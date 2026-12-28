"""Tests for the breakage answer shape and the checks on judged findings."""
from __future__ import annotations

import pytest

from versionpilot.breakage_schema import (
    BREAKAGE_FIELDS,
    BREAKAGE_JSON_SCHEMA,
    BreakageRejected,
    check_breakage,
    match_note_line,
    validate_breakages,
)

NOTES = [
    "Removed `oldlib.helpers.parse_date`, use `oldlib.dates.parse` instead (#123).",
    "`oldlib.config.load` is deprecated and will be removed in 3.0.",
    "## 2.0.0",
]
SITES = {("src/main.py", 4), ("src/main.py", 7)}


def _finding(**overrides):
    item = {
        "file": "src/main.py",
        "line": 4,
        "old_api": "oldlib.helpers.parse_date",
        "reason": "Removed in 2.0.",
        "release_note_line": "Removed `oldlib.helpers.parse_date`",
        "replacement": "oldlib.dates.parse",
        "confidence": "high",
    }
    item.update(overrides)
    return item


def test_json_schema_requires_every_field():
    assert BREAKAGE_JSON_SCHEMA["required"] == list(BREAKAGE_FIELDS)
    assert set(BREAKAGE_JSON_SCHEMA["properties"]) == set(BREAKAGE_FIELDS)


@pytest.mark.parametrize(
    "quote",
    [
        "Removed `oldlib.helpers.parse_date`",
        "- removed oldlib.helpers.parse_date, use oldlib.dates.parse instead (#123)",
        '"oldlib.config.load is deprecated and will be removed in 3.0."',
        "Changelog: Removed `oldlib.helpers.parse_date`, use `oldlib.dates.parse` instead (#123). See docs",
    ],
)
def test_match_note_line_accepts_quotes_from_the_notes(quote):
    assert match_note_line(quote, NOTES) in NOTES


def test_match_note_line_rejects_short_or_invented_quotes():
    assert match_note_line("removed", NOTES) is None
    assert match_note_line("parse_date was renamed in 3.0", NOTES) is None
    assert match_note_line("", NOTES) is None


def test_match_note_line_accepts_a_quote_across_two_lines():
    quote = "instead (#123). `oldlib.config.load` is deprecated"
    assert match_note_line(quote, NOTES) == quote


def test_check_breakage_returns_the_cited_note_line():
    breakage = check_breakage(_finding(confidence="Certain"), NOTES, SITES)
    assert breakage.release_note_line == NOTES[0]
    assert breakage.confidence == "medium"
    assert list(breakage.to_dict()) == list(BREAKAGE_FIELDS)


@pytest.mark.parametrize(
    "item, why",
    [
        ("text", "not a JSON object"),
        (_finding(line="four"), "no usable file and line"),
        ({"line": 4}, "no usable file and line"),
        (_finding(line=99), "file and line are not one of the usage sites"),
        (_finding(old_api=""), "no old_api"),
        (_finding(release_note_line=None), "no release_note_line"),
        (_finding(release_note_line="Removed in a later release for safety"), "release_note_line is not in the evidence"),
    ],
)
def test_check_breakage_rejects_bad_findings(item, why):
    with pytest.raises(BreakageRejected, match=why):
        check_breakage(item, NOTES, SITES)


def test_known_sites_none_skips_the_site_check():
    assert check_breakage(_finding(line=99), NOTES, None).line == 99


def test_validate_breakages_keeps_first_valid_finding_per_line():
    items = [
        _finding(release_note_line="made up note that is long enough"),
        _finding(line="4"),
        _finding(old_api="again"),
        _finding(line=7, old_api="oldlib.config.load",
                 release_note_line="oldlib.config.load is deprecated"),
    ]
    kept, dropped = validate_breakages(items, NOTES, SITES)
    assert [(b.file, b.line) for b in kept] == [("src/main.py", 4), ("src/main.py", 7)]
    assert [d["why"] for d in dropped] == [
        "release_note_line is not in the evidence",
        "same line listed twice",
    ]
    assert dropped[0]["file"] == "src/main.py" and dropped[0]["line"] == 4
