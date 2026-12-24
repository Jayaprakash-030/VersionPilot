"""Analyze a project folder on the local machine.

``analyze_local_project`` is the read-only entry point for checking a local
folder. It reads requirements.txt / pyproject.toml files, looks up each
dependency's latest release on PyPI and known vulnerabilities on OSV, and
returns a plain dict. It never writes to, creates or deletes anything in the
scanned folder.

GitHub activity (commits, releases, issues) does not apply to a local folder,
so the health score here uses only the dependency and security weights from
the scoring config, rescaled to sum to 1.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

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
    """Find the bundled scoring config, resolved from this file, not the cwd.

    Looks for the copy that a pip install ships inside the package
    (app/_config/), then app/config/, then the repository's top-level
    config/ folder.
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
    """Return True when a CLI target is a remote repository URL, not a folder."""
    lowered = target.strip().lower()
    return lowered.startswith(("http://", "https://", "git@", "github.com/"))


def _build_local_run_id(project_path: str, config_version: str) -> str:
    """Build a short deterministic run id for a local folder and config version."""
    payload = f"local:{project_path}|{config_version}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _local_health_score(
    dependency_score: float, security_score: float, weights: dict[str, float]
) -> float:
    """Weight dependency and security scores, leaving out GitHub activity."""
    dep_weight = weights.get("dependency", 0.0)
    sec_weight = weights.get("security", 0.0)
    total = dep_weight + sec_weight
    if total <= 0:
        raise ValueError("Scoring config needs a positive dependency or security weight")
    score = (dependency_score * dep_weight + security_score * sec_weight) / total
    return round(score, 2)


def analyze_local_project(
    path: str | os.PathLike[str] = ".",
    *,
    config_path: str | os.PathLike[str] | None = None,
    check_freshness: bool = True,
    check_vulnerabilities: bool = True,
    timeout_seconds: int = 8,
) -> dict[str, Any]:
    """Analyze the dependencies of a local project folder. Read-only.

    Raises ``ProjectPathError`` if ``path`` is missing or not a folder, and
    ``NoDependencyFilesError`` if it has no requirements.txt or pyproject.toml.
    Network failures (PyPI, OSV) do not raise: they are listed in
    ``failed_steps`` / ``failed_reasons`` and lower ``confidence_score``.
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

    return {
        "source": "local",
        "run_id": _build_local_run_id(str(root), config.version),
        "project_path": str(root),
        "config_version": config.version,
        "health_score": health_score,
        "risk_level": determine_risk_level(health_score, failed_steps),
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
