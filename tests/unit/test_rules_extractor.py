from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from versionpilot.tools.rules_extractor import RulesExtractor, _SYSTEM_PROMPT


def _mock_llm(response_text: str) -> MagicMock:
    llm = MagicMock()
    llm.call.return_value = response_text
    return llm


CANNED_RULES = [
    {
        "symbol": "flask.ext",
        "replacement": "flask_extension",
        "severity": "high",
        "note": "Removed in Flask 1.0",
    },
    {
        "symbol": "flask.signals.Namespace",
        "replacement": "blinker.Namespace",
        "severity": "medium",
        "note": "Deprecated in Flask 0.11",
    },
]


# ---------------------------------------------------------------------------
# extract_rules
# ---------------------------------------------------------------------------

def test_extract_rules_returns_list_from_llm():
    import json
    extractor = RulesExtractor(llm_client=_mock_llm(json.dumps(CANNED_RULES)))
    result = extractor.extract_rules("flask", "Flask 1.0 removed flask.ext")
    assert result == CANNED_RULES


def test_extract_rules_returns_empty_when_llm_unavailable():
    with patch("versionpilot.tools.rules_extractor.LLMClient.is_available", return_value=False):
        extractor = RulesExtractor(llm_client=None)
    result = extractor.extract_rules("flask", "Flask 1.0 removed flask.ext")
    assert result == []
    assert extractor.last_extraction_status == "unavailable"


def test_extract_rules_returns_empty_for_blank_notes():
    extractor = RulesExtractor(llm_client=_mock_llm("[]"))
    result = extractor.extract_rules("flask", "   ")
    assert result == []
    extractor.llm.call.assert_not_called()


def test_extract_rules_returns_empty_on_malformed_json():
    extractor = RulesExtractor(llm_client=_mock_llm("not valid json {{{"))
    result = extractor.extract_rules("flask", "some notes")
    assert result == []
    assert extractor.last_extraction_status == "error"


def test_extract_rules_returns_empty_when_llm_returns_non_list():
    extractor = RulesExtractor(llm_client=_mock_llm('{"symbol": "flask.ext"}'))
    result = extractor.extract_rules("flask", "some notes")
    assert result == []


def test_system_prompt_distinguishes_future_removal_from_removed_now():
    assert 'Use "high" only when the notes say the symbol is removed' in _SYSTEM_PROMPT
    assert "planned\n  for removal in a future release but is still available now" in _SYSTEM_PROMPT


# ---------------------------------------------------------------------------
# build_rules_dict
# ---------------------------------------------------------------------------

def test_build_rules_dict_produces_correct_schema():
    import json
    extractor = RulesExtractor(llm_client=_mock_llm(json.dumps(CANNED_RULES)))
    result = extractor.build_rules_dict("flask", "Flask 1.0 removed flask.ext")

    assert "flask" in result
    symbols = result["flask"]["deprecated_symbols"]
    assert "flask.ext" in symbols
    assert symbols["flask.ext"]["replacement"] == "flask_extension"
    assert symbols["flask.ext"]["severity"] == "high"
    assert "flask.signals.Namespace" in symbols


def test_build_rules_dict_returns_empty_when_no_rules():
    extractor = RulesExtractor(llm_client=_mock_llm("[]"))
    result = extractor.build_rules_dict("flask", "No deprecations here")
    assert result == {}
    assert extractor.last_extraction_status == "ok"


def test_build_rules_dict_skips_rules_missing_symbol():
    import json
    bad_rules = [{"replacement": "something", "severity": "high", "note": "missing symbol key"}]
    extractor = RulesExtractor(llm_client=_mock_llm(json.dumps(bad_rules)))
    result = extractor.build_rules_dict("flask", "some notes")
    assert result == {}


def test_build_rules_dict_drops_non_dict_items_and_bad_symbols():
    # The review's repro: strings, numbers and a list as a symbol used to raise TypeError.
    reply = json.dumps([
        "flask.ext",
        42,
        {"symbol": ["flask.ext"], "replacement": "x"},
        {"symbol": 7, "replacement": "x"},
        {"symbol": "   "},
        {"symbol": " flask.Markup ", "replacement": "markupsafe.Markup", "severity": "high"},
    ])
    extractor = RulesExtractor(llm_client=_mock_llm(reply))
    rules = extractor.build_rules_dict("flask", "notes")
    assert rules == {
        "flask": {
            "deprecated_symbols": {
                "flask.Markup": {
                    "replacement": "markupsafe.Markup",
                    "severity": "high",
                    "note": "",
                }
            }
        }
    }


def test_build_rules_dict_clamps_severity_and_text_fields():
    reply = json.dumps([
        {"symbol": "pkg.old", "severity": "catastrophic", "replacement": 5, "note": ["x"]},
        {"symbol": "pkg.other", "severity": "LOW"},
    ])
    extractor = RulesExtractor(llm_client=_mock_llm(reply))
    symbols = extractor.build_rules_dict("pkg", "notes")["pkg"]["deprecated_symbols"]
    assert symbols["pkg.old"] == {"replacement": "", "severity": "medium", "note": ""}
    assert symbols["pkg.other"]["severity"] == "low"


def test_build_rules_dict_with_only_bad_items_is_empty():
    extractor = RulesExtractor(llm_client=_mock_llm(json.dumps([1, "a", None])))
    assert extractor.build_rules_dict("pkg", "notes") == {}


def test_cleaned_rules_scan_without_crashing(tmp_path):
    from versionpilot.analysis.deprecated_api_scanner import DeprecatedAPIScanner

    (tmp_path / "app.py").write_text("import flask\nflask.Markup('x')\n", encoding="utf-8")
    reply = json.dumps([{"symbol": 3}, {"symbol": "flask.Markup"}])
    rules = RulesExtractor(llm_client=_mock_llm(reply)).build_rules_dict("flask", "notes")
    findings = DeprecatedAPIScanner(rules=rules).scan_repository_path(str(tmp_path))
    assert [f.symbol for f in findings] == ["flask.Markup"]
