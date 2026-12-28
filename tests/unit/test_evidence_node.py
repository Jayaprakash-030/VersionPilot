"""Tests for versionpilot/agents/evidence_node.py"""
from __future__ import annotations

from unittest.mock import patch

from versionpilot.agents.evidence_node import evidence_node
from versionpilot.agents.state import create_initial_state


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _base_state(**kwargs):
    state = create_initial_state(
        repo_url="https://github.com/example/repo",
        repo_path="",
        config_version="config/scoring_v1.yaml",
    )
    state.update(kwargs)
    return state


_PIPELINE_OK = {
    "status": "ok",
    "repo_metrics": {"stars": 100, "forks": 10, "last_commit_days": 5,
                     "last_release_days": 30, "open_issues": 3, "closed_issues": 20},
    "dependency_metrics": {"total_dependencies": 5, "outdated_dependencies": 1},
    "security_metrics": {"critical": 0, "high": 0, "medium": 1, "low": 2},
    "breakdown": {"activity_score": 80.0, "dependency_score": 80.0, "security_score": 90.0},
    "health_score": 83.0,
    "risk_level": "low",
    "failed_steps": [],
    "data_completeness": 1.0,
    "confidence_score": 0.9,
}

_DEP_NAMES_OK = {
    "status": "ok",
    "dependencies": [
        {"name": "requests", "version": None},
        {"name": "flask", "version": None},
    ],
}

_NOTES_OK = {"status": "ok", "notes_text": "Deprecated old_func. Use new_func instead.", "latest_version": "2.0.0"}
_NOTES_EMPTY = {"status": "ok", "notes_text": "", "latest_version": "1.0.0"}

_CHANGELOG_OK = {"status": "ok", "breaking_changes": [], "deprecations": ["old_func"]}

_SCAN_EMPTY = {"status": "ok", "finding_count": 0, "findings": []}

_SCAN_OK = {"status": "ok", "finding_count": 1, "findings": [{"symbol": "old_func", "file": "app.py", "line": 5}]}

_MIGRATION_OK = {"status": "ok", "steps": [{"action": "Replace old_func with new_func"}]}


# ---------------------------------------------------------------------------
# Core state population
# ---------------------------------------------------------------------------

def test_state_populated_from_pipeline():
    """Evidence node writes repo/dependency/security metrics from V1 pipeline."""
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor:
        registry = MockRegistry.return_value
        registry.run_v1_pipeline.return_value = _PIPELINE_OK
        registry.list_dependencies.return_value = _DEP_NAMES_OK
        registry.fetch_dependency_release_notes.return_value = _NOTES_EMPTY
        registry.generate_migration_plan.return_value = _MIGRATION_OK

        MockExtractor.return_value.build_rules_dict.return_value = {}

        result = evidence_node(_base_state())

    assert result["repo_metrics"] == _PIPELINE_OK["repo_metrics"]
    assert result["dependency_metrics"] == _PIPELINE_OK["dependency_metrics"]
    assert result["security_metrics"] == _PIPELINE_OK["security_metrics"]


# ---------------------------------------------------------------------------
# Provenance tracking
# ---------------------------------------------------------------------------

def test_provenance_tracked_per_tool():
    """Every tool call appends an entry to provenance."""
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor:
        registry = MockRegistry.return_value
        registry.run_v1_pipeline.return_value = _PIPELINE_OK
        registry.list_dependencies.return_value = _DEP_NAMES_OK
        registry.fetch_dependency_release_notes.return_value = _NOTES_OK
        registry.analyze_changelog.return_value = _CHANGELOG_OK
        registry.generate_migration_plan.return_value = _MIGRATION_OK

        MockExtractor.return_value.build_rules_dict.return_value = {}

        result = evidence_node(_base_state())

    sources = [p["source"] for p in result["provenance"]]
    assert "v1_pipeline" in sources
    assert "list_dependencies" in sources
    # One entry per dependency for release notes
    assert "release_notes:requests" in sources
    assert "release_notes:flask" in sources
    assert "migration_planner" in sources
    # All entries have a timestamp and status
    for entry in result["provenance"]:
        assert "timestamp" in entry
        assert "status" in entry


# ---------------------------------------------------------------------------
# Failed steps recording
# ---------------------------------------------------------------------------

def test_failed_tool_recorded_in_failed_steps():
    """When a tool returns status=error, it's added to failed_steps."""
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor:
        registry = MockRegistry.return_value
        registry.run_v1_pipeline.return_value = {"status": "error", "error": "network timeout"}
        registry.list_dependencies.return_value = _DEP_NAMES_OK
        registry.fetch_dependency_release_notes.return_value = _NOTES_EMPTY
        registry.generate_migration_plan.return_value = _MIGRATION_OK

        MockExtractor.return_value.build_rules_dict.return_value = {}

        result = evidence_node(_base_state())

    assert "v1_pipeline" in result["failed_steps"]


def test_v1_pipeline_failed_steps_merged():
    """failed_steps reported by V1 pipeline are merged into the node's failed_steps."""
    pipeline_with_failures = {**_PIPELINE_OK, "failed_steps": ["github_data_collector"]}
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor:
        registry = MockRegistry.return_value
        registry.run_v1_pipeline.return_value = pipeline_with_failures
        registry.list_dependencies.return_value = _DEP_NAMES_OK
        registry.fetch_dependency_release_notes.return_value = _NOTES_EMPTY
        registry.generate_migration_plan.return_value = _MIGRATION_OK

        MockExtractor.return_value.build_rules_dict.return_value = {}

        result = evidence_node(_base_state())

    assert "github_data_collector" in result["failed_steps"]


def test_permanent_failure_and_reasons_carried_into_state():
    """A repo GitHub does not know is passed on as permanent, with its reason."""
    pipeline_not_found = {
        **_PIPELINE_OK,
        "failed_steps": ["github_data_collector"],
        "failed_reasons": {"github_data_collector": "Repository not found on GitHub: example/repo"},
        "permanent_failure": True,
    }
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor:
        registry = MockRegistry.return_value
        registry.run_v1_pipeline.return_value = pipeline_not_found
        registry.list_dependencies.return_value = _DEP_NAMES_OK
        registry.fetch_dependency_release_notes.return_value = _NOTES_EMPTY
        registry.generate_migration_plan.return_value = _MIGRATION_OK

        MockExtractor.return_value.build_rules_dict.return_value = {}

        result = evidence_node(_base_state())

    assert result["permanent_failure"] is True
    assert "not found" in result["failed_reasons"]["github_data_collector"]


def test_release_notes_failure_reduces_only_migration_completeness():
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor"):
        registry = MockRegistry.return_value
        registry.scan_deprecated_apis.return_value = _SCAN_EMPTY
        registry.run_v1_pipeline.return_value = _PIPELINE_OK
        registry.list_dependencies.return_value = {
            "status": "ok",
            "dependencies": [{"name": "requests", "version": None}],
        }
        registry.fetch_dependency_release_notes.return_value = {
            "status": "error", "error": "network timeout",
        }
        registry.generate_migration_plan.return_value = _MIGRATION_OK

        result = evidence_node(_base_state(
            repo_path="/tmp/example-repo",
        ))

    assert result["migration_analysis_completeness"] < 1.0
    assert "release_notes:requests" in result["migration_analysis_failed_steps"]
    assert result["failed_steps"] == []


def test_changelog_and_rule_extraction_failures_are_visible():
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor:
        registry = MockRegistry.return_value
        registry.run_v1_pipeline.return_value = _PIPELINE_OK
        registry.list_dependencies.return_value = {
            "status": "ok",
            "dependencies": [{"name": "requests", "version": None}],
        }
        registry.fetch_dependency_release_notes.return_value = _NOTES_OK
        registry.analyze_changelog.return_value = {"status": "error", "error": "parse error"}
        registry.generate_migration_plan.return_value = _MIGRATION_OK
        extractor = MockExtractor.return_value
        extractor.build_rules_dict.return_value = {}
        extractor.last_extraction_status = "unavailable"

        result = evidence_node(_base_state())

    assert "rules_extraction:requests" in result["migration_analysis_failed_steps"]
    assert "changelog:requests" in result["migration_analysis_failed_steps"]
    assert result["migration_analysis_completeness"] < 1.0


# ---------------------------------------------------------------------------
# Deprecated API scan gating on repo_path
# ---------------------------------------------------------------------------

def test_deprecated_scan_skipped_when_no_repo_path():
    """scan_deprecated_apis must not be called when repo_path is empty."""
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor:
        registry = MockRegistry.return_value
        registry.run_v1_pipeline.return_value = _PIPELINE_OK
        registry.list_dependencies.return_value = _DEP_NAMES_OK
        registry.fetch_dependency_release_notes.return_value = _NOTES_EMPTY
        registry.generate_migration_plan.return_value = _MIGRATION_OK

        MockExtractor.return_value.build_rules_dict.return_value = {}

        result = evidence_node(_base_state(repo_path=""))

    registry.scan_deprecated_apis.assert_not_called()
    assert result["deprecated_findings"] == []


def test_deprecated_scan_runs_when_repo_path_provided():
    """scan_deprecated_apis is called when repo_path is set."""
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor:
        registry = MockRegistry.return_value
        registry.run_v1_pipeline.return_value = _PIPELINE_OK
        registry.list_dependencies.return_value = _DEP_NAMES_OK
        registry.fetch_dependency_release_notes.return_value = _NOTES_EMPTY
        registry.scan_deprecated_apis.return_value = _SCAN_OK
        registry.generate_migration_plan.return_value = _MIGRATION_OK

        MockExtractor.return_value.build_rules_dict.return_value = {}

        result = evidence_node(_base_state(repo_path="/tmp/repo"))

    registry.scan_deprecated_apis.assert_called_once()
    assert len(result["deprecated_findings"]) == 1


def test_deprecated_scan_failure_recorded():
    """scan_deprecated_apis error is recorded in failed_steps."""
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor:
        registry = MockRegistry.return_value
        registry.run_v1_pipeline.return_value = _PIPELINE_OK
        registry.list_dependencies.return_value = _DEP_NAMES_OK
        registry.fetch_dependency_release_notes.return_value = _NOTES_EMPTY
        registry.scan_deprecated_apis.return_value = {"status": "error", "error": "parse error"}
        registry.generate_migration_plan.return_value = _MIGRATION_OK

        MockExtractor.return_value.build_rules_dict.return_value = {}

        result = evidence_node(_base_state(repo_path="/tmp/repo"))

    assert "deprecated_api_scan" in result["failed_steps"]


# ---------------------------------------------------------------------------
# LLM-extracted rules passed to scanner
# ---------------------------------------------------------------------------

def test_llm_rules_passed_to_scan_deprecated_apis():
    """When RulesExtractor returns rules, they are passed to scan_deprecated_apis."""
    extracted_rules = {"requests": {"deprecated_symbols": {"requests.compat": {"replacement": "", "severity": "high", "note": "removed"}}}}
    dynamic_scan_result = {**_SCAN_OK, "rules_source": "dynamic"}

    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor:
        registry = MockRegistry.return_value
        registry.run_v1_pipeline.return_value = _PIPELINE_OK
        registry.list_dependencies.return_value = {
            "status": "ok",
            "dependencies": [{"name": "requests", "version": None}],
        }
        registry.fetch_dependency_release_notes.return_value = _NOTES_OK
        registry.analyze_changelog.return_value = _CHANGELOG_OK
        registry.scan_deprecated_apis.return_value = dynamic_scan_result
        registry.generate_migration_plan.return_value = _MIGRATION_OK

        extractor = MockExtractor.return_value
        extractor.build_rules_dict.return_value = extracted_rules

        result = evidence_node(_base_state(repo_path="/tmp/repo"))

    _, kwargs = registry.scan_deprecated_apis.call_args
    assert kwargs.get("rules") == extracted_rules
    scan_provenance = next(
        entry for entry in result["provenance"]
        if entry["source"] == "deprecated_api_scan"
    )
    assert scan_provenance["rules_source"] == "dynamic"


def test_no_llm_rules_does_not_use_static_stub():
    """When no rules are extracted, scan with empty rules — not the stub JSON."""
    empty_scan_result = {**_SCAN_OK, "rules_source": "no_rules_extracted", "findings": []}

    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor:
        registry = MockRegistry.return_value
        registry.run_v1_pipeline.return_value = _PIPELINE_OK
        registry.list_dependencies.return_value = _DEP_NAMES_OK
        registry.fetch_dependency_release_notes.return_value = _NOTES_EMPTY
        registry.scan_deprecated_apis.return_value = empty_scan_result
        registry.generate_migration_plan.return_value = _MIGRATION_OK

        MockExtractor.return_value.build_rules_dict.return_value = {}

        result = evidence_node(_base_state(repo_path="/tmp/repo"))

    _, kwargs = registry.scan_deprecated_apis.call_args
    assert kwargs.get("rules") == {}
    scan_provenance = next(
        entry for entry in result["provenance"]
        if entry["source"] == "deprecated_api_scan"
    )
    assert scan_provenance["rules_source"] == "no_rules_extracted"
    assert result["deprecated_findings"] == []


# ---------------------------------------------------------------------------
# Agent trace
# ---------------------------------------------------------------------------

def test_agent_trace_updated():
    """Evidence node appends its completion entry to agent_trace."""
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor:
        registry = MockRegistry.return_value
        registry.run_v1_pipeline.return_value = _PIPELINE_OK
        registry.list_dependencies.return_value = _DEP_NAMES_OK
        registry.fetch_dependency_release_notes.return_value = _NOTES_EMPTY
        registry.generate_migration_plan.return_value = _MIGRATION_OK

        MockExtractor.return_value.build_rules_dict.return_value = {}

        result = evidence_node(_base_state())

    evidence_entries = [t for t in result["agent_trace"] if t.get("node") == "evidence"]
    assert len(evidence_entries) == 1
    assert evidence_entries[0]["status"] == "complete"


def test_up_to_date_and_no_notes_do_not_count_as_migration_failures():
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor"):
        registry = MockRegistry.return_value
        registry.scan_deprecated_apis.return_value = _SCAN_EMPTY
        registry.run_v1_pipeline.return_value = _PIPELINE_OK
        registry.list_dependencies.return_value = {
            "status": "ok",
            "dependencies": [
                {"name": "requests", "version": "2.32.0"},
                {"name": "flask", "version": "3.0.0"},
            ],
        }

        def _notes(name, version=None):
            if name == "requests":
                return {
                    "status": "up_to_date",
                    "notes_text": "",
                    "from_version": version,
                    "to_version": version,
                }
            return {
                "status": "no_notes_available",
                "notes_text": "",
                "from_version": version,
                "to_version": "1.0.0",
            }

        registry.fetch_dependency_release_notes.side_effect = _notes
        registry.generate_migration_plan.return_value = _MIGRATION_OK

        result = evidence_node(_base_state(
            repo_path="/tmp/example-repo",
        ))

    assert "release_notes:requests" not in result["migration_analysis_failed_steps"]
    assert "release_notes:flask" not in result["migration_analysis_failed_steps"]
    assert result["migration_analysis_completeness"] == 1.0


def test_migration_filter_updates_plan_and_provenance():
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor, \
         patch("versionpilot.agents.evidence_node.filter_migration_plan") as mock_filter:
        registry = MockRegistry.return_value
        registry.scan_deprecated_apis.return_value = _SCAN_EMPTY
        registry.run_v1_pipeline.return_value = _PIPELINE_OK
        registry.list_dependencies.return_value = {
            "status": "ok",
            "dependencies": [{"name": "requests", "version": None}],
        }
        registry.fetch_dependency_release_notes.return_value = _NOTES_OK
        registry.analyze_changelog.return_value = {
            "status": "ok",
            "package": "requests",
            "from_version": "2.0.0",
            "to_version": "3.0.0",
            "findings": [
                {
                    "category": "breaking_change",
                    "text": "Removed old API",
                    "severity": "high",
                    "confidence": "regex_heuristic",
                }
            ],
        }
        registry.generate_migration_plan.return_value = {
            "status": "ok",
            "total_steps": 1,
            "effort_level": "low",
            "steps": [
                {
                    "type": "breaking_change_review",
                    "action": "Removed old API",
                    "package": "requests",
                    "severity": "high",
                    "confidence": "regex_heuristic",
                }
            ],
        }
        MockExtractor.return_value.build_rules_dict.return_value = {}
        mock_filter.return_value = {
            "status": "ok",
            "reason": "filtered",
            "candidate_count": 1,
            "kept_count": 0,
            "dropped_count": 1,
            "telemetry": {"input_tokens": 3, "output_tokens": 1, "estimated_cost_usd": 0.0, "model": "gpt-5.4-nano", "node_timings_ms": {}, "total_wall_ms": 0.0},
            "migration_plan": {"status": "ok", "total_steps": 0, "effort_level": "low", "steps": [], "llm_filter": {"status": "ok"}},
        }

        result = evidence_node(_base_state(repo_path="/tmp/example-repo"))

    assert result["migration_plan"]["steps"] == []
    filter_entry = next(p for p in result["provenance"] if p["source"] == "migration_filter")
    assert filter_entry["status"] == "ok"
    assert filter_entry["dropped_count"] == 1


def test_migration_filter_error_uses_fallback_plan_and_marks_migration_failure():
    original_plan = {
        "status": "ok",
        "total_steps": 1,
        "effort_level": "low",
        "steps": [
            {
                "type": "breaking_change_review",
                "action": "Removed old API",
                "package": "requests",
                "severity": "high",
                "confidence": "regex_heuristic",
            }
        ],
    }
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor, \
         patch("versionpilot.agents.evidence_node.filter_migration_plan") as mock_filter:
        registry = MockRegistry.return_value
        registry.scan_deprecated_apis.return_value = _SCAN_EMPTY
        registry.run_v1_pipeline.return_value = _PIPELINE_OK
        registry.list_dependencies.return_value = _DEP_NAMES_OK
        registry.fetch_dependency_release_notes.return_value = _NOTES_EMPTY
        registry.generate_migration_plan.return_value = original_plan
        MockExtractor.return_value.build_rules_dict.return_value = {}
        mock_filter.return_value = {
            "status": "error",
            "reason": "bad json",
            "candidate_count": 1,
            "kept_count": 1,
            "dropped_count": 0,
            "telemetry": {"input_tokens": 2, "output_tokens": 1, "estimated_cost_usd": 0.0, "model": "gpt-5.4-nano", "node_timings_ms": {}, "total_wall_ms": 0.0},
            "migration_plan": {**original_plan, "llm_filter": {"status": "fallback"}},
        }

        result = evidence_node(_base_state(repo_path="/tmp/example-repo"))

    assert result["migration_plan"]["steps"] == original_plan["steps"]
    assert "migration_filter" in result["migration_analysis_failed_steps"]


def test_rules_extraction_crash_only_costs_that_package():
    """A malformed LLM reply that makes the extractor raise is recorded and the run goes on."""
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor, \
         patch("versionpilot.agents.evidence_node.shutil.rmtree"):
        registry = MockRegistry.return_value
        registry.run_v1_pipeline.return_value = _PIPELINE_OK
        registry.list_dependencies.return_value = _DEP_NAMES_OK
        registry.fetch_dependency_release_notes.return_value = _NOTES_OK
        registry.analyze_changelog.return_value = _CHANGELOG_OK
        registry.clone_repo.return_value = {"status": "ok", "repo_path": "/tmp/x"}
        registry.scan_deprecated_apis.return_value = {
            **_SCAN_EMPTY, "skipped_files": ["/tmp/x/deep.py"],
        }
        registry.generate_migration_plan.return_value = _MIGRATION_OK
        MockExtractor.return_value.build_rules_dict.side_effect = [
            TypeError("unhashable type: 'list'"),
            {"flask": {"deprecated_symbols": {"flask.ext": {"severity": "high"}}}},
        ]

        result = evidence_node(_base_state())

    extraction = [p for p in result["provenance"] if p["source"].startswith("rules_extraction:")]
    assert extraction[0]["status"] == "error"
    assert "unhashable" in extraction[0]["error"]
    assert extraction[1]["status"] != "error"
    rules = registry.scan_deprecated_apis.call_args.kwargs["rules"]
    assert "flask" in rules
    scan = next(p for p in result["provenance"] if p["source"] == "deprecated_api_scan")
    assert scan["skipped_files"] == ["/tmp/x/deep.py"]


def test_partial_rule_extraction_keeps_rules_and_records_warning():
    warning = "Some deprecated or removed names may be missing: the AI's answer was cut off."
    rules = {"requests": {"deprecated_symbols": {"requests.old": {
        "replacement": "", "severity": "high", "note": ""}}}}
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor:
        registry = MockRegistry.return_value
        registry.run_v1_pipeline.return_value = _PIPELINE_OK
        registry.list_dependencies.return_value = {
            "status": "ok",
            "dependencies": [{"name": "requests", "version": None}],
        }
        registry.fetch_dependency_release_notes.return_value = _NOTES_OK
        registry.analyze_changelog.return_value = _CHANGELOG_OK
        registry.scan_deprecated_apis.return_value = _SCAN_EMPTY
        registry.generate_migration_plan.return_value = _MIGRATION_OK
        extractor = MockExtractor.return_value
        extractor.build_rules_dict.return_value = rules
        extractor.last_extraction_status = "partial"
        extractor.last_extraction_error = ""
        extractor.last_extraction_warning = warning

        result = evidence_node(_base_state(repo_path="/tmp/example-repo"))

    entry = next(e for e in result["provenance"] if e["source"] == "rules_extraction:requests")
    assert entry["status"] == "partial"
    assert entry["warning"] == warning
    assert "error" not in entry
    assert "rules_extraction:requests" in result["migration_analysis_failed_steps"]
    scan_rules = registry.scan_deprecated_apis.call_args
    assert "requests.old" in str(scan_rules)
