"""Tests for matching methods called on variables (variable_tracking.py and the scanner's method matching)."""
from __future__ import annotations

import pytest

from versionpilot.analysis.deprecated_api_scanner import DeprecatedAPIScanner, is_distinctive_name

FRAME = "pkg.core.Frame"
READER = "pkg.io.Reader"

TYPE_INFO = {
    "return_types": {
        "pkg.read": [FRAME, READER],
        "pkg.load": [FRAME],
        "pkg.Frame.merge": [FRAME],
        "pkg.core.Frame.merge": [FRAME],
    },
    "classes": {
        FRAME: {"paths": ["pkg.Frame", FRAME], "members": ["append", "head", "merge", "iteritems", "close"]},
        READER: {"paths": ["pkg.Reader", READER], "members": ["close", "get_chunk"]},
    },
}


def rules(**extra):
    symbols = {
        "pkg.Frame.append": {"severity": "high", "note": "removed", "source": "api_diff"},
        "pkg.Frame.iteritems": {"severity": "high", "note": "removed", "source": "api_diff"},
        "pkg.Frame.close": {"severity": "high", "note": "removed", "source": "api_diff"},
        "pkg.Frame.head": {
            "severity": "low", "note": "", "source": "api_diff",
            "call_checks": [{"check": "default_changed", "param": "n", "position": 1, "severity": "low",
                             "old_default": "5", "new_default": "10"}],
        },
    }
    symbols.update(extra)
    return {"pkg": {"deprecated_symbols": symbols, "type_info": TYPE_INFO}}


def scan(source, rule_set=None):
    found = DeprecatedAPIScanner(rule_set or rules()).scan_python_source(source)
    return {(f.line, f.symbol, f.certainty) for f in found}


def test_constructor_call_gives_the_variable_its_class():
    assert scan("import pkg\nf = pkg.Frame()\nf.append(1)\n") == {(3, "pkg.Frame.append", "confirmed")}


def test_return_type_from_type_info():
    assert scan("import pkg\nf = pkg.load()\nf.iteritems()\n") == {(3, "pkg.Frame.iteritems", "confirmed")}


def test_union_return_is_confirmed_when_only_one_class_has_the_name():
    assert scan("import pkg\nf = pkg.read()\nf.append(1)\n") == {(3, "pkg.Frame.append", "confirmed")}


def test_union_return_is_possible_when_another_class_has_the_name_too():
    assert scan("import pkg\nf = pkg.read()\nf.close()\n") == {(3, "pkg.Frame.close", "possible")}


def test_annotated_parameter_and_annotated_assignment():
    source = (
        "from pkg import Frame\n"
        "def f(x: Frame, y: 'Frame | None'):\n"
        "    x.append(1)\n"
        "    y.append(2)\n"
        "z: Frame = make()\n"
        "z.append(3)\n"
    )
    assert scan(source) == {
        (3, "pkg.Frame.append", "confirmed"),
        (4, "pkg.Frame.append", "confirmed"),
        (6, "pkg.Frame.append", "confirmed"),
    }


def test_method_return_and_plain_copy_follow_the_type():
    source = "import pkg\na = pkg.Frame()\nb = a.merge(a)\nc = b\nc.append(1)\n"
    assert scan(source) == {(5, "pkg.Frame.append", "confirmed")}


def test_reassignment_to_something_else_forgets_the_type():
    source = "import pkg\nf = pkg.Frame()\nf = []\nf.append(1)\n"
    assert scan(source) == set()


def test_function_scope_does_not_leak():
    source = "import pkg\ndef g():\n    f = pkg.Frame()\nf = []\nf.append(1)\n"
    assert scan(source) == set()


def test_argument_checks_count_the_receiver_as_self():
    source = "import pkg\nf = pkg.Frame()\nf.head()\nf.head(3)\nf.head(n=3)\n"
    assert scan(source) == {(3, "pkg.Frame.head", "possible")}


def test_self_is_never_matched():
    source = "import pkg\nclass Mine:\n    def iteritems(self):\n        return self.iteritems()\n"
    assert scan(source) == set()


def test_distinctive_name_on_unknown_object_is_a_possible_match():
    source = "import pkg\nx = get_it()\nx.iteritems()\nx.append(1)\nx['a'].iteritems()\n"
    assert scan(source) == {(3, "pkg.Frame.iteritems", "possible"), (5, "pkg.Frame.iteritems", "possible")}


def test_possible_match_needs_the_package_imported():
    assert scan("x = get_it()\nx.iteritems()\n") == set()


def test_known_other_type_is_not_a_possible_match():
    source = "import pkg\nr = pkg.Reader()\nr.iteritems()\n"
    assert scan(source) == set()


def test_possible_note_says_why():
    finding = DeprecatedAPIScanner(rules()).scan_python_source("import pkg\nx = f()\nx.iteritems()\n")[0]
    assert finding.certainty == "possible"
    assert "matched by method name only" in finding.note
    assert finding.to_dict()["certainty"] == "possible"


def test_works_for_release_note_rules_without_type_info():
    llm_rules = {"pkg": {"deprecated_symbols": {"pkg.Frame.append": {"replacement": "pkg.concat"}}}}
    found = DeprecatedAPIScanner(llm_rules).scan_python_source("import pkg\nf = pkg.Frame()\nf.append(1)\n")
    assert [(f.line, f.source, f.certainty) for f in found] == [(3, "changelog", "confirmed")]


def test_import_matches_stay_confirmed_and_are_not_double_counted():
    found = DeprecatedAPIScanner(rules()).scan_python_source("import pkg\npkg.Frame.append(x, 1)\n")
    assert [(f.line, f.certainty) for f in found] == [(2, "confirmed")]


@pytest.mark.parametrize(
    "name,expected",
    [("iteritems", True), ("swapaxes", True), ("append", False), ("get", False), ("copy", False),
     ("items", False), ("lookup", True), ("_private", False), ("head", False), ("split", False)],
)
def test_distinctive_names(name, expected):
    assert is_distinctive_name(name) is expected
