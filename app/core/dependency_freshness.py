"""Check how far behind each dependency is compared with its latest release on PyPI.

PyPI is the Python Package Index, where Python packages are published. For
each dependency with a version, this file asks PyPI for the newest version
and classifies the gap using semver (version numbers like 1.4.2, read as
major.minor.patch). Used by the V1 pipeline (count_outdated_dependencies), the
local-folder scan and the MCP server (check_dependency_freshness).
"""

from __future__ import annotations

import json
from packaging.version import InvalidVersion, Version
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .models import DependencySpec
from .http import USER_AGENT
from .retry import RetryError, run_with_retry


class DependencyFreshnessError(Exception):
    """Raised when the PyPI lookup for a package fails (network error, server error or bad reply)."""
    pass


DEFAULT_OUTDATED_GAP_POLICY = frozenset({"major"})


def _to_mmp(version: str) -> tuple[int, int, int] | None:
    """Turn a version string into a (major, minor, patch) tuple, or None if it cannot be read.

    Missing parts are filled with 0, so "2.1" becomes (2, 1, 0). Extra parts
    such as a fourth number, and pre-release tags like "rc1", are ignored.
    Strings that are not plain versions, such as Poetry's "^1.2" or a range
    like "1.0,<2", give None.
    """
    try:
        parsed = Version(version)
    except InvalidVersion:
        return None

    release = parsed.release
    if not release:
        return None

    padded = release + (0,) * (3 - len(release))
    return padded[0], padded[1], padded[2]


def _version_gap_level(current: str, latest: str) -> str:
    """Say how big the jump is from the current version to the latest one.

    Returns "major" if the first number is behind, else "minor" if the second
    is behind, else "patch" if the third is behind. Returns "none" when the
    current version is equal or newer, or when either version cannot be read.
    """
    current_mmp = _to_mmp(current)
    latest_mmp = _to_mmp(latest)
    if current_mmp is None or latest_mmp is None:
        return "none"

    c_major, c_minor, c_patch = current_mmp
    l_major, l_minor, l_patch = latest_mmp

    if current_mmp >= latest_mmp:
        return "none"
    if c_major < l_major:
        return "major"
    if c_minor < l_minor:
        return "minor"
    if c_patch < l_patch:
        return "patch"
    return "none"


def _is_outdated(current: str, latest: str, include_gap_levels: set[str] | frozenset[str] | None = None) -> bool:
    """Return True when the version gap is one of the levels the policy counts as outdated.

    With no policy given, only a "major" gap counts (DEFAULT_OUTDATED_GAP_POLICY).
    """
    policy = include_gap_levels if include_gap_levels is not None else DEFAULT_OUTDATED_GAP_POLICY
    return _version_gap_level(current, latest) in policy


def _fetch_latest_pypi_version(package_name: str, timeout_seconds: int = 8) -> str | None:
    """Ask PyPI for the newest released version of a package.

    Args:
        package_name: The package name, for example "requests".
        timeout_seconds: How long to wait on each request try.

    Returns:
        The latest version string, or None if PyPI's reply has no version.

    Raises:
        DependencyFreshnessError: If the lookup fails. Because run_with_retry
            wraps every HTTP error in RetryError, this includes an unknown
            package (HTTP 404); the "return None on 404" branch below is not
            reached in normal use.
    """
    request = Request(
        f"https://pypi.org/pypi/{package_name}/json",
        headers={
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )

    def _operation() -> dict:
        """Send the PyPI request once and return the decoded JSON reply."""
        with urlopen(request, timeout=timeout_seconds) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        payload = run_with_retry(_operation)
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise DependencyFreshnessError(f"PyPI lookup failed for {package_name}: {exc}") from exc
    except RetryError as exc:
        raise DependencyFreshnessError(f"PyPI lookup failed for {package_name}: {exc}") from exc
    except (URLError, TimeoutError) as exc:
        raise DependencyFreshnessError(f"PyPI lookup failed for {package_name}: {exc}") from exc

    info = payload.get("info", {}) if isinstance(payload, dict) else {}
    version = info.get("version")
    if isinstance(version, str) and version.strip():
        return version.strip()
    return None


def count_outdated_dependencies(
    dependencies: list[DependencySpec],
    timeout_seconds: int = 8,
    include_gap_levels: set[str] | frozenset[str] | None = None,
) -> int:
    """Count how many dependencies are outdated under the gap policy (used by the V1 pipeline).

    Dependencies with no version, and ones whose PyPI lookup fails or finds
    nothing, are skipped quietly, so this never raises for a single package.

    Args:
        dependencies: The dependencies to check.
        timeout_seconds: How long to wait on each PyPI request try.
        include_gap_levels: Which gaps ("major", "minor", "patch") count as
            outdated; defaults to only "major".

    Returns:
        The number of outdated dependencies.
    """
    policy = include_gap_levels if include_gap_levels is not None else DEFAULT_OUTDATED_GAP_POLICY
    outdated = 0
    for dep in dependencies:
        if not dep.version:
            continue

        try:
            latest = _fetch_latest_pypi_version(dep.name, timeout_seconds=timeout_seconds)
        except DependencyFreshnessError:
            # Skip single-package lookup failures and continue evaluating others.
            continue
        if not latest:
            continue

        if _is_outdated(dep.version, latest, include_gap_levels=policy):
            outdated += 1

    return outdated


def check_dependency_freshness(
    dependencies: list[DependencySpec],
    timeout_seconds: int = 8,
    include_gap_levels: set[str] | frozenset[str] | None = None,
) -> list[dict]:
    """Compare each dependency with its latest PyPI release and return one row per dependency.

    This is the detailed version of count_outdated_dependencies, used by the
    local-folder scan and the MCP server. It makes one PyPI request per
    dependency that has a version.

    Each row is ``{"name", "current_version", "latest_version", "gap_level",
    "outdated", "status"}``. ``status`` is ``"ok"``, ``"unpinned"`` (no version
    to compare), ``"not_found"`` (PyPI reply had no version) or
    ``"lookup_failed"`` (the request failed; in practice this also covers
    packages PyPI does not know, see _fetch_latest_pypi_version).

    Args:
        dependencies: The dependencies to check.
        timeout_seconds: How long to wait on each PyPI request try.
        include_gap_levels: Which gaps count as outdated; defaults to only "major".

    Returns:
        A list of row dictionaries in the same order as ``dependencies``.
    """
    policy = include_gap_levels if include_gap_levels is not None else DEFAULT_OUTDATED_GAP_POLICY
    rows: list[dict] = []
    for dep in dependencies:
        row = {
            "name": dep.name,
            "current_version": dep.version,
            "latest_version": None,
            "gap_level": "none",
            "outdated": False,
            "status": "ok",
        }
        if not dep.version:
            row["status"] = "unpinned"
            rows.append(row)
            continue

        try:
            latest = _fetch_latest_pypi_version(dep.name, timeout_seconds=timeout_seconds)
        except DependencyFreshnessError:
            row["status"] = "lookup_failed"
            rows.append(row)
            continue
        if not latest:
            row["status"] = "not_found"
            rows.append(row)
            continue

        row["latest_version"] = latest
        row["gap_level"] = _version_gap_level(dep.version, latest)
        row["outdated"] = row["gap_level"] in policy
        rows.append(row)

    return rows
