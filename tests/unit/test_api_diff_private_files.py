"""Argument changes on functions and classes written in a private file but imported from a public place.

No network: the fake PyPI from test_api_diff serves two versions of a small
package, and griffe runs for real in its own process.
"""
from __future__ import annotations

import pytest

from versionpilot.analysis import api_diff
from versionpilot.analysis.deprecated_api_scanner import DeprecatedAPIScanner

pytest.importorskip("griffe")
from tests.unit.test_api_diff import FakePyPI, by_symbol, make_wheel  # noqa: E402

OLD = {
    "fakepkg/__init__.py": (
        "from ._impl import read, Table, _hidden, tidy as clean\n"
        "from ._star import *\n"
        "from ._old import moved_fn\n"
    ),
    # Lists only "read", so "inner_only" is not offered here.
    "fakepkg/sub.py": "from ._impl import read, inner_only\n__all__ = ['read']\n",
    "fakepkg/_star.py": "def starred(a, b):\n    pass\n",
    "fakepkg/_old.py": "def moved_fn(x):\n    pass\n",
    "fakepkg/_impl.py": (
        "def read(path, size=1):\n    pass\n"
        "def tidy(x, deep=False):\n    pass\n"
        "def _hidden(a, b):\n    pass\n"
        "def inner_only(a, b):\n    pass\n"
        "def never_offered(a, b):\n    pass\n"
        "class _Base:\n"
        "    def shared(self, a, b=1):\n        pass\n"
        "class Table(_Base):\n"
        "    def __init__(self, rows, color=None):\n        pass\n"
        "    def append(self, row):\n        pass\n"
        "    def _private(self, x):\n        pass\n"
    ),
}

# The private file also moves, as it often does between big versions.
NEW = {
    "fakepkg/__init__.py": (
        "from ._new.impl import read, Table, _hidden, tidy as clean\n"
        "from ._star import *\n"
    ),
    "fakepkg/sub.py": "from ._new.impl import read, inner_only\n__all__ = ['read']\n",
    "fakepkg/_star.py": "def starred(a):\n    pass\n",
    "fakepkg/_old.py": "def moved_fn(x):\n    pass\n",
    "fakepkg/_new/__init__.py": "",
    "fakepkg/_new/impl.py": (
        "def read(path):\n    pass\n"
        "def tidy(x):\n    pass\n"
        "def _hidden(a):\n    pass\n"
        "def inner_only(a):\n    pass\n"
        "def never_offered(a):\n    pass\n"
        "class _Base:\n"
        "    def shared(self, a):\n        pass\n"
        "class Table(_Base):\n"
        "    def __init__(self, rows, *, color=None):\n        pass\n"
        "    def _private(self):\n        pass\n"
    ),
}


def compare(monkeypatch, tmp_path, old: dict[str, str], new: dict[str, str]) -> dict:
    monkeypatch.setenv("VERSIONPILOT_API_DIFF", "1")
    fake = FakePyPI()
    fake.add("1.0", make_wheel(old))
    fake.add("2.0", make_wheel(new))
    monkeypatch.setattr(api_diff, "_http_get", fake)
    result = api_diff.compare_package_versions("fakepkg", "1.0", "2.0", cache_dir=tmp_path / "c")
    assert result["status"] == "ok", result["reason"]
    return result


@pytest.fixture
def compared(monkeypatch, tmp_path):
    return compare(monkeypatch, tmp_path, OLD, NEW)


def test_argument_change_is_reported_under_every_public_name(compared):
    change = by_symbol(compared)["fakepkg.read"][0]
    assert change["public_paths"] == ["fakepkg.read", "fakepkg.sub.read"]
    assert change["call_check"] == {"param": "size", "position": 1, "check": "removed"}
    assert "call_checks" in compared["rules"]["fakepkg"]["deprecated_symbols"]["fakepkg.sub.read"]


def test_renamed_import_and_star_import_are_followed(compared):
    symbols = by_symbol(compared)
    assert symbols["fakepkg.clean"][0]["call_check"]["param"] == "deep"
    assert symbols["fakepkg.starred"][0]["call_check"]["param"] == "b"


def test_class_from_a_private_file(compared):
    symbols = by_symbol(compared)
    assert symbols["fakepkg.Table"][0]["call_check"]["check"] == "keyword_only_now"
    # A method from a private parent is named as the class users know.
    assert symbols["fakepkg.Table.shared"][0]["call_check"]["param"] == "b"
    # Only changed arguments are reported here, not removed methods or parents.
    assert "fakepkg.Table.append" not in symbols
    assert not any("lost a parent" in line for line in api_diff.change_lines(compared))


def test_private_names_are_never_reported(compared):
    symbols = set(by_symbol(compared))
    assert not any(part.startswith("_") for s in symbols for part in s.split("."))
    assert not any(name in s for s in symbols for name in ("inner_only", "never_offered", "hidden"))


def test_a_private_file_is_never_the_suggested_replacement(compared):
    change = by_symbol(compared)["fakepkg.moved_fn"][0]
    assert change["kind"] == "OBJECT_REMOVED"
    assert "replacement" not in change
    assert "_old" not in str(compared["rules"])


def test_removed_import_points_to_another_public_name(monkeypatch, tmp_path):
    old = {
        "fakepkg/__init__.py": "from ._impl import read\nfrom . import io\n",
        "fakepkg/io.py": "from ._impl import read\n",
        "fakepkg/_impl.py": "def read(path):\n    pass\n",
    }
    new = {**old, "fakepkg/__init__.py": "from . import io\n"}
    change = by_symbol(compare(monkeypatch, tmp_path, old, new))["fakepkg.read"][0]
    assert change["replacement"] == "fakepkg.io.read"


def test_function_that_moved_into_a_private_file(monkeypatch, tmp_path):
    old = {
        "fakepkg/__init__.py": "from .impl import read\n",
        "fakepkg/impl.py": "def read(path, size=1):\n    pass\n",
    }
    new = {
        "fakepkg/__init__.py": "from ._impl import read\n",
        "fakepkg/_impl.py": "def read(path):\n    pass\n",
    }
    symbols = by_symbol(compare(monkeypatch, tmp_path, old, new))
    assert symbols["fakepkg.read"][0]["call_check"]["param"] == "size"


def test_many_argument_changes_never_push_out_a_removed_name(monkeypatch, tmp_path):
    from versionpilot.analysis import _api_diff_worker as worker

    for version, files in (("old", OLD), ("new", NEW)):
        for name, text in files.items():
            path = tmp_path / version / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    monkeypatch.setattr(worker, "MAX_CHANGES", 2)
    roots = [worker._load("fakepkg", [str(tmp_path / v)], False) for v in ("old", "new")]
    changes = worker._compare_module(*roots)
    assert [c["symbol"] for c in changes] == ["fakepkg.moved_fn", "fakepkg.read"]


def test_scan_flags_only_the_calls_that_break(compared):
    source = (
        "import fakepkg\n"
        "from fakepkg.sub import read\n"
        "read('a')\n"                       # 3: fine
        "read('a', size=2)\n"               # 4: size was removed
        "fakepkg.read('a', 2)\n"            # 5: the same, by position
        "t = fakepkg.Table([1])\n"          # 6: fine
        "fakepkg.Table([1], 'red')\n"       # 7: color is keyword-only now
        "t.shared(1)\n"                     # 8: fine
        "t.shared(1, b=2)\n"                # 9: b was removed
    )
    findings = DeprecatedAPIScanner(compared["rules"]).scan_python_source(source, "app.py")
    assert sorted({f.line for f in findings}) == [4, 5, 7, 9]
