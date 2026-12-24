"""Tests for the old-vs-new API comparison (versionpilot/analysis/api_diff.py) with small fake packages.

No network: PyPI's JSON and the package files are served by a fake _http_get.
griffe itself runs for real, in its own process, as it does in use.
"""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
import zipfile

import pytest

from versionpilot.analysis import api_diff
from versionpilot.analysis.deprecated_api_scanner import DeprecatedAPIScanner

pytest.importorskip("griffe")

OLD = {
    "fakepkg/__init__.py": (
        "from fakepkg.core import Frame, helper\n"
        "from fakepkg.util import moved_fn\n"
        "\n"
        "def old_func(a, b=1):\n    return a\n\n"
        "def keep(a, b, c=2):\n    pass\n\n"
        "def _private(x):\n    pass\n\n"
        "def parse_date(x):\n    pass\n\n"
        "class Widget:\n"
        "    def __init__(self, size, color='red'):\n        pass\n"
        "    def draw(self, color='red'):\n        pass\n"
    ),
    "fakepkg/core.py": (
        "class Frame:\n"
        "    def append(self, other, ignore_index=False):\n        pass\n"
        "    def head(self, n=5):\n        pass\n\n"
        "def helper(x):\n    pass\n"
    ),
    "fakepkg/util.py": "def moved_fn(y):\n    pass\n\ndef tool(x):\n    pass\n",
}

NEW = {
    "fakepkg/__init__.py": (
        "from fakepkg.core import Frame\n"
        "from fakepkg.newplace import moved_fn\n"
        "\n"
        "def keep(a, c=3, *, b):\n    pass\n\n"
        "def _private(x, y):\n    pass\n\n"
        "def parse_dates(x):\n    pass\n\n"
        "class Widget:\n"
        "    def __init__(self, size, *, color='red'):\n        pass\n"
        "    def draw(self):\n        pass\n"
    ),
    "fakepkg/core.py": (
        "class Frame:\n"
        "    def head(self, n=10):\n        pass\n\n"
        "def helper(x, y):\n    pass\n"
    ),
    "fakepkg/util.py": "from fakepkg.newplace import moved_fn\n\ndef tool(x):\n    pass\n",
    "fakepkg/newplace.py": "def moved_fn(y):\n    pass\n",
}


def make_wheel(files: dict[str, str], extra: dict[str, bytes] | None = None, top_level: str = "fakepkg") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
        for name, data in (extra or {}).items():
            archive.writestr(name, data)
        archive.writestr("fakepkg-1.0.dist-info/top_level.txt", top_level + "\n")
    return buffer.getvalue()


def make_sdist(files: dict[str, str], root: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, text in files.items():
            data = text.encode("utf-8")
            info = tarfile.TarInfo(f"{root}/{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class FakePyPI:
    """Serves PyPI's per-version JSON and the files it points at; records every URL asked for."""

    def __init__(self) -> None:
        self.releases: dict[str, tuple[str, bytes, str]] = {}
        self.calls: list[str] = []

    def add(self, version: str, data: bytes, filename: str | None = None, packagetype: str = "bdist_wheel",
            sha256: str | None = None, url: str | None = None) -> None:
        filename = filename or f"fakepkg-{version}-py3-none-any.whl"
        self.releases[version] = (filename, data, packagetype)
        self._sha = getattr(self, "_sha", {})
        self._sha[version] = sha256 or hashlib.sha256(data).hexdigest()
        self._url = getattr(self, "_url", {})
        self._url[version] = url or f"https://files.pythonhosted.org/packages/xx/{filename}"

    def __call__(self, url: str, *, max_bytes: int, timeout_seconds: int = 20) -> bytes:
        self.calls.append(url)
        for version, (filename, data, packagetype) in self.releases.items():
            if url == f"https://pypi.org/pypi/fakepkg/{version}/json":
                return json.dumps(
                    {
                        "urls": [
                            {
                                "filename": filename,
                                "packagetype": packagetype,
                                "url": self._url[version],
                                "size": len(data),
                                "digests": {"sha256": self._sha[version]},
                            }
                        ]
                    }
                ).encode()
            if url == self._url[version]:
                return data
        raise OSError(f"unexpected URL {url}")


@pytest.fixture
def pypi(monkeypatch, tmp_path):
    monkeypatch.setenv("VERSIONPILOT_API_DIFF", "1")
    monkeypatch.setenv("VERSIONPILOT_CACHE_DIR", str(tmp_path / "cache"))
    fake = FakePyPI()
    fake.add("1.0", make_wheel(OLD))
    fake.add("2.0", make_wheel(NEW))
    monkeypatch.setattr(api_diff, "_http_get", fake)
    return fake


def by_symbol(result: dict) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for change in result["changes"]:
        grouped.setdefault(change["symbol"], []).append(change)
    return grouped


# ----------------------------------------------------------------------
# The comparison itself
# ----------------------------------------------------------------------


def test_finds_removed_renamed_and_changed_apis(pypi):
    result = api_diff.compare_package_versions("fakepkg", "1.0", "2.0")
    assert result["status"] == "ok", result["reason"]
    assert result["source"] == "api_diff"
    changes = by_symbol(result)

    assert changes["fakepkg.old_func"][0]["kind"] == "OBJECT_REMOVED"
    renamed = changes["fakepkg.parse_date"][0]
    assert renamed["replacement"] == "fakepkg.parse_dates"
    assert renamed["hint"] == "renamed"

    append = changes["fakepkg.core.Frame.append"][0]
    assert "fakepkg.Frame.append" in append["public_paths"]

    keep_checks = {c["call_check"]["check"] for c in changes["fakepkg.keep"]}
    assert {"keyword_only_now", "default_changed"} <= keep_checks
    helper = [c for c in changes["fakepkg.core.helper"] if c.get("call_check")][0]
    assert helper["call_check"]["check"] == "now_required"
    draw = changes["fakepkg.Widget.draw"][0]["call_check"]
    assert draw == {"param": "color", "position": 1, "check": "removed"}
    # __init__ changes are reported on the class, the name callers use.
    init = changes["fakepkg.Widget"][0]["call_check"]
    assert init["check"] == "keyword_only_now" and init["position"] == 1


def test_moved_but_still_importable_and_private_names_are_not_flagged(pypi):
    result = api_diff.compare_package_versions("fakepkg", "1.0", "2.0")
    symbols = set(by_symbol(result))
    assert "fakepkg.moved_fn" not in symbols
    assert "fakepkg.util.moved_fn" not in symbols
    assert not any("_private" in s for s in symbols)


def test_removed_import_location_points_to_where_it_is_now(pypi):
    result = api_diff.compare_package_versions("fakepkg", "1.0", "2.0")
    alias = by_symbol(result)["fakepkg.helper"][0]
    assert alias["kind"] == "OBJECT_REMOVED"
    assert alias["replacement"] == "fakepkg.core.helper"


def test_rules_are_in_the_scanner_schema_and_marked_api_diff(pypi):
    result = api_diff.compare_package_versions("fakepkg", "1.0", "2.0")
    symbols = result["rules"]["fakepkg"]["deprecated_symbols"]
    assert symbols["fakepkg.old_func"]["source"] == "api_diff"
    assert symbols["fakepkg.old_func"]["severity"] == "high"
    assert "comparing the code of 1.0 and 2.0" in symbols["fakepkg.old_func"]["note"]
    assert symbols["fakepkg.parse_date"]["replacement"] == "fakepkg.parse_dates"
    assert "fakepkg.Frame.append" in symbols
    assert symbols["fakepkg.keep"]["call_checks"]
    # A path that was removed is not also given argument checks.
    assert "call_checks" not in symbols["fakepkg.helper"]


def test_end_to_end_scan_flags_only_lines_that_break(pypi):
    result = api_diff.compare_package_versions("fakepkg", "1.0", "2.0")
    source = (
        "import fakepkg\n"
        "from fakepkg.core import helper\n"
        "fakepkg.old_func(1)\n"            # 3: removed
        "fakepkg.keep(1, 2)\n"             # 4: b passed by position, now keyword-only
        "fakepkg.keep(1, b=2, c=5)\n"      # 5: fine
        "helper(1)\n"                      # 6: y now required
        "helper(1, y=2)\n"                 # 7: fine
        "fakepkg.Widget(3)\n"              # 8: fine
        "fakepkg.Widget(3, 'blue')\n"      # 9: color now keyword-only
        "fakepkg.Frame.append\n"           # 10: removed method
    )
    findings = DeprecatedAPIScanner(result["rules"]).scan_python_source(source, "app.py")
    lines = sorted({f.line for f in findings})
    assert lines == [3, 4, 6, 9, 10]
    assert all(f.source == "api_diff" for f in findings)
    keep = [f for f in findings if f.line == 4][0]
    assert "must now be passed by name" in keep.note


def test_saved_comparison_is_reused(pypi, monkeypatch):
    first = api_diff.compare_package_versions("fakepkg", "1.0", "2.0")

    def no_worker(request, timeout):
        raise AssertionError("worker should not run again")

    monkeypatch.setattr(api_diff, "run_worker", no_worker)
    monkeypatch.setattr(api_diff, "_http_get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no download")))
    second = api_diff.compare_package_versions("fakepkg", "1.0", "2.0")
    assert second["changes"] == first["changes"]


def test_source_archive_with_src_layout(monkeypatch, tmp_path):
    monkeypatch.setenv("VERSIONPILOT_API_DIFF", "1")
    fake = FakePyPI()
    fake.add("1.0", make_sdist({f"src/{k}": v for k, v in OLD.items()} | {"setup.py": "raise SystemExit"}, "fakepkg-1.0"),
             filename="fakepkg-1.0.tar.gz", packagetype="sdist")
    fake.add("2.0", make_wheel(NEW))
    monkeypatch.setattr(api_diff, "_http_get", fake)
    result = api_diff.compare_package_versions("fakepkg", "1.0", "2.0", cache_dir=tmp_path / "c")
    assert result["status"] == "ok", result["reason"]
    assert result["modules"] == ["fakepkg"]
    assert "fakepkg.old_func" in by_symbol(result)


# ----------------------------------------------------------------------
# Compiled modules
# ----------------------------------------------------------------------


def test_compiled_module_without_stub_makes_the_result_partial(monkeypatch, tmp_path):
    monkeypatch.setenv("VERSIONPILOT_API_DIFF", "1")
    so = {"fakepkg/fast.cpython-312-x86_64-linux-gnu.so": b"\x7fELF not really"}
    fake = FakePyPI()
    fake.add("1.0", make_wheel(OLD, so))
    fake.add("2.0", make_wheel(NEW, so))
    monkeypatch.setattr(api_diff, "_http_get", fake)
    result = api_diff.compare_package_versions("fakepkg", "1.0", "2.0", cache_dir=tmp_path / "c")
    assert result["status"] == "partial"
    assert result["compiled_modules"] == ["fakepkg.fast"]
    assert "fakepkg.fast" in result["reason"]
    assert "fakepkg.old_func" in by_symbol(result)


def test_compiled_module_with_stub_is_read_statically(monkeypatch, tmp_path):
    monkeypatch.setenv("VERSIONPILOT_API_DIFF", "1")
    fake = FakePyPI()
    fake.add("1.0", make_wheel(OLD, {
        "fakepkg/fast.cpython-312-x86_64-linux-gnu.so": b"x",
        "fakepkg/fast.pyi": b"def speedy(a: int, b: int = 1) -> int: ...\n",
    }))
    fake.add("2.0", make_wheel(NEW, {
        "fakepkg/fast.cpython-312-x86_64-linux-gnu.so": b"x",
        "fakepkg/fast.pyi": b"def speedy(a: int) -> int: ...\n",
    }))
    monkeypatch.setattr(api_diff, "_http_get", fake)
    result = api_diff.compare_package_versions("fakepkg", "1.0", "2.0", cache_dir=tmp_path / "c")
    assert result["status"] == "ok"
    assert result["compiled_modules"] == []
    speedy = by_symbol(result)["fakepkg.fast.speedy"][0]
    assert speedy["call_check"]["check"] == "removed"


# ----------------------------------------------------------------------
# Statuses and safety checks
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "old,new,reason",
    [(None, "2.0", "no versions"), ("2.0", "2.0", "not newer"), ("2.0", "1.0", "not newer"), ("x!y", "2.0", "could not be read")],
)
def test_skipped_when_there_is_nothing_to_compare(monkeypatch, old, new, reason):
    monkeypatch.setenv("VERSIONPILOT_API_DIFF", "1")
    result = api_diff.compare_package_versions("fakepkg", old, new)
    assert result["status"] == "skipped"
    assert reason in result["reason"]


def test_turned_off_by_setting():
    result = api_diff.compare_package_versions("fakepkg", "1.0", "2.0")
    assert result["status"] == "skipped"
    assert "VERSIONPILOT_API_DIFF" in result["reason"]


def test_unavailable_without_griffe(monkeypatch):
    monkeypatch.setenv("VERSIONPILOT_API_DIFF", "1")
    monkeypatch.setattr(api_diff, "griffe_available", lambda: False)
    result = api_diff.compare_package_versions("fakepkg", "1.0", "2.0")
    assert result["status"] == "unavailable"
    assert "versionpilot[api-diff]" in result["reason"]


def test_checksum_mismatch_is_an_error(pypi):
    pypi._sha["2.0"] = "0" * 64
    result = api_diff.compare_package_versions("fakepkg", "1.0", "2.0")
    assert result["status"] == "error"
    assert "checksum" in result["reason"]


def test_file_on_another_host_is_refused(pypi):
    pypi._url["2.0"] = "https://evil.example.com/fakepkg-2.0-py3-none-any.whl"
    result = api_diff.compare_package_versions("fakepkg", "1.0", "2.0")
    assert result["status"] == "error"
    assert "files.pythonhosted.org" in result["reason"]


def test_too_large_file_is_refused(pypi, monkeypatch):
    monkeypatch.setattr(api_diff, "MAX_ARCHIVE_BYTES", 10)
    result = api_diff.compare_package_versions("fakepkg", "1.0", "2.0")
    assert result["status"] == "error"
    assert "over the limit" in result["reason"]


def test_unsafe_archive_paths_are_never_unpacked(tmp_path):
    wheel = make_wheel(OLD, {"../escape.py": b"x = 1", "/abs.py": b"y = 2", "fakepkg/ok.py": b"z = 3"})
    api_diff._unpack(wheel, "fakepkg-1.0-py3-none-any.whl", tmp_path / "out")
    assert (tmp_path / "out" / "fakepkg" / "ok.py").exists()
    assert not (tmp_path / "escape.py").exists()
    assert not list((tmp_path / "out").rglob("abs.py"))


def test_unpack_limits_total_size(tmp_path, monkeypatch):
    monkeypatch.setattr(api_diff, "MAX_UNPACKED_BYTES", 50)
    with pytest.raises(api_diff.ApiDiffError, match="too large"):
        api_diff._unpack(make_wheel(OLD), "fakepkg-1.0-py3-none-any.whl", tmp_path / "out")


def test_tar_links_are_skipped(tmp_path):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        link = tarfile.TarInfo("pkg-1.0/fakepkg/link.py")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        archive.addfile(link)
    api_diff._unpack(buffer.getvalue(), "pkg-1.0.tar.gz", tmp_path / "out")
    assert not list((tmp_path / "out").rglob("link.py"))


def test_worker_timeout_becomes_an_error(pypi, monkeypatch):
    def slow(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="python", timeout=1)

    monkeypatch.setattr(api_diff.subprocess, "run", slow)
    result = api_diff.compare_package_versions("fakepkg", "1.0", "2.0")
    assert result["status"] == "error"
    assert "longer than" in result["reason"]


def test_picks_pure_wheel_then_this_platform_then_sdist():
    files = [
        {"filename": "p-1.0.tar.gz", "packagetype": "sdist"},
        {"filename": "p-1.0-cp99-cp99-weird_platform.whl", "packagetype": "bdist_wheel"},
        {"filename": "p-1.0-py3-none-any.whl", "packagetype": "bdist_wheel"},
    ]
    assert api_diff._pick_file(files)["filename"] == "p-1.0-py3-none-any.whl"
    assert api_diff._pick_file(files[:2])["filename"].endswith("weird_platform.whl")
    assert api_diff._pick_file(files[:1])["filename"] == "p-1.0.tar.gz"
    assert api_diff._pick_file([]) is None


# ----------------------------------------------------------------------
# Turning changes into rules and merging with the release-note rules
# ----------------------------------------------------------------------


def test_merge_keeps_llm_replacement_and_marks_both_sources():
    llm = {"pkg": {"deprecated_symbols": {
        "pkg.old": {"replacement": "pkg.new", "severity": "medium", "note": "removed in 2.0"},
        "pkg.only_notes": {"replacement": "", "severity": "low", "note": ""},
    }}}
    api = {"pkg": {"deprecated_symbols": {
        "pkg.old": {"replacement": "", "severity": "high", "note": "pkg.old no longer exists", "source": "api_diff"},
        "pkg.only_code": {"replacement": "", "severity": "high", "note": "gone", "source": "api_diff"},
    }}}
    merged = api_diff.merge_rules(llm, api)["pkg"]["deprecated_symbols"]
    assert merged["pkg.old"] == {
        "replacement": "pkg.new", "severity": "high", "note": "removed in 2.0", "source": "changelog+api_diff",
    }
    assert merged["pkg.only_notes"]["source"] == "changelog"
    assert merged["pkg.only_code"]["source"] == "api_diff"


def test_merge_with_one_side_empty():
    api = {"pkg": {"deprecated_symbols": {"pkg.x": {"note": "n", "source": "api_diff"}}}}
    assert api_diff.merge_rules({}, api) == api
    assert api_diff.merge_rules(None, None) == {}


def test_merged_rule_drops_call_checks_and_matches_every_use():
    llm = {"pkg": {"deprecated_symbols": {"pkg.f": {"replacement": "pkg.g", "note": "f is deprecated"}}}}
    api = {"pkg": {"deprecated_symbols": {"pkg.f": {
        "source": "api_diff", "severity": "low", "note": "", "replacement": "",
        "call_checks": [{"check": "default_changed", "param": "x", "position": 0}],
    }}}}
    merged = api_diff.merge_rules(llm, api)
    assert "call_checks" not in merged["pkg"]["deprecated_symbols"]["pkg.f"]
    findings = DeprecatedAPIScanner(merged).scan_python_source("import pkg\npkg.f(1)\n")
    assert [(f.line, f.source) for f in findings] == [(2, "changelog+api_diff")]


def test_changes_to_rules_groups_argument_checks_on_one_symbol():
    changes = [
        {"kind": "PARAMETER_REMOVED", "severity": "high", "symbol": "p.f", "public_paths": ["p.f"],
         "description": "p.f: argument 'a' was removed", "call_check": {"check": "removed", "param": "a", "position": 0}},
        {"kind": "PARAMETER_CHANGED_DEFAULT", "severity": "low", "symbol": "p.f", "public_paths": ["p.f"],
         "description": "p.f: default", "call_check": {"check": "default_changed", "param": "b", "position": 1}},
    ]
    rule = api_diff.changes_to_rules("p", changes, "1", "2")["p"]["deprecated_symbols"]["p.f"]
    assert rule["severity"] == "high"
    assert [c["check"] for c in rule["call_checks"]] == ["removed", "default_changed"]
    assert rule["source"] == "api_diff"


def test_type_info_lets_the_scan_follow_returned_objects(monkeypatch, tmp_path):
    monkeypatch.setenv("VERSIONPILOT_API_DIFF", "1")
    old = dict(OLD)
    old["fakepkg/io.py"] = (
        "from fakepkg.core import Frame\n\n"
        "class Reader:\n    def close(self):\n        pass\n\n"
        "def load(path) -> Frame:\n    return Frame()\n\n"
        "def read(path) -> 'Frame | Reader':\n    return Frame()\n"
    )
    new = dict(NEW)
    new["fakepkg/io.py"] = old["fakepkg/io.py"]
    fake = FakePyPI()
    fake.add("1.0", make_wheel(old))
    fake.add("2.0", make_wheel(new))
    monkeypatch.setattr(api_diff, "_http_get", fake)
    result = api_diff.compare_package_versions("fakepkg", "1.0", "2.0", cache_dir=tmp_path / "c")
    info = result["rules"]["fakepkg"]["type_info"]
    assert info["return_types"]["fakepkg.io.load"] == ["fakepkg.core.Frame"]
    assert "fakepkg.Frame" in info["classes"]["fakepkg.core.Frame"]["paths"]
    source = (
        "from fakepkg.io import load, read\n"
        "f = load('x')\n"
        "f.append(1)\n"           # 3: removed method, type from the return annotation
        "g = read('x')\n"
        "g.append(1)\n"           # 5: Frame | Reader, only Frame has append
        "h = something()\n"
        "h.append(1)\n"           # 7: unknown object, common name: not flagged
    )
    findings = DeprecatedAPIScanner(result["rules"]).scan_python_source(source)
    assert sorted((f.line, f.certainty) for f in findings) == [(3, "confirmed"), (5, "confirmed")]
