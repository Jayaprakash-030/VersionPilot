"""The tool registry: one object whose methods are the steps the LangGraph agents can run.

ToolRegistry wraps VersionPilot's existing modules (the V1 pipeline,
dependency parser, release notes fetcher, changelog analyzer, deprecated API
scanner and migration planner) so that no step ever raises; each returns a
dict with "status" "ok" or "error". Its main user is versionpilot/agents/evidence_node.py.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from typing import Any

from versionpilot.analysis.changelog_analyzer import ChangelogAnalyzer
from versionpilot.core.dependency_parser import fetch_dependencies
from versionpilot.analysis.api_diff import compare_package_versions
from versionpilot.analysis.deprecated_api_scanner import DeprecatedAPIScanner
from versionpilot.analysis.migration_planner import MigrationPlanner
from versionpilot.core.github_client import GitHubClientError, parse_repo_url
from versionpilot.core.pipeline import is_transient_error, run_pipeline
from versionpilot.analysis.release_notes_fetcher import (
    fetch_release_notes as _fetch_release_notes,
)
from versionpilot.analysis.release_notes_fetcher import (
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
        """Shallow-clone a GitHub repo to a temp directory so its code can be scanned.

        Shallow means only the latest commit is downloaded (``git clone
        --depth=1``). Only a link that parse_repo_url accepts is cloned, and
        always as the plain https://github.com/<owner>/<repo> address, so a
        GitLab link, a local path or anything git would read as an option is
        refused without running git. The address goes after ``--`` and git
        is told never to ask for a password (GIT_TERMINAL_PROMPT=0), so a
        private repo fails at once instead of waiting. Needs git installed
        and gives up after 120 seconds.

        Returns ``{"status": "ok", "repo_path": "<tmp_dir>"}`` on success,
        or ``{"status": "error", "error": "<message>", "transient": bool}``
        on failure, where transient says whether trying again could help
        (a timeout or a network error, not a bad link or a missing repo).
        On success the caller is responsible for deleting the temp directory;
        the evidence node does this after the deprecated API scan. On failure
        the temp directory is deleted here, so nothing is left behind.
        """
        try:
            ref = parse_repo_url(repo_url)
        except GitHubClientError as exc:
            return {"status": "error", "error": str(exc), "transient": False}
        clone_url = f"https://github.com/{ref.owner}/{ref.repo}"

        tmp_dir: str | None = None
        try:
            tmp_dir = tempfile.mkdtemp(prefix="versionpilot-")
            result = subprocess.run(
                ["git", "clone", "--depth=1", "--", clone_url, tmp_dir],
                capture_output=True,
                text=True,
                timeout=120,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
            if result.returncode != 0:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                stderr = result.stderr.strip()
                return {
                    "status": "error",
                    "error": stderr,
                    "transient": _git_error_is_transient(stderr),
                }
            return {"status": "ok", "repo_path": tmp_dir}
        except Exception as exc:
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            transient = isinstance(
                exc, (subprocess.TimeoutExpired, TimeoutError, ConnectionError)
            )
            return {"status": "error", "error": str(exc), "transient": transient}

    # ------------------------------------------------------------------
    # V1 pipeline
    # ------------------------------------------------------------------

    def run_v1_pipeline(
        self, repo_url: str, config_path: str = "config/scoring_v1.yaml"
    ) -> dict[str, Any]:
        """Run the full V1 pipeline and return the HealthReport as a dict.

        The V1 pipeline (versionpilot/core/pipeline.py) is the original straight-line
        health check: GitHub activity, outdated dependencies and known
        vulnerabilities, turned into scores.

        Args:
            repo_url: The GitHub repository to check.
            config_path: The YAML file with the scoring weights.

        Returns:
            On success: run_id, health_score, risk_level, repo_metrics,
            dependency_metrics, security_metrics, breakdown, failed_steps,
            failed_reasons (the error message for each failed step),
            permanent_failure (True when a retry cannot help, such as a
            repository GitHub does not know), transient_failed_steps (the
            failed steps a retry could fix), data_completeness and
            confidence_score.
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
                "failed_reasons": dict(report.failed_reasons),
                "permanent_failure": report.permanent_failure,
                "transient_failed_steps": list(report.transient_failed_steps),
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

        ``rules`` come from the LLM's reading of the release notes, the
        old-vs-new API comparison, or both merged (or ``{}`` when none were
        found); None counts as ``{}``. With no rules nothing can match, and
        rules_source says "no_rules_extracted" instead of "dynamic".

        Returns:
            On success: rules_source, rule_sources (which kinds of rule were
            used, such as ["api_diff", "changelog"]), finding_count, findings
            (each a dict with its own "source") and skipped_files (files that could not be read or parsed, such
            as a very deeply nested one). On failure the dict also carries
            rules_source.
        """
        effective_rules = rules if rules is not None else {}
        rules_source = "dynamic" if effective_rules else "no_rules_extracted"
        try:
            scanner = DeprecatedAPIScanner(rules=effective_rules)
            findings = scanner.scan_repository_path(repo_path)
            return {
                "status": "ok",
                "rules_source": rules_source,
                "rule_sources": _rule_sources(effective_rules),
                "finding_count": len(findings),
                "findings": [f.to_dict() for f in findings],
                "skipped_files": list(scanner.skipped_files),
            }
        except Exception as exc:
            return {
                "status": "error",
                "rules_source": rules_source,
                "error": str(exc),
            }

    # ------------------------------------------------------------------
    # Old-vs-new API comparison
    # ------------------------------------------------------------------

    def compare_package_apis(
        self,
        package: str,
        from_version: str | None,
        to_version: str | None,
    ) -> dict[str, Any]:
        """Compare the public API of two versions of a package (versionpilot/analysis/api_diff.py).

        Needs no LLM. Returns the api_diff result dict: status ("ok",
        "partial", "skipped", "unavailable" or "error"), reason, changes and
        rules (in the scanner's rules shape, each marked source "api_diff").
        Never raises.
        """
        try:
            return compare_package_versions(package, from_version, to_version)
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "reason": str(exc), "changes": [], "rules": {}}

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
            (version is None when the package is not pinned). On failure the
            dict also says whether the error was "transient" (a network
            problem a retry could fix).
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
            return {
                "status": "error",
                "error": str(exc),
                "transient": is_transient_error(exc),
            }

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


# Phrases in git's error output that point to a network problem rather than
# a bad or missing repository.
_TRANSIENT_GIT_MARKERS = (
    "could not resolve host",
    "connection timed out",
    "connection reset",
    "connection refused",
    "operation timed out",
    "failed to connect",
    "early eof",
    "rpc failed",
    "the remote end hung up unexpectedly",
    "http 429",
    "error: 429",
    "error: 500",
    "error: 502",
    "error: 503",
    "error: 504",
)


def _rule_sources(rules: dict[str, Any]) -> list[str]:
    """List the sources behind a rules dict ("changelog", "api_diff"), sorted; "changelog+api_diff" counts as both."""
    found: set[str] = set()
    for package_rules in rules.values():
        for meta in (package_rules or {}).get("deprecated_symbols", {}).values():
            source = str((meta or {}).get("source") or "changelog")
            found.update(source.split("+"))
    return sorted(found)


def _git_error_is_transient(stderr: str) -> bool:
    """Return True when git's error output points to a network problem a retry could fix."""
    text = stderr.casefold()
    return any(marker in text for marker in _TRANSIENT_GIT_MARKERS)
