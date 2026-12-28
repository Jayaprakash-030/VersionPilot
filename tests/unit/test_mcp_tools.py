"""Tests for the read-only MCP tool functions (no network, no LLM, no mcp SDK)."""
from __future__ import annotations

from pathlib import Path

import pytest

from versionpilot import local_scan
from versionpilot.core import dependency_freshness
from versionpilot.core.models import SecurityMetrics
from versionpilot.mcp_server import project, tools


NOTES = """\
## 2.0.0
- Removed `oldlib.helpers.parse_date`, use `oldlib.dates.parse` instead (#123).
- `oldlib.config.load` is deprecated and will be removed in 3.0.
- Dropped support for Python 3.8, which is no longer supported.
"""


@pytest.fixture
def sample_project(tmp_path: Path) -> Path:
    (tmp_path / "requirements.txt").write_text(
        "oldlib==1.4.0\nrequests>=2.31\nunpinned-pkg\n", encoding="utf-8"
    )
    pkg = tmp_path / "src"
    pkg.mkdir()
    (pkg / "main.py").write_text(
        "import oldlib\n"
        "from oldlib.helpers import parse_date\n"
        "\n"
        "value = oldlib.helpers.parse_date('2024-01-01')\n",
        encoding="utf-8",
    )
    (pkg / "other.py").write_text("import requests\n", encoding="utf-8")
    venv = tmp_path / ".venv" / "lib"
    venv.mkdir(parents=True)
    (venv / "ignored.py").write_text("import oldlib\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def offline(monkeypatch):
    latest = {"oldlib": "2.0.0", "requests": "2.32.3", "unpinned-pkg": "1.0.0"}
    monkeypatch.setattr(
        dependency_freshness,
        "_fetch_latest_pypi_version",
        lambda name, timeout_seconds=8: latest.get(name),
    )
    monkeypatch.setattr(
        local_scan,
        "fetch_security_metrics",
        lambda deps, timeout_seconds=8: SecurityMetrics(critical=0, high=1, medium=0, low=0),
    )
    monkeypatch.setattr(
        tools,
        "_query_osv",
        lambda deps: [
            {"vulns": [{"id": "GHSA-1", "database_specific": {"severity": "HIGH"}}]}
            if d.name == "oldlib"
            else {}
            for d in deps
        ],
    )

    def fake_notes(package, version=None, to_version=None, **kwargs):
        return {
            "package": package,
            "status": "ok",
            "source": "github_release_span",
            "versions_in_range": ["1.5.0", "2.0.0"],
            "versions_with_notes": ["2.0.0"],
            "versions_without_notes": ["1.5.0"],
            "versions_truncated": [],
            "from_version": "1.4.0",
            "to_version": "2.0.0",
            "latest_version": "2.0.0",
            "upstream_repo_url": "https://github.com/example/oldlib",
            "notes_text": NOTES,
            "version_spec": version,
        }

    monkeypatch.setattr(tools, "fetch_release_notes_for_range", fake_notes)
    return latest


class FakeExtractor:
    last_extraction_status = "ok"

    def build_rules_dict(self, package, notes_text):
        return {
            package: {
                "deprecated_symbols": {
                    "oldlib.helpers.parse_date": {
                        "replacement": "oldlib.dates.parse",
                        "severity": "high",
                        "note": "removed in 2.0",
                    }
                }
            }
        }


@pytest.fixture(autouse=True)
def reset_hooks():
    yield
    tools.set_rules_extractor_factory(None)


# ----------------------------------------------------------------------
# project helpers
# ----------------------------------------------------------------------


def test_resolve_project_path_rejects_missing(tmp_path):
    with pytest.raises(project.ProjectPathError):
        project.resolve_project_path(str(tmp_path / "nope"))


def test_resolve_project_path_rejects_empty():
    with pytest.raises(project.ProjectPathError):
        project.resolve_project_path("  ")


def test_load_dependencies_reads_requirements_and_pyproject(tmp_path):
    (tmp_path / "requirements.txt").write_text("a==1.0\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["b>=2", "a==9"]\n', encoding="utf-8"
    )
    names = sorted(s.name for s in project.load_dependencies(str(tmp_path)))
    assert names == ["a", "b"]


def test_iter_python_files_skips_virtualenvs(sample_project):
    files = [p.name for p in project.iter_python_files(sample_project)]
    assert "ignored.py" not in files
    assert sorted(files) == ["main.py", "other.py"]


def test_find_import_sites_uses_import_name_overrides(tmp_path):
    (tmp_path / "a.py").write_text("import yaml\nfrom bs4 import BeautifulSoup\n", encoding="utf-8")
    assert project.find_import_sites(tmp_path, "PyYAML") == [
        {"file": "a.py", "line": 1, "module": "yaml"}
    ]
    assert project.find_import_sites(tmp_path, "beautifulsoup4")[0]["line"] == 2


def test_file_inside_project_blocks_escape(sample_project):
    with pytest.raises(project.ProjectPathError):
        project.file_inside_project(sample_project, "../outside.py")


# ----------------------------------------------------------------------
# health_report
# ----------------------------------------------------------------------


def test_health_report_summarises_dependencies(sample_project, offline):
    result = tools.health_report(str(sample_project))
    assert result["status"] == "ok"
    assert result["dependency_files"] == ["requirements.txt"]
    summary = result["summary"]
    assert summary["total_dependencies"] == 3
    assert summary["outdated"] == 1
    assert summary["vulnerabilities_by_severity"]["high"] == 1
    assert summary["vulnerable_packages"] == ["oldlib"]
    assert result["breakdown"]["activity_score"] is None
    assert isinstance(result["health_score"], float)
    oldlib = next(r for r in result["dependencies"] if r["package"] == "oldlib")
    assert oldlib["gap"] == "major"
    assert oldlib["outdated"] is True
    assert oldlib["vulnerability"] == {"severity": "high", "ids": ["GHSA-1"]}
    unpinned = next(r for r in result["dependencies"] if r["package"] == "unpinned-pkg")
    assert unpinned["gap"] == "unpinned"


def test_health_report_no_dependency_files(tmp_path, offline):
    result = tools.health_report(str(tmp_path))
    assert result["status"] == "error"
    assert "requirements.txt" in result["next_step"]


def test_health_report_bad_path_returns_error(tmp_path, offline):
    result = tools.health_report(str(tmp_path / "missing"))
    assert result["status"] == "error"
    assert "next_step" in result


def test_health_report_reports_osv_failure_as_warning(sample_project, offline, monkeypatch):
    def boom(deps):
        raise TimeoutError("slow")

    monkeypatch.setattr(tools, "_query_osv", boom)
    result = tools.health_report(str(sample_project))
    assert result["status"] == "ok"
    assert any("OSV" in w for w in result["warnings"])


# ----------------------------------------------------------------------
# scan_project
# ----------------------------------------------------------------------


def test_scan_project_ranks_major_upgrades(sample_project, offline):
    result = tools.scan_project(str(sample_project))
    assert result["status"] == "ok"
    assert [c["package"] for c in result["upgrades_waiting"]] == ["oldlib"]
    first = result["upgrades_waiting"][0]
    assert first["files_importing"] == 1
    assert first["import_sites"] == 2
    assert first["sample_files"] == ["src/main.py"]


def test_scan_project_include_minor(sample_project, offline, monkeypatch):
    latest = {"oldlib": "1.5.0", "requests": "2.40"}
    monkeypatch.setattr(
        dependency_freshness,
        "_fetch_latest_pypi_version",
        lambda name, timeout_seconds=8: latest.get(name),
    )
    result = tools.scan_project(str(sample_project), include_minor=True)
    assert {c["package"] for c in result["upgrades_waiting"]} == {"oldlib", "requests"}


# ----------------------------------------------------------------------
# get_breaking_changes
# ----------------------------------------------------------------------


def test_get_breaking_changes_splits_findings(offline):
    result = tools.get_breaking_changes("oldlib", "1.4.0")
    assert result["status"] == "ok"
    assert result["to_version"] == "2.0.0"
    assert result["source_link"] == "https://github.com/example/oldlib/releases"
    assert any("parse_date" in t for t in result["breaking_changes"])
    assert any("config.load" in t for t in result["deprecations"])
    assert result["names_in_notes"] == {
        "breaking": ["oldlib.helpers.parse_date"],
        "deprecated": ["oldlib.config.load"],
    }


def test_get_breaking_changes_validates_versions(offline):
    assert tools.get_breaking_changes("oldlib", "")["status"] == "error"
    assert tools.get_breaking_changes("oldlib", "1.0", "not a version")["status"] == "error"
    assert tools.get_breaking_changes("", "1.0")["status"] == "error"


def test_get_breaking_changes_passes_target_to_range_fetch(offline, monkeypatch):
    calls = {}

    def fake_range(package, from_version, to_version=None, **kwargs):
        calls["args"] = (package, from_version, to_version)
        return {
            "status": "ok",
            "source": "changelog_file",
            "from_version": "1.4.0",
            "to_version": "1.9.0",
            "upstream_repo_url": "https://github.com/example/oldlib",
            "notes_text": "- Removed `oldlib.thing` support completely in this version.",
            "versions_in_range": ["1.5.0", "1.9.0"],
            "versions_without_notes": [],
            "versions_truncated": [],
        }

    monkeypatch.setattr(tools, "fetch_release_notes_for_range", fake_range)
    result = tools.get_breaking_changes("oldlib", "1.4.0", "1.9.0")
    assert calls["args"] == ("oldlib", "1.4.0", "1.9.0")
    assert result["to_version"] == "1.9.0"
    assert result["notes_source"] == "changelog_file"
    assert len(result["breaking_changes"]) == 1


def test_get_breaking_changes_reports_range_coverage(offline):
    result = tools.get_breaking_changes("oldlib", "1.4.0")
    assert result["versions_in_range"] == ["1.5.0", "2.0.0"]
    assert result["versions_without_notes"] == ["1.5.0"]
    assert result["versions_truncated"] == []


def test_get_breaking_changes_unknown_package(monkeypatch):
    monkeypatch.setattr(
        tools, "fetch_release_notes_for_range", lambda p, v=None, t=None, **k: {"status": "not_found"}
    )
    assert tools.get_breaking_changes("nope", "1.0")["status"] == "error"


# ----------------------------------------------------------------------
# check_upgrade
# ----------------------------------------------------------------------


class ExplodingExtractor:
    """Fails the test if check_upgrade reaches for VersionPilot's own LLM."""

    def __init__(self):
        raise AssertionError("check_upgrade must not call an LLM outside server mode")


def test_check_upgrade_without_key_returns_evidence_pack(sample_project, offline, monkeypatch):
    monkeypatch.delenv("VERSIONPILOT_MCP_JUDGE", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-be-used")
    tools.set_rules_extractor_factory(ExplodingExtractor)
    result = tools.check_upgrade(str(sample_project), "oldlib")

    assert result["status"] == "ok"
    assert result["from_version"] == "1.4.0"
    assert result["to_version"] == "2.0.0"
    assert result["judged_by"] == "calling_agent"
    assert result["breakages"] == []
    assert "you decide which lines break" in result["instructions"]
    assert result["evidence"]["versions_without_notes"] == ["1.5.0"]
    assert "versions_without_notes" in result["instructions"]
    assert "rules_status" not in result

    evidence = result["evidence"]
    assert evidence["breaking_changes"]
    assert evidence["deprecations"]
    assert "oldlib.helpers.parse_date" in evidence["names_in_notes"]["breaking"]
    assert "oldlib.dates.parse" not in evidence["names_in_notes"]["breaking"]
    assert "oldlib.config.load" in evidence["names_in_notes"]["deprecated"]
    assert "parse_date" in evidence["release_notes_excerpt"]

    sites = {(s["file"], s["line"]): s for s in evidence["usage_sites"]}
    assert set(sites) == {("src/main.py", 1), ("src/main.py", 2), ("src/main.py", 4)}
    flagged = sites[("src/main.py", 4)]
    assert flagged["mentioned_in_notes"] is True
    assert flagged["note_kind"] == "breaking"
    assert flagged["symbols"] == ["oldlib.helpers.parse_date"]
    assert "4 | value = oldlib.helpers.parse_date" in flagged["context"]
    assert sites[("src/main.py", 1)]["mentioned_in_notes"] is False
    assert evidence["usage_sites"][0]["mentioned_in_notes"] is True
    assert evidence["flagged_site_count"] == 2
    assert evidence["import_site_count"] == 2

    scores = result["scores"]
    assert scores["version_gap"] == "major"
    assert scores["upgrade_risk"] == "high"
    assert scores["usage_site_count"] == 3
    assert "suggest_fix" in result["next_step"]


def test_check_upgrade_server_mode_uses_own_llm(sample_project, offline, monkeypatch):
    monkeypatch.setenv("VERSIONPILOT_MCP_JUDGE", "server")
    tools.set_rules_extractor_factory(FakeExtractor)
    result = tools.check_upgrade(str(sample_project), "oldlib")
    assert result["judged_by"] == "server_llm"
    assert result["rules_status"] == "ok"
    lines = sorted((b["file"], b["line"]) for b in result["breakages"])
    assert lines == [("src/main.py", 2), ("src/main.py", 4)]
    first = result["breakages"][0]
    assert first["old_api"] == "oldlib.helpers.parse_date"
    assert first["replacement"] == "oldlib.dates.parse"
    assert first["confidence"] == "high"
    assert first["method"] == "ast_scan"
    assert first["severity"] == "high"
    assert first["release_note_line"].startswith("- Removed `oldlib.helpers.parse_date`")
    assert result["evidence"]["usage_site_count"] == 3


def test_check_upgrade_server_mode_without_llm_falls_back(sample_project, offline, monkeypatch):
    monkeypatch.setenv("VERSIONPILOT_MCP_JUDGE", "server")

    def no_llm():
        raise ImportError("openai not installed")

    tools.set_rules_extractor_factory(no_llm)
    result = tools.check_upgrade(str(sample_project), "oldlib")
    assert result["status"] == "ok"
    assert result["rules_status"] == "unavailable"
    assert result["judged_by"] == "calling_agent"
    assert result["breakages"] == []
    assert result["evidence"]["usage_sites"]


def test_check_upgrade_package_not_imported(tmp_path, offline):
    (tmp_path / "requirements.txt").write_text("oldlib==1.4.0\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("print('hi')\n", encoding="utf-8")
    result = tools.check_upgrade(str(tmp_path), "oldlib")
    assert result["evidence"]["usage_sites"] == []
    assert result["scores"]["upgrade_risk"] == "low"
    assert "does not import" in result["next_step"]


def test_check_upgrade_unknown_and_unpinned(sample_project, offline):
    assert tools.check_upgrade(str(sample_project), "flask")["status"] == "error"
    assert tools.check_upgrade(str(sample_project), "unpinned-pkg")["status"] == "error"


def test_check_upgrade_up_to_date(sample_project, monkeypatch):
    monkeypatch.setattr(
        tools,
        "fetch_release_notes_for_range",
        lambda p, v=None, t=None, **k: {"status": "up_to_date", "to_version": "1.4.0", "latest_version": "1.4.0"},
    )
    result = tools.check_upgrade(str(sample_project), "oldlib")
    assert result["up_to_date"] is True


def test_check_upgrade_does_not_modify_project(sample_project, offline):
    tools.set_rules_extractor_factory(FakeExtractor)
    before = {p: p.read_bytes() for p in sample_project.rglob("*") if p.is_file()}
    tools.check_upgrade(str(sample_project), "oldlib")
    tools.health_report(str(sample_project))
    tools.scan_project(str(sample_project))
    after = {p: p.read_bytes() for p in sample_project.rglob("*") if p.is_file()}
    assert before == after


# ----------------------------------------------------------------------
# suggest_fix
# ----------------------------------------------------------------------


def test_suggest_fix_manual_returns_context_and_instructions(sample_project):
    result = tools.suggest_fix(
        str(sample_project),
        "src/main.py",
        4,
        "oldlib.helpers.parse_date",
        note="Removed `oldlib.helpers.parse_date`",
    )
    assert result["status"] == "ok"
    assert result["after"] is None
    assert result["judged_by"] == "calling_agent"
    assert result["note"] == "Removed `oldlib.helpers.parse_date`"
    assert "4 | value = oldlib.helpers.parse_date" in result["context"]
    assert "you write the change" in result["instructions"]


def test_suggest_fix_full_path(sample_project):
    result = tools.suggest_fix(
        str(sample_project), "src/main.py", 4, "oldlib.helpers.parse_date", "oldlib.dates.parse"
    )
    assert result["after"] == "value = oldlib.dates.parse('2024-01-01')"
    assert result["confidence"] == "text_substitution"


def test_suggest_fix_from_import_keeps_local_name(sample_project):
    result = tools.suggest_fix(
        str(sample_project), "src/main.py", 2, "oldlib.helpers.parse_date", "oldlib.dates.parse"
    )
    assert result["after"] == "from oldlib.dates import parse as parse_date"


def test_suggest_fix_does_not_guess_method_names(tmp_path):
    (tmp_path / "requirements.txt").write_text("pandas==1.5.0\n", encoding="utf-8")
    (tmp_path / "a.py").write_text("df = df.append(other)\n", encoding="utf-8")
    result = tools.suggest_fix(str(tmp_path), "a.py", 1, "pandas.DataFrame.append", "pandas.concat")
    assert result["after"] is None
    assert result["confidence"] == "manual"


def test_suggest_fix_rejects_paths_outside_project(sample_project):
    result = tools.suggest_fix(str(sample_project), "../../etc/passwd", 1, "x", "y")
    assert result["status"] == "error"


def test_suggest_fix_bad_line(sample_project):
    result = tools.suggest_fix(str(sample_project), "src/main.py", 99, "x", "y")
    assert result["status"] == "error"


def test_suggest_fix_never_writes(sample_project):
    target = sample_project / "src" / "main.py"
    original = target.read_text(encoding="utf-8")
    tools.suggest_fix(str(sample_project), "src/main.py", 4, "oldlib.helpers.parse_date", "oldlib.dates.parse")
    assert target.read_text(encoding="utf-8") == original


def test_upgrade_plan_prompt_mentions_tools():
    text = tools.upgrade_plan_prompt("/repo", "pydantic", "2.0")
    assert "pydantic to 2.0" in text
    assert "check_upgrade" in text and "suggest_fix" in text
    assert "you judge which lines break" in text
    assert "evidence.usage_sites" in text


def test_get_breaking_changes_says_when_no_notes(monkeypatch):
    monkeypatch.setattr(
        tools,
        "fetch_release_notes_for_range",
        lambda p, v=None, t=None, **k: {
            "status": "ok",
            "source": "none",
            "from_version": "1.0",
            "to_version": "2.0",
            "latest_version": "2.0",
            "upstream_repo_url": None,
            "notes_text": "",
        },
    )
    result = tools.get_breaking_changes("pkg", "1.0")
    assert result["status"] == "ok"
    assert result["source_link"] == "https://pypi.org/project/pkg/#history"
    assert "No release notes" in result["next_step"]


def test_check_upgrade_server_mode_reports_partial_rules(sample_project, offline, monkeypatch):
    from versionpilot import prompts
    from versionpilot.tools.rules_extractor import RulesExtractor

    monkeypatch.setenv("VERSIONPILOT_MCP_JUDGE", "server")
    cut_off = (
        '[{"symbol": "oldlib.helpers.parse_date", "replacement": "oldlib.dates.parse", '
        '"severity": "high", "note": "removed in 2.0"}, {"symbol": "oldlib.ot'
    )

    class CutOffLLM:
        def call(self, system_prompt, user_prompt, max_tokens=1024):
            return cut_off

    tools.set_rules_extractor_factory(lambda: RulesExtractor(llm_client=CutOffLLM()))
    result = tools.check_upgrade(str(sample_project), "oldlib")
    assert result["rules_status"] == "partial"
    assert result["rules_status_note"] == prompts.RULES_PARTIAL_NOTE
    assert result["judged_by"] == "server_llm"
    assert {b["old_api"] for b in result["breakages"]} == {"oldlib.helpers.parse_date"}
