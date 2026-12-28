import unittest

from versionpilot.core.models import RepoMetrics
from versionpilot.core.pipeline import compute_activity_score, compute_data_quality, compute_dependency_score, compute_security_score
import tempfile
from pathlib import Path
from unittest.mock import patch

from versionpilot.core.pipeline import run_pipeline


class TestPipelineActivityScore(unittest.TestCase):
    def test_activity_score_decreases_with_staleness_and_open_issues(self) -> None:
        metrics = RepoMetrics(
            stars=0,
            forks=0,
            last_commit_days=42,
            last_release_days=None,
            open_issues=5,
            closed_issues=0,
        )

        # 100 - 42 - (5*2) = 48
        self.assertEqual(compute_activity_score(metrics), 48.0)

    def test_activity_score_adds_issue_resolution_bonus(self) -> None:
        metrics = RepoMetrics(
            stars=0,
            forks=0,
            last_commit_days=10,
            last_release_days=None,
            open_issues=5,
            closed_issues=15,
        )

        # Base: 100 - 10 - (5*2) = 80; resolution bonus: (15/20)*15 = 11.25 -> 91.25
        self.assertEqual(compute_activity_score(metrics), 91.25)


class TestPipelineDependencyScore(unittest.TestCase):
    def test_dependency_score_uses_outdated_ratio(self) -> None:
        # 2 outdated out of 8 total => 25% outdated => score 75
        from versionpilot.core.models import DependencyMetrics

        metrics = DependencyMetrics(total_dependencies=8, outdated_dependencies=2)
        self.assertEqual(compute_dependency_score(metrics), 75.0)


class TestPipelineSecurityScore(unittest.TestCase):
    def test_security_score_applies_severity_penalties(self) -> None:
        from versionpilot.core.models import SecurityMetrics

        metrics = SecurityMetrics(critical=1, high=1, medium=1, low=1)
        # 100 - (40 + 20 + 8 + 2) = 30
        self.assertEqual(compute_security_score(metrics), 30.0)


class TestPipelineDataQuality(unittest.TestCase):
    def test_data_quality_based_on_failed_steps(self) -> None:
        completeness, confidence = compute_data_quality(["github_data_collector"])
        self.assertEqual(completeness, 0.65)
        self.assertEqual(confidence, 0.55)

    def test_v1_pipeline_failure_has_zero_data_quality(self) -> None:
        self.assertEqual(compute_data_quality(["v1_pipeline"]), (0.0, 0.0))


class TestDetermineRiskLevel(unittest.TestCase):
    def test_normal_score_returns_risk_tier(self):
        from versionpilot.core.pipeline import determine_risk_level
        self.assertEqual(determine_risk_level(80.0, []), "Low")
        self.assertEqual(determine_risk_level(60.0, []), "Medium")
        self.assertEqual(determine_risk_level(40.0, []), "High")

    def test_github_failure_returns_unknown(self):
        from versionpilot.core.pipeline import determine_risk_level
        self.assertEqual(determine_risk_level(100.0, ["github_data_collector"]), "Unknown")

    def test_dependency_parser_failure_returns_unknown(self):
        from versionpilot.core.pipeline import determine_risk_level
        self.assertEqual(determine_risk_level(100.0, ["dependency_parser"]), "Unknown")

    def test_vulnerability_scanner_failure_returns_unknown(self):
        from versionpilot.core.pipeline import determine_risk_level
        self.assertEqual(determine_risk_level(100.0, ["vulnerability_scanner"]), "Unknown")

    def test_v1_pipeline_failure_returns_unknown(self):
        from versionpilot.core.pipeline import determine_risk_level
        self.assertEqual(determine_risk_level(100.0, ["v1_pipeline"]), "Unknown")

    def test_dependency_freshness_failure_returns_unknown(self):
        from versionpilot.core.pipeline import determine_risk_level
        self.assertEqual(determine_risk_level(80.0, ["dependency_freshness"]), "Unknown")


class TestRunPipelineUnknownRisk(unittest.TestCase):
    def test_github_failure_produces_unknown_risk(self):
        from unittest.mock import patch
        from versionpilot.core.pipeline import run_pipeline
        from versionpilot.core.github_client import GitHubClientError

        with patch("versionpilot.core.pipeline.fetch_repo_metrics", side_effect=GitHubClientError("fail")), \
             patch("versionpilot.core.pipeline.fetch_dependencies", return_value=[]), \
             patch("versionpilot.core.pipeline.check_dependency_freshness", return_value=[]), \
             patch("versionpilot.core.pipeline.fetch_security_metrics", return_value=__import__("versionpilot.core.models", fromlist=["SecurityMetrics"]).SecurityMetrics(0, 0, 0, 0)):
            report = run_pipeline("https://github.com/test/repo")

        self.assertEqual(report.risk_level, "Unknown")

    def test_dependency_parser_failure_produces_unknown_risk(self):
        from unittest.mock import patch
        from versionpilot.core.pipeline import run_pipeline
        from versionpilot.core.dependency_parser import DependencyParserError
        from versionpilot.core.models import RepoMetrics, SecurityMetrics

        mock_repo = RepoMetrics(stars=100, forks=10, last_commit_days=5,
                                last_release_days=10, open_issues=2, closed_issues=20)
        with patch("versionpilot.core.pipeline.fetch_repo_metrics", return_value=mock_repo), \
             patch("versionpilot.core.pipeline.fetch_dependencies", side_effect=DependencyParserError("fail")), \
             patch("versionpilot.core.pipeline.fetch_security_metrics", return_value=SecurityMetrics(0, 0, 0, 0)):
            report = run_pipeline("https://github.com/test/repo")

        self.assertEqual(report.risk_level, "Unknown")

    def test_dependency_freshness_failure_produces_unknown_risk(self):
        from unittest.mock import patch
        from versionpilot.core.pipeline import run_pipeline
        from versionpilot.core.dependency_freshness import DependencyFreshnessError
        from versionpilot.core.models import RepoMetrics, SecurityMetrics

        mock_repo = RepoMetrics(stars=100, forks=10, last_commit_days=5,
                                last_release_days=10, open_issues=2, closed_issues=20)
        with patch("versionpilot.core.pipeline.fetch_repo_metrics", return_value=mock_repo), \
             patch("versionpilot.core.pipeline.fetch_dependencies", return_value=[]), \
             patch("versionpilot.core.pipeline.check_dependency_freshness",
                   side_effect=DependencyFreshnessError("fail")), \
             patch("versionpilot.core.pipeline.fetch_security_metrics",
                   return_value=SecurityMetrics(0, 0, 0, 0)):
            report = run_pipeline("https://github.com/test/repo")

        self.assertEqual(report.risk_level, "Unknown")


_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "scoring_v1.yaml"


class TestPipelineInvalidUrl(unittest.TestCase):
    def test_non_github_url_gives_failed_report_without_network_calls(self) -> None:
        with patch("versionpilot.core.pipeline.fetch_repo_metrics") as mock_repo, \
             patch("versionpilot.core.pipeline.fetch_dependencies") as mock_deps, \
             patch("versionpilot.core.pipeline.fetch_security_metrics") as mock_sec:
            report = run_pipeline("https://gitlab.com/org/repo", config_path=str(_CONFIG_PATH))
        mock_repo.assert_not_called()
        mock_deps.assert_not_called()
        mock_sec.assert_not_called()
        self.assertIn("github_data_collector", report.failed_steps)
        self.assertIn("dependency_parser", report.failed_steps)
        self.assertIn("GitHub URL", report.failed_reasons["github_data_collector"])
        self.assertEqual(report.risk_level, "Unknown")
        self.assertEqual(report.repo_url, "https://gitlab.com/org/repo")
        self.assertTrue(report.permanent_failure)


class TestPipelinePermanentFailure(unittest.TestCase):
    def _run(self, repo_error):
        from versionpilot.core.models import SecurityMetrics

        with patch("versionpilot.core.pipeline.fetch_repo_metrics", side_effect=repo_error), \
             patch("versionpilot.core.pipeline.fetch_dependencies", return_value=[]), \
             patch("versionpilot.core.pipeline.check_dependency_freshness", return_value=[]), \
             patch("versionpilot.core.pipeline.fetch_security_metrics",
                   return_value=SecurityMetrics(0, 0, 0, 0)):
            return run_pipeline("https://github.com/test/repo", config_path=str(_CONFIG_PATH))

    def test_repo_not_found_is_permanent(self) -> None:
        from versionpilot.core.github_client import GitHubRepoNotFoundError

        report = self._run(GitHubRepoNotFoundError("Repository not found on GitHub: test/repo"))
        self.assertTrue(report.permanent_failure)
        self.assertIn("not found", report.failed_reasons["github_data_collector"])

    def test_other_github_failure_can_be_retried(self) -> None:
        from versionpilot.core.github_client import GitHubClientError

        report = self._run(GitHubClientError("Failed to fetch repo metadata: timed out"))
        self.assertIn("github_data_collector", report.failed_steps)
        self.assertFalse(report.permanent_failure)


if __name__ == "__main__":
    unittest.main()


class TestSeriousVulnerabilitiesCapRisk(unittest.TestCase):
    def test_high_vuln_lifts_low_to_medium(self):
        from versionpilot.core.models import SecurityMetrics
        from versionpilot.core.pipeline import determine_risk_level

        sec = SecurityMetrics(critical=0, high=1, medium=0, low=0)
        self.assertEqual(determine_risk_level(94.0, [], sec), "Medium")

    def test_critical_vuln_from_dict_lifts_low_to_medium(self):
        from versionpilot.core.pipeline import determine_risk_level

        sec = {"critical": 1, "high": 0, "medium": 0, "low": 0}
        self.assertEqual(determine_risk_level(90.0, [], sec), "Medium")

    def test_medium_and_low_vulns_leave_low_alone(self):
        from versionpilot.core.pipeline import determine_risk_level

        sec = {"critical": 0, "high": 0, "medium": 3, "low": 2}
        self.assertEqual(determine_risk_level(90.0, [], sec), "Low")

    def test_high_risk_stays_high(self):
        from versionpilot.core.pipeline import determine_risk_level

        sec = {"critical": 2, "high": 0, "medium": 0, "low": 0}
        self.assertEqual(determine_risk_level(30.0, [], sec), "High")

    def test_run_pipeline_with_one_high_vuln_is_medium(self):
        from versionpilot.core.models import RepoMetrics, SecurityMetrics

        repo = RepoMetrics(stars=500, forks=50, last_commit_days=1,
                           last_release_days=5, open_issues=0, closed_issues=50)
        with patch("versionpilot.core.pipeline.fetch_repo_metrics", return_value=repo), \
             patch("versionpilot.core.pipeline.fetch_dependencies", return_value=[]), \
             patch("versionpilot.core.pipeline.check_dependency_freshness", return_value=[]), \
             patch("versionpilot.core.pipeline.fetch_security_metrics",
                   return_value=SecurityMetrics(critical=0, high=1, medium=0, low=0)):
            report = run_pipeline("https://github.com/test/repo", config_path=str(_CONFIG_PATH))

        self.assertGreaterEqual(report.health_score, 75)
        self.assertEqual(report.risk_level, "Medium")


class TestEveryPyPILookupFailed(unittest.TestCase):
    def _run(self, rows):
        from versionpilot.core.models import DependencySpec, RepoMetrics, SecurityMetrics

        repo = RepoMetrics(stars=500, forks=50, last_commit_days=1,
                           last_release_days=5, open_issues=0, closed_issues=50)
        deps = [DependencySpec(name="flask", version="2.0.0"),
                DependencySpec(name="requests", version="2.31.0"),
                DependencySpec(name="click")]
        with patch("versionpilot.core.pipeline.fetch_repo_metrics", return_value=repo), \
             patch("versionpilot.core.pipeline.fetch_dependencies", return_value=deps), \
             patch("versionpilot.core.pipeline.check_dependency_freshness", return_value=rows), \
             patch("versionpilot.core.pipeline.fetch_security_metrics",
                   return_value=SecurityMetrics(0, 0, 0, 0)):
            return run_pipeline("https://github.com/test/repo", config_path=str(_CONFIG_PATH))

    def test_all_pinned_lookups_failed_is_unknown_with_low_confidence(self):
        report = self._run([
            {"name": "flask", "status": "lookup_failed", "outdated": False},
            {"name": "requests", "status": "lookup_failed", "outdated": False},
            {"name": "click", "status": "unpinned", "outdated": False},
        ])
        self.assertEqual(report.risk_level, "Unknown")
        self.assertIn("dependency_freshness", report.failed_steps)
        self.assertIn("every pinned dependency", report.failed_reasons["dependency_freshness"])
        self.assertLessEqual(report.confidence_score, 0.5)
        self.assertIn("dependency_freshness", report.transient_failed_steps)

    def test_some_lookups_working_is_not_a_failure(self):
        report = self._run([
            {"name": "flask", "status": "ok", "outdated": True},
            {"name": "requests", "status": "lookup_failed", "outdated": False},
            {"name": "click", "status": "unpinned", "outdated": False},
        ])
        self.assertNotIn("dependency_freshness", report.failed_steps)
        self.assertEqual(report.dependency_metrics.outdated_dependencies, 1)

    def test_real_freshness_code_with_pypi_down(self):
        # Every PyPI request fails, as when PyPI is unreachable.
        from urllib.error import URLError

        from versionpilot.core.models import DependencySpec, RepoMetrics, SecurityMetrics

        repo = RepoMetrics(stars=500, forks=50, last_commit_days=1,
                           last_release_days=5, open_issues=0, closed_issues=50)
        with patch("versionpilot.core.pipeline.fetch_repo_metrics", return_value=repo), \
             patch("versionpilot.core.pipeline.fetch_dependencies",
                   return_value=[DependencySpec(name="flask", version="2.0.0")]), \
             patch("versionpilot.core.dependency_freshness.urlopen", side_effect=URLError("down")), \
             patch("versionpilot.core.retry.time.sleep"), \
             patch("versionpilot.core.pipeline.fetch_security_metrics",
                   return_value=SecurityMetrics(0, 0, 0, 0)):
            report = run_pipeline("https://github.com/test/repo", config_path=str(_CONFIG_PATH))
        self.assertEqual(report.risk_level, "Unknown")
        self.assertLessEqual(report.confidence_score, 0.5)


class TestTransientFailures(unittest.TestCase):
    def test_network_errors_are_transient(self):
        from urllib.error import HTTPError, URLError

        from versionpilot.core.pipeline import is_transient_error
        from versionpilot.core.retry import RetryError

        for cause in (URLError("down"), TimeoutError("slow"),
                      HTTPError("u", 503, "busy", None, None),
                      HTTPError("u", 429, "slow down", None, None)):
            try:
                try:
                    raise RetryError("gave up", attempts=3) from cause
                except RetryError as inner:
                    raise RuntimeError("lookup failed") from inner
            except RuntimeError as exc:
                self.assertTrue(is_transient_error(exc), cause)

    def test_permanent_errors_are_not_transient(self):
        from urllib.error import HTTPError

        from versionpilot.core.pipeline import is_transient_error
        from versionpilot.core.retry import RetryError

        for cause in (HTTPError("u", 403, "forbidden", None, None),
                      HTTPError("u", 404, "missing", None, None),
                      ValueError("bad json")):
            try:
                raise RetryError("gave up", attempts=1) from cause
            except RetryError as exc:
                self.assertFalse(is_transient_error(exc), cause)
        self.assertFalse(is_transient_error(ValueError("no dependency file")))

    def test_github_timeout_is_marked_transient(self):
        from urllib.error import URLError

        from versionpilot.core.github_client import GitHubClientError
        from versionpilot.core.models import SecurityMetrics

        error = GitHubClientError("Failed to fetch repo metadata")
        error.__cause__ = URLError("timed out")
        with patch("versionpilot.core.pipeline.fetch_repo_metrics", side_effect=error), \
             patch("versionpilot.core.pipeline.fetch_dependencies", return_value=[]), \
             patch("versionpilot.core.pipeline.check_dependency_freshness", return_value=[]), \
             patch("versionpilot.core.pipeline.fetch_security_metrics",
                   return_value=SecurityMetrics(0, 0, 0, 0)):
            report = run_pipeline("https://github.com/test/repo", config_path=str(_CONFIG_PATH))
        self.assertEqual(report.transient_failed_steps, ["github_data_collector"])
