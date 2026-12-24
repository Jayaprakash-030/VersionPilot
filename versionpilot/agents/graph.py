"""Wires the five agent nodes into one LangGraph workflow and runs it for a repository.

LangGraph is a library for wiring the steps of an AI workflow into a graph; a
node is one step, and the state is the shared dictionary every node reads and
updates. The order is evidence, scoring, critic, then either report (the end)
or recovery, which loops back to evidence so the data is collected again. Every node is timed. The
graph is built once when this file is imported. Main entry points: run_graph
(used by the CLI in versionpilot/main.py) and build_graph.
"""

import time
from langgraph.graph import END, START, StateGraph

from versionpilot.agents.critic_node import critic_node
from versionpilot.agents.evidence_node import evidence_node
from versionpilot.agents.recovery_node import recovery_node
from versionpilot.agents.report_node import report_node
from versionpilot.agents.scoring_node import scoring_node
from versionpilot.agents.state import VersionPilotState, create_initial_state


# ---------------------------------------------------------------------------
# Conditional edge (1.4)
# ---------------------------------------------------------------------------


MAX_RETRIES = 2


def should_retry_or_report(state: VersionPilotState) -> str:
    """Choose the step after the critic: "report" unless a retry could change the answer, else "recovery".

    This is the graph's only branch point. A retry collects all the data
    again, so it only helps when a lookup failed on a passing network
    problem (a timeout, a dropped connection, a rate limit or a server
    error), which the evidence node lists in transient_failed_steps. When
    the critic disagrees with data that was collected fine, or a step
    failed for good (a bad GitHub URL, a repository GitHub does not know, a
    403, no dependency file), the same data would come back, so the report
    is written straight away (marked unverified if the critic never
    passed). Because the limit is retry_count >= MAX_RETRIES, the recovery
    loop can run at most twice.

    Reads state keys: critic_passed, retry_count, permanent_failure,
    transient_failed_steps.

    Returns:
        The name of the next node, "report" or "recovery".
    """
    if state.get("critic_passed"):
        return "report"
    if state.get("permanent_failure"):
        return "report"
    if not state.get("transient_failed_steps"):
        return "report"
    if state.get("retry_count", 0) >= MAX_RETRIES:
        return "report"
    return "recovery"


def with_timing(node_name, function):
    """Wrap a node function so its running time is added to telemetry["node_timings_ms"].

    Args:
        node_name: The key to store the time under, for example "scoring".
        function: The node function to wrap.

    Returns:
        A new node function that runs the original and records its time.
    """

    def wrapped(state):
        """Run the node, then add its elapsed milliseconds to its timing entry.

        Times add up when a node runs more than once (evidence, scoring and
        critic run again after each recovery). Uses the node's own returned telemetry if
        it sent one, otherwise the state's, and always returns telemetry.
        """
        t0 = time.perf_counter()
        updates = function(state) or {}
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        telemetry = dict(updates.get("telemetry") or state.get("telemetry") or {})
        timings = dict(telemetry.get("node_timings_ms") or {})
        # A node can run again after recovery, so accumulate
        timings[node_name] = timings.get(node_name, 0.0) + elapsed_ms
        telemetry["node_timings_ms"] = timings
        updates["telemetry"] = telemetry
        return updates

    return wrapped


# ---------------------------------------------------------------------------
# Graph definition (1.4)
# ---------------------------------------------------------------------------


def build_graph() -> StateGraph:
    """Assemble the five nodes and their connections, then compile them into a runnable graph.

    Edges: start to evidence, evidence to scoring, scoring to critic, critic
    to report or recovery (decided by should_retry_or_report), recovery back
    to evidence, and report to the end. Each node is wrapped by with_timing.

    Returns:
        The compiled graph, ready for .invoke(state). (The type hint says
        StateGraph, but the value is LangGraph's compiled graph object.)
    """
    graph = StateGraph(VersionPilotState)

    graph.add_node("evidence", with_timing("evidence", evidence_node))
    graph.add_node("scoring", with_timing("scoring", scoring_node))
    graph.add_node("critic", with_timing("critic", critic_node))
    graph.add_node("recovery", with_timing("recovery", recovery_node))
    graph.add_node("report", with_timing("report", report_node))

    graph.add_edge(START, "evidence")
    graph.add_edge("evidence", "scoring")
    graph.add_edge("scoring", "critic")
    graph.add_conditional_edges(
        "critic",
        should_retry_or_report,
        {
            "report": "report",
            "recovery": "recovery",
        },
    )
    graph.add_edge("recovery", "evidence")
    graph.add_edge("report", END)

    return graph.compile()


compiled_graph = build_graph()


def run_graph(
    repo_url: str,
    repo_path: str = "",
    config_version: str = "config/scoring_v1.yaml",
    run_id: str = "",
) -> dict:
    """Run the whole agent pipeline for one repository and return the final state.

    Builds a blank starting state, runs the compiled graph with tracing labels
    (a run name, tags and the repo URL and run id as metadata, used by
    LangSmith, a tool for recording LLM runs), then stores the total running
    time in telemetry["total_wall_ms"]. Called by the CLI in versionpilot/main.py.

    Args:
        repo_url: GitHub URL of the repository to analyze.
        repo_path: Optional local copy of the repo; "" lets the evidence node
            clone it.
        config_version: Path to the scoring YAML file.
        run_id: Optional run id; a random one is made when it is "".

    Returns:
        The final state dictionary, including final_report and telemetry.
    """
    initial_state = create_initial_state(
        repo_url, repo_path, config_version, run_id=run_id
    )

    t0 = time.perf_counter()
    final_state = compiled_graph.invoke(
        initial_state,
        config={
            "run_name": f"versionpilot: {repo_url}",
            "tags": ["agent", "versionpilot"],
            "metadata": {"repo_url": repo_url, "run_id": initial_state["run_id"]},
        },
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    telemetry = dict(final_state.get("telemetry") or {})
    telemetry["total_wall_ms"] = elapsed_ms
    final_state["telemetry"] = telemetry
    return final_state
