import unittest
from pathlib import Path

from versionpilot.analysis.deprecated_api_scanner import DeprecatedAPIScanner

_FLASK_RULES = {
    "flask": {
        "deprecated_symbols": {
            "flask.ext": {
                "replacement": "Use extension packages directly (for example flask_sqlalchemy)",
                "severity": "high",
                "note": "flask.ext style imports were removed in modern Flask",
            }
        }
    }
}


class TestDeprecatedApiScanner(unittest.TestCase):
    def test_scan_python_source_detects_flask_ext_usage(self) -> None:
        source = """
from flask.ext import sqlalchemy

app = object()
"""
        scanner = DeprecatedAPIScanner(rules=_FLASK_RULES)
        findings = scanner.scan_python_source(source, file_path="sample.py")

        self.assertEqual(len(findings), 1)
        finding = findings[0]
        self.assertEqual(finding.package, "flask")
        self.assertEqual(finding.symbol, "flask.ext")
        self.assertEqual(finding.file_path, "sample.py")
        self.assertEqual(finding.severity, "high")
        self.assertTrue(finding.replacement)



_OLD_FUNC_RULES = {
    "pkg": {
        "deprecated_symbols": {
            "pkg.mod.old_func": {"replacement": "pkg.mod.new_func", "severity": "medium"}
        }
    }
}


class TestScannerFolderWalkAndImports(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile
        from pathlib import Path

        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, relative: str, data: bytes) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def test_from_import_of_module_flags_attribute_calls(self) -> None:
        source = "from pkg import mod\nfrom pkg import mod as m\n\nmod.old_func()\nm.old_func(1)\nmod.other()\n"
        findings = DeprecatedAPIScanner(rules=_OLD_FUNC_RULES).scan_python_source(source)
        self.assertEqual([f.line for f in findings], [4, 5])
        self.assertTrue(all(f.symbol == "pkg.mod.old_func" for f in findings))

    def test_relative_and_star_imports_are_not_bound(self) -> None:
        source = "from . import mod\nfrom pkg import *\nmod.old_func()\n"
        findings = DeprecatedAPIScanner(rules=_OLD_FUNC_RULES).scan_python_source(source)
        self.assertEqual(findings, [])

    def test_skips_virtualenvs_hidden_and_build_folders(self) -> None:
        use = b"from pkg import mod\nmod.old_func()\n"
        self._write("src/app.py", use)
        for folder in (".venv", "venv", "env", ".tox", "build", "dist", "node_modules",
                       "demo.egg-info", "lib/site-packages", "__pycache__"):
            self._write(f"{folder}/vendored.py", use)
        # A virtual environment with an unusual name is recognized by its pyvenv.cfg file.
        self._write("my-env/pyvenv.cfg", b"home = /usr/bin\n")
        self._write("my-env/lib/vendored.py", use)

        findings = DeprecatedAPIScanner(rules=_OLD_FUNC_RULES).scan_repository_path(str(self.root))

        self.assertEqual({Path(f.file_path).relative_to(self.root).as_posix() for f in findings}, {"src/app.py"})

    def test_non_utf8_files_are_scanned_instead_of_failing(self) -> None:
        latin1_declared = "# -*- coding: latin-1 -*-\n# caf\xe9\nfrom pkg import mod\nmod.old_func()\n"
        self._write("declared.py", latin1_declared.encode("latin-1"))
        self._write("undeclared.py", b"# caf\xe9\nfrom pkg import mod\nmod.old_func()\n")
        self._write("bom.py", b"\xef\xbb\xbffrom pkg import mod\nmod.old_func()\n")

        scanner = DeprecatedAPIScanner(rules=_OLD_FUNC_RULES)
        findings = scanner.scan_repository_path(str(self.root))

        self.assertEqual(sorted(Path(f.file_path).name for f in findings), ["bom.py", "declared.py", "undeclared.py"])
        self.assertEqual(scanner.skipped_files, [])


if __name__ == "__main__":
    unittest.main()


def test_deeply_nested_file_is_skipped_not_fatal(tmp_path):
    from versionpilot.analysis.deprecated_api_scanner import DeprecatedAPIScanner

    (tmp_path / "ok.py").write_text("import flask\nflask.Markup('x')\n", encoding="utf-8")
    # Python's parser gives up on this with RecursionError or MemoryError.
    (tmp_path / "deep.py").write_text("x = 1" + " + 1" * 200_000 + "\n", encoding="utf-8")
    scanner = DeprecatedAPIScanner(
        rules={"flask": {"deprecated_symbols": {"flask.Markup": {"replacement": "markupsafe.Markup"}}}}
    )
    findings = scanner.scan_repository_path(str(tmp_path))
    assert [f.symbol for f in findings] == ["flask.Markup"]
    assert any(path.endswith("deep.py") for path in scanner.skipped_files)


def test_very_large_file_is_skipped(tmp_path, monkeypatch):
    from versionpilot.analysis import deprecated_api_scanner as module

    monkeypatch.setattr(module, "MAX_SCAN_FILE_BYTES", 100)
    (tmp_path / "big.py").write_text("import flask\n" + "#" * 500 + "\n", encoding="utf-8")
    scanner = module.DeprecatedAPIScanner(rules={})
    assert scanner.scan_repository_path(str(tmp_path)) == []
    assert scanner.skipped_files == [str(tmp_path / "big.py")]
