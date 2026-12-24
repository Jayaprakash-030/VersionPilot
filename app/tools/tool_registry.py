"""The tool registry: one object whose methods are the steps the LangGraph agents can run.

ToolRegistry wraps VersionPilot's existing modules (the V1 pipeline,
dependency parser, release notes fetcher, changelog analyzer, deprecated API
scanner and migration planner) so that no step ever raises; each returns a
dict with "status" "ok" or "error". Its main user is app/agents/evidence_node.py.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
from typing import Any

from app.analysis.changelog_analyzer import ChangelogAnalyzer
from app.core.dependency_parser import fetch_dependencies
from app.analysis.deprecated_api_scanner import DeprecatedAPIScanner
from app.analysis.migration_planner import MigrationPlanner
from app.core.pipeline import run_pipeline
from app.analysis.release_notes_fetcher import (
    fetch_release_notes as _fetch_release_notes,
)
from app.analysis.release_notes_fetcher import (
    fetch_dependency_release_notes as _fetch_dep_release_notes,
)


class ToolRegistry:
    """Wraps existing VersionPilot modules as callable tools.

    Every method returns either::

        {"status": "ok", ...data}

    or on failure::

        {"status": "error", "error": "<message>"}

    This means callers never crash; they just record failures. The class
    holds no state, so one instance can be reused for a whole run.
    """

    # ------------------------------------------------------------------
    # Repo cloning
    # ------------------------------------------------------------------

    def clone_repo(self, repo_url: str) -> dict[str, Any]:
        """Shallow-clone a repo to a temp directory so its code can be scanned.

        Shallow means only the latest commit is downloaded (``git clone
        --depth=1``). Needs git installed and gives up after 120 seconds.

        Returns ``{"status": "ok", "repo_path": "<tmp_dir>"}`` on success,
        or ``{"status": "error", "error": "<message>"}`` on failure.
        On success the caller is responsible for deleting the temp directory;
        the evidence node does this after the deprecated API scan. On failure
        the temp directory is deleted here, so nothing is left behind.
        """
        tmp_dir: str | None = None
        try:
            tmp_dir = tempfile.mkdtemp(prefix="versionpilot-")
            result = subprocess.run(
                ["git", "clone", "--depth=1", repo_url, tmp_dir],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if result.returncode != 0:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return {"status": "error", "error": result.stderr.strip()}
            return {"status": "ok", "repo_path": tmp_dir}
        except Exception as exc:
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            return {"status": "error", "error": str(exc)}

    # ------------------------------------------------------------------
    # V1 pipeline
    # ------------------------------------------------------------------

    def run_v1_pipeline(
        self, repo_url: str, config_path: str = "config/scoring_v1.yaml"
    ) -> dict[str, Any]:
        """Run the full V1 pipeline and return the HealthReport as a dict.

        The V1 pipeline (app/core/pipeline.py) is the original straight-line
        health check: GitHub activity, outdated dependencies and known
        vulnerabilities, turned into scores.

        Args:
            repo_url: The GitHub repository to check.
            config_path: The YAML file with the scoring weights.

        Returns:
            On success: run_id, health_score, risk_level, repo_metrics,
            dependency_metrics, security_metrics, breakdown, failed_steps,
            data_completeness and confidence_score.
        """
        try:
            report = run_pipeline(repo_url=repo_url, config_path=config_path)
            return {
                "status": "ok",
                "run_id": report.run_id,
                "health_score": report.health_score,
                "risk_level": report.risk_level,
                "repo_metrics": {
                    "stars": report.repo_metrics.stars,
                    "forks": report.repo_metrics.forks,
                    "last_commit_days": report.repo_metrics.last_commit_days,
                    "last_release_days": report.repo_metrics.last_release_days,
                    "open_issues": report.repo_metrics.open_issues,
                    "closed_issues": report.repo_metrics.closed_issues,
                },
                "dependency_metrics": {
                    "total_dependencies": report.dependency_metrics.total_dependencies,
                    "outdated_dependencies": report.dependency_metrics.outdated_dependencies,
                },
                "security_metrics": {
                    "critical": report.security_metrics.critical,
                    "high": report.security_metrics.high,
                    "medium": report.security_metrics.medium,
                    "low": report.security_metrics.low,
                },
                "breakdown": {
                    "activity_score": report.breakdown.activity_score,
                    "dependency_score": report.breakdown.dependency_score,
                    "security_score": report.breakdown.security_score,
                },
                "failed_steps": list(report.failed_steps),
                "data_completeness": report.data_completeness,
                "confidence_score": report.confidence_score,
            }
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

    # ------------------------------------------------------------------
    # Deprecated API scanner
    # ------------------------------------------------------------------

    def scan_deprecated_apis(
        self,
        repo_path: str,
        rules: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Scan every Python file in a local repo clone for uses of deprecated APIs.

        ``rules`` should be LLM-extracted (or ``{}`` when none were found);
        None counts as ``{}``. With no rules nothing can match, and
        rules_source says "no_rules_extracted" instead of "dynamic".

        Returns:
            On success: rules_source, finding_count and findings (each a
            dict). On failure the dict also carries rules_source.
        """
        effective_rules = rules if rules is not None else {}
        rules_source = "dynamic" if effective_rules else "no_rules_extracted"
        try:
            scanner = DeprecatedAPIScanner(rules=effective_rules)
            findings = scanner.scan_repository_path(repo_path)
            return {
                "status": "ok",
                "rules_source": rules_source,
                "finding_count": len(findings),
                "findings": [f.to_dict() for f in findings],
            }
        except Exception as exc:
            return {
                "status": "error",
                "rules_source": rules_source,
                "error": str(exc),
            }

    # ------------------------------------------------------------------
    # Dependency name list (needed for per-dependency release notes)
    # ------------------------------------------------------------------

    def list_dependencies(self, repo_url: str) -> dict[str, Any]:
        """Return the dependencies parsed from the repo's files, each with its name and version.

        Uses dependency_parser.fetch_dependencies, which downloads the repo's
        requirements.txt and pyproject.toml from GitHub. The evidence node
        uses the result to fetch release notes per dependency.

        Returns:
            On success: "dependencies", a list of {"name", "version"} dicts
            (version is None when the package is not pinned).
        """
        try:
            specs = fetch_dependencies(repo_url)
            return {
                "status": "ok",
                "dependencies": [
                    {"name": s.name, "version": s.version} for s in specs
                ],  # version may be None if unpinned,
            }
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

    def fetch_dependency_names(self, repo_url: str) -> dict[str, Any]:
        """Old name for list_dependencies, kept until the evidence node switches to the new name.

        The old name suggested it returned names only, but it returns names
        and versions. Remove this once nothing calls it.
        """
        return self.list_dependencies(repo_url)

    # ------------------------------------------------------------------
    # Release notes fetcher
    # ------------------------------------------------------------------

    def fetch_release_notes(self, repo_url: str) -> dict[str, Any]:
        """Fetch the latest release notes from GitHub for a repo URL.

        Returns:
            On success: notes_text ("" when there are none) and has_notes.
        """
        try:
            notes_text = _fetch_release_notes(repo_url)
            return {
                "status": "ok",
                "notes_text": notes_text or "",
                "has_notes": notes_text is not None,
            }
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

    def fetch_dependency_release_notes(
        self, package_name: str, version: str | None = None
    ) -> dict[str, Any]:
        """Fetch release notes for a PyPI package by name, from ``version`` up to the latest release.

        Passes through the fetcher's dict, whose status can be "ok",
        "up_to_date" or "not_found".
        """
        try:
            result = _fetch_dep_release_notes(package_name, version)
            return {"status": result.get("status", "ok"), **result}
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

    # ------------------------------------------------------------------
    # Changelog analyzer
    # ------------------------------------------------------------------

    def analyze_changelog(
        self,
        notes_text: str,
        package_name: str,
        from_version: str = "unknown",
        to_version: str = "latest",
    ) -> dict[str, Any]:
        """Analyze changelog/release notes text for breaking changes and deprecations.

        Uses ChangelogAnalyzer, which matches keywords line by line (no LLM).
        On success the analyzer's result is merged into the reply.
        """
        try:
            analyzer = ChangelogAnalyzer()
            result = analyzer.analyze_release_notes(
                package_name=package_name,
                from_version=from_version,
                to_version=to_version,
                notes_text=notes_text,
            )
            return {"status": "ok", **result}
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

    # ------------------------------------------------------------------
    # Migration planner
    # ------------------------------------------------------------------

    def generate_migration_plan(
        self,
        deprecated_findings: list[dict[str, Any]],
        breaking_change_analysis: dict[str, Any],
    ) -> dict[str, Any]:
        """Generate ordered migration steps from deprecated API findings and breaking changes.

        Uses MigrationPlanner. On success the planner's result is merged into
        the reply.
        """
        try:
            planner = MigrationPlanner()
            result = planner.generate_plan(
                deprecated_findings=deprecated_findings,
                breaking_change_analysis=breaking_change_analysis,
            )
            return {"status": "ok", **result}
        except Exception as exc:
            return {"status": "error", "error": str(exc)}
