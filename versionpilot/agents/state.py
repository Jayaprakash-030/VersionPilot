"""The shared state record that every step of the agent pipeline reads and updates.

LangGraph (a library for wiring the steps of an AI workflow into a graph) passes
one dictionary, the "state", from node to node (a node is one step in that
graph). This file defines the shape of that dictionary and builds the blank
starting copy. Main entry points: VersionPilotState and create_initial_state,
which graph.run_graph calls before the first node runs.
"""

import uuid
from typing import NotRequired, TypedDict


class VersionPilotState(TypedDict):
    """The shared dictionary that carries one analysis run through every node.

    Each node reads the keys it needs and returns only the keys it changed;
    LangGraph merges those changes back in before the next node runs.

    Attributes:
        repo_url: GitHub URL of the repository being analyzed (input).
        repo_path: Local folder holding a copy of the repo, or "" to let the
            evidence node clone it (input).
        config_version: Path to the scoring YAML file, for example
            "config/scoring_v1.yaml" (input).
        run_id: Unique id for this run; a random UUID if none is given.
        repo_metrics: GitHub activity numbers (stars, forks, days since last
            commit and so on), written by the evidence node.
        dependency_metrics: Total and outdated dependency counts, written by
            the evidence node.
        security_metrics: Known vulnerability counts by severity (critical,
            high, medium, low), written by the evidence node.
        health_score: Overall 0 to 100 score, written by the scoring node.
        risk_level: Risk label ("Low", "Medium", "High" or "Unknown"),
            written by the scoring node.
        breakdown: The component scores behind the health score, written by
            the scoring node.
        deprecated_findings: Places in the code that use deprecated APIs
            (outdated functions or classes), found by the evidence node.
        breaking_change_analysis: Breaking changes found in each dependency's
            release notes, gathered by the evidence node.
        migration_plan: Suggested upgrade steps, built and filtered by the
            evidence node.
        migration_analysis_completeness: Share (0.0 to 1.0) of the
            migration-related checks that finished without error.
        migration_analysis_failed_steps: Names of the migration-related
            checks that failed.
        agent_trace: A running log, one entry per node visit, of what each
            node did.
        critic_feedback: The critic node's explanation of any problem it found.
        critic_passed: True when the critic node found the results consistent.
        retry_count: How many times the recovery node has run.
        provenance: One record per tool the evidence node ran: its source
            name, a timestamp and its status.
        data_completeness: Share (0.0 to 1.0) of the core evidence that was
            collected, set by the scoring node.
        confidence_score: How far to trust the result (0.0 to 1.0), set by
            the scoring node after subtracting any recovery penalty.
        confidence_penalty: Total amount the recovery node has taken off the
            confidence score so far (0.2 per retry).
        failed_steps: Names of data-collection steps that failed.
        failed_reasons: The error message for each failed V1 pipeline step,
            keyed by step name.
        permanent_failure: True when the V1 pipeline found a problem a retry
            cannot fix (a bad GitHub URL, or a repository GitHub does not
            know), so the graph skips recovery.
        transient_failed_steps: The failed steps whose error was a passing
            network problem (timeout, dropped connection, rate limit or
            server error). The graph only retries when this is not empty.
        telemetry: Run statistics: model name, time spent in each node, total
            time, LLM (large language model) tokens used and estimated cost.
        final_report: The finished report, written by the report node. It may
            be missing until then.
    """
    # Input
    repo_url: str
    repo_path: str
    config_version: str
    run_id: str

    # V1 signals
    repo_metrics: dict
    dependency_metrics: dict
    security_metrics: dict
    health_score: float
    risk_level: str
    breakdown: dict

    # Phase 2 signals
    deprecated_findings: list[dict]
    breaking_change_analysis: dict
    migration_plan: dict
    migration_analysis_completeness: float
    migration_analysis_failed_steps: list[str]

    # Agent reasoning
    agent_trace: list[dict]

    # Critic
    critic_feedback: str
    critic_passed: bool
    retry_count: int

    # Production / data quality
    provenance: list[dict]
    data_completeness: float
    confidence_score: float
    confidence_penalty: float
    failed_steps: list[str]
    failed_reasons: dict[str, str]
    permanent_failure: bool
    transient_failed_steps: list[str]

    # telemetry
    telemetry: dict

    # Output
    final_report: NotRequired[dict]


def create_initial_state(
    repo_url: str,
    repo_path: str = "",
    config_version: str = "config/scoring_v1.yaml",
    run_id: str = "",
) -> VersionPilotState:
    """Build a blank VersionPilotState with empty defaults for a new analysis run.

    Every signal starts empty or zero, the telemetry counters start at zero and
    final_report starts as an empty dict. Called by graph.run_graph.

    Args:
        repo_url: GitHub URL of the repository to analyze.
        repo_path: Optional local copy of the repo; "" means clone it later.
        config_version: Path to the scoring YAML file.
        run_id: Optional run id; a new random UUID is used when it is "".

    Returns:
        The starting state dictionary for the graph.
    """
    return VersionPilotState(
        repo_url=repo_url,
        repo_path=repo_path,
        config_version=config_version,
        run_id=run_id or str(uuid.uuid4()),
        repo_metrics={},
        dependency_metrics={},
        security_metrics={},
        health_score=0.0,
        risk_level="",
        breakdown={},
        deprecated_findings=[],
        breaking_change_analysis={},
        migration_plan={},
        migration_analysis_completeness=0.0,
        migration_analysis_failed_steps=[],
        agent_trace=[],
        critic_feedback="",
        critic_passed=False,
        retry_count=0,
        provenance=[],
        data_completeness=0.0,
        confidence_score=0.0,
        confidence_penalty=0.0,
        failed_steps=[],
        failed_reasons={},
        permanent_failure=False,
        transient_failed_steps=[],
        telemetry={
            "model": "",
            "node_timings_ms": {},
            "total_wall_ms": 0.0,
            "input_tokens": 0,
            "output_tokens": 0,
            "estimated_cost_usd": 0.0,
        },
        final_report={},
    )
