"""The V1 health pipeline: one straight run of every check against a GitHub repository.

run_pipeline collects GitHub activity numbers, reads the repo's dependency
files, counts outdated dependencies and known vulnerabilities, turns each into
a 0 to 100 score, and combines them into a HealthReport. A step that fails is
recorded instead of stopping the run. The CLI (versionpilot/main.py) and the evidence
agent node (through tools/tool_registry.run_v1_pipeline) call run_pipeline;
the scoring helpers here are also reused by the scoring agent node and the
local-folder scan.
"""

from __future__ import annotations

import hashlib
from urllib.error import HTTPError, URLError

from .dependency_freshness import DependencyFreshnessError, check_dependency_freshness
from .dependency_parser import DependencyParserError, fetch_dependencies
from .github_client import (
    GitHubClientError,
    GitHubRepoNotFoundError,
    fetch_repo_metrics,
    parse_repo_url,
)
from .models import DependencyMetrics, HealthReport, RepoMetrics, SecurityMetrics
from .risk_scoring import (
    compute_health_score,
    load_scoring_config,
    risk_level_from_score,
)
from .retry import RetryError
from .vulnerability_scanner import VulnerabilityScannerError, fetch_security_metrics


def build_run_id(repo_url: str, config_version: str) -> str:
    """Make a 16-character run id from the repo URL and config version.

    Deterministic: the same repo and config always give the same id, because
    it is the start of a SHA-256 hash (a fixed-length fingerprint of the text).
    """
    payload = f"{repo_url}|{config_version}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def compute_activity_score(repo_metrics: RepoMetrics) -> float:
    # Simple deterministic baseline: stale commits/releases and open issues reduce activity score.
    """Score how active and maintained a repo looks, from 0 to 100.

    Starts at 100 and subtracts: 1 point per day since the last push (up to
    100), 0.2 points per day since the last release (up to 24), and 2 points
    per open issue (up to 40). Adds up to 15 points for the share of issues
    that are closed. The result is rounded and kept between 0 and 100.
    """
    recency_penalty = float(min(repo_metrics.last_commit_days, 100))
    release_penalty = 0.0
    if repo_metrics.last_release_days is not None:
        release_penalty = float(min(repo_metrics.last_release_days, 120)) * 0.2
    open_issue_penalty = float(min(repo_metrics.open_issues * 2, 40))
    resolution_bonus = 0.0
    total_issues = repo_metrics.open_issues + repo_metrics.closed_issues
    if total_issues > 0:
        resolution_rate = repo_metrics.closed_issues / total_issues
        resolution_bonus = round(resolution_rate * 15.0, 2)

    score = (
        100.0
        - recency_penalty
        - release_penalty
        - open_issue_penalty
        + resolution_bonus
    )
    return max(0.0, min(100.0, round(score, 2)))


def compute_dependency_score(dependency_metrics: DependencyMetrics) -> float:
    """Score how up to date the dependencies are, from 0 to 100.

    The score is 100 minus the percentage of dependencies that are outdated.
    A project with no dependencies scores 100.
    """
    if dependency_metrics.total_dependencies <= 0:
        return 100.0

    outdated_ratio = (
        dependency_metrics.outdated_dependencies / dependency_metrics.total_dependencies
    )
    score = 100.0 - (outdated_ratio * 100.0)
    return max(0.0, min(100.0, round(score, 2)))


def compute_security_score(security_metrics: SecurityMetrics) -> float:
    # Weighted penalty by severity; clamp to [0, 100].
    """Score how free the dependencies are of known vulnerabilities, from 0 to 100.

    Starts at 100 and subtracts 40 per critical, 20 per high, 8 per medium and
    2 per low count, never going below 0.
    """
    penalty = (
        security_metrics.critical * 40
        + security_metrics.high * 20
        + security_metrics.medium * 8
        + security_metrics.low * 2
    )
    score = 100.0 - float(penalty)
    return max(0.0, min(100.0, round(score, 2)))


_CRITICAL_STEPS = frozenset(
    {
        "github_data_collector",
        "dependency_parser",
        "dependency_freshness",
        "vulnerability_scanner",
        "v1_pipeline",
    }
)

# The steps whose failure makes the health score meaningless (public name).
KEY_DATA_STEPS = _CRITICAL_STEPS


def determine_risk_level(
    health_score: float,
    failed_steps: list[str],
    security_metrics: SecurityMetrics | dict | None = None,
) -> str:
    """Pick the risk label, or "Unknown" when a key data-collection step failed.

    If any step in _CRITICAL_STEPS (GitHub data, dependency parsing,
    freshness, vulnerability scan, or the whole V1 pipeline) is in
    ``failed_steps``, the score is not trusted and "Unknown" is returned.
    Otherwise it uses risk_scoring.risk_level_from_score, except that any
    critical or high vulnerability in ``security_metrics`` makes the risk at
    least "Medium", however good the rest of the score is.
    """
    if _CRITICAL_STEPS & set(failed_steps):
        return "Unknown"
    level = risk_level_from_score(health_score)
    if level == "Low" and has_serious_vulnerabilities(security_metrics):
        return "Medium"
    return level


def has_serious_vulnerabilities(security_metrics: SecurityMetrics | dict | None) -> bool:
    """Return True when the vulnerability counts include any critical or high one."""
    if security_metrics is None:
        return False
    if isinstance(security_metrics, dict):
        critical = security_metrics.get("critical") or 0
        high = security_metrics.get("high") or 0
    else:
        critical, high = security_metrics.critical, security_metrics.high
    return critical > 0 or high > 0


# Highest confidence a result may claim when its risk level is "Unknown".
UNKNOWN_RISK_MAX_CONFIDENCE = 0.5


def cap_confidence(confidence_score: float, risk_level: str) -> float:
    """Keep the confidence at or below UNKNOWN_RISK_MAX_CONFIDENCE when the risk is "Unknown"."""
    if risk_level == "Unknown":
        return min(confidence_score, UNKNOWN_RISK_MAX_CONFIDENCE)
    return confidence_score


def is_transient_error(exc: BaseException | None) -> bool:
    """Return True when an error, or one it was raised from, is a passing network problem.

    A timeout, a dropped connection, HTTP 429 (rate limited) or a 5xx
    server error can go away on a later try. A 404, a 403, a bad URL or a
    reply that could not be parsed will not, so a retry would only repeat
    the same answer.
    """
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, HTTPError):
            if exc.code == 429 or 500 <= exc.code <= 599:
                return True
        elif isinstance(exc, (URLError, TimeoutError, ConnectionError)):
            return True
        if isinstance(exc, RetryError) and exc.__cause__ is None:
            return False
        exc = exc.__cause__ or exc.__context__
    return False


def compute_data_quality(
    failed_steps: list[str],
    step_weights: dict[str, float] | None = None,
) -> tuple[float, float]:
    """Work out how complete the collected evidence is and how far to trust the result.

    Each step has a weight (by default GitHub data 0.35, dependency parsing
    0.30, freshness 0.15, vulnerability scan 0.20). Completeness is 1.0 minus
    the weights of the steps that failed. Confidence is always 0.1 lower than
    completeness, so it is at most 0.9 even when nothing failed. If the whole
    V1 pipeline failed ("v1_pipeline"), both are 0.

    Args:
        failed_steps: Names of the steps that failed. Unknown names count as 0.
        step_weights: Optional custom weights; they must add up to 1.0.

    Returns:
        A pair (data_completeness, confidence_score), each from 0.0 to 1.0.

    Raises:
        ValueError: If the weights do not add up to 1.0.
    """
    if "v1_pipeline" in failed_steps:
        return 0.0, 0.0

    weights = step_weights or {
        "github_data_collector": 0.35,
        "dependency_parser": 0.30,
        "dependency_freshness": 0.15,
        "vulnerability_scanner": 0.20,
    }
    total = sum(weights.values())
    if total <= 0:
        raise ValueError("step_weights must have a positive total weight")
    if abs(total - 1.0) > 1e-9:
        raise ValueError("step_weights must sum to 1.0")

    failed_weight = 0.0
    for step in set(failed_steps):
        failed_weight += weights.get(step, 0.0)

    data_completeness = round(max(0.0, min(1.0, 1.0 - failed_weight)), 2)
    # Confidence is slightly conservative vs completeness.
    confidence_score = round(max(0.0, min(1.0, data_completeness - 0.1)), 2)
    return data_completeness, confidence_score


def _invalid_url_report(repo_url: str, config, reason: str) -> HealthReport:
    """Build the report for a URL that is not a GitHub repository link.

    Nothing is fetched. The GitHub and dependency steps are recorded as failed
    with the URL problem as the reason, every metric is zero, and the risk
    level comes from determine_risk_level like any other run with failures.
    The report is marked as a permanent failure, since the URL stays wrong.
    """
    failed_steps = ["github_data_collector", "dependency_parser"]
    failed_reasons = {step: reason for step in failed_steps}
    repo_metrics = RepoMetrics(
        stars=0,
        forks=0,
        last_commit_days=0,
        last_release_days=None,
        open_issues=0,
        closed_issues=0,
    )
    dependency_metrics = DependencyMetrics(total_dependencies=0, outdated_dependencies=0)
    security_metrics = SecurityMetrics(critical=0, high=0, medium=0, low=0)
    health_score, breakdown = compute_health_score(
        activity_score=compute_activity_score(repo_metrics),
        dependency_score=compute_dependency_score(dependency_metrics),
        security_score=compute_security_score(security_metrics),
        config=config,
    )
    data_completeness, confidence_score = compute_data_quality(failed_steps)
    return HealthReport(
        run_id=build_run_id(repo_url=repo_url, config_version=config.version),
        repo_url=repo_url,
        config_version=config.version,
        health_score=health_score,
        risk_level="Unknown",
        breakdown=breakdown,
        repo_metrics=repo_metrics,
        dependency_metrics=dependency_metrics,
        security_metrics=security_metrics,
        failed_steps=failed_steps,
        failed_reasons=failed_reasons,
        data_completeness=data_completeness,
        confidence_score=cap_confidence(confidence_score, "Unknown"),
        permanent_failure=True,
    )


def run_pipeline(
    repo_url: str, config_path: str = "config/scoring_v1.yaml"
) -> HealthReport:
    """Run every health check on a GitHub repository and return a HealthReport.

    Steps, in order: load the scoring config; fetch GitHub activity numbers;
    find and parse the repo's dependency files; count outdated dependencies
    on PyPI; look up vulnerabilities on OSV; compute the three component
    scores and the weighted health score; work out completeness, confidence
    and the risk label. When a step fails, its name and error go into
    ``failed_steps`` and ``failed_reasons``, it uses empty or zero values, and
    the run carries on.

    Args:
        repo_url: A GitHub URL like https://github.com/owner/repo.
        config_path: Path to the scoring YAML config.

    Returns:
        The finished HealthReport.

    A URL that is not a GitHub repository link is also recorded as a failure
    (for the GitHub and dependency steps, with no network calls) instead of
    raising, so the caller always gets a report back. That case, and GitHub
    saying the repository does not exist, set ``permanent_failure`` so callers
    know a retry will not help. Steps that failed on a passing network problem
    (a timeout, a dropped connection, a rate limit or a server error) are also
    listed in ``transient_failed_steps``; those are the only ones a retry can
    fix. When PyPI answers for none of the pinned dependencies, freshness is
    recorded as failed rather than counted as "none outdated".

    Raises:
        ValueError or FileNotFoundError: If the scoring config cannot be loaded.
    """
    config = load_scoring_config(config_path)
    failed_steps = []
    failed_reasons: dict[str, str] = {}
    transient_failed_steps: list[str] = []
    permanent_failure = False

    try:
        parse_repo_url(repo_url)
    except GitHubClientError as exc:
        return _invalid_url_report(repo_url, config, str(exc))

    try:
        repo_metrics = fetch_repo_metrics(repo_url)
    except GitHubClientError as exc:
        # A missing repo stays missing, so a retry would only repeat the 404
        permanent_failure = isinstance(exc, GitHubRepoNotFoundError)
        failed_steps.append("github_data_collector")
        failed_reasons["github_data_collector"] = str(exc)
        if is_transient_error(exc):
            transient_failed_steps.append("github_data_collector")
        repo_metrics = RepoMetrics(
            stars=0,
            forks=0,
            last_commit_days=0,
            last_release_days=None,
            open_issues=0,
            closed_issues=0,
        )

    try:
        dependencies = fetch_dependencies(repo_url)
        try:
            freshness_rows = check_dependency_freshness(
                dependencies,
                include_gap_levels=config.include_gap_levels,
            )
        except DependencyFreshnessError as exc:
            failed_steps.append("dependency_freshness")
            failed_reasons["dependency_freshness"] = str(exc)
            if is_transient_error(exc):
                transient_failed_steps.append("dependency_freshness")
            freshness_rows = []
        outdated_dependencies = sum(1 for row in freshness_rows if row.get("outdated"))
        # Same rule as the local-folder scan: when PyPI answered for none of
        # the pinned packages, nothing is known about freshness.
        pinned = [row for row in freshness_rows if row.get("status") != "unpinned"]
        if pinned and all(row.get("status") == "lookup_failed" for row in pinned):
            failed_steps.append("dependency_freshness")
            failed_reasons["dependency_freshness"] = (
                "PyPI lookup failed for every pinned dependency"
            )
            transient_failed_steps.append("dependency_freshness")

        dependency_metrics = DependencyMetrics(
            total_dependencies=len(dependencies),
            outdated_dependencies=outdated_dependencies,
        )
    except (DependencyParserError, GitHubClientError) as exc:
        failed_steps.append("dependency_parser")
        failed_reasons["dependency_parser"] = str(exc)
        if is_transient_error(exc):
            transient_failed_steps.append("dependency_parser")
        dependencies = []
        dependency_metrics = DependencyMetrics(
            total_dependencies=0, outdated_dependencies=0
        )

    try:
        security_metrics = fetch_security_metrics(dependencies)
    except VulnerabilityScannerError as exc:
        failed_steps.append("vulnerability_scanner")
        failed_reasons["vulnerability_scanner"] = str(exc)
        if is_transient_error(exc):
            transient_failed_steps.append("vulnerability_scanner")
        security_metrics = SecurityMetrics(critical=0, high=0, medium=0, low=0)

    activity_score = compute_activity_score(repo_metrics)
    dependency_score = compute_dependency_score(dependency_metrics)
    security_score = compute_security_score(security_metrics)

    health_score, breakdown = compute_health_score(
        activity_score=activity_score,
        dependency_score=dependency_score,
        security_score=security_score,
        config=config,
    )
    data_completeness, confidence_score = compute_data_quality(failed_steps)
    risk_level = determine_risk_level(health_score, failed_steps, security_metrics)
    confidence_score = cap_confidence(confidence_score, risk_level)

    run_id = build_run_id(repo_url=repo_url, config_version=config.version)

    return HealthReport(
        run_id=run_id,
        repo_url=repo_url,
        config_version=config.version,
        health_score=health_score,
        risk_level=risk_level,
        breakdown=breakdown,
        repo_metrics=repo_metrics,
        dependency_metrics=dependency_metrics,
        security_metrics=security_metrics,
        failed_steps=failed_steps,
        failed_reasons=failed_reasons,
        data_completeness=data_completeness,
        confidence_score=confidence_score,
        permanent_failure=permanent_failure,
        transient_failed_steps=transient_failed_steps,
    )
