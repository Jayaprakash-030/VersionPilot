import unittest
from unittest.mock import patch

from versionpilot.core.models import DependencySpec, RepoMetrics, SecurityMetrics
from versionpilot.core.pipeline import run_pipeline


class TestPipelineIntegration(unittest.TestCase):
    @patch("versionpilot.core.pipeline.check_dependency_freshness")
    @patch("versionpilot.core.pipeline.fetch_security_metrics")
    @patch("versionpilot.core.pipeline.fetch_dependencies")
    @patch("versionpilot.core.pipeline.fetch_repo_metrics")
    def test_run_pipeline_with_mocked_sources(self, mock_repo, mock_deps, mock_sec, mock_outdated) -> None:
        mock_repo.return_value = RepoMetrics(
            stars=120,
            forks=30,
            last_commit_days=10,
            last_release_days=30,
            open_issues=2,
            closed_issues=20,
        )
        mock_deps.return_value = [
            DependencySpec(name="requests", version="2.31.0"),
            DependencySpec(name="fastapi", version="0.110.0"),
        ]
        mock_outdated.return_value = [
            {"name": "requests", "status": "ok", "outdated": True},
            {"name": "fastapi", "status": "ok", "outdated": False},
        ]
        mock_sec.return_value = SecurityMetrics(critical=0, high=1, medium=1, low=0)

        report = run_pipeline("https://github.com/org/repo")

        self.assertEqual(report.failed_steps, [])
        self.assertEqual(report.dependency_metrics.total_dependencies, 2)
        self.assertEqual(report.security_metrics.high, 1)
        self.assertEqual(report.security_metrics.medium, 1)

        # activity = 100 - 10 - (30*0.2) - (2*2) + ((20/22)*15) = 93.64
        self.assertEqual(report.breakdown.activity_score, 93.64)
        # dependency score = 50 (1 outdated / 2 total)
        self.assertEqual(report.breakdown.dependency_score, 50.0)
        # security penalty = 20 + 8 = 28 => 72
        self.assertEqual(report.breakdown.security_score, 72.0)

        # weighted: 93.64*0.3 + 50*0.4 + 72*0.3 = 69.69
        self.assertEqual(report.health_score, 69.69)
        self.assertEqual(report.risk_level, "Medium")
        self.assertEqual(report.data_completeness, 1.0)
        self.assertEqual(report.confidence_score, 0.9)


if __name__ == "__main__":
    unittest.main()
