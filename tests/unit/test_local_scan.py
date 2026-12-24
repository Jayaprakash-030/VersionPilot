import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from versionpilot.core.models import SecurityMetrics
from versionpilot.core.vulnerability_scanner import VulnerabilityScannerError
from versionpilot.local_scan import (
    DEFAULT_CONFIG_PATH,
    NoDependencyFilesError,
    ProjectPathError,
    analyze_local_project,
    is_remote_target,
)

_LATEST = {"requests": "2.32.3", "pydantic": "2.9.0", "flask": "3.1.0"}


def _fake_latest(package_name: str, timeout_seconds: int = 8):
    return _LATEST.get(package_name)


def _no_vulns(dependencies, timeout_seconds: int = 8):
    return SecurityMetrics(critical=0, high=0, medium=0, low=0)


def _snapshot(root: Path) -> dict:
    """Map every file and folder under root to its content hash and mtime."""
    state = {}
    for current, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = Path(current) / name
            rel = path.relative_to(root).as_posix()
            if path.is_file():
                state[rel] = (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
            else:
                state[rel] = ("dir", path.stat().st_mtime_ns)
    return state


class TestIsRemoteTarget(unittest.TestCase):
    def test_urls_are_remote(self) -> None:
        self.assertTrue(is_remote_target("https://github.com/org/repo"))
        self.assertTrue(is_remote_target("http://github.com/org/repo"))
        self.assertTrue(is_remote_target("git@github.com:org/repo.git"))
        self.assertTrue(is_remote_target("github.com/org/repo"))

    def test_paths_are_local(self) -> None:
        for target in (".", "..", "./my-project", "/home/me/project", "~/code/app", "C:\\code\\app"):
            self.assertFalse(is_remote_target(target), target)


@patch("versionpilot.local_scan.fetch_security_metrics", side_effect=_no_vulns)
@patch("versionpilot.core.dependency_freshness._fetch_latest_pypi_version", side_effect=_fake_latest)
class TestAnalyzeLocalProject(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "requirements.txt").write_text(
            "requests==2.31.0\npydantic==1.10.13\nnumpy\n", encoding="utf-8"
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_returns_documented_shape(self, _pypi, _osv) -> None:
        result = analyze_local_project(self.root)

        self.assertEqual(result["source"], "local")
        self.assertEqual(result["project_path"], str(self.root.resolve()))
        self.assertEqual(result["dependency_files"], ["requirements.txt"])
        self.assertEqual(result["breakdown"]["activity_score"], None)
        self.assertIn("github_data_collector", result["skipped_steps"])
        for key in (
            "run_id", "config_version", "health_score", "risk_level", "breakdown",
            "dependency_files", "dependency_file_errors", "dependencies",
            "dependency_metrics", "security_metrics", "failed_steps",
            "failed_reasons", "skipped_steps", "data_completeness", "confidence_score",
        ):
            self.assertIn(key, result)

    def test_flags_major_upgrades_per_dependency(self, _pypi, _osv) -> None:
        result = analyze_local_project(self.root)
        by_name = {d["name"]: d for d in result["dependencies"]}

        self.assertTrue(by_name["pydantic"]["outdated"])
        self.assertEqual(by_name["pydantic"]["latest_version"], "2.9.0")
        self.assertEqual(by_name["pydantic"]["gap_level"], "major")
        self.assertFalse(by_name["requests"]["outdated"])
        self.assertEqual(by_name["requests"]["gap_level"], "minor")
        self.assertEqual(by_name["numpy"]["freshness_status"], "unpinned")
        self.assertEqual(
            result["dependency_metrics"],
            {"total_dependencies": 3, "outdated_dependencies": 1},
        )

    def test_score_uses_dependency_and_security_weights_only(self, _pypi, _osv) -> None:
        result = analyze_local_project(self.root)

        # scoring_v1 weights dependency 0.40 and security 0.30; activity is left out
        # and the two are rescaled. 1 of 3 outdated -> dependency 66.67; no
        # vulnerabilities -> security 100. (66.67*0.4 + 100*0.3) / 0.7 = 80.95.
        dep = result["breakdown"]["dependency_score"]
        sec = result["breakdown"]["security_score"]
        self.assertEqual(sec, 100.0)
        self.assertAlmostEqual(dep, 66.67)
        self.assertEqual(result["health_score"], 80.95)
        self.assertEqual(result["risk_level"], "Low")
        self.assertEqual(result["failed_steps"], [])
        self.assertEqual(result["data_completeness"], 1.0)
        self.assertEqual(result["confidence_score"], 0.9)
        self.assertTrue(0 <= result["health_score"] <= 100)
        self.assertGreater(result["health_score"], dep)

    def test_default_path_is_current_folder(self, _pypi, _osv) -> None:
        previous = os.getcwd()
        os.chdir(self.root)
        try:
            result = analyze_local_project()
        finally:
            os.chdir(previous)
        self.assertEqual(result["project_path"], str(self.root.resolve()))

    def test_does_not_change_the_project_folder(self, _pypi, _osv) -> None:
        (self.root / "pyproject.toml").write_text(
            "[project]\nname='demo'\ndependencies=['flask==2.0.0']\n", encoding="utf-8"
        )
        (self.root / "src").mkdir()
        (self.root / "src" / "app.py").write_text("import flask\n", encoding="utf-8")
        before = _snapshot(self.root)

        analyze_local_project(self.root)

        self.assertEqual(_snapshot(self.root), before)

    def test_no_dependency_file_raises(self, _pypi, _osv) -> None:
        (self.root / "requirements.txt").unlink()
        with self.assertRaises(NoDependencyFilesError):
            analyze_local_project(self.root)

    def test_missing_folder_raises(self, _pypi, _osv) -> None:
        with self.assertRaises(ProjectPathError):
            analyze_local_project(self.root / "nope")

    def test_vulnerability_lookup_failure_is_recorded_not_raised(self, _pypi, osv) -> None:
        osv.side_effect = VulnerabilityScannerError("OSV down")

        result = analyze_local_project(self.root)

        self.assertEqual(result["failed_steps"], ["vulnerability_scanner"])
        self.assertIn("OSV down", result["failed_reasons"]["vulnerability_scanner"])
        self.assertEqual(result["risk_level"], "Unknown")
        self.assertLess(result["confidence_score"], 0.9)

    def test_all_pypi_lookups_failing_marks_freshness_failed(self, pypi, _osv) -> None:
        from versionpilot.core.dependency_freshness import DependencyFreshnessError

        pypi.side_effect = DependencyFreshnessError("offline")

        result = analyze_local_project(self.root)

        self.assertIn("dependency_freshness", result["failed_steps"])
        self.assertEqual(result["risk_level"], "Unknown")

    def test_checks_can_be_turned_off(self, pypi, osv) -> None:
        result = analyze_local_project(
            self.root, check_freshness=False, check_vulnerabilities=False
        )

        pypi.assert_not_called()
        osv.assert_not_called()
        self.assertIn("dependency_freshness", result["skipped_steps"])
        self.assertIn("vulnerability_scanner", result["skipped_steps"])
        self.assertEqual(result["failed_steps"], [])
        self.assertLess(result["data_completeness"], 1.0)
        self.assertEqual(result["dependencies"][0]["freshness_status"], "not_checked")

    def test_run_id_is_stable_for_same_folder(self, _pypi, _osv) -> None:
        first = analyze_local_project(self.root)["run_id"]
        second = analyze_local_project(str(self.root))["run_id"]
        self.assertEqual(first, second)


class TestDefaultConfigPath(unittest.TestCase):
    def test_default_config_exists_independent_of_cwd(self) -> None:
        self.assertTrue(Path(DEFAULT_CONFIG_PATH).is_file())
        self.assertTrue(Path(DEFAULT_CONFIG_PATH).is_absolute())


if __name__ == "__main__":
    unittest.main()
