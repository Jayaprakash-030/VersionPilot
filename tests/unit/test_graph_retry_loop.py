"""Graph retry loop tests — critic fail/pass cycles, max retry cap."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from versionpilot.agents.graph import build_graph
from versionpilot.agents.state import create_initial_state


# ---------------------------------------------------------------------------
# Shared mock data (same as test_graph_skeleton)
# ---------------------------------------------------------------------------

_PIPELINE_RESULT = {
    "status": "ok",
    "repo_metrics": {"stars": 10, "forks": 2, "last_commit_days": 5, "open_issues": 1, "closed_issues": 10},
    "dependency_metrics": {"total_dependencies": 3, "outdated_dependencies": 1},
    "security_metrics": {"critical": 0, "high": 0, "medium": 0, "low": 0},
}


# A lookup that timed out: the only kind of failure a retry can fix.
_TRANSIENT_RESULT = {
    **_PIPELINE_RESULT,
    "failed_steps": ["vulnerability_scanner"],
    "failed_reasons": {"vulnerability_scanner": "OSV request timed out"},
    "transient_failed_steps": ["vulnerability_scanner"],
}


def _mock_registry(pipeline_result=None):
    registry = MagicMock()
    registry.run_v1_pipeline.return_value = pipeline_result or _PIPELINE_RESULT
    registry.list_dependencies.return_value = {"status": "ok", "dependencies": []}
    registry.fetch_dependency_release_notes.return_value = {"status": "ok", "notes": ""}
    registry.scan_deprecated_apis.return_value = {"status": "ok", "findings": [], "summary": {}}
    registry.analyze_changelog.return_value = {"status": "ok", "breaking_changes": [], "deprecations": []}
    registry.generate_migration_plan.return_value = {"status": "ok", "steps": []}
    registry.clone_repo.return_value = {"status": "ok", "repo_path": "/tmp/mock-clone"}
    return registry


@pytest.fixture(autouse=True)
def mock_externals():
    with (
        patch("versionpilot.agents.evidence_node.ToolRegistry", return_value=_mock_registry()),
        patch("versionpilot.agents.evidence_node.RulesExtractor", return_value=MagicMock(build_rules_dict=MagicMock(return_value={}))),
        patch("versionpilot.agents.critic_node.LLMClient.is_available", return_value=False),
    ):
        yield


def _transient_externals():
    """Patch the evidence tools so every V1 pipeline run reports a timed-out lookup."""
    return patch(
        "versionpilot.agents.evidence_node.ToolRegistry",
        return_value=_mock_registry(_TRANSIENT_RESULT),
    )


def _initial_state():
    return create_initial_state("https://github.com/example/repo", "", "config/scoring_v1.yaml")


# ---------------------------------------------------------------------------
# Helper: build a mock critic that fails N times then passes
# ---------------------------------------------------------------------------

def _make_critic(fail_times: int):
    call_count = {"n": 0}

    def mock_critic(state):
        call_count["n"] += 1
        trace = list(state.get("agent_trace", []))
        if call_count["n"] <= fail_times:
            trace.append({"node": "critic", "status": "complete", "passed": False})
            return {"critic_passed": False, "critic_feedback": "mock: suspicious result", "agent_trace": trace}
        trace.append({"node": "critic", "status": "complete", "passed": True})
        return {"critic_passed": True, "critic_feedback": "", "agent_trace": trace}

    return mock_critic


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestRetryThenPass:
    def test_retry_count_is_1_after_one_failure(self):
        with _transient_externals(), patch("versionpilot.agents.graph.critic_node", _make_critic(fail_times=1)):
            graph = build_graph()
            result = graph.invoke(_initial_state())
        assert result["retry_count"] == 1

    def test_recovery_appears_in_trace(self):
        with _transient_externals(), patch("versionpilot.agents.graph.critic_node", _make_critic(fail_times=1)):
            graph = build_graph()
            result = graph.invoke(_initial_state())
        nodes = [e["node"] for e in result["agent_trace"]]
        assert "recovery" in nodes

    def test_graph_reaches_report_after_retry(self):
        with _transient_externals(), patch("versionpilot.agents.graph.critic_node", _make_critic(fail_times=1)):
            graph = build_graph()
            result = graph.invoke(_initial_state())
        nodes = [e["node"] for e in result["agent_trace"]]
        assert "report" in nodes
        assert result["final_report"] is not None


class TestMaxRetries:
    def test_graph_reaches_report_when_critic_always_fails(self):
        with _transient_externals(), patch("versionpilot.agents.graph.critic_node", _make_critic(fail_times=99)):
            graph = build_graph()
            result = graph.invoke(_initial_state())
        nodes = [e["node"] for e in result["agent_trace"]]
        assert "report" in nodes

    def test_retry_count_capped_at_2(self):
        with _transient_externals(), patch("versionpilot.agents.graph.critic_node", _make_critic(fail_times=99)):
            graph = build_graph()
            result = graph.invoke(_initial_state())
        assert result["retry_count"] == 2

    def test_confidence_degraded_after_two_retries(self):
        with _transient_externals(), patch("versionpilot.agents.graph.critic_node", _make_critic(fail_times=99)):
            graph = build_graph()
            result = graph.invoke(_initial_state())
        # Two recovery passes: 1.0 → 0.8 → 0.6 (but scoring_node recomputes from failed_steps)
        # With no failed_steps, scoring_node sets confidence to 1.0 each time,
        # then recovery drops it. After 2 recoveries the last recovery set it to 0.6.
        assert result["confidence_score"] < 1.0


class TestHappyPathNoRecovery:
    def test_no_recovery_when_critic_passes_first_time(self):
        # Default mocked critic (LLM unavailable, clean state) should pass
        graph = build_graph()
        result = graph.invoke(_initial_state())
        nodes = [e["node"] for e in result["agent_trace"]]
        assert "recovery" not in nodes
        assert result["retry_count"] == 0


class TestRecoveryRefetchesEvidence:
    def test_evidence_runs_again_after_each_recovery(self):
        with _transient_externals(), patch("versionpilot.agents.graph.critic_node", _make_critic(fail_times=99)):
            graph = build_graph()
            result = graph.invoke(_initial_state())
        nodes = [e["node"] for e in result["agent_trace"]]
        assert nodes.count("evidence") == 3
        # each recovery is followed straight away by a fresh evidence pass
        for index, node in enumerate(nodes):
            if node == "recovery":
                assert nodes[index + 1] == "evidence"

    def test_retry_refetches_data_and_drops_old_failures(self):
        registry = _mock_registry()
        registry.run_v1_pipeline.side_effect = [_TRANSIENT_RESULT, _PIPELINE_RESULT]
        with (
            patch("versionpilot.agents.evidence_node.ToolRegistry", return_value=registry),
            patch("versionpilot.agents.graph.critic_node", _make_critic(fail_times=1)),
        ):
            graph = build_graph()
            result = graph.invoke(_initial_state())

        assert registry.run_v1_pipeline.call_count == 2
        assert result["failed_steps"] == []
        recovery = next(e for e in result["agent_trace"] if e["node"] == "recovery")
        assert recovery["previous_failed_steps"] == ["vulnerability_scanner"]
        v1_entries = [p for p in result["provenance"] if p["source"] == "v1_pipeline"]
        assert len(v1_entries) == 1


class TestNoRetryOnPermanentFailure:
    def test_repo_not_found_skips_recovery(self):
        registry = _mock_registry()
        registry.run_v1_pipeline.return_value = {
            **_PIPELINE_RESULT,
            "failed_steps": ["github_data_collector"],
            "failed_reasons": {"github_data_collector": "Repository not found on GitHub: example/repo"},
            "permanent_failure": True,
        }
        with (
            patch("versionpilot.agents.evidence_node.ToolRegistry", return_value=registry),
            patch("versionpilot.agents.graph.critic_node", _make_critic(fail_times=99)),
        ):
            graph = build_graph()
            result = graph.invoke(_initial_state())

        nodes = [e["node"] for e in result["agent_trace"]]
        assert "recovery" not in nodes
        assert result["retry_count"] == 0
        assert registry.run_v1_pipeline.call_count == 1
        assert result["final_report"]


class TestNoRetryWhenARetryCannotHelp:
    def test_critic_disagreement_without_failures_reports_once(self):
        registry = _mock_registry()
        with (
            patch("versionpilot.agents.evidence_node.ToolRegistry", return_value=registry),
            patch("versionpilot.agents.graph.critic_node", _make_critic(fail_times=99)),
        ):
            result = build_graph().invoke(_initial_state())

        assert registry.run_v1_pipeline.call_count == 1
        assert result["retry_count"] == 0
        assert result["final_report"]["risk_level"] == "Unverified"

    def test_github_403_is_not_retried(self):
        registry = _mock_registry(
            {
                **_PIPELINE_RESULT,
                "failed_steps": ["github_data_collector"],
                "failed_reasons": {"github_data_collector": "HTTP Error 403: rate limit exceeded"},
                "transient_failed_steps": [],
            }
        )
        with (
            patch("versionpilot.agents.evidence_node.ToolRegistry", return_value=registry),
            patch("versionpilot.agents.graph.critic_node", _make_critic(fail_times=99)),
        ):
            result = build_graph().invoke(_initial_state())

        assert registry.run_v1_pipeline.call_count == 1
        assert "recovery" not in [e["node"] for e in result["agent_trace"]]


class TestOneHighVulnerability:
    """The review's repro: one high vulnerability on an otherwise healthy repo."""

    def _registry(self):
        return _mock_registry(
            {
                **_PIPELINE_RESULT,
                "repo_metrics": {
                    "stars": 500, "forks": 50, "last_commit_days": 1,
                    "last_release_days": 5, "open_issues": 0, "closed_issues": 50,
                },
                "dependency_metrics": {"total_dependencies": 4, "outdated_dependencies": 0},
                "security_metrics": {"critical": 0, "high": 1, "medium": 0, "low": 0},
            }
        )

    def test_runs_once_and_reports_medium(self):
        registry = self._registry()
        with patch("versionpilot.agents.evidence_node.ToolRegistry", return_value=registry):
            result = build_graph().invoke(_initial_state())

        assert registry.run_v1_pipeline.call_count == 1
        assert result["retry_count"] == 0
        assert result["critic_passed"] is True
        assert result["final_report"]["risk_level"] == "Medium"

    def test_llm_critic_saying_pass_cannot_make_it_low(self):
        llm = MagicMock()
        llm.call.return_value = '{"passed": true, "feedback": "looks fine"}'
        llm.input_tokens = llm.output_tokens = 0
        llm.estimated_cost_usd = 0.0
        with (
            patch("versionpilot.agents.evidence_node.ToolRegistry", return_value=self._registry()),
            patch("versionpilot.agents.critic_node.LLMClient.is_available", return_value=True),
            patch("versionpilot.agents.critic_node.LLMClient", return_value=llm),
        ):
            result = build_graph().invoke(_initial_state())

        assert result["risk_level"] == "Medium"
        assert result["final_report"]["risk_level"] == "Medium"
