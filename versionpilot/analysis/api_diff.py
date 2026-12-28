"""Compare a package's old and new versions directly, to catch API breaks the release notes never mention.

Release notes are written by people and often leave things out. This module
downloads both versions of a package from PyPI into a private cache folder
(never the user's environment, and nothing is installed or run), reads their
code with griffe (the open-source tool behind mkdocstrings) and lists what
changed between them: functions and classes that were removed, ones that
look renamed or moved, and changed arguments (removed, moved, newly
required, changed default). No AI model is involved, so it works without any
API key.

The result is a rules dict in the same shape DeprecatedAPIScanner reads, so
the existing code scan finds the lines that use those names. Every rule is
marked ``"source": "api_diff"`` so reports can say where a finding came
from; merge_rules combines these rules with the ones the LLM read from the
release notes.

Safety and limits:
- Only wheel or source archives from files.pythonhosted.org are downloaded,
  their sha256 is checked, they are size-limited, and only .py/.pyi files
  (plus compiled-module names) are unpacked, with path checks.
- griffe runs in a separate ``python -I`` process with a time limit
  (_api_diff_worker.py). By default it only reads the files ("static
  loading") and never imports the package.
- Compiled modules (.so/.pyd) with no .pyi stub cannot be read statically,
  so the result is "partial" and names them. Setting
  VERSIONPILOT_API_DIFF_INSPECT=1 lets griffe import those modules to read
  them; that runs the package's own code, so it happens only in its own
  separate process per version, with a time limit, and is off by default.

Main entry points: compare_package_versions, merge_rules.
Needs the optional griffe dependency: pip install "versionpilot[api-diff]".
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable
from urllib.parse import quote, urlparse
from urllib.request import Request, build_opener

from packaging.tags import sys_tags
from packaging.version import InvalidVersion, Version

from versionpilot.analysis.release_notes_fetcher import (
    _SameHostRedirectHandler,
    _check_download_url,
    _read_limited,
)
from versionpilot.core.http import USER_AGENT

SOURCE = "api_diff"
CHANGELOG_SOURCE = "changelog"
BOTH_SOURCES = "changelog+api_diff"

# Download and unpack limits for one package version.
MAX_ARCHIVE_BYTES = 80_000_000
MAX_UNPACKED_BYTES = 400_000_000
MAX_ARCHIVE_FILES = 40_000
DOWNLOAD_SECONDS = 120.0
# How long the griffe process may run for one comparison.
COMPARE_TIMEOUT_SECONDS = 180
INSPECT_TIMEOUT_SECONDS = 120
# Top-level modules compared per package (most packages have one).
MAX_MODULES = 8

_KEEP_SUFFIXES = (".py", ".pyi")
_COMPILED_SUFFIXES = (".so", ".pyd")
_SKIP_TOP_LEVEL = {"tests", "test", "testing", "docs", "doc", "examples", "benchmarks", "setup", "conftest"}
_WORKER = Path(__file__).with_name("_api_diff_worker.py")
_DOWNLOAD_HOST = "files.pythonhosted.org"

_SEVERITY_RANK = {"high": 3, "medium": 2, "low": 1}


class ApiDiffError(Exception):
    """A step of the comparison failed; the message says which and why."""


# Network access goes through this one function, which tests replace.
def _http_get(url: str, *, max_bytes: int, timeout_seconds: int = 20) -> bytes:
    """Download one https URL with VersionPilot's safety checks (public host, same-host redirects, size and time limits)."""
    _check_download_url(url)
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    opener = build_opener(_SameHostRedirectHandler)
    deadline = time.monotonic() + DOWNLOAD_SECONDS
    with opener.open(request, timeout=timeout_seconds) as response:
        return _read_limited(response, max_bytes=max_bytes, deadline=deadline)


def griffe_available() -> bool:
    """True when the optional griffe package is installed."""
    return importlib.util.find_spec("griffe") is not None


def inspection_enabled() -> bool:
    """True when VERSIONPILOT_API_DIFF_INSPECT asks griffe to import compiled modules (off by default)."""
    return os.environ.get("VERSIONPILOT_API_DIFF_INSPECT", "").strip().lower() in {"1", "true", "yes", "on"}


def api_diff_enabled() -> bool:
    """False when VERSIONPILOT_API_DIFF is set to 0/false/off, so the comparison can be turned off."""
    return os.environ.get("VERSIONPILOT_API_DIFF", "").strip().lower() not in {"0", "false", "no", "off"}


def default_cache_dir() -> Path:
    """Where downloaded package files are kept: $VERSIONPILOT_CACHE_DIR, else the user cache folder."""
    configured = os.environ.get("VERSIONPILOT_CACHE_DIR")
    if configured:
        return Path(configured) / "packages"
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "versionpilot" / "packages"


def _normalize(name: str) -> str:
    """PyPI's name rule: "My_Package" and "my-package" are the same project."""
    return re.sub(r"[-_.]+", "-", name).lower()


# ----------------------------------------------------------------------
# Download and unpack
# ----------------------------------------------------------------------


def _pick_file(files: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Choose which file of a release to download.

    Static reading only needs the .py and .pyi files, which are the same in
    every wheel of a release, so: a pure-Python wheel first, then a wheel
    built for this computer (useful if inspection is turned on), then any
    wheel, then the source archive.
    """
    wheels = [f for f in files if f.get("packagetype") == "bdist_wheel" and not f.get("yanked")]
    for wheel in wheels:
        if str(wheel.get("filename", "")).endswith("-none-any.whl"):
            return wheel
    supported = {str(tag) for tag in sys_tags()}
    for wheel in wheels:
        stem = str(wheel.get("filename", ""))[: -len(".whl")]
        parts = stem.split("-")
        if len(parts) >= 5:
            py, abi, plat = parts[-3], parts[-2], parts[-1]
            tags = {f"{p}-{a}-{pl}" for p in py.split(".") for a in abi.split(".") for pl in plat.split(".")}
            if tags & supported:
                return wheel
    if wheels:
        return wheels[0]
    for sdist in files:
        name = str(sdist.get("filename", ""))
        if sdist.get("packagetype") == "sdist" and name.endswith((".tar.gz", ".zip", ".tgz")):
            return sdist
    return None


def _safe_member(name: str) -> PurePosixPath | None:
    """Return a relative path for an archive member, or None when it is unsafe (absolute, "..", odd characters)."""
    path = PurePosixPath(name.replace("\\", "/"))
    if path.is_absolute() or not path.parts or ".." in path.parts:
        return None
    if any(part in ("", ".") or ":" in part for part in path.parts):
        return None
    return path


def _wanted(path: PurePosixPath) -> bool:
    """True for files worth unpacking: Python source, stubs, compiled modules and a wheel's top_level.txt."""
    name = path.name
    if name == "top_level.txt" and path.parent.name.endswith(".dist-info"):
        return True
    return name.endswith(_KEEP_SUFFIXES) or name.endswith(_COMPILED_SUFFIXES) or ".cpython-" in name


def _unpack(data: bytes, filename: str, dest: Path) -> None:
    """Unpack the wanted files of a wheel, zip or tar archive into dest, within the size and count limits."""
    total = 0
    count = 0

    def write(member: PurePosixPath, payload: bytes) -> None:
        nonlocal total, count
        total += len(payload)
        count += 1
        if total > MAX_UNPACKED_BYTES or count > MAX_ARCHIVE_FILES:
            raise ApiDiffError(f"{filename} is too large to unpack")
        target = dest.joinpath(*member.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)

    if filename.endswith((".whl", ".zip")):
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as exc:
            raise ApiDiffError(f"{filename} is not a valid archive") from exc
        with archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                member = _safe_member(info.filename)
                if member is None or not _wanted(member):
                    continue
                if info.file_size > MAX_UNPACKED_BYTES:
                    raise ApiDiffError(f"{filename} is too large to unpack")
                write(member, archive.read(info))
        return

    try:
        archive = tarfile.open(fileobj=io.BytesIO(data), mode="r:*")
    except tarfile.TarError as exc:
        raise ApiDiffError(f"{filename} is not a valid archive") from exc
    with archive:
        for info in archive:
            if not info.isfile():
                continue  # links, devices and folders are never unpacked
            member = _safe_member(info.name)
            if member is None or not _wanted(member):
                continue
            if info.size > MAX_UNPACKED_BYTES:
                raise ApiDiffError(f"{filename} is too large to unpack")
            handle = archive.extractfile(info)
            if handle is not None:
                write(member, handle.read())


def _source_root(unpacked: Path, archive_name: str) -> Path:
    """The folder a version's top-level modules sit in: the wheel root, or a source archive's project or src/ folder."""
    if archive_name.endswith(".whl"):
        return unpacked
    entries = [p for p in unpacked.iterdir() if not p.name.startswith(".")]
    if any(p.name.endswith(".dist-info") for p in entries):
        return unpacked
    if len(entries) == 1 and entries[0].is_dir():
        project = entries[0]
        for sub in ("src", "lib"):
            candidate = project / sub
            if candidate.is_dir() and top_level_modules(candidate):
                return candidate
        return project
    return unpacked


def top_level_modules(root: Path) -> list[str]:
    """Import names found at the top of an unpacked version (sklearn for scikit-learn, yaml for PyYAML).

    A wheel's top_level.txt is used when present; otherwise every folder
    with Python files in it and every top-level .py/.pyi file counts, except
    tests, docs, setup scripts and other non-library names.
    """
    names: list[str] = []
    for info in root.glob("*.dist-info/top_level.txt"):
        for line in info.read_text(encoding="utf-8", errors="replace").splitlines():
            name = line.strip().split("/")[0]
            if name and name.isidentifier() and name not in names and not name.startswith("_"):
                names.append(name)
    if names:
        return [n for n in names if (root / n).exists() or any(root.glob(f"{n}.py*"))] or names
    for entry in sorted(root.iterdir()):
        stem = entry.name.split(".")[0]
        if not stem.isidentifier() or stem.startswith("_") or stem.lower() in _SKIP_TOP_LEVEL:
            continue
        if entry.is_dir():
            if entry.name.endswith((".dist-info", ".data", ".egg-info")):
                continue
            if any(entry.glob("*.py")) or any(entry.glob("*.pyi")):
                if stem not in names:
                    names.append(stem)
        elif entry.name.endswith(_KEEP_SUFFIXES) and stem not in names:
            names.append(stem)
    return names


def compiled_without_stubs(root: Path, modules: list[str]) -> list[str]:
    """Dotted names of compiled modules (.so/.pyd) that have no .py or .pyi next to them.

    Static loading cannot see inside these, so anything removed from them
    would be missed.
    """
    found: list[str] = []
    for module in modules:
        base = root / module
        candidates = list(base.rglob("*")) if base.is_dir() else list(root.glob(f"{module}.*"))
        for path in candidates:
            name = path.name
            if not (name.endswith(_COMPILED_SUFFIXES) or ".cpython-" in name):
                continue
            stem = name.split(".")[0]
            if (path.parent / f"{stem}.pyi").exists() or (path.parent / f"{stem}.py").exists():
                continue
            if (path.parent / stem).is_dir():
                continue
            relative = path.parent.relative_to(root).parts + (stem,)
            if any(part.startswith("_") for part in relative):
                continue  # private compiled helpers rarely hold public API
            found.append(".".join(relative))
    return sorted(set(found))


def fetch_version(package: str, version: str, cache_dir: Path | None = None) -> Path:
    """Download and unpack one version of a package into the cache; return the folder its modules are in.

    A version already in the cache is reused. Nothing is installed and no
    code from the package runs.

    Raises:
        ApiDiffError: When PyPI has no such version or file, the download
            fails or is refused, the checksum does not match, or the archive
            is too big or broken.
    """
    cache = Path(cache_dir) if cache_dir else default_cache_dir()
    folder = cache / _normalize(package) / version
    done = folder / ".complete"
    if done.exists():
        return _source_root(folder / "files", done.read_text(encoding="utf-8").strip())

    url = f"https://pypi.org/pypi/{quote(_normalize(package))}/{quote(version)}/json"
    try:
        info = json.loads(_http_get(url, max_bytes=20_000_000).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ApiDiffError(f"could not read {package} {version} from PyPI: {exc}") from exc
    files = info.get("urls") if isinstance(info, dict) else None
    chosen = _pick_file(files if isinstance(files, list) else [])
    if chosen is None:
        raise ApiDiffError(f"{package} {version} has no wheel or source archive on PyPI")
    file_url = str(chosen.get("url", ""))
    if urlparse(file_url).hostname != _DOWNLOAD_HOST or urlparse(file_url).scheme != "https":
        raise ApiDiffError(f"{package} {version} file is not on {_DOWNLOAD_HOST}")
    size = chosen.get("size")
    if isinstance(size, int) and size > MAX_ARCHIVE_BYTES:
        raise ApiDiffError(f"{package} {version} file is {size // 1_000_000} MB, over the limit")
    try:
        data = _http_get(file_url, max_bytes=MAX_ARCHIVE_BYTES, timeout_seconds=60)
    except Exception as exc:  # noqa: BLE001
        raise ApiDiffError(f"could not download {package} {version}: {exc}") from exc
    expected = (chosen.get("digests") or {}).get("sha256")
    if not expected or hashlib.sha256(data).hexdigest() != expected:
        raise ApiDiffError(f"{package} {version} download does not match PyPI's checksum")

    folder.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=folder, prefix=".unpack-"))
    try:
        _unpack(data, str(chosen.get("filename", "")), staging)
        target = folder / "files"
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        staging.rename(target)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    done.write_text(str(chosen.get("filename", "")), encoding="utf-8")
    return _source_root(folder / "files", str(chosen.get("filename", "")))


# ----------------------------------------------------------------------
# Running griffe in its own process
# ----------------------------------------------------------------------


def _run_worker(request: dict[str, Any], timeout: int) -> dict[str, Any]:
    """Run _api_diff_worker.py in a fresh ``python -I`` process and return its JSON answer.

    The process starts in an empty temporary folder with only a minimal
    environment, so nothing from the user's project or settings is loaded.

    Raises:
        ApiDiffError: On a timeout, a crash or an unreadable answer.
    """
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONHASHSEED": "0", "PYTHONDONTWRITEBYTECODE": "1"}
    with tempfile.TemporaryDirectory(prefix="versionpilot-griffe-") as workdir:
        try:
            done = subprocess.run(  # noqa: S603
                [sys.executable, "-I", str(_WORKER)],
                input=json.dumps(request),
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=workdir,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ApiDiffError(f"the comparison took longer than {timeout} seconds") from exc
    if done.returncode != 0:
        tail = (done.stderr or "").strip().splitlines()[-1:] or ["no error output"]
        raise ApiDiffError(f"the comparison process failed: {tail[0][:300]}")
    try:
        return json.loads(done.stdout)
    except ValueError as exc:
        raise ApiDiffError("the comparison process gave an unreadable answer") from exc


# Tests replace this to run without a subprocess.
run_worker: Callable[[dict[str, Any], int], dict[str, Any]] = _run_worker


# ----------------------------------------------------------------------
# From changes to scanner rules
# ----------------------------------------------------------------------


def _rule_note(change: dict[str, Any], from_version: str, to_version: str) -> str:
    """The rule's note: what changed and that the two versions' code showed it."""
    text = str(change.get("description") or change.get("symbol"))
    hint = change.get("hint")
    if hint == "renamed" and change.get("replacement"):
        text += f"; a similar name, {change['replacement']}, was added in the same place (it may be the new name)"
    elif hint == "moved" and change.get("replacement") and "still at" not in text:
        text += f"; an object with the same name now lives at {change['replacement']}"
    return f"{text} (found by comparing the code of {from_version} and {to_version})"


def changes_to_rules(package: str, changes: list[dict[str, Any]], from_version: str, to_version: str) -> dict:
    """Turn the comparison's changes into a scanner rules dict for one package.

    Each change gets one rule per public way to name the object (for
    example both pandas.core.frame.DataFrame.append and
    pandas.DataFrame.append). Argument changes become "call_checks" on the
    function's rule, so the scanner only flags calls that the change
    actually breaks. A path that was itself removed is not also given
    argument checks. A removed method or attribute of a class is marked
    "method": True, so the code scan can match it on variables by name.

    Returns:
        {package: {"deprecated_symbols": {symbol: {replacement, severity,
        note, source, kind, ...}}}}, or {} when nothing changed.
    """
    removed = {
        path
        for change in changes
        if change.get("kind") == "OBJECT_REMOVED"
        for path in _rule_paths(change)
    }
    symbols: dict[str, dict[str, Any]] = {}
    for change in changes:
        kind = str(change.get("kind", "OBJECT_REMOVED"))
        if kind == "CLASS_REMOVED_BASE":
            # Not a rule: flagging every use of a class that lost a parent
            # class was mostly noise (sqlalchemy.Integer, marshmallow.Schema),
            # and the rule also hid that class's argument checks. The
            # comparison instead lists the members the class lost with its
            # parent as removed methods, and the change itself stays in the
            # change list as a note for reports.
            continue
        check = change.get("call_check")
        if check and check.get("check") == "default_changed" and not default_change_matters(
            check.get("old_default"), check.get("new_default")
        ):
            continue
        for path in change.get("shim_paths") or []:
            if path not in symbols:
                symbols[path] = {
                    "replacement": str(change.get("replacement") or ""),
                    "severity": "low",
                    "note": (
                        f"{change.get('symbol')} moved; {path} still works, but only through a compatibility or "
                        f"deprecated module, so it may warn and be removed later (found by comparing the code of "
                        f"{from_version} and {to_version})"
                    ),
                    "source": SOURCE,
                    "kind": "moved_still_importable",
                    "method": bool(change.get("in_class")),
                }
        for path in _rule_paths(change):
            if check and path in removed:
                continue
            note = _rule_note(change, from_version, to_version)
            existing = symbols.get(path)
            if check:
                entry = existing or {
                    "replacement": "",
                    "severity": change.get("severity", "medium"),
                    "note": "",
                    "source": SOURCE,
                    "kind": "signature_changed",
                    "call_checks": [],
                }
                if "call_checks" not in entry:
                    continue  # the object itself is already flagged as removed or changed
                entry["call_checks"].append({**check, "severity": change.get("severity", "medium")})
                entry["note"] = "; ".join(x for x in (entry["note"], note) if x)
                if _SEVERITY_RANK.get(change.get("severity"), 0) > _SEVERITY_RANK.get(entry["severity"], 0):
                    entry["severity"] = change.get("severity")
                symbols[path] = entry
            else:
                symbols[path] = {
                    "replacement": str(change.get("replacement") or ""),
                    "severity": change.get("severity", "high"),
                    "note": note,
                    "source": SOURCE,
                    "kind": str(change.get("kind", "OBJECT_REMOVED")).lower(),
                    "method": bool(change.get("in_class")),
                }
    return {package: {"deprecated_symbols": symbols}} if symbols else {}


def _rule_paths(change: dict[str, Any]) -> list[str]:
    """The names a change's rule is written for: its public paths, or its own path when it has none.

    A removed object whose every public name still resolves in the new
    version (or is only served by a compatibility module) has an empty
    list on purpose and gets no "removed" rule.
    """
    paths = change.get("public_paths")
    if not paths and "shim_paths" not in change and "still_importable_as" not in change:
        paths = [change.get("symbol")]
    return [p for p in (paths or []) if p]


# Defaults that only mean "not given" or "decided later", not a value: a
# library swaps one of these in when it deprecates an argument, so code that
# leaves the argument out behaves as before.
_PLACEHOLDER_MARKERS = (
    "no_default", "nodefault", "no_arg", "noarg", "novalue", "no_value", "notset", "not_set",
    "missing", "sentinel", "deprecated", "unset", "_default",
)
_EMPTY_DEFAULTS = frozenset(
    {"none", "()", "[]", "{}", "''", '""', "dict()", "list()", "tuple()", "frozenset()", "set()",
     "util.empty_dict", "empty_dict", "util.immutabledict()", "immutabledict()", "util.empty_set"}
)


def default_change_matters(old: Any, new: Any) -> bool:
    """Say whether a changed default can change what a call that leaves the argument out does.

    A changed default is only flagged on calls that do not pass the
    argument, and only when this returns True. It returns False when:
    - the new default is a placeholder rather than a value
      (lib.no_default, _NoArg.NO_ARG and the like), which is how libraries
      mark an argument as deprecated without changing what happens when
      it is left out (pandas' read_csv(verbose=...), Series(fastpath=...));
    - either side is "..." (a type stub's way of not saying);
    - both sides are the same value written differently
      (attributes.PASSIVE_OFF and PassiveFlag.PASSIVE_OFF), or both mean
      "nothing" (None, an empty tuple, dict or string);
    - either side is None, which usually means "work it out at run time"
      (pandas 2's copy=None, to_datetime(utc=None)), so the effective
      value often stays the same.
    It returns True for a value changing to another value (False to True,
    'evaluate' to 'auto') and for a placeholder giving way to a value
    (numeric_only=lib.no_default to False), which is a deprecation being
    finished. These findings are reported as "possible" and low severity,
    since whether the new default matters depends on what the code does next.
    """
    old_text = "" if old is None else str(old).strip()
    new_text = "" if new is None else str(new).strip()
    if not old_text or not new_text:
        return True  # not known, so it can't be ruled out
    if old_text == new_text or "..." in (old_text, new_text) or "Ellipsis" in (old_text, new_text):
        return False
    if _is_placeholder(new_text):
        return False
    if old_text.rsplit(".", 1)[-1] == new_text.rsplit(".", 1)[-1]:
        return False
    if old_text.lower() in _EMPTY_DEFAULTS and new_text.lower() in _EMPTY_DEFAULTS:
        return False
    if "None" in (old_text, new_text):
        return False
    return True


def _is_placeholder(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


def merge_rules(changelog_rules: dict | None, api_rules: dict | None) -> dict:
    """Combine the LLM's release-note rules with the API comparison's rules, one rule per symbol.

    Rules without a "source" are taken to come from the release notes and
    are marked "changelog". When both name the same symbol, the release-note
    rule's replacement and note are kept (they usually say what to use
    instead), an empty one is filled from the comparison, the higher
    severity wins, and the source becomes "changelog+api_diff". The rule
    then matches every use of the symbol, as release-note rules do.
    """
    merged: dict[str, dict] = {}
    for package, package_rules in (changelog_rules or {}).items():
        symbols = (package_rules or {}).get("deprecated_symbols", {}) or {}
        merged[package] = {
            **{k: v for k, v in (package_rules or {}).items() if k != "deprecated_symbols"},
            "deprecated_symbols": {
                symbol: {**meta, "source": meta.get("source") or CHANGELOG_SOURCE}
                for symbol, meta in symbols.items()
                if isinstance(meta, dict)
            },
        }
    for package, package_rules in (api_rules or {}).items():
        entry = merged.setdefault(package, {"deprecated_symbols": {}})
        if isinstance((package_rules or {}).get("type_info"), dict):
            entry["type_info"] = package_rules["type_info"]
        target = entry["deprecated_symbols"]
        for symbol, meta in ((package_rules or {}).get("deprecated_symbols", {}) or {}).items():
            kept = target.get(symbol)
            if kept is None:
                target[symbol] = dict(meta)
                continue
            if kept.get("source") == SOURCE:
                continue
            combined = dict(kept)
            for field in ("replacement", "note"):
                if not str(combined.get(field) or "").strip():
                    combined[field] = meta.get(field, "")
            if _SEVERITY_RANK.get(meta.get("severity"), 0) > _SEVERITY_RANK.get(combined.get("severity"), 0):
                combined["severity"] = meta.get("severity")
            combined["source"] = BOTH_SOURCES
            target[symbol] = combined
    return {pkg: rules for pkg, rules in merged.items() if rules["deprecated_symbols"]}


def change_lines(result: dict[str, Any]) -> list[str]:
    """One plain line per change, for evidence lists and reports."""
    return [str(change.get("description")) for change in result.get("changes", []) if change.get("description")]


# ----------------------------------------------------------------------
# Main entry point
# ----------------------------------------------------------------------


def _result(package: str, from_version: Any, to_version: Any, status: str, reason: str = "", **extra: Any) -> dict:
    base = {
        "source": SOURCE,
        "package": package,
        "from_version": None if from_version is None else str(from_version),
        "to_version": None if to_version is None else str(to_version),
        "status": status,
        "reason": reason,
        "changes": [],
        "change_count": 0,
        "rules": {},
        "warnings": [],
    }
    base.update(extra)
    return base


def _inspect_dumps(root: Path, modules: list[str]) -> tuple[dict[str, str], list[str]]:
    """Load modules with inspection in their own process and return their griffe JSON (VERSIONPILOT_API_DIFF_INSPECT=1 only)."""
    try:
        answer = run_worker({"action": "dump", "dirs": [str(root)], "modules": modules}, INSPECT_TIMEOUT_SECONDS)
    except ApiDiffError as exc:
        return {}, [f"inspection failed: {exc}"]
    return dict(answer.get("dumps") or {}), list(answer.get("errors") or [])


def compare_package_versions(
    package: str,
    from_version: str | None,
    to_version: str | None,
    *,
    cache_dir: str | os.PathLike[str] | None = None,
    timeout_seconds: int = COMPARE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Compare the public API of two versions of a package and return the changes as scanner rules.

    Never raises. The "status" says how it went:
    - "ok": both versions were read and compared fully.
    - "partial": compared, but something was left out; "warnings" says
      what (compiled modules with no stubs, modules that failed to load,
      a capped change list).
    - "skipped": nothing to compare (no versions, same version, a
      downgrade, or turned off with VERSIONPILOT_API_DIFF=0).
    - "unavailable": griffe is not installed.
    - "error": a download or the comparison failed; "reason" says why.

    Args:
        package: The PyPI package name.
        from_version: The version the project is on now.
        to_version: The version to compare against.
        cache_dir: Where to keep downloaded files (default_cache_dir when None).
        timeout_seconds: Time limit for the comparison process.

    Returns:
        A dict with source ("api_diff"), package, from_version, to_version,
        status, reason, changes (each with kind, severity, symbol,
        public_paths, description, and call_check or replacement where
        known), change_count, rules (the scanner rules dict, each rule marked
        source "api_diff"), modules, compiled_modules and warnings.
    """
    if not api_diff_enabled():
        return _result(package, from_version, to_version, "skipped", "turned off with VERSIONPILOT_API_DIFF")
    if not from_version or not to_version:
        return _result(package, from_version, to_version, "skipped", "no versions to compare")
    try:
        old_v, new_v = Version(str(from_version)), Version(str(to_version))
    except InvalidVersion:
        return _result(package, from_version, to_version, "skipped", "a version could not be read")
    if new_v <= old_v:
        return _result(package, from_version, to_version, "skipped", "the target version is not newer")
    if not griffe_available():
        return _result(
            package, from_version, to_version, "unavailable",
            'griffe is not installed; install it with: pip install "versionpilot[api-diff]"',
        )

    cache = Path(cache_dir) if cache_dir else default_cache_dir()
    saved = _load_saved(cache, package, str(from_version), str(to_version))
    if saved is not None:
        return saved

    try:
        old_root = fetch_version(package, str(from_version), Path(cache_dir) if cache_dir else None)
        new_root = fetch_version(package, str(to_version), Path(cache_dir) if cache_dir else None)
    except ApiDiffError as exc:
        return _result(package, from_version, to_version, "error", str(exc))

    modules = top_level_modules(old_root)
    if not modules:
        return _result(package, from_version, to_version, "error", "no Python modules found in the old version")
    warnings: list[str] = []
    if len(modules) > MAX_MODULES:
        warnings.append(f"only the first {MAX_MODULES} of {len(modules)} top-level modules were compared")
        modules = modules[:MAX_MODULES]

    compiled = compiled_without_stubs(old_root, modules)
    request: dict[str, Any] = {
        "action": "compare",
        "old_dirs": [str(old_root)],
        "new_dirs": [str(new_root)],
        "modules": modules,
        "allow_inspection": False,
    }
    if compiled and inspection_enabled():
        old_dump, old_errors = _inspect_dumps(old_root, modules)
        new_dump, new_errors = _inspect_dumps(new_root, modules)
        warnings.extend(old_errors + new_errors)
        if set(old_dump) == set(modules) and set(new_dump) == set(modules):
            request["old_dump"], request["new_dump"] = old_dump, new_dump
            compiled = []
        else:
            warnings.append("inspection did not load every module, so static reading was used")

    try:
        answer = run_worker(request, timeout_seconds)
    except ApiDiffError as exc:
        return _result(package, from_version, to_version, "error", str(exc), modules=modules)

    changes = [c for c in answer.get("changes", []) if isinstance(c, dict)]
    warnings.extend(str(e) for e in answer.get("errors", []))
    if answer.get("truncated"):
        warnings.append("the list of changes was cut at its limit")
    if compiled:
        shown = ", ".join(compiled[:10]) + (" and more" if len(compiled) > 10 else "")
        warnings.append(
            f"compiled modules with no type stubs could not be read, so changes inside them may be missed: {shown}"
        )
    status = "partial" if warnings else "ok"
    if not answer.get("compared_modules") and answer.get("errors"):
        status = "error"
    rules = changes_to_rules(package, changes, str(from_version), str(to_version))
    type_info = answer.get("type_info")
    if rules and isinstance(type_info, dict) and type_info.get("return_types"):
        rules[package]["type_info"] = type_info
    result = _result(
        package,
        from_version,
        to_version,
        status,
        "; ".join(warnings) if status != "ok" else "",
        changes=changes,
        change_count=len(changes),
        rules=rules,
        modules=modules,
        compiled_modules=compiled,
        warnings=warnings,
    )
    if status in ("ok", "partial"):
        _save(cache, result)
    return result


# Saved comparisons: comparing two big versions takes up to a minute, and the
# same pair is often asked about again (check_upgrade, then
# get_breaking_changes). A result is reused only when it was made by the
# same RESULT_FORMAT and griffe version, and never when inspection is on.
RESULT_FORMAT = 5


def _griffe_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    for name in ("griffelib", "griffe"):
        try:
            return version(name)
        except PackageNotFoundError:
            continue
    return "unknown"


def _saved_path(cache: Path, package: str, from_version: str, to_version: str) -> Path:
    key = f"{from_version}-{to_version}-f{RESULT_FORMAT}-g{_griffe_version()}"
    return cache / _normalize(package) / "comparisons" / f"{re.sub(r'[^A-Za-z0-9._+-]', '_', key)}.json"


def _load_saved(cache: Path, package: str, from_version: str, to_version: str) -> dict[str, Any] | None:
    """Return a saved comparison of the same two versions, or None."""
    if inspection_enabled():
        return None
    path = _saved_path(cache, package, from_version, to_version)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("source") == SOURCE else None


def _save(cache: Path, result: dict[str, Any]) -> None:
    """Save a finished comparison for _load_saved; a failure to save is ignored."""
    if inspection_enabled():
        return
    path = _saved_path(cache, result["package"], result["from_version"], result["to_version"])
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result), encoding="utf-8")
    except OSError:
        pass
