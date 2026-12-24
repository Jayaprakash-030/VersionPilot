"""The scoring node: turns the evidence node's raw numbers into a health score, risk label and confidence.

In LangGraph (a library for wiring the steps of an AI workflow into a graph), a
node is one step and the state is the shared dictionary every node reads and
updates. This node runs after the evidence node (and again after each recovery
pass), reads repo_metrics, dependency_metrics, security_metrics, failed_steps
and confidence_penalty, and writes health_score, risk_level, breakdown,
data_completeness and confidence_score for the critic node that runs next. It
reuses the scoring code in versionpilot/core. Main entry point: scoring_node.
"""

from __future__ import annotations

from dataclasses import asdict

from versionpilot.agents.state import VersionPilotState
from versionpilot.core.models import DependencyMetrics, RepoMetrics, SecurityMetrics
from versionpilot.core.pipeline import (
    cap_confidence,
    compute_activity_score,
    compute_data_quality,
    compute_dependency_score,
    compute_health_score,
    compute_security_score,
    determine_risk_level,
)
from versionpilot.core.risk_scoring import load_scoring_config

_REPO_DEFAULTS = {
    "stars": 0,
    "forks": 0,
    "last_commit_days": 0,
    "last_release_days": None,
    "open_issues": 0,
    "closed_issues": 0,
}
_DEP_DEFAULTS = {"total_dependencies": 0, "outdated_dependencies": 0}
_SEC_DEFAULTS = {"critical": 0, "high": 0, "medium": 0, "low": 0}


def scoring_node(state: VersionPilotState) -> dict:
    """Compute the health score, risk label and confidence from the collected metrics.

    This node uses no LLM (large language model); it is plain rules. It fills
    any missing metric with a safe default (zero, or None for days since last
    release), builds the core metric records, scores activity, dependencies
    and security, and combines them with the weights in the scoring config.
    The risk label is "Unknown" when a key data-collection step failed, and
    at least "Medium" when there is any critical or high vulnerability. The
    confidence score is the core confidence (at most 0.5 when the risk is
    "Unknown") minus the recovery penalty, never below 0.

    Reads state keys: config_version, repo_metrics, dependency_metrics,
    security_metrics, failed_steps, confidence_penalty, agent_trace.

    Returns:
        A dict with health_score, risk_level, breakdown (the component scores
        as a plain dict), data_completeness, confidence_score and agent_trace
        (one "scoring" entry added).
    """
    config_version = state.get("config_version", "config/scoring_v1.yaml")
    config = load_scoring_config(config_version)

    repo_dict = {**_REPO_DEFAULTS, **state.get("repo_metrics", {})}
    dep_dict = {**_DEP_DEFAULTS, **state.get("dependency_metrics", {})}
    sec_dict = {**_SEC_DEFAULTS, **state.get("security_metrics", {})}

    repo_metrics = RepoMetrics(**repo_dict)
    dep_metrics = DependencyMetrics(**dep_dict)
    sec_metrics = SecurityMetrics(**sec_dict)

    activity = compute_activity_score(repo_metrics)
    dependency = compute_dependency_score(dep_metrics)
    security = compute_security_score(sec_metrics)

    health_score, breakdown = compute_health_score(activity, dependency, security, config)
    failed_steps = state.get("failed_steps", [])
    risk_level = determine_risk_level(health_score, failed_steps, sec_metrics)
    data_completeness, confidence_score = compute_data_quality(failed_steps)
    confidence_score = cap_confidence(confidence_score, risk_level)
    confidence_score = max(0.0, round(confidence_score - state.get("confidence_penalty", 0.0), 2))

    trace = list(state.get("agent_trace", []))
    trace.append({"node": "scoring", "status": "complete", "health_score": health_score, "risk_level": risk_level})

    return {
        "health_score": health_score,
        "risk_level": risk_level,
        "breakdown": asdict(breakdown),
        "data_completeness": data_completeness,
        "confidence_score": confidence_score,
        "agent_trace": trace,
    }
