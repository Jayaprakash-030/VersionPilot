"""The recovery node: runs when the critic rejects the results, and lowers confidence before a retry.

In LangGraph (a library for wiring the steps of an AI workflow into a graph), a
node is one step and the state is the shared dictionary every node reads and
updates. This node runs after the critic node fails a run, and hands back to
the scoring node, which then goes to the critic again. It does not collect new
evidence. Main entry point: recovery_node.
"""

from __future__ import annotations

from app.agents.state import VersionPilotState


def recovery_node(state: VersionPilotState) -> dict:
    """Count one more retry and add 0.2 to the confidence penalty after a critic failure.

    This node uses no LLM (large language model); it is plain rules. The
    scoring node later subtracts the total penalty from the confidence score,
    so each retry makes the final result look less certain. The graph stops
    retrying after two recovery passes.

    Reads state keys: retry_count, confidence_penalty, agent_trace,
    critic_feedback.

    Returns:
        A dict with the updated retry_count, confidence_penalty and
        agent_trace (with one "recovery" entry added that records the
        critic's feedback).
    """
    retry_count = state.get("retry_count", 0) + 1
    confidence_penalty = round(state.get("confidence_penalty", 0.0) + 0.2, 2)

    trace = list(state.get("agent_trace", []))
    trace.append({
        "node": "recovery",
        "action": f"retry {retry_count}: confidence_penalty → {confidence_penalty:.2f}",
        "critic_feedback": state.get("critic_feedback", ""),
    })

    return {
        "retry_count": retry_count,
        "confidence_penalty": confidence_penalty,
        "agent_trace": trace,
    }
