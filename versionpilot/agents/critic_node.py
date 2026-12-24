"""The critic node: checks that the scores make sense before the report is written.

In LangGraph (a library for wiring the steps of an AI workflow into a graph), a
node is one step and the state is the shared dictionary every node reads and
updates. This node runs after the scoring node. It looks for suspicious
combinations, such as a high score built on missing data, using an LLM (large
language model) when one is configured and fixed rules otherwise. It writes
critic_passed and critic_feedback; the graph then goes to the report node if
it passed, or to the recovery node if not. Main entry point: critic_node.
"""

from __future__ import annotations

import json

from versionpilot import prompts
from versionpilot.agents.state import VersionPilotState
from versionpilot.agents.llm_client import LLMClient, merge_llm_usage

# The risk labels the scoring node can produce (see versionpilot/core/risk_scoring.py
# and versionpilot/core/pipeline.determine_risk_level), compared in lower case.
# Scoring already lifts "Low" to "Medium" when there is a critical or high
# vulnerability, so check 3 below only fires on a scoring bug.
RISK_LABELS = ("low", "medium", "high", "unknown")

# The wording lives in versionpilot/prompts.py with every other prompt.
_SYSTEM_PROMPT = prompts.CRITIC_SYSTEM


def _deterministic_check(state: VersionPilotState) -> tuple[bool, str]:
    """Run three fixed consistency checks; they always run, with or without the LLM.

    The checks, in order (the first one that fails is reported):
    1. Health score above 80 while any data-collection step failed.
    2. Dependency parsing (or the whole V1 pipeline) failed, zero
       dependencies were counted, yet the dependency score is 100 or more.
    3. Any critical or high vulnerabilities while the risk label is "Low"
       (compared in lower case; the scoring code only produces Low,
       Medium, High and Unknown, listed in RISK_LABELS).

    Returns:
        A pair (passed, feedback): True and "" when all checks pass, else
        False and a short sentence describing the problem.
    """
    failed_steps = state.get("failed_steps", [])
    health_score = state.get("health_score", 0.0)
    breakdown = state.get("breakdown", {})
    security_metrics = state.get("security_metrics", {})

    if failed_steps and health_score > 80:
        return (
            False,
            f"High score ({health_score:.1f}) with failed data collection steps: {failed_steps}",
        )

    dep_score = breakdown.get("dependency_score", None)
    dep_metrics = state.get("dependency_metrics", {})
    total_deps = dep_metrics.get("total_dependencies", None)
    dependency_evidence_failed = (
        "dependency_parser" in failed_steps or "v1_pipeline" in failed_steps
    )
    if (
        dependency_evidence_failed
        and total_deps == 0
        and dep_score is not None
        and dep_score >= 100
    ):
        return (
            False,
            "Zero dependencies parsed but dependency_score is 100 — parser likely failed",
        )

    critical_vulns = security_metrics.get("critical", 0)
    high_vulns = security_metrics.get("high", 0)
    risk_level = str(state.get("risk_level", "")).lower()
    if (critical_vulns > 0 or high_vulns > 0) and risk_level == "low":
        return (
            False,
            f"Low risk level '{risk_level}' despite {critical_vulns} critical and {high_vulns} high vulnerabilities",
        )

    return True, ""


def critic_node(state: VersionPilotState) -> dict:
    """Decide whether the scored results are consistent enough to report.

    The fixed checks in _deterministic_check always run. When an API key is
    set, the LLM is asked too, with the scores, failed steps and metrics,
    and must return JSON with a true/false "passed" and a text "feedback".
    The result passes only when both agree it passes, so an LLM cannot
    switch off a fixed check (for example "Low risk with a high
    vulnerability"); it can only add a failure of its own. If there is no
    key, the call fails, or the answer has the wrong shape, the fixed checks
    decide alone. The agent_trace entry records which path was taken
    ("complete", or "fallback" with reason "llm_error" or "llm_unavailable")
    and whether the fixed checks passed.

    Reads state keys: health_score, risk_level, breakdown, failed_steps,
    dependency_metrics, security_metrics, data_completeness,
    confidence_score, agent_trace, telemetry.

    Returns:
        A dict with critic_passed, critic_feedback, agent_trace and
        telemetry (with LLM token use added when the LLM answered).
    """
    trace = list(state.get("agent_trace", []))
    telemetry = dict(state.get("telemetry") or {})

    fixed_passed, fixed_feedback = _deterministic_check(state)
    passed, feedback = fixed_passed, fixed_feedback

    if LLMClient.is_available():
        try:
            llm = LLMClient()
            user_prompt = (
                f"health_score: {state.get('health_score', 0.0)}\n"
                f"risk_level: {state.get('risk_level', '')}\n"
                f"breakdown: {json.dumps(state.get('breakdown', {}))}\n"
                f"failed_steps: {json.dumps(state.get('failed_steps', []))}\n"
                f"dependency_metrics: {json.dumps(state.get('dependency_metrics', {}))}\n"
                f"security_metrics: {json.dumps(state.get('security_metrics', {}))}\n"
                f"data_completeness: {state.get('data_completeness', 1.0)}\n"
                f"confidence_score: {state.get('confidence_score', 1.0)}"
            )
            raw = llm.call(_SYSTEM_PROMPT, user_prompt, max_tokens=256)
            telemetry = merge_llm_usage(telemetry, llm)
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError("critic response must be a JSON object")
            raw_passed = result.get("passed")
            if not isinstance(raw_passed, bool):
                raise ValueError("critic response 'passed' must be boolean")
            raw_feedback = result.get("feedback", "")
            if not isinstance(raw_feedback, str):
                raise ValueError("critic response 'feedback' must be a string")
            if not fixed_passed:
                passed, feedback = False, fixed_feedback
            else:
                passed, feedback = raw_passed, raw_feedback
            trace.append(
                {
                    "node": "critic",
                    "status": "complete",
                    "passed": passed,
                    "fixed_checks_passed": fixed_passed,
                }
            )
        except Exception:
            trace.append(
                {
                    "node": "critic",
                    "status": "fallback",
                    "reason": "llm_error",
                    "fixed_checks_passed": fixed_passed,
                }
            )
    else:
        trace.append(
            {
                "node": "critic",
                "status": "fallback",
                "reason": "llm_unavailable",
                "fixed_checks_passed": fixed_passed,
            }
        )

    return {
        "critic_passed": passed,
        "critic_feedback": feedback,
        "agent_trace": trace,
        "telemetry": telemetry,
    }
