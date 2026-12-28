"""Tests that the old-vs-new API comparison reaches agent mode, basic mode, the MCP tools and the report.

The comparison itself is faked here (see test_api_diff.py for the real one),
so these tests need no network and no griffe.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from versionpilot import local_scan
from versionpilot.agents.evidence_node import evidence_node
from versionpilot.agents.report_node import _template_report
from versionpilot.agents.state import create_initial_state
from versionpilot.analysis.deprecated_api_scanner import DeprecatedAPIScanner
from versionpilot.mcp_server import tools

API_RULES = {
    "oldlib": {
        "deprecated_symbols": {
            "oldlib.helpers.parse_date": {
                "replacement": "",
                "severity": "high",
                "note": "oldlib.helpers.parse_date no longer exists in the new version",
                "source": "api_diff",
                "kind": "object_removed",
            },
            "oldlib.connect": {
                "replacement": "",
                "severity": "high",
                "note": "",
                "source": "api_diff",
                "kind": "signature_changed",
                "call_checks": [{"check": "removed", "param": "timeout", "position": 1, "severity": "high"}],
            },
        }
    }
}

API_RESULT = {
    "source": "api_diff",
    "package": "oldlib",
    "from_version": "1.4.0",
    "to_version": "2.0.0",
    "status": "ok",
    "reason": "",
    "changes": [
        {
            "kind": "OBJECT_REMOVED",
            "severity": "high",
            "symbol": "oldlib.helpers.parse_date",
            "public_paths": ["oldlib.helpers.parse_date"],
            "description": "oldlib.helpers.parse_date no longer exists in the new version",
        },
        {
            "kind": "PARAMETER_REMOVED",
            "severity": "high",
            "symbol": "oldlib.connect",
            "public_paths": ["oldlib.connect"],
            "description": "oldlib.connect: argument 'timeout' was removed",
            "call_check": {"check": "removed", "param": "timeout", "position": 1},
        },
    ],
    "change_count": 2,
    "rules": API_RULES,
}


# ----------------------------------------------------------------------
# Scanner: argument checks
# ----------------------------------------------------------------------


def _scan(checks, source):
    rules = {"p": {"deprecated_symbols": {"p.f": {"source": "api_diff", "severity": "high", "call_checks": checks}}}}
    return DeprecatedAPIScanner(rules).scan_python_source(source)


@pytest.mark.parametrize(
    "check,call,breaks",
    [
        ({"check": "removed", "param": "x", "position": 1}, "p.f(1)", False),
        ({"check": "removed", "param": "x", "position": 1}, "p.f(1, 2)", True),
        ({"check": "removed", "param": "x", "position": 1}, "p.f(1, x=2)", True),
        ({"check": "removed", "param": "x", "position": 1}, "p.f(*args)", True),
        ({"check": "moved", "param": "x", "position": 1}, "p.f(1, x=2)", False),
        ({"check": "moved", "param": "x", "position": 1}, "p.f(1, 2)", True),
        ({"check": "keyword_only_now", "param": "x", "position": 0}, "p.f(x=1)", False),
        ({"check": "keyword_only_now", "param": "x", "position": 0}, "p.f(1)", True),
        ({"check": "positional_only_now", "param": "x", "position": 0}, "p.f(1)", False),
        ({"check": "positional_only_now", "param": "x", "position": 0}, "p.f(x=1)", True),
        ({"check": "now_required", "param": "y", "position": None, "new_position": 1}, "p.f(1)", True),
        ({"check": "now_required", "param": "y", "position": None, "new_position": 1}, "p.f(1, y=2)", False),
        ({"check": "now_required", "param": "y", "position": None, "new_position": 1}, "p.f(1, 2)", False),
        ({"check": "default_changed", "param": "n", "position": 0}, "p.f()", True),
        ({"check": "default_changed", "param": "n", "position": 0}, "p.f(5)", False),
        ({"check": "signature_changed", "param": "a", "position": 0}, "p.f()", True),
    ],
)
def test_argument_checks_flag_only_calls_that_break(check, call, breaks):
    findings = _scan([check], f"import p\n{call}\n")
    assert bool(findings) is breaks
    if findings:
        assert findings[0].line == 2
        assert findings[0].source == "api_diff"


def test_argument_checks_ignore_non_call_uses_and_follow_from_imports():
    checks = [{"check": "removed", "param": "x", "position": 0, "severity": "high"}]
    assert _scan(checks, "from p import f\ng = f\n") == []
    findings = _scan(checks, "from p import f as g\ng(1)\n")
    assert [(f.line, f.symbol) for f in findings] == [(2, "p.f")]


def test_default_change_is_low_severity():
    findings = _scan([{"check": "default_changed", "param": "n", "position": 0, "severity": "low",
                       "old_default": "5", "new_default": "10"}], "import p\np.f()\n")
    assert findings[0].severity == "low"
    assert "changed from 5 to 10" in findings[0].note


def test_old_rules_without_a_source_are_changelog_findings():
    rules = {"p": {"deprecated_symbols": {"p.old": {"replacement": "p.new"}}}}
    finding = DeprecatedAPIScanner(rules).scan_python_source("import p\np.old()\n")[0]
    assert finding.source == "changelog"
    assert finding.to_dict()["source"] == "changelog"


# ----------------------------------------------------------------------
# Agent mode: evidence node
# ----------------------------------------------------------------------

_PIPELINE_OK = {
    "status": "ok",
    "repo_metrics": {},
    "dependency_metrics": {"total_dependencies": 1, "outdated_dependencies": 1},
    "security_metrics": {"critical": 0, "high": 0, "medium": 0, "low": 0},
    "failed_steps": [],
}


def _run_evidence(llm_rules, api_result, notes_text="Removed oldlib.helpers.parse_date."):
    state = create_initial_state("https://github.com/example/repo", "/tmp/checkout", "config/scoring_v1.yaml")
    with patch("versionpilot.agents.evidence_node.ToolRegistry") as MockRegistry, \
         patch("versionpilot.agents.evidence_node.RulesExtractor") as MockExtractor:
        registry = MockRegistry.return_value
        registry.run_v1_pipeline.return_value = _PIPELINE_OK
        registry.list_dependencies.return_value = {"status": "ok", "dependencies": [{"name": "oldlib", "version": "==1.4.0"}]}
        registry.fetch_dependency_release_notes.return_value = {
            "status": "ok", "notes_text": notes_text, "from_version": "1.4.0", "to_version": "2.0.0",
        }
        registry.analyze_changelog.return_value = {"status": "ok", "findings": []}
        registry.compare_package_apis.return_value = api_result
        registry.scan_deprecated_apis.return_value = {"status": "ok", "findings": [], "rules_source": "dynamic"}
        registry.generate_migration_plan.return_value = {"status": "ok", "steps": []}
        extractor = MockExtractor.return_value
        extractor.build_rules_dict.return_value = llm_rules
        extractor.last_extraction_status = "ok" if llm_rules else "unavailable"
        extractor.llm = None
        result = evidence_node(state)
    return result, registry


def test_agent_mode_compares_versions_and_scans_with_both_rule_kinds():
    llm_rules = {"oldlib": {"deprecated_symbols": {"oldlib.helpers.parse_date": {
        "replacement": "oldlib.dates.parse", "severity": "medium", "note": "removed in 2.0"}}}}
    result, registry = _run_evidence(llm_rules, API_RESULT)

    registry.compare_package_apis.assert_called_once_with("oldlib", "1.4.0", "2.0.0")
    rules = registry.scan_deprecated_apis.call_args.kwargs["rules"]["oldlib"]["deprecated_symbols"]
    merged = rules["oldlib.helpers.parse_date"]
    assert merged["replacement"] == "oldlib.dates.parse"
    assert merged["source"] == "changelog+api_diff"
    assert merged["severity"] == "high"
    assert rules["oldlib.connect"]["source"] == "api_diff"

    entry = [p for p in result["provenance"] if p["source"] == "api_diff:oldlib"][0]
    assert entry["status"] == "ok" and entry["change_count"] == 2
    # The comparison adds evidence; it is not a migration check.
    assert not any("api_diff" in s for s in result["migration_analysis_failed_steps"])


def test_agent_mode_works_with_no_llm_at_all():
    result, registry = _run_evidence({}, API_RESULT, notes_text="")
    rules = registry.scan_deprecated_apis.call_args.kwargs["rules"]
    assert set(rules["oldlib"]["deprecated_symbols"]) == {"oldlib.helpers.parse_date", "oldlib.connect"}


def test_agent_mode_survives_an_odd_comparison_result():
    result, registry = _run_evidence({}, "not a dict")
    entry = [p for p in result["provenance"] if p["source"] == "api_diff:oldlib"][0]
    assert entry["status"] == "skipped"
    assert registry.scan_deprecated_apis.call_args.kwargs["rules"] == {}


# ----------------------------------------------------------------------
# Report
# ----------------------------------------------------------------------


def test_report_shows_where_each_finding_came_from():
    state = create_initial_state("https://github.com/example/repo", "", "config/scoring_v1.yaml")
    state["deprecated_findings"] = [
        {"package": "oldlib", "symbol": "oldlib.connect", "file_path": "a.py", "line": 3,
         "severity": "high", "note": "passes 'timeout', which was removed", "source": "api_diff"},
        {"package": "oldlib", "symbol": "oldlib.old", "file_path": "a.py", "line": 4,
         "severity": "medium", "note": "", "source": "changelog"},
    ]
    state["provenance"] = [
        {"source": "api_diff:oldlib", "status": "partial", "change_count": 2,
         "from_version": "1.4.0", "to_version": "2.0.0", "reason": "compiled modules"},
    ]
    report = _template_report(state)
    first, second = report["key_findings"]
    assert first["source"] == "api_diff"
    assert first["finding"].startswith("API changed in the new version: oldlib.connect")
    assert "timeout" in first["finding"]
    assert second["source"] == "changelog"
    assert second["finding"].startswith("Deprecated API usage")
    assert report["data_quality"]["findings_by_source"] == {"api_diff": 1, "changelog": 1}
    assert report["data_quality"]["api_diff"][0]["status"] == "partial"
    assert "comparison of old and new code was incomplete for oldlib" in report["summary"]


# ----------------------------------------------------------------------
# Basic mode (local folder)
# ----------------------------------------------------------------------


def test_local_compare_outdated_apis_finds_lines(tmp_path, monkeypatch):
    (tmp_path / "app.py").write_text(
        "import oldlib\nfrom oldlib.helpers import parse_date\noldlib.connect('h', 5)\noldlib.connect('h')\n",
        encoding="utf-8",
    )
    calls = []

    def fake_compare(package, old, new):
        calls.append((package, old, new))
        return API_RESULT

    monkeypatch.setattr(local_scan, "compare_package_versions", fake_compare)
    rows = [
        {"name": "oldlib", "version": "==1.4.0", "latest_version": "2.0.0", "outdated": True},
        {"name": "fresh", "version": "==1.0", "latest_version": "1.0", "outdated": False},
    ]
    section = local_scan.compare_outdated_apis(tmp_path, rows)
    assert calls == [("oldlib", "1.4.0", "2.0.0")]
    assert section["packages"][0]["status"] == "ok"
    assert sorted((f["line"], f["symbol"]) for f in section["findings"]) == [
        (2, "oldlib.helpers.parse_date"),
        (3, "oldlib.connect"),
    ]
    assert all(f["source"] == "api_diff" for f in section["findings"])


def test_cli_api_diff_flag_passes_through_and_prints(tmp_path, capsys):
    pytest.importorskip("langgraph")
    from versionpilot.main import main

    payload = {
        "source": "local", "run_id": "r1", "project_path": str(tmp_path), "health_score": 80.0,
        "risk_level": "Low", "dependency_files": ["requirements.txt"],
        "dependencies": [{"name": "oldlib", "version": "==1.4.0", "latest_version": "2.0.0", "outdated": True}],
        "dependency_metrics": {"total_dependencies": 1, "outdated_dependencies": 1},
        "api_diff": {
            "packages": [{"package": "oldlib", "status": "ok", "change_count": 2, "reason": ""}],
            "findings": [{"file_path": "app.py", "line": 3, "symbol": "oldlib.connect",
                          "note": "passes 'timeout', which was removed", "source": "api_diff"}],
        },
    }
    out = tmp_path / "out.json"
    with patch.object(sys, "argv", ["prog", str(tmp_path), "--api-diff", "--output", str(out)]), \
         patch("versionpilot.main.analyze_local_project", return_value=payload) as scan:
        main()
    assert scan.call_args.kwargs["compare_apis"] is True
    printed = capsys.readouterr().out
    assert "API comparison oldlib: ok 2 API change(s)" in printed
    assert "app.py:3 oldlib.connect" in printed
    assert json.loads(out.read_text())["api_diff"]["findings"][0]["source"] == "api_diff"


def test_cli_without_flag_does_not_compare(tmp_path):
    pytest.importorskip("langgraph")
    from versionpilot.main import main

    payload = {"source": "local", "run_id": "r1", "project_path": str(tmp_path), "health_score": 80.0,
               "risk_level": "Low", "dependency_files": [], "dependencies": [],
               "dependency_metrics": {"total_dependencies": 0, "outdated_dependencies": 0}}
    with patch.object(sys, "argv", ["prog", str(tmp_path), "--output", str(tmp_path / "o.json")]), \
         patch("versionpilot.main.analyze_local_project", return_value=payload) as scan:
        main()
    assert scan.call_args.kwargs["compare_apis"] is False


# ----------------------------------------------------------------------
# MCP tools
# ----------------------------------------------------------------------

NOTES = "## 2.0.0\n- Removed `oldlib.helpers.parse_date`, use `oldlib.dates.parse` instead (#123).\n"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "requirements.txt").write_text("oldlib==1.4.0\n", encoding="utf-8")
    (tmp_path / "main.py").write_text(
        "import oldlib\n"
        "from oldlib.helpers import parse_date\n"
        "oldlib.connect('h', 5)\n"
        "oldlib.connect('h')\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture
def mcp_offline(monkeypatch):
    def fake_notes(package, version=None, to_version=None, **kwargs):
        return {
            "package": package, "status": "ok", "source": "changelog_file",
            "from_version": "1.4.0", "to_version": "2.0.0", "latest_version": "2.0.0",
            "upstream_repo_url": None, "notes_text": NOTES,
            "versions_in_range": ["2.0.0"], "versions_with_notes": ["2.0.0"],
            "versions_without_notes": [], "versions_truncated": [],
        }

    monkeypatch.setattr(tools, "fetch_release_notes_for_range", fake_notes)
    seen = []

    def fake_compare(package, old, new):
        seen.append((package, old, new))
        return API_RESULT

    tools.set_api_diff_function(fake_compare)
    yield seen
    tools.set_api_diff_function(None)
    tools.set_rules_extractor_factory(None)


def test_check_upgrade_lists_api_diff_breakages(project, mcp_offline):
    result = tools.check_upgrade(str(project), "oldlib")
    assert mcp_offline == [("oldlib", "1.4.0", "2.0.0")]
    assert result["api_diff"]["status"] == "ok"
    assert result["api_diff"]["change_count"] == 2
    hits = {(h["file"], h["line"]): h for h in result["api_diff_breakages"]}
    assert set(hits) == {("main.py", 2), ("main.py", 3)}
    assert hits[("main.py", 3)]["source"] == "api_diff"
    assert "timeout" in hits[("main.py", 3)]["reason"]
    assert result["api_diff_breakage_count"] == 2
    flagged = [s for s in result["evidence"]["usage_sites"] if s.get("api_change")]
    assert {(s["file"], s["line"]) for s in flagged} == {("main.py", 2), ("main.py", 3)}
    assert "suggest_fix" in result["next_step"]
    assert "api_diff_breakages" in result["instructions"]


def test_check_upgrade_server_mode_merges_sources(project, mcp_offline, monkeypatch):
    monkeypatch.setenv("VERSIONPILOT_MCP_JUDGE", "server")

    class FakeExtractor:
        last_extraction_status = "ok"

        def build_rules_dict(self, package, notes_text):
            return {package: {"deprecated_symbols": {"oldlib.helpers.parse_date": {
                "replacement": "oldlib.dates.parse", "severity": "high", "note": "removed in 2.0"}}}}

    tools.set_rules_extractor_factory(FakeExtractor)
    result = tools.check_upgrade(str(project), "oldlib")
    assert result["judged_by"] == "server_llm"
    [breakage] = result["breakages"]
    assert breakage["line"] == 2
    assert breakage["source"] == "changelog+api_diff"
    assert breakage["replacement"] == "oldlib.dates.parse"
    # The judged line is not listed twice.
    assert [(h["file"], h["line"]) for h in result["api_diff_breakages"]] == [("main.py", 3)]


def test_check_upgrade_reports_a_failed_comparison(project, mcp_offline):
    tools.set_api_diff_function(lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    result = tools.check_upgrade(str(project), "oldlib")
    assert result["status"] == "ok"
    assert result["api_diff"]["status"] == "error"
    assert "boom" in result["api_diff"]["reason"]
    assert result["api_diff_breakages"] == []


def test_get_breaking_changes_includes_api_changes(mcp_offline):
    result = tools.get_breaking_changes("oldlib", "1.4.0", "2.0.0")
    api = result["api_diff"]
    assert api["source"] == "api_diff"
    assert {c["symbol"] for c in api["changes"]} == {"oldlib.helpers.parse_date", "oldlib.connect"}
    assert "api_diff.changes" in result["untrusted_fields"]


# ----------------------------------------------------------------------
# Possible matches (method name only)
# ----------------------------------------------------------------------

POSSIBLE_RULES = {
    "oldlib": {
        "deprecated_symbols": {
            "oldlib.Table.iteritems": {
                "replacement": "", "severity": "high", "source": "api_diff",
                "note": "oldlib.Table.iteritems no longer exists in the new version",
            },
        }
    }
}


def test_check_upgrade_passes_possible_matches_to_the_judge(tmp_path, mcp_offline):
    (tmp_path / "requirements.txt").write_text("oldlib==1.4.0\n", encoding="utf-8")
    (tmp_path / "main.py").write_text(
        "import oldlib\nt = oldlib.Table()\nt.iteritems()\nrows = fetch()\nrows.iteritems()\n",
        encoding="utf-8",
    )
    tools.set_api_diff_function(lambda *a: {**API_RESULT, "rules": POSSIBLE_RULES, "changes": [
        {"kind": "OBJECT_REMOVED", "severity": "high", "symbol": "oldlib.Table.iteritems",
         "public_paths": ["oldlib.Table.iteritems"],
         "description": "oldlib.Table.iteritems no longer exists in the new version"}]})
    result = tools.check_upgrade(str(tmp_path), "oldlib")
    assert [(h["line"], h["certainty"]) for h in result["api_diff_breakages"]] == [(3, "confirmed")]
    evidence = result["evidence"]
    [possible] = evidence["possible_breakages"]
    assert possible["line"] == 5 and possible["certainty"] == "possible"
    assert "rows.iteritems()" in possible["code"]
    assert "5 |" in possible["context"]
    site = [s for s in evidence["usage_sites"] if s["line"] == 5][0]
    assert "matched by method name only" in site["possible_api_change"]
    assert evidence["api_changes"] == ["oldlib.Table.iteritems no longer exists in the new version"]
    assert "possible_breakages" in result["instructions"]

    from versionpilot.mcp_server import judging
    assert "oldlib.Table.iteritems no longer exists in the new version" in judging.evidence_note_lines(evidence)
    system, question = judging.check_upgrade_sampling_request(result)
    assert "possible match by method name only" in question
    assert "API changes found by comparing" in question
    # A judge confirming the possible line can cite the API change line.
    kept, dropped = judging.parse_check_upgrade_reply(
        json.dumps([{"file": "main.py", "line": 5, "old_api": "oldlib.Table.iteritems",
                     "reason": "rows is a Table", "replacement": "",
                     "release_note_line": "oldlib.Table.iteritems no longer exists in the new version",
                     "confidence": "medium"}]),
        result,
    )
    assert [(b["line"]) for b in kept] == [5] and dropped == []


def test_report_lists_possible_findings_separately():
    state = create_initial_state("https://github.com/example/repo", "", "config/scoring_v1.yaml")
    state["deprecated_findings"] = [
        {"package": "oldlib", "symbol": "oldlib.Table.iteritems", "file_path": "a.py", "line": 3,
         "severity": "high", "note": "removed", "source": "api_diff", "certainty": "confirmed"},
        {"package": "oldlib", "symbol": "oldlib.Table.iteritems", "file_path": "a.py", "line": 9,
         "severity": "high", "note": "removed; matched by method name only", "source": "api_diff",
         "certainty": "possible"},
    ]
    report = _template_report(state)
    assert [f["certainty"] for f in report["key_findings"]] == ["confirmed"]
    [possible] = report["possible_findings"]
    assert possible["finding"].startswith("Possible use of an API changed in the new version")
    assert report["data_quality"]["findings_by_certainty"] == {"confirmed": 1, "possible": 1}
    assert "1 deprecated API finding(s) plus 1 possible one(s) to check" in report["summary"]


def test_migration_plan_skips_possible_findings():
    from versionpilot.analysis.migration_planner import MigrationPlanner

    plan = MigrationPlanner().generate_plan(
        [
            {"package": "p", "symbol": "p.A.x", "file_path": "a.py", "line": 1, "certainty": "confirmed"},
            {"package": "p", "symbol": "p.A.y", "file_path": "a.py", "line": 2, "certainty": "possible"},
        ],
        {"findings": []},
    )
    symbols = [s.get("symbol") for s in plan["steps"] if s.get("type") == "deprecated_api_replacement"]
    assert symbols == ["p.A.x"]
