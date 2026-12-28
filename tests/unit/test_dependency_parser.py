import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from versionpilot.core.dependency_parser import (
    DependencyParserError,
    fetch_dependencies,
    MAX_MANIFEST_FILES,
    parse_pyproject_specs,
    parse_pyproject_text,
    parse_requirements_specs,
    parse_requirements_text,
    normalize_package_name,
    lower_bound_of,
    _merge_dependency_specs,
    _poetry_rule_to_pep440,
)
from versionpilot.core.models import DependencySpec


class TestDependencyParser(unittest.TestCase):
    def test_parse_requirements_text_filters_and_extracts_packages(self) -> None:
        text = """
# comment
requests==2.31.0
numpy>=1.26
pandas; python_version >= '3.10'
-r extra.txt
--constraint constraints.txt

requests==2.31.0
"""
        deps = parse_requirements_text(text)
        self.assertEqual(deps, ["requests", "numpy", "pandas"])

    def test_parse_pyproject_text_extracts_project_and_poetry_dependencies(self) -> None:
        text = """
[project]
dependencies = ["fastapi>=0.110", "uvicorn==0.30.0"]

[tool.poetry.dependencies]
python = "^3.11"
requests = "^2.31.0"
"""
        deps = parse_pyproject_text(text)
        self.assertEqual(deps, ["fastapi", "uvicorn", "requests"])

    def test_parse_pyproject_text_includes_optional_dependencies(self) -> None:
        text = """
[project]
dependencies = ["fastapi>=0.110"]

[project.optional-dependencies]
dev = ["pytest>=8.0", "ruff==0.5.0"]
docs = ["mkdocs>=1.6", "pytest>=8.0"]
"""
        deps = parse_pyproject_text(text)
        self.assertEqual(deps, ["fastapi", "pytest", "ruff", "mkdocs"])

    def test_parse_pyproject_text_raises_for_invalid_toml(self) -> None:
        invalid_text = """
[project
dependencies = ["fastapi"]
"""
        with self.assertRaises(DependencyParserError):
            parse_pyproject_text(invalid_text)

    def test_parse_requirements_specs_extracts_version_when_present(self) -> None:
        text = "requests==2.31.0\nnumpy>=1.26\nflask\nuvicorn[standard]==0.34.2\n"
        specs = parse_requirements_specs(text)
        self.assertEqual(specs[0].name, "requests")
        self.assertEqual(specs[0].version, "2.31.0")
        self.assertEqual(specs[1].name, "numpy")
        self.assertEqual(specs[1].version, "1.26")
        self.assertEqual(specs[2].name, "flask")
        self.assertIsNone(specs[2].version)
        self.assertEqual(specs[3].name, "uvicorn")
        self.assertEqual(specs[3].version, "0.34.2")

    def test_parse_pyproject_specs_extracts_poetry_version(self) -> None:
        text = """
[tool.poetry.dependencies]
python = "^3.11"
requests = "^2.31.0"
"""
        specs = parse_pyproject_specs(text)
        self.assertEqual(specs[0].name, "requests")
        self.assertEqual(specs[0].version, "2.31.0")
        self.assertEqual(specs[0].specifier, ">=2.31.0,<3.0.0")

    def test_fetch_dependencies_uses_available_source_when_other_fails(self) -> None:
        def fake_fetch(_repo_url: str, path: str, timeout_seconds: int = 8) -> str:
            if path == "backend/requirements.txt":
                raise HTTPError(url="", code=500, msg="server error", hdrs=None, fp=None)
            if path == "services/api/pyproject.toml":
                return """
[project]
dependencies = ["fastapi>=0.110", "uvicorn==0.30.0"]
"""
            return ""

        with patch(
            "versionpilot.core.dependency_parser._discover_dependency_manifest_paths",
            return_value=["backend/requirements.txt", "services/api/pyproject.toml"],
        ), patch("versionpilot.core.dependency_parser._fetch_file_content", side_effect=fake_fetch):
            deps = fetch_dependencies("https://github.com/org/repo")

        self.assertEqual([d.name for d in deps], ["fastapi", "uvicorn"])

    def test_fetch_dependencies_discovers_nested_requirements_and_pyproject(self) -> None:
        def fake_fetch(_repo_url: str, path: str, timeout_seconds: int = 8) -> str:
            if path == "backend/requirements.txt":
                return "requests==2.31.0\nnumpy>=1.26\n"
            if path == "services/api/pyproject.toml":
                return """
[project]
dependencies = ["fastapi>=0.110", "requests==2.32.0"]
"""
            return ""

        with patch(
            "versionpilot.core.dependency_parser._discover_dependency_manifest_paths",
            return_value=["backend/requirements.txt", "services/api/pyproject.toml"],
        ), patch("versionpilot.core.dependency_parser._fetch_file_content", side_effect=fake_fetch):
            deps = fetch_dependencies("https://github.com/org/repo")

        self.assertEqual([d.name for d in deps], ["requests", "numpy", "fastapi"])
        self.assertEqual(deps[0].version, "2.31.0")

    def test_fetch_dependencies_skips_non_utf8_file_and_reads_the_rest(self) -> None:
        import base64

        files = {
            "legacy/requirements.txt": b"caf\xe9==1.0\n",
            "requirements.txt": b"\xef\xbb\xbfrequests==2.31.0\n",
            "pyproject.toml": b'project = "x"\n',
            "win/requirements.txt": "flask==3.0.0\r\n".encode("utf-16"),
        }

        def fake_run(operation):
            path = fake_run.paths.pop(0)
            return {"content": base64.b64encode(files[path]).decode("ascii")}

        fake_run.paths = list(files)
        with patch(
            "versionpilot.core.dependency_parser._discover_dependency_manifest_paths",
            return_value=list(files),
        ), patch("versionpilot.core.dependency_parser.run_with_retry", side_effect=fake_run):
            deps = fetch_dependencies("https://github.com/org/repo")

        self.assertEqual([(d.name, d.version) for d in deps], [("requests", "2.31.0"), ("flask", "3.0.0")])

    def test_fetch_dependencies_raises_parser_error_when_only_file_is_unreadable(self) -> None:
        with patch(
            "versionpilot.core.dependency_parser._discover_dependency_manifest_paths",
            return_value=["requirements.txt"],
        ), patch(
            "versionpilot.core.dependency_parser._fetch_file_content",
            side_effect=DependencyParserError("requirements.txt is not UTF-8 or UTF-16 text"),
        ):
            with self.assertRaises(DependencyParserError):
                fetch_dependencies("https://github.com/org/repo")

    def test_pyproject_with_scalar_sections_gives_no_dependencies(self) -> None:
        self.assertEqual(parse_pyproject_specs('project = "x"\n'), [])
        self.assertEqual(parse_pyproject_specs('[tool]\npoetry = 1\n'), [])
        self.assertEqual(parse_pyproject_specs('[project]\noptional-dependencies = "x"\n'), [])

    def test_fetch_dependencies_returns_empty_when_no_manifests_found(self) -> None:
        with patch(
            "versionpilot.core.dependency_parser._discover_dependency_manifest_paths",
            return_value=[],
        ):
            deps = fetch_dependencies("https://github.com/org/repo")

        self.assertEqual(deps, [])

    def test_discovered_manifest_count_is_limited(self) -> None:
        manifest_paths = [f"service{i}/requirements.txt" for i in range(30)]

        with patch(
            "versionpilot.core.dependency_parser._fetch_default_branch",
            return_value="main",
        ), patch("versionpilot.core.dependency_parser.open_github") as mock_urlopen:
            response = mock_urlopen.return_value.__enter__.return_value
            response.read.return_value = (
                '{"tree": ['
                + ",".join(
                    f'{{"type": "blob", "path": "{path}"}}'
                    for path in manifest_paths
                )
                + "]}"
            ).encode("utf-8")

            from versionpilot.core.dependency_parser import _discover_dependency_manifest_paths

            discovered = _discover_dependency_manifest_paths("https://github.com/org/repo")

        self.assertEqual(len(discovered), MAX_MANIFEST_FILES)


if __name__ == "__main__":
    unittest.main()


class TestVersionRules(unittest.TestCase):
    def test_multi_clause_rule_keeps_whole_specifier_and_lower_bound(self) -> None:
        spec = parse_requirements_specs("urllib3>=2.0,<3\n")[0]
        self.assertEqual((spec.name, spec.version, spec.specifier), ("urllib3", "2.0", ">=2.0,<3"))

    def test_exclusion_only_rule_has_no_comparable_version(self) -> None:
        spec = parse_requirements_specs("pkg!=1.5\n")[0]
        self.assertIsNone(spec.version)
        self.assertEqual(spec.specifier, "!=1.5")

    def test_upper_bound_written_first_still_finds_lower_bound(self) -> None:
        spec = parse_requirements_specs("pkg<=2,>=1\n")[0]
        self.assertEqual(spec.version, "1")
        self.assertEqual(spec.specifier, ">=1,<=2")

    def test_extras_markers_and_comments_are_dropped(self) -> None:
        text = "requests[socks]>=2.0 ; python_version > '3.8'\nnumpy >= 1.26 , < 2  # pinned for torch\n"
        specs = parse_requirements_specs(text)
        self.assertEqual(
            [(s.name, s.version, s.specifier) for s in specs],
            [("requests", "2.0", ">=2.0"), ("numpy", "1.26", ">=1.26,<2")],
        )

    def test_hash_locked_requirements_keep_versions(self) -> None:
        text = (
            "# This file is autogenerated by pip-compile\n"
            "requests==2.31.0 \\\n"
            "    --hash=sha256:abc \\\n"
            "    --hash=sha256:def\n"
            "    # via -r requirements.in\n"
            "idna==3.6 --hash=sha256:123\n"
        )
        specs = parse_requirements_specs(text)
        self.assertEqual(
            [(s.name, s.version, s.specifier) for s in specs],
            [("requests", "2.31.0", "==2.31.0"), ("idna", "3.6", "==3.6")],
        )

    def test_review_repro_hash_line_keeps_version(self) -> None:
        spec = parse_requirements_specs("requests==2.31.0 \\\n--hash=sha256:abc\n")[0]
        self.assertEqual((spec.version, spec.specifier), ("2.31.0", "==2.31.0"))

    def test_tab_comments_and_pip_option_lines_are_ignored(self) -> None:
        text = (
            "--index-url https://pypi.org/simple\n"
            "--extra-index-url https://example.org/simple\n"
            "-i https://pypi.org/simple\n"
            "--find-links ./wheels\n"
            "flask>=2.0\t# tab comment\n"
            "click==8.1.7\t--hash=sha256:aaa\n"
        )
        specs = parse_requirements_specs(text)
        self.assertEqual(
            [(s.name, s.version) for s in specs], [("flask", "2.0"), ("click", "8.1.7")]
        )

    def test_continuation_at_end_of_file_still_reads(self) -> None:
        spec = parse_requirements_specs("numpy==1.26.4 \\")[0]
        self.assertEqual(spec.version, "1.26.4")

    def test_url_requirement_keeps_name_only(self) -> None:
        spec = parse_requirements_specs("mypkg @ https://example.org/mypkg-1.0.whl\n")[0]
        self.assertEqual((spec.name, spec.version, spec.specifier), ("mypkg", None, None))

    def test_names_are_normalized(self) -> None:
        self.assertEqual(normalize_package_name("Typing_Extensions"), "typing-extensions")
        self.assertEqual(normalize_package_name("zope.Interface"), "zope-interface")
        self.assertEqual(normalize_package_name("a--b__c"), "a-b-c")

    def test_duplicates_in_one_file_are_merged(self) -> None:
        specs = parse_requirements_specs("Django>=4.2\ndjango<5\nflask\nFlask==3.0\n")
        self.assertEqual(
            [(s.name, s.version, s.specifier) for s in specs],
            [("django", "4.2", ">=4.2,<5"), ("flask", "3.0", "==3.0")],
        )

    def test_conflicting_pins_keep_first(self) -> None:
        specs = parse_requirements_specs("pkg==1.0\npkg==2.0\n")
        self.assertEqual((specs[0].version, specs[0].specifier), ("1.0", "==1.0"))

    def test_merge_across_files_normalizes_and_joins(self) -> None:
        merged = _merge_dependency_specs(
            [
                [DependencySpec("Pydantic", "1.10", ">=1.10")],
                [DependencySpec("pydantic", None, "<2")],
            ]
        )
        self.assertEqual(merged, [DependencySpec("pydantic", "1.10", ">=1.10,<2")])

    def test_lower_bound_of(self) -> None:
        self.assertEqual(lower_bound_of(">=1.2,<2"), "1.2")
        self.assertEqual(lower_bound_of("==2.*"), "2")
        self.assertIsNone(lower_bound_of("<3"))
        self.assertIsNone(lower_bound_of("not a rule"))
        self.assertIsNone(lower_bound_of(None))

    def test_lower_bound_prefers_exact_pin_then_highest_bound(self) -> None:
        self.assertEqual(lower_bound_of("==2.0,>=1.0"), "2.0")
        self.assertEqual(lower_bound_of(">=1.0,>=2.0"), "2.0")
        self.assertEqual(lower_bound_of(">=1.0,~=1.4"), "1.4")
        self.assertEqual(lower_bound_of("===4.2.0,>3.0"), "4.2.0")

    def test_pin_in_one_file_beats_range_in_another(self) -> None:
        pyproject = parse_pyproject_specs('[project]\ndependencies = ["django>=3.0"]\n')
        requirements = parse_requirements_specs("django==4.2.0\n")
        for groups in ([pyproject, requirements], [requirements, pyproject]):
            merged = _merge_dependency_specs(groups)
            self.assertEqual(len(merged), 1)
            self.assertEqual(merged[0].version, "4.2.0")
            self.assertIn("==4.2.0", merged[0].specifier)

    def test_two_lower_bounds_keep_the_higher_one(self) -> None:
        merged = _merge_dependency_specs(
            [parse_requirements_specs("flask>=2.0\n"), parse_requirements_specs("flask>=3.0\n")]
        )
        self.assertEqual(merged[0].version, "3.0")

    def test_poetry_rules_translate_to_pep440(self) -> None:
        self.assertEqual(_poetry_rule_to_pep440("^1.2.3"), ">=1.2.3,<2.0.0")
        self.assertEqual(_poetry_rule_to_pep440("^0.2.3"), ">=0.2.3,<0.3.0")
        self.assertEqual(_poetry_rule_to_pep440("~1.2"), ">=1.2,<1.3")
        self.assertEqual(_poetry_rule_to_pep440("1.0"), "==1.0")
        self.assertEqual(_poetry_rule_to_pep440("*"), "")
        self.assertEqual(_poetry_rule_to_pep440(">=1,<2"), ">=1,<2")

    def test_pyproject_merges_main_and_optional_groups(self) -> None:
        text = """
[project]
dependencies = ["httpx>=0.24"]

[project.optional-dependencies]
dev = ["HTTPX<1"]
"""
        specs = parse_pyproject_specs(text)
        self.assertEqual([(s.name, s.specifier) for s in specs], [("httpx", ">=0.24,<1")])
