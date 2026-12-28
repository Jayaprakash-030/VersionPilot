"""Check the dependencies of a project folder on this computer, without needing GitHub.

It reads requirements.txt and pyproject.toml files, looks up each
dependency's latest release on PyPI (the Python Package Index) and known
vulnerabilities on OSV (Open Source Vulnerabilities, a public database of
security problems), and returns a plain dict report. It only reads; it never
writes to, creates or deletes anything in the scanned folder. GitHub activity
does not apply to a local folder, so the health score uses only the
dependency and security weights from the scoring config, rescaled to sum to 1.
With compare_apis=True (the CLI's --api-diff), it also compares the public
API of each outdated package's current and latest versions (api_diff.py, no
AI key needed) and scans the folder's code for the lines those changes
break. Used by the CLI (main.run_local) and the MCP server. Main entry
points: analyze_local_project and is_remote_target.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

from .analysis.api_diff import compare_package_versions
from .analysis.deprecated_api_scanner import DeprecatedAPIScanner
from .analysis.release_notes_fetcher import resolve_pin_lower_bound
from .core.dependency_freshness import (
    DependencyFreshnessError,
    check_dependency_freshness,
)
from .core.dependency_parser import DependencyParserError
from .core.local_project import (
    NoDependencyFilesError,
    ProjectPathError,
    read_local_dependencies,
    resolve_project_path,
)
from .core.models import DependencyMetrics, SecurityMetrics
from .core.pipeline import (
    compute_data_quality,
    compute_dependency_score,
    compute_security_score,
    determine_risk_level,
)
from .core.risk_scoring import load_scoring_config
from .core.vulnerability_scanner import (
    VulnerabilityScannerError,
    fetch_security_metrics,
)

__all__ = [
    "DEFAULT_CONFIG_PATH",
    "NoDependencyFilesError",
    "ProjectPathError",
    "analyze_local_project",
    "is_remote_target",
]

def _default_config_path() -> Path:
    """Find the scoring config file that ships with VersionPilot, located from this file rather than the current folder.

    Looks for the copy that a pip install puts inside the package
    (versionpilot/_config/), then versionpilot/config/, then the repository's top-level
    config/ folder. If none exists, it still returns the last path, and
    loading it fails later.
    """
    package_dir = Path(__file__).resolve().parent
    candidates = (
        package_dir / "_config" / "scoring_v1.yaml",
        package_dir / "config" / "scoring_v1.yaml",
        package_dir.parent / "config" / "scoring_v1.yaml",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[-1]


DEFAULT_CONFIG_PATH = _default_config_path()

# Data-quality weights for a local run: the V1 weights without the GitHub
# collector (0.30, 0.15, 0.20), rescaled to sum to 1.
_LOCAL_STEP_WEIGHTS = {
    "dependency_parser": 0.30 / 0.65,
    "dependency_freshness": 0.15 / 0.65,
    "vulnerability_scanner": 0.20 / 0.65,
}


def is_remote_target(target: str) -> bool:
    """Return True when a CLI (command-line interface) target is a remote repository link (http, https, git@ or github.com/), not a local folder."""
    lowered = target.strip().lower()
    return lowered.startswith(("http://", "https://", "git@", "github.com/"))


def _build_local_run_id(project_path: str, config_version: str) -> str:
    """Make a 16-character run id from the folder path and config version; the same inputs always give the same id."""
    payload = f"local:{project_path}|{config_version}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _local_health_score(
    dependency_score: float, security_score: float, weights: dict[str, float]
) -> float:
    """Combine the dependency and security scores into one health score, leaving out GitHub activity.

    Each score is multiplied by its weight from the config, and the result
    is divided by the sum of the two weights, so they act as if they add up
    to 1. Rounded to 2 decimals.

    Raises:
        ValueError: If both weights are zero or missing.
    """
    dep_weight = weights.get("dependency", 0.0)
    sec_weight = weights.get("security", 0.0)
    total = dep_weight + sec_weight
    if total <= 0:
        raise ValueError("Scoring config needs a positive dependency or security weight")
    score = (dependency_score * dep_weight + security_score * sec_weight) / total
    return round(score, 2)


# Most outdated packages compared in one local run.
MAX_API_DIFF_PACKAGES = 20


def compare_outdated_apis(root: Path, dependency_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare each outdated package's current and latest API and find the lines in the folder that break.

    Only rows that are outdated and have a readable pinned version are
    compared, at most MAX_API_DIFF_PACKAGES of them. No AI is used. The
    folder is only read.

    Returns:
        {"packages": [{package, from_version, to_version, status, reason,
        change_count}], "findings": [scanner findings as dicts, each with
        source "api_diff" and certainty "confirmed" or "possible"],
        "finding_count", "possible_count", "skipped_files"}.
    """
    packages: list[dict[str, Any]] = []
    rules: dict[str, Any] = {}
    outdated = [r for r in dependency_rows if r.get("outdated") and r.get("latest_version")]
    for row in outdated[:MAX_API_DIFF_PACKAGES]:
        from_version = resolve_pin_lower_bound(row.get("version"))
        result = compare_package_versions(row["name"], from_version, row["latest_version"])
        packages.append(
            {
                "package": row["name"],
                "from_version": from_version,
                "to_version": row["latest_version"],
                "status": result.get("status"),
                "reason": result.get("reason", ""),
                "change_count": result.get("change_count", 0),
            }
        )
        rules.update(result.get("rules") or {})
    for row in outdated[MAX_API_DIFF_PACKAGES:]:
        packages.append(
            {
                "package": row["name"],
                "status": "skipped",
                "reason": f"only {MAX_API_DIFF_PACKAGES} packages are compared per run",
            }
        )
    findings: list[dict[str, Any]] = []
    skipped_files: list[str] = []
    if rules:
        scanner = DeprecatedAPIScanner(rules=rules)
        findings = [f.to_dict() for f in scanner.scan_repository_path(str(root))]
        skipped_files = list(scanner.skipped_files)
    return {
        "packages": packages,
        "findings": findings,
        "finding_count": sum(1 for f in findings if f.get("certainty") != "possible"),
        "possible_count": sum(1 for f in findings if f.get("certainty") == "possible"),
        "skipped_files": skipped_files,
    }


def analyze_local_project(
    path: str | os.PathLike[str] = ".",
    *,
    config_path: str | os.PathLike[str] | None = None,
    check_freshness: bool = True,
    check_vulnerabilities: bool = True,
    timeout_seconds: int = 8,
    compare_apis: bool = False,
) -> dict[str, Any]:
    """Check the dependencies of a local project folder and return a report. Read-only.

    Flow: find the folder and load the scoring config; read the dependency
    files; check each dependency's latest version on PyPI; look up known
    vulnerabilities on OSV; then compute the dependency, security and health
    scores, the risk level, and how complete and trustworthy the data is.
    Network failures (PyPI, OSV) do not raise: they are listed in
    ``failed_steps`` and ``failed_reasons`` and lower ``confidence_score``.
    The freshness step also counts as failed when every pinned dependency's
    PyPI lookup failed. Checks turned off by the flags are listed in
    ``skipped_steps`` and also lower completeness and confidence.

    Args:
        path: The project folder to check (default: the current folder).
        config_path: The scoring config file; the bundled one if None.
        check_freshness: Whether to ask PyPI for latest versions.
        check_vulnerabilities: Whether to ask OSV for known vulnerabilities.
        timeout_seconds: How long to wait on each network request.
        compare_apis: Also compare each outdated package's current and
            latest API and scan the folder for lines that break
            (compare_outdated_apis); the result goes in "api_diff". It
            downloads both versions of each package into a private cache.

    Returns:
        A dict with the run id, folder, scores (activity_score is None), risk
        level, dependency files found and any that could not be read, one row
        per dependency (version, latest version, gap level, outdated flag),
        dependency and security counts, failed and skipped steps, and data
        completeness and confidence.

    Raises:
        ProjectPathError: If ``path`` is missing or not a folder.
        NoDependencyFilesError: If it has no requirements.txt or pyproject.toml.
        DependencyParserError: If no dependency file could be read.
    """
    root = resolve_project_path(path)
    config = load_scoring_config(str(config_path or DEFAULT_CONFIG_PATH))

    failed_steps: list[str] = []
    failed_reasons: dict[str, str] = {}
    skipped_steps: list[str] = ["github_data_collector"]

    try:
        local = read_local_dependencies(root)
    except (ProjectPathError, NoDependencyFilesError):
        raise
    except DependencyParserError as exc:
        raise DependencyParserError(
            f"Could not read any dependency file in {root}: {exc}"
        ) from exc

    dependencies = local.dependencies
    file_errors = list(local.errors)

    freshness_rows: list[dict[str, Any]] = []
    if check_freshness:
        try:
            freshness_rows = check_dependency_freshness(
                dependencies,
                timeout_seconds=timeout_seconds,
                include_gap_levels=config.include_gap_levels,
            )
        except DependencyFreshnessError as exc:
            failed_steps.append("dependency_freshness")
            failed_reasons["dependency_freshness"] = str(exc)
        pinned = [r for r in freshness_rows if r["status"] != "unpinned"]
        if pinned and all(r["status"] == "lookup_failed" for r in pinned):
            failed_steps.append("dependency_freshness")
            failed_reasons["dependency_freshness"] = (
                "PyPI lookup failed for every pinned dependency"
            )
    else:
        skipped_steps.append("dependency_freshness")

    freshness_by_name = {row["name"]: row for row in freshness_rows}
    outdated_count = sum(1 for row in freshness_rows if row.get("outdated"))
    dependency_metrics = DependencyMetrics(
        total_dependencies=len(dependencies),
        outdated_dependencies=outdated_count,
    )

    security_metrics = SecurityMetrics(critical=0, high=0, medium=0, low=0)
    if check_vulnerabilities:
        try:
            security_metrics = fetch_security_metrics(
                dependencies, timeout_seconds=timeout_seconds
            )
        except VulnerabilityScannerError as exc:
            failed_steps.append("vulnerability_scanner")
            failed_reasons["vulnerability_scanner"] = str(exc)
    else:
        skipped_steps.append("vulnerability_scanner")

    dependency_score = compute_dependency_score(dependency_metrics)
    security_score = compute_security_score(security_metrics)
    health_score = _local_health_score(dependency_score, security_score, config.weights)

    # Skipped checks count as missing evidence for completeness and confidence.
    quality_gaps = failed_steps + [s for s in skipped_steps if s in _LOCAL_STEP_WEIGHTS]
    data_completeness, confidence_score = compute_data_quality(
        quality_gaps, step_weights=_LOCAL_STEP_WEIGHTS
    )

    dependency_rows = []
    for spec in dependencies:
        row = freshness_by_name.get(spec.name, {})
        dependency_rows.append(
            {
                "name": spec.name,
                "version": spec.version,
                "latest_version": row.get("latest_version"),
                "gap_level": row.get("gap_level"),
                "outdated": bool(row.get("outdated", False)),
                "freshness_status": row.get("status", "not_checked"),
            }
        )

    payload: dict[str, Any] = {
        "source": "local",
        "run_id": _build_local_run_id(str(root), config.version),
        "project_path": str(root),
        "config_version": config.version,
        "health_score": health_score,
        "risk_level": determine_risk_level(health_score, failed_steps, security_metrics),
        "breakdown": {
            "activity_score": None,
            "dependency_score": dependency_score,
            "security_score": security_score,
        },
        "dependency_files": list(local.dependency_files),
        "dependency_file_errors": file_errors,
        "dependencies": dependency_rows,
        "dependency_metrics": {
            "total_dependencies": dependency_metrics.total_dependencies,
            "outdated_dependencies": dependency_metrics.outdated_dependencies,
        },
        "security_metrics": {
            "critical": security_metrics.critical,
            "high": security_metrics.high,
            "medium": security_metrics.medium,
            "low": security_metrics.low,
        },
        "failed_steps": failed_steps,
        "failed_reasons": failed_reasons,
        "skipped_steps": skipped_steps,
        "data_completeness": data_completeness,
        "confidence_score": confidence_score,
    }
    if compare_apis:
        payload["api_diff"] = compare_outdated_apis(root, dependency_rows)
    return payload
