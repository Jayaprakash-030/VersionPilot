from __future__ import annotations

import json
from packaging.version import InvalidVersion, Version
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .models import DependencySpec
from .retry import RetryError, run_with_retry


class DependencyFreshnessError(Exception):
    """Raised when dependency freshness lookups fail unexpectedly."""
    pass


DEFAULT_OUTDATED_GAP_POLICY = frozenset({"major"})


def _to_mmp(version: str) -> tuple[int, int, int] | None:
    """Parse a version string into a major/minor/patch tuple when possible."""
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
    """Classify the version gap between current and latest as major, minor, patch, or none."""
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
    """Return True when the version gap falls within the configured outdated policy."""
    policy = include_gap_levels if include_gap_levels is not None else DEFAULT_OUTDATED_GAP_POLICY
    return _version_gap_level(current, latest) in policy


def _fetch_latest_pypi_version(package_name: str, timeout_seconds: int = 8) -> str | None:
    """Fetch the latest published version for a package from PyPI."""
    request = Request(
        f"https://pypi.org/pypi/{package_name}/json",
        headers={
            "Accept": "application/json",
            "User-Agent": "ai-health-inspector/0.1",
        },
    )

    def _operation() -> dict:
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
    """Count dependencies whose latest version exceeds the configured gap policy."""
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
    """Compare each dependency with its latest PyPI release, one row per dependency.

    Each row is ``{"name", "current_version", "latest_version", "gap_level",
    "outdated", "status"}``. ``status`` is ``"ok"``, ``"unpinned"`` (no version
    to compare), ``"not_found"`` (no PyPI release found) or ``"lookup_failed"``.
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
