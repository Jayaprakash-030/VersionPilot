"""The recovery node: runs when the critic rejects the results, and sets up a fresh evidence pass.

In LangGraph (a library for wiring the steps of an AI workflow into a graph), a
node is one step and the state is the shared dictionary every node reads and
updates. This node runs after the critic node fails a run and hands back to
the evidence node, which collects the data again (a failed GitHub, PyPI or
vulnerability lookup is often a passing network problem), then scoring and the
critic run again. The graph allows at most two recovery passes. Main entry
point: recovery_node.
"""

from __future__ import annotations

from versionpilot.agents.state import VersionPilotState


def recovery_node(state: VersionPilotState) -> dict:
    """Count one more retry, add 0.2 to the confidence penalty and clear the last pass's failure records.

    This node uses no LLM (large language model); it is plain rules. The
    scoring node later subtracts the total penalty from the confidence score,
    so each retry makes the final result look less certain. The failed-step
    lists and provenance are emptied so that the evidence node's next pass
    starts clean and the report only describes the data it was built on; the
    old failed steps are kept in this node's trace entry.

    Reads state keys: retry_count, confidence_penalty, failed_steps,
    agent_trace, critic_feedback.

    Returns:
        A dict with the updated retry_count and confidence_penalty, empty
        failed_steps, failed_reasons, transient_failed_steps,
        migration_analysis_failed_steps and
        provenance, and
        agent_trace (with one "recovery" entry added that records the
        critic's feedback and the failed steps being retried).
    """
    retry_count = state.get("retry_count", 0) + 1
    confidence_penalty = round(state.get("confidence_penalty", 0.0) + 0.2, 2)

    trace = list(state.get("agent_trace", []))
    trace.append({
        "node": "recovery",
        "action": (
            f"retry {retry_count}: re-collecting evidence, "
            f"confidence_penalty → {confidence_penalty:.2f}"
        ),
        "critic_feedback": state.get("critic_feedback", ""),
        "previous_failed_steps": list(state.get("failed_steps") or []),
    })

    return {
        "retry_count": retry_count,
        "confidence_penalty": confidence_penalty,
        "failed_steps": [],
        "failed_reasons": {},
        "transient_failed_steps": [],
        "migration_analysis_failed_steps": [],
        "provenance": [],
        "agent_trace": trace,
    }
