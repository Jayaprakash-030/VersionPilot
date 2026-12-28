"""Long release notes are read in parts, and a cut-off answer keeps the rules it gave."""
from __future__ import annotations

import json

from versionpilot import prompts
from versionpilot.agents.report_node import _template_report
from versionpilot.agents.state import create_initial_state
from versionpilot.tools import rules_extractor
from versionpilot.tools.rules_extractor import (
    ANSWER_MAX_TOKENS,
    CHUNK_CHARS,
    MAX_CHUNKS,
    RulesExtractor,
    merge_rules,
    parse_rules_reply,
    split_notes,
)


class ScriptedLLM:
    """Answers each call from a list of replies and records what it was asked."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def call(self, system_prompt, user_prompt, max_tokens=1024):
        self.calls.append({"system": system_prompt, "user": user_prompt, "max_tokens": max_tokens})
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


def _rule(symbol, severity="medium", replacement="", note=""):
    return {"symbol": symbol, "replacement": replacement, "severity": severity, "note": note}


def _release(version, count, word="Removed"):
    lines = [f"- {word} deprecated `pkg.v{version.replace('.', '_')}_{i}` use the new name" for i in range(count)]
    return f"## {version}\n" + "\n".join(lines)


def _long_notes(versions=("1.5.0", "2.0.0", "2.1.0"), per_version=90):
    return "\n\n".join(_release(v, per_version) for v in versions)


# ---------------------------------------------------------------------------
# Splitting
# ---------------------------------------------------------------------------

def test_short_notes_stay_one_part():
    notes = "## 2.0.0\n- Removed `pkg.old`"
    assert split_notes(notes) == [notes]


def test_long_notes_split_at_release_headings_within_limit():
    notes = _long_notes()
    parts = split_notes(notes)
    assert len(parts) >= 3
    assert all(len(part) <= CHUNK_CHARS + 50 for part in parts)
    assert all(part.startswith("## ") for part in parts)
    # Nothing is lost or repeated, apart from "(continued)" headings.
    body = [line for part in parts for line in part.splitlines() if line.startswith("- ")]
    assert body == [line for line in notes.splitlines() if line.startswith("- ")]


def test_section_longer_than_a_part_repeats_its_heading():
    notes = _release("2.0.0", 200)
    parts = split_notes(notes)
    assert len(parts) >= 2
    assert parts[0].startswith("## 2.0.0\n")
    assert all(part.startswith("## 2.0.0 (continued)\n") for part in parts[1:])


def test_one_huge_line_is_cut():
    parts = split_notes("x" * (CHUNK_CHARS * 2 + 10))
    assert [len(p) for p in parts] == [CHUNK_CHARS, CHUNK_CHARS, 10]


# ---------------------------------------------------------------------------
# Reading replies
# ---------------------------------------------------------------------------

def test_cut_off_reply_keeps_complete_items():
    raw = json.dumps([_rule("pkg.a"), _rule("pkg.b")])[:-1] + ', {"symbol": "pkg.c", "repl'
    items, complete = parse_rules_reply(raw)
    assert [i["symbol"] for i in items] == ["pkg.a", "pkg.b"]
    assert complete is False


def test_reply_in_code_fence_or_with_trailing_text_is_complete():
    body = json.dumps([_rule("pkg.a")])
    assert parse_rules_reply(f"```json\n{body}\n```") == ([_rule("pkg.a")], True)
    assert parse_rules_reply(f"{body}\nThat is all.") == ([_rule("pkg.a")], True)


def test_reply_without_array_is_unusable():
    assert parse_rules_reply('{"symbol": "pkg.a"}') == (None, True)
    assert parse_rules_reply("no deprecations here") == (None, True)


# ---------------------------------------------------------------------------
# Merging
# ---------------------------------------------------------------------------

def test_merge_keeps_one_rule_per_symbol_with_highest_severity():
    merged = merge_rules(
        [
            [_rule("pkg.a", "medium", note="deprecated in 1.5"), _rule("pkg.b", "low")],
            [_rule(" pkg.a ", "high", replacement="pkg.new_a"), _rule("pkg.c", "high")],
        ]
    )
    assert [r["symbol"] for r in merged] == ["pkg.a", "pkg.b", "pkg.c"]
    a = merged[0]
    assert a["severity"] == "high"
    assert a["replacement"] == "pkg.new_a"
    assert a["note"] == "deprecated in 1.5"


# ---------------------------------------------------------------------------
# RulesExtractor
# ---------------------------------------------------------------------------

def test_short_notes_make_one_call_as_before():
    llm = ScriptedLLM([json.dumps([_rule("pkg.old", "high")])])
    extractor = RulesExtractor(llm_client=llm)
    rules = extractor.extract_rules("pkg", "## 2.0.0\n- Removed `pkg.old`")
    assert rules == [_rule("pkg.old", "high")]
    assert extractor.last_extraction_status == "ok"
    assert extractor.last_extraction_warning == ""
    assert len(llm.calls) == 1
    call = llm.calls[0]
    assert call["system"] == prompts.RULES_EXTRACTOR_SYSTEM
    assert call["user"] == "Package: pkg\n" + prompts.untrusted_block(
        "release notes", "## 2.0.0\n- Removed `pkg.old`"
    )
    assert call["max_tokens"] == ANSWER_MAX_TOKENS


def test_long_notes_are_sent_in_parts_and_merged():
    notes = _long_notes()
    parts = split_notes(notes)
    replies = [json.dumps([_rule(f"pkg.part{i}"), _rule("pkg.shared", "medium")]) for i in range(len(parts))]
    replies[-1] = json.dumps([_rule("pkg.shared", "high", replacement="pkg.new")])
    llm = ScriptedLLM(replies)
    extractor = RulesExtractor(llm_client=llm)

    result = extractor.build_rules_dict("pkg", notes)

    assert len(llm.calls) == len(parts)
    for number, call in enumerate(llm.calls, start=1):
        assert f"Part {number} of {len(parts)} of the release notes." in call["user"]
        assert prompts.untrusted_block("release notes", parts[number - 1]) in call["user"]
    symbols = result["pkg"]["deprecated_symbols"]
    assert set(symbols) == {f"pkg.part{i}" for i in range(len(parts) - 1)} | {"pkg.shared"}
    assert symbols["pkg.shared"] == {"replacement": "pkg.new", "severity": "high", "note": ""}
    assert extractor.last_extraction_status == "ok"


def test_too_many_parts_are_capped_and_reported(monkeypatch):
    monkeypatch.setattr(rules_extractor, "CHUNK_CHARS", 70)
    sections = [f"## {v}.0.0\n- Fixed a typo in the docs\n- Faster startup" for v in range(1, 15)]
    sections[12] = "## 13.0.0\n- Removed deprecated `pkg.gone`, breaking change"
    notes = "\n\n".join(sections)
    llm = ScriptedLLM(["[]"])
    extractor = RulesExtractor(llm_client=llm)

    extractor.extract_rules("pkg", notes)

    assert len(llm.calls) == MAX_CHUNKS
    assert any("pkg.gone" in call["user"] for call in llm.calls)
    assert extractor.last_extraction_status == "partial"
    assert "too long" in extractor.last_extraction_warning


def test_cut_off_answer_keeps_rules_and_marks_partial():
    raw = json.dumps([_rule("pkg.a", "high"), _rule("pkg.b")])[:-1] + ', {"symbol": "pkg.'
    extractor = RulesExtractor(llm_client=ScriptedLLM([raw]))
    result = extractor.build_rules_dict("pkg", "## 2.0.0\n- Removed `pkg.a`, `pkg.b`, `pkg.c`")
    assert set(result["pkg"]["deprecated_symbols"]) == {"pkg.a", "pkg.b"}
    assert extractor.last_extraction_status == "partial"
    assert "cut off" in extractor.last_extraction_warning


def test_one_failed_part_keeps_the_others_as_partial():
    notes = _long_notes()
    count = len(split_notes(notes))
    replies = [json.dumps([_rule(f"pkg.part{i}")]) for i in range(count)]
    replies[1] = RuntimeError("provider timed out")
    extractor = RulesExtractor(llm_client=ScriptedLLM(replies))
    rules = extractor.extract_rules("pkg", notes)
    assert {r["symbol"] for r in rules} == {f"pkg.part{i}" for i in range(count) if i != 1}
    assert extractor.last_extraction_status == "partial"
    assert f"1 of {count} parts got no usable answer" in extractor.last_extraction_warning


def test_every_part_failing_is_still_an_error():
    extractor = RulesExtractor(llm_client=ScriptedLLM(["not json"]))
    assert extractor.extract_rules("pkg", _long_notes()) == []
    assert extractor.last_extraction_status == "error"
    assert extractor.last_extraction_error == "LLM response was not a JSON array"


# ---------------------------------------------------------------------------
# The partial status reaches the report
# ---------------------------------------------------------------------------

def _state_with_extraction(entries):
    state = create_initial_state("https://github.com/example/repo", "", "config/scoring_v1.yaml")
    state["provenance"] = entries
    return state


def test_partial_extraction_is_named_in_report():
    state = _state_with_extraction(
        [
            {"source": "rules_extraction:pandas", "status": "partial",
             "warning": "Some deprecated or removed names may be missing: the AI's answer was cut off."},
            {"source": "rules_extraction:requests", "status": "ok"},
        ]
    )
    report = _template_report(state)
    assert "names may be missing for pandas" in report["summary"]
    assert "requests" not in report["summary"]
    assert report["data_quality"]["rules_extraction_incomplete"] == [
        {
            "package": "pandas",
            "status": "partial",
            "reason": "Some deprecated or removed names may be missing: the AI's answer was cut off.",
        }
    ]


def test_report_has_no_gap_notice_when_extraction_is_complete():
    state = _state_with_extraction([{"source": "rules_extraction:requests", "status": "ok"}])
    report = _template_report(state)
    assert "may be missing" not in report["summary"]
    assert report["data_quality"]["rules_extraction_incomplete"] == []
