"""Tests for critic_node: LLM validation + deterministic fallback + routing."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from versionpilot.agents.critic_node import RISK_LABELS, _deterministic_check, critic_node
from versionpilot.agents.graph import should_retry_or_report
from versionpilot.agents.state import create_initial_state


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _state(**kwargs):
    s = create_initial_state("https://github.com/example/repo", "", "config/scoring_v1.yaml")
    s.update(kwargs)
    return s


# ---------------------------------------------------------------------------
# Deterministic fallback checks
# ---------------------------------------------------------------------------

class TestDeterministicCheck:
    def test_clean_state_passes(self):
        state = _state(health_score=75.0, failed_steps=[], risk_level="medium")
        passed, feedback = _deterministic_check(state)
        assert passed is True
        assert feedback == ""

    def test_high_score_with_failed_steps_fails(self):
        state = _state(health_score=90.0, failed_steps=["v1_pipeline"])
        passed, feedback = _deterministic_check(state)
        assert passed is False
        assert "failed" in feedback.lower() or "90" in feedback

    def test_high_score_threshold_is_exclusive(self):
        # Exactly 80 should NOT trigger the failed_steps check
        state = _state(health_score=80.0, failed_steps=["v1_pipeline"])
        passed, _ = _deterministic_check(state)
        assert passed is True

    def test_verified_zero_deps_with_perfect_dep_score_passes(self):
        state = _state(
            dependency_metrics={"total_dependencies": 0, "outdated_dependencies": 0},
            breakdown={"dependency_score": 100},
            health_score=50.0,
        )
        passed, _ = _deterministic_check(state)
        assert passed is True

    def test_zero_deps_with_parser_failure_fails(self):
        state = _state(
            dependency_metrics={"total_dependencies": 0, "outdated_dependencies": 0},
            breakdown={"dependency_score": 100},
            failed_steps=["dependency_parser"],
            health_score=50.0,
        )
        passed, feedback = _deterministic_check(state)
        assert passed is False
        assert "zero" in feedback.lower() or "dependencies" in feedback.lower()

    def test_low_risk_with_critical_vulns_fails(self):
        state = _state(
            security_metrics={"critical": 2, "high": 0, "medium": 0, "low": 0},
            risk_level="low",
            health_score=50.0,
        )
        passed, feedback = _deterministic_check(state)
        assert passed is False
        assert "critical" in feedback.lower() or "risk" in feedback.lower()

    def test_low_risk_with_high_vulns_fails(self):
        state = _state(
            security_metrics={"critical": 0, "high": 3, "medium": 0, "low": 0},
            risk_level="low",
            health_score=50.0,
        )
        passed, feedback = _deterministic_check(state)
        assert passed is False

    def test_capitalized_low_risk_with_critical_vuln_fails(self):
        # risk_level_from_score returns "Low" (capitalized) — must still be caught
        state = _state(
            security_metrics={"critical": 1, "high": 0, "medium": 0, "low": 0},
            risk_level="Low",
            health_score=50.0,
        )
        passed, feedback = _deterministic_check(state)
        assert passed is False

    def test_capitalized_low_risk_with_high_vuln_fails(self):
        state = _state(
            security_metrics={"critical": 0, "high": 2, "medium": 0, "low": 0},
            risk_level="Low",
            health_score=50.0,
        )
        passed, feedback = _deterministic_check(state)
        assert passed is False

    def test_medium_risk_with_high_vuln_passes(self):
        # Medium risk with high vulns is not flagged, only Low is
        state = _state(
            security_metrics={"critical": 0, "high": 1, "medium": 0, "low": 0},
            risk_level="Medium",
            health_score=60.0,
        )
        passed, _ = _deterministic_check(state)
        assert passed is True


# ---------------------------------------------------------------------------
# critic_node — LLM unavailable path
# ---------------------------------------------------------------------------

class TestCriticNodeFallback:
    @patch("versionpilot.agents.critic_node.LLMClient.is_available", return_value=False)
    def test_fallback_clean_state(self, _mock):
        state = _state(health_score=70.0, failed_steps=[], risk_level="medium")
        result = critic_node(state)
        assert result["critic_passed"] is True
        assert result["critic_feedback"] == ""
        trace_nodes = [e["node"] for e in result["agent_trace"]]
        assert "critic" in trace_nodes

    @patch("versionpilot.agents.critic_node.LLMClient.is_available", return_value=False)
    def test_fallback_suspicious_state_fails(self, _mock):
        state = _state(health_score=95.0, failed_steps=["github_data_collector"])
        result = critic_node(state)
        assert result["critic_passed"] is False
        assert result["critic_feedback"] != ""


# ---------------------------------------------------------------------------
# critic_node — LLM available path
# ---------------------------------------------------------------------------

class TestCriticNodeLLM:
    @patch("versionpilot.agents.critic_node.LLMClient.is_available", return_value=True)
    @patch("versionpilot.agents.critic_node.LLMClient")
    def test_llm_pass(self, MockLLM, _mock_avail):
        mock_instance = MagicMock()
        mock_instance.call.return_value = json.dumps({"passed": True, "feedback": ""})
        MockLLM.return_value = mock_instance

        state = _state(health_score=70.0, risk_level="medium")
        result = critic_node(state)
        assert result["critic_passed"] is True
        assert result["critic_feedback"] == ""

    @patch("versionpilot.agents.critic_node.LLMClient.is_available", return_value=True)
    @patch("versionpilot.agents.critic_node.LLMClient")
    def test_llm_fail(self, MockLLM, _mock_avail):
        mock_instance = MagicMock()
        mock_instance.call.return_value = json.dumps({
            "passed": False,
            "feedback": "High score with failed steps",
        })
        MockLLM.return_value = mock_instance

        state = _state(health_score=92.0, failed_steps=["v1_pipeline"])
        result = critic_node(state)
        assert result["critic_passed"] is False
        assert "failed" in result["critic_feedback"].lower()

    @patch("versionpilot.agents.critic_node.LLMClient.is_available", return_value=True)
    @patch("versionpilot.agents.critic_node.LLMClient")
    def test_llm_bad_json_falls_back_to_deterministic(self, MockLLM, _mock_avail):
        mock_instance = MagicMock()
        mock_instance.call.return_value = "not valid json {{{"
        MockLLM.return_value = mock_instance

        # Clean state → deterministic check passes even after LLM error
        state = _state(health_score=60.0, failed_steps=[], risk_level="medium")
        result = critic_node(state)
        assert result["critic_passed"] is True
        trace_statuses = [e.get("status") for e in result["agent_trace"] if e.get("node") == "critic"]
        assert "fallback" in trace_statuses

    @pytest.mark.parametrize("invalid_passed", ["false", 1, None])
    @patch("versionpilot.agents.critic_node.LLMClient.is_available", return_value=True)
    @patch("versionpilot.agents.critic_node.LLMClient")
    def test_invalid_passed_type_falls_back(self, MockLLM, _mock_avail, invalid_passed):
        mock_instance = MagicMock()
        mock_instance.call.return_value = json.dumps({"passed": invalid_passed, "feedback": ""})
        MockLLM.return_value = mock_instance

        state = _state(health_score=95.0, failed_steps=["v1_pipeline"])
        result = critic_node(state)

        assert result["critic_passed"] is False
        statuses = [e.get("status") for e in result["agent_trace"] if e.get("node") == "critic"]
        assert "fallback" in statuses


# ---------------------------------------------------------------------------
# should_retry_or_report routing function
# ---------------------------------------------------------------------------

class TestShouldRetryOrReport:
    def test_passes_goes_to_report(self):
        state = _state(critic_passed=True, retry_count=0)
        assert should_retry_or_report(state) == "report"

    def test_fails_goes_to_recovery(self):
        state = _state(
            critic_passed=False, retry_count=0, transient_failed_steps=["vulnerability_scanner"]
        )
        assert should_retry_or_report(state) == "recovery"

    def test_fails_without_transient_failure_goes_to_report(self):
        # The critic disagreeing with data that was collected fine, or a step
        # that failed for good, would only repeat on a retry.
        state = _state(critic_passed=False, retry_count=0, transient_failed_steps=[])
        assert should_retry_or_report(state) == "report"

    def test_max_retries_goes_to_report(self):
        state = _state(critic_passed=False, retry_count=2)
        assert should_retry_or_report(state) == "report"

    def test_one_retry_still_goes_to_recovery(self):
        state = _state(
            critic_passed=False, retry_count=1, transient_failed_steps=["github_data_collector"]
        )
        assert should_retry_or_report(state) == "recovery"


class TestRiskLabels:
    def test_labels_match_what_scoring_produces(self):
        from versionpilot.core.pipeline import determine_risk_level

        produced = {
            determine_risk_level(score, []).lower() for score in (0.0, 49.0, 50.0, 74.0, 75.0, 100.0)
        }
        produced.add(determine_risk_level(90.0, ["v1_pipeline"]).lower())
        assert produced <= set(RISK_LABELS)

    def test_unknown_risk_with_high_vulns_is_not_flagged_as_low(self):
        state = _state(
            security_metrics={"critical": 0, "high": 2, "medium": 0, "low": 0},
            risk_level="Unknown",
            health_score=40.0,
        )
        passed, _ = _deterministic_check(state)
        assert passed is True

    def test_prompt_names_the_real_labels(self):
        from versionpilot.agents.critic_node import _SYSTEM_PROMPT

        for label in ("Low", "Medium", "High", "Unknown"):
            assert f'"{label}"' in _SYSTEM_PROMPT
        assert "healthy" not in _SYSTEM_PROMPT.lower()
