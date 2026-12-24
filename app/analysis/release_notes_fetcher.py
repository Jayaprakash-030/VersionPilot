"""Download release notes for a dependency, from GitHub releases or, failing that, from PyPI.

PyPI is the Python Package Index, where Python packages are published. For a
package, this file asks PyPI for the latest version and the project's GitHub
link, then gathers the GitHub release notes between the version in use and
the latest one. The text is then read by changelog_analyzer.py. Used by the
agent pipeline's evidence step (through the tool registry) and the MCP
server. Main entry points: fetch_dependency_release_notes,
fetch_release_notes_span, fetch_release_notes and resolve_pin_lower_bound.
"""

from __future__ import annotations

import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from app.core.github_client import parse_repo_url
from app.core.retry import RetryError, run_with_retry

_NOTES_CHAR_LIMIT = 12_000


class ReleaseNotesFetcherError(Exception):
    """Raised when release notes from GitHub or package details from PyPI cannot be downloaded."""

    pass


def resolve_pin_lower_bound(version_spec: str | None) -> str | None:
    """Work out the lowest version a version rule allows, to use as the "from" version.

    A pin is an exact version ("2.31.0"); a range is a rule like ">=1.26,<3".
    The dependency parser often drops the first operator, so
    ``urllib3>=1.26,<3`` arrives here as ``1.26,<3``; a clause with no
    operator is read as ``>=``. The answer is the smallest version named by a
    ``>=``, ``>``, ``==``, ``~=`` or ``===`` clause.

    Args:
        version_spec: The version text from a dependency file, or None.

    Returns:
        A version string such as "1.26", or None when the text is empty,
        cannot be read, or has no lower bound (for example only "<3").
    """
    if not version_spec or not str(version_spec).strip():
        return None

    raw = str(version_spec).strip()
    try:
        return str(Version(raw.lstrip("vV")))
    except InvalidVersion:
        pass

    spec_set: SpecifierSet | None
    try:
        spec_set = SpecifierSet(raw)
    except InvalidSpecifier:
        parts: list[str] = []
        for part in raw.split(","):
            clause = part.strip()
            if not clause:
                continue
            if clause[0] in "<>=!~":
                parts.append(clause)
            else:
                parts.append(f">={clause}")
        try:
            spec_set = SpecifierSet(",".join(parts))
        except InvalidSpecifier:
            return None

    lower_bounds: list[Version] = []
    for spec in spec_set:
        if spec.operator in (">=", ">", "==", "~=", "==="):
            try:
                lower_bounds.append(Version(spec.version))
            except InvalidVersion:
                continue

    if not lower_bounds:
        return None
    return str(min(lower_bounds))


def _github_headers() -> dict[str, str]:
    """Build the headers for GitHub API requests, adding the GITHUB_TOKEN environment variable as a login when it is set."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "ai-health-inspector/0.1",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_release_notes(repo_url: str, timeout_seconds: int = 8) -> str | None:
    """Download the notes text of a GitHub repository's latest release.

    Args:
        repo_url: The GitHub repository link.
        timeout_seconds: How long to wait for GitHub on each try.

    Returns:
        The release notes text, or None if the latest release has no text.

    Raises:
        ReleaseNotesFetcherError: If the request fails. Because run_with_retry
            wraps every error in RetryError, this also happens when the repo
            has no releases (GitHub answers 404); the "return None on 404"
            branch below is never reached.
    """
    ref = parse_repo_url(repo_url)
    release_url = f"https://api.github.com/repos/{ref.owner}/{ref.repo}/releases/latest"
    request = Request(release_url, headers=_github_headers())

    def _operation() -> dict:
        """Make one request for the latest release and return the decoded JSON reply."""
        with urlopen(request, timeout=timeout_seconds) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        payload = run_with_retry(_operation)
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise ReleaseNotesFetcherError(f"Failed to fetch release notes: {exc}") from exc
    except RetryError as exc:
        raise ReleaseNotesFetcherError(f"Failed to fetch release notes: {exc}") from exc
    except (URLError, TimeoutError) as exc:
        raise ReleaseNotesFetcherError(f"Failed to fetch release notes: {exc}") from exc

    body = payload.get("body") if isinstance(payload, dict) else None
    if isinstance(body, str) and body.strip():
        return body
    return None


def _parse_release_tag(tag: str) -> Version | None:
    """Read a release tag like "v2.1.0" as a version (a leading "v" is dropped); return None if it is not a version."""
    cleaned = tag.strip().lstrip("vV")
    try:
        return Version(cleaned)
    except InvalidVersion:
        return None


def fetch_release_notes_span(
    repo_url: str,
    from_version: str,
    to_version: str,
    timeout_seconds: int = 8,
) -> str:
    """Join the notes of every GitHub release newer than from_version, up to and including to_version.

    Only the 30 most recent releases are looked at. Each release's notes are
    put under a "## <tag>" heading, and the joined text is cut to 12,000
    characters.

    Args:
        repo_url: The GitHub repository link.
        from_version: The version in use now (not included).
        to_version: The target version (included).
        timeout_seconds: How long to wait for GitHub on each try.

    Returns:
        The joined notes, or "" when no release in range has notes, the reply
        is not a list, or either version cannot be read.

    Raises:
        ReleaseNotesFetcherError: If the request fails. As in
            fetch_release_notes, a 404 also ends up here, because
            run_with_retry wraps it; the "return '' on 404" branch is never reached.
    """
    ref = parse_repo_url(repo_url)
    releases_url = (
        f"https://api.github.com/repos/{ref.owner}/{ref.repo}/releases?per_page=30"
    )
    request = Request(releases_url, headers=_github_headers())

    def _operation() -> list:
        """Make one request for the release list and return the decoded JSON reply."""
        with urlopen(request, timeout=timeout_seconds) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        releases = run_with_retry(_operation)
    except HTTPError as exc:
        if exc.code == 404:
            return ""
        raise ReleaseNotesFetcherError(f"Failed to fetch release list: {exc}") from exc
    except RetryError as exc:
        raise ReleaseNotesFetcherError(f"Failed to fetch release list: {exc}") from exc
    except (URLError, TimeoutError) as exc:
        raise ReleaseNotesFetcherError(f"Failed to fetch release list: {exc}") from exc

    if not isinstance(releases, list):
        return ""

    try:
        lo = Version(from_version)
        hi = Version(to_version)
    except InvalidVersion:
        return ""

    chunks: list[str] = []
    for release in releases:
        if not isinstance(release, dict):
            continue
        tag = release.get("tag_name") or ""
        ver = _parse_release_tag(str(tag))
        if ver is None or not (lo < ver <= hi):
            continue
        body = release.get("body")
        if isinstance(body, str) and body.strip():
            chunks.append(f"## {tag}\n{body.strip()}")

    return "\n\n".join(chunks)[:_NOTES_CHAR_LIMIT]


# GitHub pages that are not repositories (e.g. a Sponsors link in project_urls).
_NON_REPO_GITHUB_PATHS = frozenset({"sponsors", "orgs", "features", "marketplace", "apps"})


def _extract_github_repo_url(
    project_urls: dict[str, str] | None, home_page: str | None
) -> str | None:
    """Find the project's GitHub repository link among the links PyPI lists for it.

    Checks the project_urls values first, then the home page. Takes the
    first github.com link with an owner and repo name, skipping GitHub pages
    that are not repositories (such as Sponsors), and returns it as
    "https://github.com/<owner>/<repo>". Returns None if there is none.
    """
    candidates: list[str] = []
    if isinstance(project_urls, dict):
        candidates.extend(str(v) for v in project_urls.values() if isinstance(v, str))
    if isinstance(home_page, str) and home_page.strip():
        candidates.append(home_page.strip())

    for url in candidates:
        try:
            parsed = urlparse(url)
        except Exception:  # noqa: BLE001
            continue
        if parsed.netloc != "github.com":
            continue
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if parts and parts[0].lower() in _NON_REPO_GITHUB_PATHS:
            continue
        if len(parts) >= 2:
            return f"https://github.com/{parts[0]}/{parts[1]}"
    return None


def _pypi_fallback_notes(info: dict, latest_version: str | None, package_name: str) -> dict:
    """Build a result from PyPI's own text when no GitHub release notes were found.

    Uses the package description (cut to 4,000 characters) if there is one,
    else the one-line summary, else returns status "no_notes_available" with
    empty text. The caller then fills in from_version and version_spec.
    """
    description = info.get("description")
    if isinstance(description, str) and description.strip():
        return {
            "package": package_name,
            "status": "ok",
            "source": "pypi_description",
            "from_version": None,
            "to_version": latest_version,
            "latest_version": latest_version,
            "notes_text": description.strip()[:4000],
        }

    summary = info.get("summary")
    if isinstance(summary, str) and summary.strip():
        return {
            "package": package_name,
            "status": "ok",
            "source": "pypi_summary",
            "from_version": None,
            "to_version": latest_version,
            "latest_version": latest_version,
            "notes_text": summary.strip(),
        }

    return {
        "package": package_name,
        "status": "no_notes_available",
        "source": "none",
        "from_version": None,
        "to_version": latest_version,
        "latest_version": latest_version,
        "notes_text": "",
    }


def fetch_dependency_release_notes(
    package_name: str,
    version: str | None = None,
    timeout_seconds: int = 8,
) -> dict:
    """Get the release notes that matter for upgrading one package from its current version to the latest.

    Steps, stopping at the first that gives text:
    1. Ask PyPI for the latest version and the project's GitHub link.
    2. If the version in use is already the latest or newer, return
       status "up_to_date" with no notes.
    3. If it is behind, join the GitHub release notes between the two
       versions (source "github_release_span").
    4. Otherwise use the latest GitHub release's notes (source
       "github_latest_release_fallback", or "unpinned_latest_fallback" when
       no version was given).
    5. Otherwise use PyPI's description or summary (_pypi_fallback_notes).
    GitHub failures in steps 3 and 4 are swallowed and the next step is tried.

    Args:
        package_name: The PyPI package name.
        version: The version text from the dependency file, or None if
            unpinned; the "from" version is worked out with resolve_pin_lower_bound.
        timeout_seconds: How long to wait on each request try.

    Returns:
        A dict with package, status, source, from_version, to_version,
        latest_version, notes_text and version_spec, plus upstream_repo_url
        when a GitHub link was found.

    Raises:
        ReleaseNotesFetcherError: If the PyPI request fails. Because
            run_with_retry wraps every error, this includes an unknown
            package (404); the "not_found" result below is never reached.
    """
    # Always use project JSON so latest_version is the true latest on PyPI.
    pypi_url = f"https://pypi.org/pypi/{package_name}/json"
    request = Request(
        pypi_url,
        headers={
            "Accept": "application/json",
            "User-Agent": "ai-health-inspector/0.1",
        },
    )

    def _operation() -> dict:
        """Make one request to PyPI for the package's details and return the decoded JSON reply."""
        with urlopen(request, timeout=timeout_seconds) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        payload = run_with_retry(_operation)
    except HTTPError as exc:
        if exc.code == 404:
            return {
                "package": package_name,
                "status": "not_found",
                "source": "none",
                "from_version": resolve_pin_lower_bound(version),
                "to_version": None,
                "latest_version": None,
                "notes_text": "",
                "version_spec": version,
            }
        raise ReleaseNotesFetcherError(
            f"Failed to fetch package metadata for {package_name}: {exc}"
        ) from exc
    except RetryError as exc:
        raise ReleaseNotesFetcherError(
            f"Failed to fetch package metadata for {package_name}: {exc}"
        ) from exc
    except (URLError, TimeoutError) as exc:
        raise ReleaseNotesFetcherError(
            f"Failed to fetch package metadata for {package_name}: {exc}"
        ) from exc

    info = payload.get("info", {}) if isinstance(payload, dict) else {}
    latest_version = info.get("version") if isinstance(info.get("version"), str) else None
    project_urls = info.get("project_urls")
    home_page = info.get("home_page")
    github_repo_url = _extract_github_repo_url(project_urls, home_page)
    from_version = resolve_pin_lower_bound(version)

    base = {
        "package": package_name,
        "from_version": from_version,
        "to_version": latest_version,
        "latest_version": latest_version,
        "upstream_repo_url": github_repo_url,
        "version_spec": version,
    }

    if from_version and latest_version:
        try:
            if Version(from_version) >= Version(latest_version):
                return {
                    **base,
                    "status": "up_to_date",
                    "source": "none",
                    "notes_text": "",
                }
        except InvalidVersion:
            pass

    if github_repo_url and from_version and latest_version:
        try:
            if Version(from_version) < Version(latest_version):
                span_notes = fetch_release_notes_span(
                    github_repo_url,
                    from_version=from_version,
                    to_version=latest_version,
                    timeout_seconds=timeout_seconds,
                )
                if span_notes.strip():
                    return {
                        **base,
                        "status": "ok",
                        "source": "github_release_span",
                        "notes_text": span_notes,
                    }
        except (InvalidVersion, ReleaseNotesFetcherError):
            pass

    if github_repo_url:
        try:
            notes_text = fetch_release_notes(
                github_repo_url, timeout_seconds=timeout_seconds
            )
        except ReleaseNotesFetcherError:
            notes_text = None
        if notes_text:
            if version:
                source = "github_latest_release_fallback"
            else:
                source = "unpinned_latest_fallback"
            return {
                **base,
                "status": "ok",
                "source": source,
                "notes_text": notes_text,
            }

    fallback = _pypi_fallback_notes(info, latest_version, package_name)
    fallback["from_version"] = from_version
    fallback["to_version"] = latest_version
    fallback["version_spec"] = version
    if github_repo_url:
        fallback["upstream_repo_url"] = github_repo_url
    return fallback
