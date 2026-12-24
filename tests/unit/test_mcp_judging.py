"""Tests for the MCP judging helpers and usage-site finder (no network, no LLM, no mcp SDK)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from versionpilot.breakage_schema import BREAKAGE_FIELDS
from versionpilot.mcp_server import judging, project

BELONGS = project.package_matcher("oldlib")


@pytest.fixture
def usage_project(tmp_path: Path) -> Path:
    (tmp_path / "main.py").write_text(
        "import oldlib\n"
        "from oldlib.helpers import parse_date\n"
        "import oldlib.config as cfg\n"
        "\n"
        "value = oldlib.helpers.parse_date('x')\n"
        "other = parse_date('y')\n"
        "cfg.load()\n"
        "import requests\n"
        "requests.get('z')\n",
        encoding="utf-8",
    )
    (tmp_path / "broken.py").write_text("def (:\n", encoding="utf-8")
    return tmp_path


def test_find_usage_sites_resolves_aliases_and_from_imports(usage_project):
    sites = project.find_usage_sites(usage_project, "oldlib", context_lines=1)
    by_line = {s["line"]: s["symbols"] for s in sites}
    assert by_line == {
        1: ["oldlib"],
        2: ["oldlib.helpers.parse_date"],
        3: ["oldlib.config"],
        5: ["oldlib.helpers.parse_date"],
        6: ["oldlib.helpers.parse_date"],
        7: ["oldlib.config.load"],
    }
    seventh = next(s for s in sites if s["line"] == 7)
    assert seventh["file"] == "main.py"
    assert seventh["code"] == "cfg.load()"
    assert seventh["context"].splitlines() == [
        "6 | other = parse_date('y')",
        "7 | cfg.load()",
        "8 | import requests",
    ]


def test_read_context_handles_bad_lines(usage_project):
    assert project.read_context(usage_project / "main.py", 99) == ""
    assert "1 | import oldlib" in project.read_context(usage_project / "main.py", 1)


@pytest.mark.parametrize(
    "line, expected",
    [
        ("Removed `oldlib.helpers.parse_date`, use `oldlib.dates.parse` instead.", ["oldlib.helpers.parse_date"]),
        ("Use `oldlib.dates.parse` instead of `oldlib.helpers.parse_date`.", ["oldlib.helpers.parse_date"]),
        ("`oldlib.config.load()` is deprecated.", ["oldlib.config.load"]),
        ("oldlib.legacy.Client was removed -> oldlib.Client", ["oldlib.legacy.Client"]),
        ("Use the new API everywhere.", []),
        ("Dropped support for Python 3.8.", []),
    ],
)
def test_old_names_in_line(line, expected):
    assert judging.old_names_in_line(line, BELONGS) == expected


def test_flag_usage_sites_matches_full_partial_and_bare_names():
    named = {
        "breaking": {"oldlib.helpers": ["Removed oldlib.helpers"]},
        "deprecated": {"Frame.append": ["Frame.append is deprecated"], "load": ["`load` is deprecated"]},
    }
    sites = [
        {"symbols": ["oldlib.helpers.parse_date"]},
        {"symbols": ["oldlib.Frame.append"]},
        {"symbols": ["oldlib.config.load"]},
        {"symbols": ["oldlib.config.loader"]},
    ]
    judging.flag_usage_sites(sites, named)
    assert [s["mentioned_in_notes"] for s in sites] == [True, True, True, False]
    assert sites[0]["note_kind"] == "breaking"
    assert sites[1]["note_lines"] == ["Frame.append is deprecated"]


@pytest.mark.parametrize(
    "old, new, gap",
    [("1.4.0", "2.0.0", "major"), ("1.4.0", "1.5.0", "minor"), ("1.4.0", "1.4.2", "patch"),
     ("1.4.0", "1.4.0", "none"), ("1.4.0", None, "unknown")],
)
def test_version_gap(old, new, gap):
    assert judging.version_gap(old, new) == gap


def test_upgrade_risk_levels():
    breaking_site = [{"mentioned_in_notes": True, "note_kind": "breaking"}]
    plain_site = [{"mentioned_in_notes": False}]
    assert judging.upgrade_risk("minor", 0, breaking_site, True)[0] == "high"
    assert judging.upgrade_risk("major", 2, plain_site, True)[0] == "medium"
    assert judging.upgrade_risk("major", 0, plain_site, False)[0] == "unknown"
    assert judging.upgrade_risk("minor", 0, [], True)[0] == "low"


def test_judge_mode_reads_env(monkeypatch):
    monkeypatch.delenv(judging.JUDGE_ENV, raising=False)
    assert judging.judge_mode() == "auto"
    monkeypatch.setenv(judging.JUDGE_ENV, "Agent")
    assert judging.judge_mode() == "agent"
    monkeypatch.setenv(judging.JUDGE_ENV, "openai")
    assert judging.judge_mode() == "auto"


RESULT = {
    "status": "ok",
    "package": "oldlib",
    "from_version": "1.4.0",
    "to_version": "2.0.0",
    "source_link": "https://github.com/example/oldlib/releases",
    "evidence": {
        "breaking_changes": ["Removed `oldlib.helpers.parse_date`"],
        "deprecations": [],
        "release_notes_excerpt": "## 2.0.0\n- Removed `oldlib.helpers.parse_date`",
        "usage_sites": [
            {"file": "src/main.py", "line": 4, "symbols": ["oldlib.helpers.parse_date"],
             "context": "4 | value = oldlib.helpers.parse_date('x')"},
        ],
    },
}


def test_check_upgrade_sampling_request_carries_the_evidence():
    system, user = judging.check_upgrade_sampling_request(RESULT)
    assert "JSON array" in system
    assert "Upgrade: 1.4.0 to 2.0.0" in user
    assert "Removed `oldlib.helpers.parse_date`" in user
    assert "src/main.py:4 uses oldlib.helpers.parse_date" in user


def test_check_upgrade_sampling_request_skips_when_nothing_to_judge():
    assert judging.check_upgrade_sampling_request({**RESULT, "evidence": {"usage_sites": []}}) is None
    assert judging.check_upgrade_sampling_request({"status": "error"}) is None


def test_parse_check_upgrade_reply_keeps_only_cited_known_sites():
    reply = "```json\n" + json.dumps(
        [
            {"file": "src/main.py", "line": 4, "old_api": "oldlib.helpers.parse_date",
             "reason": "removed", "release_note_line": "Removed `oldlib.helpers.parse_date`",
             "replacement": "oldlib.dates.parse", "confidence": "HIGH"},
            {"file": "src/main.py", "line": "4", "old_api": "dup",
             "release_note_line": "Removed `oldlib.helpers.parse_date`"},
            {"file": "src/other.py", "line": 9, "old_api": "made.up",
             "release_note_line": "Removed `oldlib.helpers.parse_date`"},
            "junk",
        ]
    ) + "\n```"
    breakages, dropped = judging.parse_check_upgrade_reply(reply, RESULT)
    assert len(breakages) == 1
    first = breakages[0]
    assert set(first) == set(BREAKAGE_FIELDS) | {"source_link", "judged_by"}
    assert first["replacement"] == "oldlib.dates.parse"
    assert first["confidence"] == "high"
    assert first["release_note_line"] == "Removed `oldlib.helpers.parse_date`"
    assert first["judged_by"] == "client_model"
    assert first["source_link"] == RESULT["source_link"]
    assert [d["why"] for d in dropped] == [
        "same line listed twice",
        "file and line are not one of the usage sites",
        "not a JSON object",
    ]


def test_parse_check_upgrade_reply_drops_uncited_findings():
    reply = json.dumps(
        [
            {"file": "src/main.py", "line": 4, "old_api": "oldlib.helpers.parse_date",
             "reason": "removed", "confidence": "high"},
            {"file": "src/main.py", "line": 4, "old_api": "oldlib.helpers.parse_date",
             "release_note_line": "parse_date was renamed in the 3.0 release"},
        ]
    )
    breakages, dropped = judging.parse_check_upgrade_reply(reply, RESULT)
    assert breakages == []
    assert [d["why"] for d in dropped] == [
        "no release_note_line",
        "release_note_line is not in the evidence",
    ]


@pytest.mark.parametrize("reply", ["", "no idea", "[not json", '{"a": 1}'])
def test_parse_check_upgrade_reply_rejects_unusable_text(reply):
    assert judging.parse_check_upgrade_reply(reply, RESULT) is None


def test_parse_check_upgrade_reply_accepts_empty_list():
    assert judging.parse_check_upgrade_reply("[]", RESULT) == ([], [])


def test_apply_judgment_keeps_calling_agent_when_every_finding_was_dropped():
    result = {**RESULT, "judged_by": "calling_agent", "breakages": [], "breakage_count": 0}
    dropped = [{"file": "src/main.py", "line": 4, "why": "no release_note_line"}]
    judging.apply_check_upgrade_judgment(result, [], dropped)
    assert result["judged_by"] == "calling_agent"
    assert result["client_model_dropped_count"] == 1
    assert "dropped" in result["next_step"]

    judging.apply_check_upgrade_judgment(result, [], [])
    assert result["judged_by"] == "client_model"
    assert "found no breaking lines" in result["next_step"]


def test_evidence_note_lines_gathers_every_note_source():
    evidence = {
        "breaking_changes": ["Removed `a.b`"],
        "deprecations": ["`a.c` is deprecated"],
        "release_notes_excerpt": "## 2.0\n\n- Removed `a.b`",
        "usage_sites": [{"note_lines": ["Changed `a.d` signature"]}, {}],
    }
    assert judging.evidence_note_lines(evidence) == [
        "Removed `a.b`", "`a.c` is deprecated", "## 2.0", "- Removed `a.b`", "Changed `a.d` signature",
    ]


def test_suggest_fix_request_and_reply():
    fix = {"status": "ok", "file": "a.py", "line": 3, "before": "x = old()", "after": None,
           "old_api": "pkg.old", "replacement": "pkg.new", "note": "removed", "context": "3 | x = old()"}
    system, user = judging.suggest_fix_sampling_request(fix)
    assert "JSON object" in system
    assert "Old API: pkg.old" in user and "3 | x = old()" in user
    assert judging.suggest_fix_sampling_request({**fix, "after": "x = new()"}) is None

    assert judging.parse_suggest_fix_reply('{"after": "x = new()", "explanation": "renamed"}') == {
        "after": "x = new()", "explanation": "renamed"}
    assert judging.parse_suggest_fix_reply('{"after": null}') == {"after": None, "explanation": ""}
    assert judging.parse_suggest_fix_reply('{"after": 5}') is None
    assert judging.parse_suggest_fix_reply("sure!") is None
