"""Imported names followed to every use, and the rules that were too loud in the benchmark.

No network: the API comparison tests use the fake PyPI from test_api_diff,
with griffe running for real in its own process.
"""
from __future__ import annotations

import pytest

from versionpilot.analysis import api_diff
from versionpilot.analysis.deprecated_api_scanner import DeprecatedAPIScanner


def scan(source: str, symbols: dict) -> set[tuple[int, str, str]]:
    rules = {"pkg": {"deprecated_symbols": symbols}}
    return {(f.line, f.symbol, f.certainty) for f in DeprecatedAPIScanner(rules).scan_python_source(source)}


# ----------------------------------------------------------------------
# Imported names
# ----------------------------------------------------------------------

REMOVED = {"pkg.enc.force_text": {"severity": "high"}}


def test_imported_name_is_flagged_at_each_use():
    source = (
        "from pkg.enc import force_text\n"   # 1
        "x = force_text('a')\n"               # 2: call
        "@force_text\n"                       # 3: decorator
        "def f():\n"
        "    pass\n"
        "class C(force_text):\n"              # 6: subclassing
        "    pass\n"
        "ok = isinstance(x, force_text)\n"    # 8: passed as a value
        "y = force_text.attr\n"               # 9: attribute access
    )
    lines = sorted(line for line, _, _ in scan(source, REMOVED))
    assert lines == [1, 2, 3, 6, 8, 9]


def test_aliased_import_and_module_alias_are_followed():
    source = (
        "from pkg.enc import force_text as ft\n"
        "ft('a')\n"
        "import pkg.enc as e\n"
        "handler = e\n"
    )
    found = scan(source, {"pkg.enc.force_text": {}, "pkg.enc": {}})
    assert (2, "pkg.enc.force_text", "confirmed") in found
    assert (4, "pkg.enc", "confirmed") in found


def test_one_finding_per_line_even_with_several_uses():
    source = "from pkg.enc import force_text\nforce_text(force_text('a'))\n"
    assert sorted(line for line, _, _ in scan(source, REMOVED)) == [1, 2]


def test_name_the_file_rebinds_is_not_followed():
    source = (
        "from pkg.enc import force_text\n"
        "def g(force_text):\n"
        "    return force_text(1)\n"
    )
    assert sorted(line for line, _, _ in scan(source, REMOVED)) == [1]


def test_plain_package_import_is_not_followed_as_a_bare_name():
    source = "import pkg\nhandler = pkg\npkg.enc.force_text('a')\n"
    found = scan(source, {"pkg": {}, "pkg.enc.force_text": {}})
    assert 2 not in {line for line, symbol, _ in found if symbol == "pkg"}
    assert (3, "pkg.enc.force_text", "confirmed") in found


def test_relative_import_is_the_projects_own_module():
    source = "from .pkg import validator\nvalidator(1)\n"
    assert scan(source, {"pkg.validator": {}}) == set()


# ----------------------------------------------------------------------
# Changed defaults
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "old, new, matters",
    [
        ("False", "lib.no_default", False),
        ("None", "...", False),
        ("NO_ARG", "_NoArg.NO_ARG", False),
        ("attributes.PASSIVE_OFF", "PassiveFlag.PASSIVE_OFF", False),
        ("util.EMPTY_DICT", "None", False),
        ("''", "None", False),
        ("True", "None", False),
        ("None", "'both'", False),
        ("lib.no_default", "False", True),
        ("False", "True", True),
        ("'evaluate'", "'auto'", True),
        ("5", "10", True),
        (None, None, True),
    ],
)
def test_default_change_matters(old, new, matters):
    assert api_diff.default_change_matters(old, new) is matters


def test_placeholder_default_gives_no_rule():
    changes = [
        {"kind": "PARAMETER_CHANGED_DEFAULT", "severity": "low", "symbol": "p.read", "public_paths": ["p.read"],
         "description": "p.read: default", "call_check": {"check": "default_changed", "param": "verbose",
                                                          "position": 1, "old_default": "False",
                                                          "new_default": "lib.no_default"}},
    ]
    assert api_diff.changes_to_rules("p", changes, "1", "2") == {}


def test_changed_default_is_only_a_possible_finding():
    symbols = {
        "pkg.read": {
            "severity": "low",
            "call_checks": [{"check": "default_changed", "param": "n", "position": 1, "severity": "low",
                             "old_default": "5", "new_default": "10"}],
        },
    }
    source = "from pkg import read\nread('a')\nread('a', 3)\n"
    assert scan(source, symbols) == {(2, "pkg.read", "possible")}


def test_a_real_break_on_the_same_call_stays_confirmed():
    symbols = {
        "pkg.read": {
            "severity": "high",
            "call_checks": [
                {"check": "default_changed", "param": "n", "position": 1, "severity": "low",
                 "old_default": "5", "new_default": "10"},
                {"check": "removed", "param": "mode", "position": None, "severity": "high"},
            ],
        },
    }
    source = "from pkg import read\nread('a', mode='x')\n"
    assert scan(source, symbols) == {(2, "pkg.read", "confirmed")}


# ----------------------------------------------------------------------
# The API comparison: moved names and lost parent classes
# ----------------------------------------------------------------------

griffe = pytest.importorskip("griffe")
from tests.unit.test_api_diff import FakePyPI, make_wheel  # noqa: E402

OLD = {
    "fakepkg/__init__.py": (
        "from fakepkg.core.numeric import total, gone_fn\nfrom fakepkg.things import Thing, Base\n"
        "from fakepkg.tools import old_tool\nfrom fakepkg.mail import Email\n"
    ),
    "fakepkg/tools.py": "def old_tool(x):\n    pass\n\ndef keep(x):\n    pass\n",
    "fakepkg/mail.py": "class Email:\n    pass\n",
    "fakepkg/core/__init__.py": "",
    "fakepkg/core/numeric.py": "def total(x):\n    pass\n\ndef gone_fn(x):\n    pass\n",
    "fakepkg/things.py": (
        "class Base:\n"
        "    def legacy(self):\n        pass\n"
        "    def shared(self):\n        pass\n\n"
        "class Thing(Base):\n"
        "    def __init__(self, x, y=1):\n        pass\n"
    ),
}

NEW = {
    "fakepkg/__init__.py": (
        "from fakepkg._core.numeric import total\nfrom fakepkg.things import Thing\n"
        "from fakepkg.deprecated.tools import old_tool\nfrom fakepkg.mail import *\n"
        "__all__ = ['total', 'Thing', 'old_tool', 'Email']\n"
    ),
    # Like pydantic 2: deprecated helpers re-exported from a "deprecated" package.
    "fakepkg/deprecated/__init__.py": "",
    "fakepkg/deprecated/tools.py": "def old_tool(x):\n    pass\n",
    "fakepkg/tools.py": "def keep(x):\n    pass\n",
    # Like pydantic 2's EmailStr: defined under TYPE_CHECKING, exported by a wildcard.
    "fakepkg/mail.py": (
        "from typing import TYPE_CHECKING\n__all__ = ['Email']\n"
        "if TYPE_CHECKING:\n    Email = str\nelse:\n    class Email:\n        pass\n"
    ),
    "fakepkg/_core/__init__.py": "",
    "fakepkg/_core/numeric.py": "def total(x):\n    pass\n",
    # Like numpy 2's numpy/core: the old module only forwards names.
    "fakepkg/core/__init__.py": "",
    "fakepkg/core/numeric.py": (
        "def __getattr__(name):\n"
        "    import fakepkg._core.numeric as real\n"
        "    return getattr(real, name)\n"
    ),
    "fakepkg/things.py": (
        "class Thing:\n"
        "    def __init__(self, x):\n        pass\n"
        "    def shared(self):\n        pass\n"
    ),
}


@pytest.fixture
def compared(monkeypatch, tmp_path):
    monkeypatch.setenv("VERSIONPILOT_API_DIFF", "1")
    fake = FakePyPI()
    fake.add("1.0", make_wheel(OLD))
    fake.add("2.0", make_wheel(NEW))
    monkeypatch.setattr(api_diff, "_http_get", fake)
    return api_diff.compare_package_versions("fakepkg", "1.0", "2.0", cache_dir=tmp_path / "c")


def test_moved_name_that_still_resolves_is_not_removed(compared):
    symbols = compared["rules"]["fakepkg"]["deprecated_symbols"]
    assert "fakepkg.total" not in symbols
    assert symbols["fakepkg.gone_fn"]["kind"] == "object_removed"
    assert symbols["fakepkg.gone_fn"]["severity"] == "high"


def test_name_reexported_from_a_deprecated_module_is_a_low_deprecation(compared):
    rule = compared["rules"]["fakepkg"]["deprecated_symbols"]["fakepkg.old_tool"]
    assert rule["kind"] == "moved_still_importable"
    assert rule["severity"] == "low"


def test_name_listed_in_all_is_not_removed(compared):
    assert "fakepkg.Email" not in compared["rules"]["fakepkg"]["deprecated_symbols"]


def test_name_served_by_module_getattr_is_a_low_deprecation(compared):
    rule = compared["rules"]["fakepkg"]["deprecated_symbols"]["fakepkg.core.numeric.total"]
    assert rule["kind"] == "moved_still_importable"
    assert rule["severity"] == "low"


def test_lost_parent_class_flags_only_what_depended_on_it(compared):
    rules = compared["rules"]
    symbols = rules["fakepkg"]["deprecated_symbols"]
    # Losing a parent class is no longer a rule on every use of the class,
    # and the class's argument checks still run.
    assert "call_checks" in symbols["fakepkg.Thing"]
    assert symbols["fakepkg.Thing.legacy"]["method"] is True
    assert "fakepkg.Thing.shared" not in symbols
    source = (
        "from fakepkg import Thing\n"
        "a = Thing(1)\n"           # 2: fine
        "b = Thing(1, y=2)\n"      # 3: y was removed
        "a.legacy()\n"             # 4: came from the lost parent
        "a.shared()\n"             # 5: Thing still has it
        "isinstance(a, Thing)\n"   # 6: fine
    )
    findings = DeprecatedAPIScanner(rules).scan_python_source(source)
    assert sorted((f.line, f.symbol) for f in findings) == [(3, "fakepkg.Thing"), (4, "fakepkg.Thing.legacy")]
    assert any("parent" in line for line in api_diff.change_lines(compared))
