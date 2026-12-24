"""Shared data records passed between the core modules and the pipeline.

Every record here is a frozen dataclass (a simple, read-only bundle of named
fields). The fetchers fill in RepoMetrics, DependencySpec and SecurityMetrics,
the scorer produces ScoreBreakdown, and pipeline.run_pipeline returns the final
HealthReport that the CLI and agents turn into output.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List


@dataclass(frozen=True)
class RepoMetrics:
    """Activity numbers for one GitHub repository, used for the activity score.

    Filled in by github_client.fetch_repo_metrics.

    Attributes:
        stars: Number of GitHub stars.
        forks: Number of forks.
        last_commit_days: Days since the last push to the repo.
        last_release_days: Days since the latest GitHub release, or None if the
            repo has no release or it could not be fetched.
        open_issues: Open issue count as GitHub reports it (GitHub's number
            also includes open pull requests).
        closed_issues: Closed issue count from GitHub search, 0 if unavailable.
    """
    stars: int
    forks: int
    last_commit_days: int
    last_release_days: int | None
    open_issues: int
    closed_issues: int


@dataclass(frozen=True)
class DependencyMetrics:
    """How many dependencies a project has and how many are outdated.

    Attributes:
        total_dependencies: Number of unique dependencies found.
        outdated_dependencies: How many of them are behind their latest
            release by a gap the scoring config counts (for example "major").
    """
    total_dependencies: int
    outdated_dependencies: int


@dataclass(frozen=True)
class DependencySpec:
    """One dependency as written in a requirements or pyproject file.

    Attributes:
        name: Package name, normalized the way PyPI does it (PEP 503):
            lower case, with runs of "-", "_" and "." turned into one "-".
            "Typing_Extensions" becomes "typing-extensions".
        version: One version to compare against PyPI: the pin for
            "requests==2.31.0" ("2.31.0"), or the lowest version a range
            allows, so ">=2.0,<3" gives "2.0". It is not an installed version.
            None when nothing is given or the rule has no lower bound ("<3").
        specifier: The full version rule, cleaned up, for example
            ">=2.0,<3" or "!=1.5". None when no rule was given.
    """
    name: str
    version: str | None = None
    specifier: str | None = None


@dataclass(frozen=True)
class SecurityMetrics:
    """Known-vulnerability counts grouped by severity level.

    Each count is the number of dependencies whose worst known vulnerability
    has that severity, not the total number of vulnerabilities.

    Attributes:
        critical: Dependencies whose worst issue is critical.
        high: Dependencies whose worst issue is high.
        medium: Dependencies whose worst issue is medium.
        low: Dependencies whose worst issue is low.
    """
    critical: int
    high: int
    medium: int
    low: int


@dataclass(frozen=True)
class ScoreBreakdown:
    """The three component scores (each 0 to 100) behind the overall health score.

    Attributes:
        activity_score: How active and maintained the repo looks.
        dependency_score: How up to date the dependencies are.
        security_score: How free of known vulnerabilities the dependencies are.
    """
    activity_score: float
    dependency_score: float
    security_score: float


@dataclass(frozen=True)
class HealthReport:
    """The complete result of one health-check run on a GitHub repository.

    Built by pipeline.run_pipeline and printed or saved by the CLI.

    Attributes:
        run_id: Short id made from the repo URL and config version.
        repo_url: The GitHub repository that was checked.
        config_version: Version string of the scoring config used.
        health_score: Weighted overall score from 0 to 100 (higher is healthier).
        risk_level: "Low", "Medium", "High", or "Unknown" when key data was missing.
        breakdown: The three component scores.
        repo_metrics: Raw GitHub activity numbers.
        dependency_metrics: Dependency and outdated counts.
        security_metrics: Vulnerability counts by severity.
        failed_steps: Names of data-collection steps that failed.
        failed_reasons: Error message for each failed step, keyed by step name.
        data_completeness: Share of evidence collected, from 0.0 to 1.0.
        confidence_score: How much to trust the result, from 0.0 to 1.0.
        permanent_failure: True when running again cannot help, because the
            URL is not a GitHub repository link or GitHub says the repository
            does not exist (or is private).
        transient_failed_steps: The failed steps whose error was a passing
            network problem (timeout, dropped connection, rate limit or
            server error), so running again could help.
    """
    run_id: str
    repo_url: str
    config_version: str
    health_score: float
    risk_level: str
    breakdown: ScoreBreakdown
    repo_metrics: RepoMetrics
    dependency_metrics: DependencyMetrics
    security_metrics: SecurityMetrics
    failed_steps: List[str]
    failed_reasons: Dict[str, str]
    data_completeness: float
    confidence_score: float
    permanent_failure: bool = False
    transient_failed_steps: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Turn this report, nested records included, into a plain dictionary for JSON output."""
        return asdict(self)
