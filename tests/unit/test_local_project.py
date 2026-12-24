import tempfile
import unittest
from pathlib import Path

from app.core.dependency_parser import DependencyParserError
from app.core.local_project import (
    NoDependencyFilesError,
    ProjectPathError,
    find_dependency_files,
    read_local_dependencies,
)


def _write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class TestFindDependencyFiles(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_finds_root_files_before_subfolders(self) -> None:
        _write(self.root, "services/api/requirements.txt", "flask==2.0\n")
        _write(self.root, "requirements.txt", "requests==2.31.0\n")
        _write(self.root, "pyproject.toml", "[project]\nname='x'\n")

        found = [p.relative_to(self.root).as_posix() for p in find_dependency_files(self.root)]

        self.assertEqual(
            found, ["pyproject.toml", "requirements.txt", "services/api/requirements.txt"]
        )

    def test_skips_virtualenvs_hidden_and_build_folders(self) -> None:
        _write(self.root, "requirements.txt", "requests==2.31.0\n")
        _write(self.root, ".venv/lib/requirements.txt", "junk==1.0\n")
        _write(self.root, ".git/requirements.txt", "junk==1.0\n")
        _write(self.root, "node_modules/pkg/pyproject.toml", "[project]\n")
        _write(self.root, "build/lib/requirements.txt", "junk==1.0\n")
        _write(self.root, "mypkg.egg-info/requirements.txt", "junk==1.0\n")
        # A virtual environment with an unusual folder name is spotted by pyvenv.cfg.
        _write(self.root, "myenv/pyvenv.cfg", "home = /usr/bin\n")
        _write(self.root, "myenv/lib/requirements.txt", "junk==1.0\n")

        found = [p.relative_to(self.root).as_posix() for p in find_dependency_files(self.root)]

        self.assertEqual(found, ["requirements.txt"])

    def test_missing_path_raises_project_path_error(self) -> None:
        with self.assertRaises(ProjectPathError):
            find_dependency_files(self.root / "does-not-exist")

    def test_file_path_raises_project_path_error(self) -> None:
        file_path = _write(self.root, "requirements.txt", "requests\n")
        with self.assertRaises(ProjectPathError):
            find_dependency_files(file_path)


class TestReadLocalDependencies(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reads_requirements_only_project(self) -> None:
        _write(
            self.root,
            "requirements.txt",
            "# comment\nrequests==2.31.0\npydantic>=1.10\n-r other.txt\nnumpy\n",
        )

        result = read_local_dependencies(self.root)

        self.assertEqual(result.dependency_files, ["requirements.txt"])
        self.assertEqual(
            [(d.name, d.version) for d in result.dependencies],
            [("requests", "2.31.0"), ("pydantic", "1.10"), ("numpy", None)],
        )
        self.assertEqual(result.errors, [])
        self.assertEqual(result.project_path, str(self.root.resolve()))

    def test_reads_pyproject_only_project(self) -> None:
        _write(
            self.root,
            "pyproject.toml",
            "[project]\nname = 'demo'\n"
            "dependencies = ['fastapi==0.100.0', 'httpx>=0.24']\n"
            "[project.optional-dependencies]\ndev = ['pytest==7.0.0']\n",
        )

        result = read_local_dependencies(self.root)

        self.assertEqual(
            [(d.name, d.version) for d in result.dependencies],
            [("fastapi", "0.100.0"), ("httpx", "0.24"), ("pytest", "7.0.0")],
        )

    def test_merges_files_keeping_first_occurrence(self) -> None:
        _write(self.root, "requirements.txt", "requests==2.31.0\n")
        _write(
            self.root,
            "pyproject.toml",
            "[project]\nname='demo'\ndependencies=['requests==1.0', 'click==8.0']\n",
        )

        result = read_local_dependencies(self.root)

        self.assertEqual(result.dependency_files, ["pyproject.toml", "requirements.txt"])
        self.assertEqual(
            [(d.name, d.version) for d in result.dependencies],
            [("requests", "1.0"), ("click", "8.0")],
        )

    def test_no_dependency_file_raises_clear_error(self) -> None:
        _write(self.root, "main.py", "print('hi')\n")
        _write(self.root, ".venv/requirements.txt", "junk==1.0\n")

        with self.assertRaises(NoDependencyFilesError) as ctx:
            read_local_dependencies(self.root)

        message = str(ctx.exception)
        self.assertIn("No dependency file found", message)
        self.assertIn("requirements.txt", message)
        self.assertIn("pyproject.toml", message)

    def test_no_dependency_file_error_is_a_parser_error(self) -> None:
        self.assertTrue(issubclass(NoDependencyFilesError, DependencyParserError))

    def test_bad_pyproject_is_reported_when_another_file_reads(self) -> None:
        _write(self.root, "pyproject.toml", "this is [not toml\n")
        _write(self.root, "requirements.txt", "requests==2.31.0\n")

        result = read_local_dependencies(self.root)

        self.assertEqual(result.dependency_files, ["requirements.txt"])
        self.assertEqual([d.name for d in result.dependencies], ["requests"])
        self.assertEqual(len(result.errors), 1)
        self.assertIn("pyproject.toml parse failed", result.errors[0])

    def test_only_unreadable_files_raise_parser_error(self) -> None:
        _write(self.root, "pyproject.toml", "this is [not toml\n")

        with self.assertRaises(DependencyParserError) as ctx:
            read_local_dependencies(self.root)
        self.assertNotIsInstance(ctx.exception, NoDependencyFilesError)


class TestOddDependencyFiles(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_utf8_bom_keeps_first_package(self) -> None:
        (self.root / "requirements.txt").write_bytes(b"\xef\xbb\xbfrequests==2.31.0\nflask==3.0.0\n")
        result = read_local_dependencies(self.root)
        self.assertEqual([d.name for d in result.dependencies], ["requests", "flask"])
        self.assertEqual(result.dependencies[0].version, "2.31.0")
        self.assertEqual(result.errors, [])

    def test_utf16_pip_freeze_file_is_read(self) -> None:
        text = "requests==2.31.0\r\nflask==3.0.0\r\n"
        (self.root / "requirements.txt").write_bytes(text.encode("utf-16"))
        result = read_local_dependencies(self.root)
        self.assertEqual(
            [(d.name, d.version) for d in result.dependencies],
            [("requests", "2.31.0"), ("flask", "3.0.0")],
        )

    def test_utf16_without_bom_is_read(self) -> None:
        (self.root / "requirements.txt").write_bytes("idna==3.6\n".encode("utf-16-le"))
        result = read_local_dependencies(self.root)
        self.assertEqual([(d.name, d.version) for d in result.dependencies], [("idna", "3.6")])

    def test_non_utf8_file_is_noted_and_others_still_read(self) -> None:
        _write(self.root, "pyproject.toml", '[project]\ndependencies = ["httpx>=0.24"]\n')
        sub = self.root / "legacy"
        sub.mkdir()
        (sub / "requirements.txt").write_bytes(b"caf\xe9==1.0\n\xff\xfe\x00")
        result = read_local_dependencies(self.root)
        self.assertEqual([d.name for d in result.dependencies], ["httpx"])
        self.assertEqual(len(result.errors), 1)
        self.assertIn("legacy/requirements.txt", result.errors[0])

    def test_pyproject_with_non_table_sections_does_not_crash(self) -> None:
        _write(self.root, "pyproject.toml", 'project = "x"\ntool = 3\n')
        _write(self.root, "sub/pyproject.toml", '[tool]\npoetry = "x"\n[project]\ndependencies = "flask"\n')
        _write(self.root, "requirements.txt", "requests==2.31.0\n")
        result = read_local_dependencies(self.root)
        self.assertEqual([d.name for d in result.dependencies], ["requests"])
        self.assertEqual(result.errors, [])


if __name__ == "__main__":
    unittest.main()
