"""Unit tests for recovery_node: retry count, confidence degradation, trace logging."""
from __future__ import annotations

from versionpilot.agents.recovery_node import recovery_node
from versionpilot.agents.state import create_initial_state


def _state(**kwargs):
    s = create_initial_state("https://github.com/example/repo", "", "config/scoring_v1.yaml")
    s.update(kwargs)
    return s


class TestRetryCount:
    def test_increments_from_zero(self):
        state = _state(retry_count=0)
        result = recovery_node(state)
        assert result["retry_count"] == 1

    def test_increments_from_one(self):
        state = _state(retry_count=1)
        result = recovery_node(state)
        assert result["retry_count"] == 2

    def test_increments_when_missing(self):
        state = _state()
        state.pop("retry_count", None)
        result = recovery_node(state)
        assert result["retry_count"] == 1


class TestConfidenceDegradation:
    def test_penalty_increases_by_0_2(self):
        state = _state(confidence_penalty=0.0)
        result = recovery_node(state)
        assert abs(result["confidence_penalty"] - 0.2) < 1e-9

    def test_penalty_accumulates_across_retries(self):
        state = _state(confidence_penalty=0.2)
        result = recovery_node(state)
        assert abs(result["confidence_penalty"] - 0.4) < 1e-9

    def test_penalty_starts_from_zero_when_missing(self):
        state = _state()
        state.pop("confidence_penalty", None)
        result = recovery_node(state)
        assert abs(result["confidence_penalty"] - 0.2) < 1e-9


class TestCompletenessDegradation:
    def test_completeness_not_modified_by_recovery(self):
        # Completeness reflects evidence availability only — critic failure must not reduce it
        state = _state(data_completeness=1.0)
        result = recovery_node(state)
        assert "data_completeness" not in result
        assert "completeness_penalty" not in result


class TestTrace:
    def test_recovery_action_logged(self):
        state = _state(retry_count=0, confidence_score=1.0, data_completeness=1.0)
        result = recovery_node(state)
        critic_entries = [e for e in result["agent_trace"] if e.get("node") == "recovery"]
        assert len(critic_entries) == 1

    def test_trace_includes_retry_number(self):
        state = _state(retry_count=0)
        result = recovery_node(state)
        entry = next(e for e in result["agent_trace"] if e.get("node") == "recovery")
        assert "1" in entry["action"]

    def test_critic_feedback_preserved_in_trace(self):
        state = _state(critic_feedback="High score with failed steps")
        result = recovery_node(state)
        entry = next(e for e in result["agent_trace"] if e.get("node") == "recovery")
        assert entry["critic_feedback"] == "High score with failed steps"

    def test_empty_feedback_preserved(self):
        state = _state(critic_feedback="")
        result = recovery_node(state)
        entry = next(e for e in result["agent_trace"] if e.get("node") == "recovery")
        assert entry["critic_feedback"] == ""


class TestFreshEvidencePass:
    def test_clears_failure_records_for_the_next_pass(self):
        state = _state(
            failed_steps=["github_data_collector"],
            migration_analysis_failed_steps=["release_notes:requests"],
            provenance=[{"source": "v1_pipeline", "status": "error"}],
        )
        result = recovery_node(state)
        assert result["failed_steps"] == []
        assert result["migration_analysis_failed_steps"] == []
        assert result["provenance"] == []

    def test_previous_failed_steps_kept_in_trace(self):
        state = _state(failed_steps=["github_data_collector"])
        result = recovery_node(state)
        entry = next(e for e in result["agent_trace"] if e.get("node") == "recovery")
        assert entry["previous_failed_steps"] == ["github_data_collector"]
