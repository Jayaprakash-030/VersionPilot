"""Find and read a project's dependency files (requirements.txt and pyproject.toml).

Turns the text of these files into DependencySpec records (package name plus
version). The parse_* functions work on text and are shared with the
local-folder scan (local_project.py). fetch_dependencies downloads the files
from a GitHub repository through the GitHub API and is used by the V1
pipeline. Main entry points: fetch_dependencies, parse_requirements_specs and
parse_pyproject_specs.
"""

from __future__ import annotations

import base64
import json
import os
import re
import tomllib
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from .github_client import parse_repo_url
from .http import USER_AGENT
from .models import DependencySpec
from .retry import RetryError, run_with_retry


class DependencyParserError(Exception):
    """Raised when dependency files cannot be fetched or parsed.

    A "manifest" in this file means a dependency file (requirements.txt or
    pyproject.toml).
    """
    pass


MANIFEST_FILENAMES = frozenset({"requirements.txt", "pyproject.toml"})
MAX_MANIFEST_FILES = 20

_NAME_SEPARATORS = re.compile(r"[-_.]+")
# Fallback for lines PEP 508 rejects: a name, optional [extras], then the rule.
_FALLBACK_SPLIT = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(?P<rule>.*)$")


def _github_headers() -> dict[str, str]:
    """Build the headers for GitHub API requests, adding the GITHUB_TOKEN environment variable as a login when it is set.

    A token raises GitHub's rate limit and allows private repos.
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def normalize_package_name(name: str) -> str:
    """Normalize a package name the way PyPI does (PEP 503).

    Lower-cases the name and turns every run of "-", "_" and "." into a
    single "-", so "Django", "typing_extensions" and "Typing.Extensions"
    compare equal to "django" and "typing-extensions".
    """
    return _NAME_SEPARATORS.sub("-", name.strip()).lower()


def decode_manifest_bytes(data: bytes, name: str = "dependency file") -> str:
    """Turn the raw bytes of a dependency file into text.

    Handles the encodings these files show up in: UTF-8 with or without a
    byte-order mark (Windows Notepad adds one) and UTF-16 (PowerShell's
    "pip freeze > requirements.txt" writes it), detected by its byte-order
    mark or by the zero bytes every ASCII character carries in UTF-16.

    Raises:
        DependencyParserError: If the bytes are none of these, so the caller
            can note the file and carry on with the others.
    """
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    elif data[:2].count(b"\x00") == 1 and len(data) % 2 == 0:
        encoding = "utf-16-le" if data[1:2] == b"\x00" else "utf-16-be"
    else:
        encoding = "utf-8-sig"
    try:
        return data.decode(encoding)
    except UnicodeDecodeError as exc:
        raise DependencyParserError(f"{name} is not UTF-8 or UTF-16 text") from exc


def version_from_specifiers(spec_set: SpecifierSet) -> str | None:
    """Pick the one version that best describes a set of version clauses, or None if none is named.

    An exact pin ("==4.2.0" or "===4.2.0") wins, because that is the version
    actually installed. Otherwise the largest lower bound from a ">=", ">",
    "~=" or wildcard "==" clause is used, since every bound must hold at once:
    ">=3.0" together with ">=4.0" means at least 4.0. Shared with
    release_notes_fetcher.resolve_pin_lower_bound.
    """
    pins: list[Version] = []
    bounds: list[Version] = []
    for spec in spec_set:
        if spec.operator not in (">=", ">", "==", "~=", "==="):
            continue
        is_wildcard = spec.version.endswith(".*")
        try:
            version = Version(spec.version[:-2] if is_wildcard else spec.version)
        except InvalidVersion:
            continue
        if spec.operator in ("==", "===") and not is_wildcard:
            pins.append(version)
        else:
            bounds.append(version)
    if pins:
        return str(max(pins))
    if bounds:
        return str(max(bounds))
    return None


def lower_bound_of(specifier: str | None) -> str | None:
    """Return the version a version rule points at, or None if it names none.

    An exact "==" pin wins, so "==4.2.0,>=3.0" gives "4.2.0". Without a pin
    the largest lower bound is used, so ">=2.0,<3" gives "2.0" and
    ">=3.0,>=4.0" gives "4.0". Rules with no lower bound, such as "<3" or
    "!=1.5", give None, as does text that is not a valid PEP 440 rule.
    """
    if not specifier:
        return None
    try:
        spec_set = SpecifierSet(specifier)
    except InvalidSpecifier:
        return None
    return version_from_specifiers(spec_set)


_OPERATOR_ORDER = {"===": 0, "==": 0, "~=": 1, ">=": 2, ">": 2, "!=": 3, "<=": 4, "<": 4}


def _clean_specifier(spec_set: SpecifierSet) -> str | None:
    """Write a SpecifierSet as one stable string, lower bounds first (">=2.0,<3"), or None when empty."""
    clauses = sorted(
        spec_set,
        key=lambda spec: (_OPERATOR_ORDER.get(spec.operator, 5), spec.version, spec.operator),
    )
    return ",".join(str(spec) for spec in clauses) or None


def _spec_from_rule(name: str, rule: str | None) -> DependencySpec:
    """Build a DependencySpec from a name and a PEP 440 version rule (or None)."""
    specifier = rule.strip() if rule and rule.strip() else None
    if specifier:
        try:
            specifier = _clean_specifier(SpecifierSet(specifier))
        except InvalidSpecifier:
            pass
    return DependencySpec(
        name=normalize_package_name(name),
        version=lower_bound_of(specifier),
        specifier=specifier,
    )


def _extract_name_version(dep: str) -> DependencySpec | None:
    """Split one requirement line, such as "requests[socks]>=2.0,<3; python_version>'3.8'", into name and version rule.

    The line is read with the packaging library's PEP 508 parser, which
    understands extras ("[socks]"), environment markers (the part after
    ";"), URL forms ("pkg @ https://...") and multi-clause rules. The name is
    normalized (normalize_package_name), the rule is kept whole in
    ``specifier`` (">=2.0,<3"), and ``version`` is its lower bound ("2.0").
    Lines the strict parser rejects, such as "pkg>=1.0 # note" or a stray
    space inside the rule, fall back to a simple split at the first operator.

    Returns:
        A DependencySpec, or None for a blank line or a line with no name.
    """
    base = dep.split(" #", 1)[0].strip()
    if not base or base.startswith("#"):
        return None

    try:
        requirement = Requirement(base)
    except InvalidRequirement:
        requirement = None

    if requirement is not None:
        return _spec_from_rule(requirement.name, str(requirement.specifier) or None)

    base = base.split(";", 1)[0].strip()
    match = _FALLBACK_SPLIT.match(base)
    if not match:
        return None
    name = match.group("name").strip()
    if not name:
        return None
    rule = match.group("rule").replace(" ", "") or None
    return _spec_from_rule(name, rule)


def _poetry_rule_to_pep440(rule: str) -> str:
    """Translate Poetry's "^" and "~" version rules into PEP 440, leaving anything else unchanged.

    Poetry is another Python packaging tool with its own shorthand:
    "^1.2.3" means ">=1.2.3,<2.0.0" (the first non-zero part may not change)
    and "~1.2" means ">=1.2,<1.3". "*" means any version and gives "".
    Comma-separated clauses are translated one by one.
    """
    clauses: list[str] = []
    for raw_clause in rule.split(","):
        clause = raw_clause.strip()
        if not clause or clause == "*":
            continue
        if clause[0] in "^~" and not clause.startswith("~="):
            operator, raw_version = clause[0], clause[1:].strip()
            try:
                release = Version(raw_version).release
            except InvalidVersion:
                clauses.append(clause)
                continue
            if operator == "^":
                upper_index = next((i for i, part in enumerate(release) if part != 0), len(release) - 1)
            else:
                upper_index = 1 if len(release) > 1 else 0
            upper = list(release[: upper_index + 1])
            upper[-1] += 1
            upper += [0] * (len(release) - len(upper))
            clauses.append(f">={raw_version},<{'.'.join(str(n) for n in upper)}")
            continue
        if clause[0].isdigit():
            clauses.append(f"=={clause}")
            continue
        clauses.append(clause)
    return ",".join(clauses)


def _combine_specs(first: DependencySpec, second: DependencySpec) -> DependencySpec:
    """Merge two entries for the same package into one, joining their version rules.

    "pkg>=1.0" and "pkg<2" become ">=1.0,<2". A side with no rule adds
    nothing. If the two rules cannot be joined (one is not valid PEP 440, or
    both pin different exact versions, as two subprojects in one repo might),
    the first entry is kept unchanged.
    """
    if not second.specifier:
        return first
    if not first.specifier:
        return DependencySpec(first.name, second.version, second.specifier)
    try:
        left, right = SpecifierSet(first.specifier), SpecifierSet(second.specifier)
    except InvalidSpecifier:
        return first
    pins = {s.version for s in list(left) + list(right) if s.operator in ("==", "===")}
    if len(pins) > 1:
        return first
    merged = _clean_specifier(left & right)
    return DependencySpec(first.name, lower_bound_of(merged), merged)


def _merge_into(specs: list[DependencySpec], index: dict[str, int], spec: DependencySpec) -> None:
    """Add one spec to a list, or merge it into the entry already there for the same package."""
    if spec.name in index:
        position = index[spec.name]
        specs[position] = _combine_specs(specs[position], spec)
        return
    index[spec.name] = len(specs)
    specs.append(spec)


# A "#" at the start of a line or after whitespace starts a comment, as in pip.
_REQUIREMENT_COMMENT = re.compile(r"(?:^|\s)#.*$")
# Per-requirement pip options such as "--hash=sha256:..." start at whitespace
# followed by "-" or "--" and run to the end of the line.
_REQUIREMENT_OPTIONS = re.compile(r"\s-{1,2}[A-Za-z].*$")


def _requirement_lines(requirements_text: str) -> list[str]:
    """Turn requirements.txt text into one clean requirement per item, the way pip reads the file.

    Lines ending in "\\" are joined with the next line (pip-compile and
    hash-locked files split each entry this way), comments are removed, and
    per-requirement pip options such as "--hash=sha256:..." are dropped.
    Lines that are only an option (-r, -c, -e, --index-url, --hash, ...) are
    skipped, since they name no package of their own.
    """
    logical: list[str] = []
    pending = ""
    for raw_line in requirements_text.splitlines():
        line = raw_line.rstrip()
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        logical.append(pending + line)
        pending = ""
    if pending:
        logical.append(pending)

    cleaned: list[str] = []
    for line in logical:
        line = _REQUIREMENT_COMMENT.sub("", line).strip()
        if not line or line.startswith("-"):
            continue
        line = _REQUIREMENT_OPTIONS.sub("", " " + line).strip()
        if line:
            cleaned.append(line)
    return cleaned


def parse_requirements_specs(requirements_text: str) -> list[DependencySpec]:
    """Turn the text of a requirements.txt file into a list of dependencies, one per package name.

    The text is first read the way pip reads it (see _requirement_lines):
    continued lines are joined and comments and per-line options such as
    "--hash=..." are dropped. Lines that are only an option (-r, -c, -e,
    --index-url and so on) are skipped. If a package appears twice, the two
    entries are merged into one, joining their version rules (see
    _combine_specs).
    """
    specs: list[DependencySpec] = []
    index: dict[str, int] = {}

    for line in _requirement_lines(requirements_text):
        spec = _extract_name_version(line)
        if spec:
            _merge_into(specs, index, spec)

    return specs


def parse_requirements_text(requirements_text: str) -> list[str]:
    """Return just the package names from requirements.txt text (a thin wrapper over parse_requirements_specs)."""
    return [spec.name for spec in parse_requirements_specs(requirements_text)]


def parse_pyproject_specs(pyproject_text: str) -> list[DependencySpec]:
    """Turn the text of a pyproject.toml file into a list of dependencies, one per package name.

    It reads three places, in this order: [project] dependencies, every group
    in [project.optional-dependencies], and [tool.poetry.dependencies]
    (Poetry is another Python packaging tool; its "python" entry is skipped).
    A package listed more than once becomes one entry with the version rules
    joined (see _combine_specs). Poetry's "^1.2" and "~1.2" rules are
    translated into PEP 440 (">=1.2,<2.0") so they can be compared.

    Raises:
        DependencyParserError: If the text is not valid TOML (the config
            file format pyproject.toml uses).
    """
    try:
        data = tomllib.loads(pyproject_text)
    except tomllib.TOMLDecodeError as exc:
        raise DependencyParserError("Could not parse pyproject.toml") from exc

    if not isinstance(data, dict):
        return []
    specs: list[DependencySpec] = []
    index: dict[str, int] = {}

    def _table(parent: object, key: str) -> dict:
        """Return parent[key] when both are tables (dicts), else an empty dict, so "project = 'x'" is skipped, not a crash."""
        if not isinstance(parent, dict):
            return {}
        value = parent.get(key)
        return value if isinstance(value, dict) else {}

    project = _table(data, "project")
    poetry = _table(_table(data, "tool"), "poetry")

    def _add_raw_dep(raw_dep: str) -> None:
        """Parse one requirement string and add it to the results, merging with an earlier entry for the same package."""
        spec = _extract_name_version(raw_dep)
        if spec:
            _merge_into(specs, index, spec)

    # PEP 621 style: [project] dependencies = [...]
    project_deps = project.get("dependencies", [])
    if isinstance(project_deps, list):
        for dep in project_deps:
            if isinstance(dep, str):
                _add_raw_dep(dep)

    # PEP 621 optional dependencies: [project.optional-dependencies]
    optional_deps = project.get("optional-dependencies", {})
    if isinstance(optional_deps, dict):
        for dep_list in optional_deps.values():
            if isinstance(dep_list, list):
                for dep in dep_list:
                    if isinstance(dep, str):
                        _add_raw_dep(dep)

    # Poetry style: [tool.poetry.dependencies]
    poetry_deps = poetry.get("dependencies", {})
    if isinstance(poetry_deps, dict):
        for name, value in poetry_deps.items():
            if name.lower() == "python":
                continue

            rule: str | None = None
            if isinstance(value, str):
                rule = value.strip() or None
            elif isinstance(value, dict):
                raw_version = value.get("version")
                if isinstance(raw_version, str):
                    rule = raw_version.strip() or None

            if rule:
                rule = _poetry_rule_to_pep440(rule) or None
            _merge_into(specs, index, _spec_from_rule(str(name), rule))

    return specs


def parse_pyproject_text(pyproject_text: str) -> list[str]:
    """Return just the package names from pyproject.toml text (a thin wrapper over parse_pyproject_specs)."""
    return [spec.name for spec in parse_pyproject_specs(pyproject_text)]


def _fetch_file_content(repo_url: str, path: str, timeout_seconds: int = 8) -> str:
    """Download one file from a GitHub repo and return its text.

    GitHub's Contents API sends the file base64-encoded (binary-safe text
    encoding), so this decodes it to UTF-8 text. It reads the default branch.

    Raises:
        HTTPError: For an error not worth retrying, such as 404 (no such file).
        RetryError: If a temporary failure (network, 429, 5xx) kept failing.
        DependencyParserError: If the file is not readable text.
    """
    ref = parse_repo_url(repo_url)
    api_url = f"https://api.github.com/repos/{ref.owner}/{ref.repo}/contents/{path}"

    request = Request(
        api_url,
        headers=_github_headers(),
    )

    def _operation() -> dict:
        """Send the request once and return the decoded JSON reply."""
        with urlopen(request, timeout=timeout_seconds) as response:
            return json.loads(response.read().decode("utf-8"))

    payload = run_with_retry(_operation)
    encoded = payload.get("content", "")
    if not encoded:
        return ""
    try:
        raw = base64.b64decode(encoded)
    except ValueError as exc:
        raise DependencyParserError(f"{path} could not be decoded") from exc
    return decode_manifest_bytes(raw, path)


def _fetch_default_branch(repo_url: str, timeout_seconds: int = 8) -> str:
    """Ask GitHub for the repo's default branch name, falling back to "main" if the reply has none.

    Raises:
        HTTPError: For an error not worth retrying, such as 404.
        RetryError: If a temporary failure kept failing.
    """
    ref = parse_repo_url(repo_url)
    api_url = f"https://api.github.com/repos/{ref.owner}/{ref.repo}"

    request = Request(
        api_url,
        headers=_github_headers(),
    )

    def _operation() -> dict:
        """Send the request once and return the decoded JSON reply."""
        with urlopen(request, timeout=timeout_seconds) as response:
            return json.loads(response.read().decode("utf-8"))

    payload = run_with_retry(_operation)
    branch = payload.get("default_branch")
    return str(branch or "main")


def _discover_dependency_manifest_paths(
    repo_url: str,
    timeout_seconds: int = 8,
) -> list[str]:
    """List the paths of every requirements.txt and pyproject.toml in a GitHub repo.

    Looks up the default branch, then fetches its full file tree in one
    request and keeps files with those exact names. Paths are sorted
    alphabetically and capped at MAX_MANIFEST_FILES (20). Unlike the local
    scan, nothing is skipped (virtual environments or vendored folders are
    included) and ordering is plain alphabetical, not by depth.

    Raises:
        HTTPError: For an error not worth retrying, such as 404.
        RetryError: If a temporary failure kept failing.
    """
    ref = parse_repo_url(repo_url)
    default_branch = _fetch_default_branch(repo_url, timeout_seconds=timeout_seconds)
    api_url = (
        f"https://api.github.com/repos/{ref.owner}/{ref.repo}"
        f"/git/trees/{default_branch}?recursive=1"
    )

    request = Request(
        api_url,
        headers=_github_headers(),
    )

    def _operation() -> dict:
        """Send the request once and return the decoded JSON reply."""
        with urlopen(request, timeout=timeout_seconds) as response:
            return json.loads(response.read().decode("utf-8"))

    payload = run_with_retry(_operation)
    paths: list[str] = []
    for entry in payload.get("tree", []):
        if entry.get("type") != "blob":
            continue
        path = str(entry.get("path", ""))
        if Path(path).name in MANIFEST_FILENAMES:
            paths.append(path)

    return sorted(paths)[:MAX_MANIFEST_FILES]


def _merge_dependency_specs(spec_groups: list[list[DependencySpec]]) -> list[DependencySpec]:
    """Join several dependency lists into one entry per package, merging version rules.

    Names are compared after PEP 503 normalization. Rules are joined as in
    _combine_specs, so two files that pin different exact versions keep the
    first file's pin. Also used by local_project.py, even though the leading
    underscore marks it as private to this file.
    """
    merged: list[DependencySpec] = []
    index: dict[str, int] = {}
    for specs in spec_groups:
        for spec in specs:
            normalized = DependencySpec(
                normalize_package_name(spec.name), spec.version, spec.specifier
            )
            _merge_into(merged, index, normalized)
    return merged


def fetch_dependencies(repo_url: str, timeout_seconds: int = 8) -> list[DependencySpec]:
    """Download and parse every dependency file in a GitHub repo and merge the results.

    Called by the V1 pipeline. It finds the files with
    _discover_dependency_manifest_paths, downloads each with
    _fetch_file_content, parses it, and merges with _merge_dependency_specs.
    Individual failures are collected as error messages rather than stopping.

    Returns:
        The merged dependency list if at least one file was downloaded (even
        if that list is empty). An empty list if no dependency files were
        found and nothing failed.

    Raises:
        DependencyParserError: If no file could be downloaded and at least one
            error happened; the message joins all the errors.
        GitHubClientError: If the URL is not a valid GitHub URL (not caught here).

    A 404 from GitHub (no such repo or file) is not an error here: it just
    means there is nothing to read at that path.
    """
    dependency_groups: list[list[DependencySpec]] = []
    manifest_available = False
    errors: list[str] = []

    try:
        manifest_paths = _discover_dependency_manifest_paths(
            repo_url,
            timeout_seconds=timeout_seconds,
        )
    except HTTPError as exc:
        if exc.code == 404:
            manifest_paths = []
        else:
            errors.append(f"dependency manifest discovery failed: {exc}")
            manifest_paths = []
    except (RetryError, URLError, TimeoutError) as exc:
        errors.append(f"dependency manifest discovery failed: {exc}")
        manifest_paths = []

    for path in manifest_paths:
        try:
            manifest_text = _fetch_file_content(
                repo_url,
                path,
                timeout_seconds=timeout_seconds,
            )
            manifest_available = True
            if Path(path).name == "requirements.txt":
                dependency_groups.append(parse_requirements_specs(manifest_text))
            elif Path(path).name == "pyproject.toml" and manifest_text:
                dependency_groups.append(parse_pyproject_specs(manifest_text))
        except HTTPError as exc:
            if exc.code != 404:
                errors.append(f"{path} fetch failed: {exc}")
        except DependencyParserError as exc:
            errors.append(f"{path} parse failed: {exc}")
        except (ValueError, TypeError, AttributeError) as exc:
            errors.append(f"{path} parse failed: {type(exc).__name__}: {exc}")
        except (RetryError, URLError, TimeoutError) as exc:
            errors.append(f"{path} fetch failed: {exc}")

    merged = _merge_dependency_specs(dependency_groups)

    # If at least one dependency source is available, use what we have.
    if manifest_available:
        return merged

    # Neither file found: valid case, repo may not declare dependencies here.
    if not errors:
        return []

    raise DependencyParserError("; ".join(errors))
