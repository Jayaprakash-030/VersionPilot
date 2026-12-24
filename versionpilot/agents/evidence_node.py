"""The evidence node: runs every data-gathering tool for the repo and stores what it found.

In LangGraph (a library for wiring the steps of an AI workflow into a graph), a
node is one step and the state is the shared dictionary every node reads and
updates. This node runs first, and again after each recovery pass, before the
scoring node. It reads repo_url and repo_path; collects GitHub, dependency and
vulnerability numbers, release notes, breaking changes, deprecated-API use in
the code and a migration plan; and writes them to the state with a provenance
record (where each piece came from and whether it worked). Main entry point:
evidence_node.
"""

from __future__ import annotations

import shutil
from datetime import datetime, timezone

from versionpilot.agents.migration_filter import filter_migration_plan
from versionpilot.agents.state import VersionPilotState
from versionpilot.agents.llm_client import merge_llm_usage
from versionpilot.analysis.api_diff import merge_rules
from versionpilot.tools.rules_extractor import RulesExtractor
from versionpilot.tools.tool_registry import ToolRegistry


# Most packages compared per run, so a project with many dependencies does
# not spend minutes downloading them all.
MAX_API_DIFF_PACKAGES = 20


def _now_iso() -> str:
    """Return the current UTC time as an ISO-8601 timestamp string."""
    return datetime.now(timezone.utc).isoformat()


def evidence_node(state: VersionPilotState) -> dict:
    """Run all the evidence tools in order and return the collected signals.

    Most steps are plain rules, but two can call an LLM (large language
    model): the rules extractor, which reads release notes for deprecated
    APIs, and the migration filter. Each step is logged in
    provenance, and a failure is recorded instead of stopping the run.
    Steps, in order:
    1. Run the V1 pipeline: GitHub activity, dependency counts, vulnerabilities.
    2. Fetch the repo's dependency names and versions (skipped, like the
       clone in step 4, when the V1 pipeline found a permanent failure such
       as a link that is not a GitHub repository).
    3. For each dependency, fetch release notes and compare the public API
       of the current and latest versions (api_diff, no LLM needed, for at
       most MAX_API_DIFF_PACKAGES packages per run); if there are notes,
       have the LLM extract deprecation rules and scan the notes for
       breaking changes.
    4. Scan the code for deprecated-API use with both kinds of rule merged
       (api_diff.merge_rules; each finding says where it came from). With
       no repo_path, the repo is cloned to a temporary folder first and
       deleted after the scan.
    5. Gather all breaking-change findings into one summary.
    6. Build a migration plan, then let the migration filter drop noisy
       steps, and work out migration_analysis_completeness.

    Reads state keys: repo_url, repo_path, config_version, provenance, failed_steps, migration_analysis_failed_steps, agent_trace,
    telemetry.

    Returns:
        A dict with repo_metrics, dependency_metrics, security_metrics,
        deprecated_findings, breaking_change_analysis, migration_plan,
        migration_analysis_completeness, migration_analysis_failed_steps,
        provenance, failed_steps, failed_reasons (an error message per
        failed step), permanent_failure (True when the V1 pipeline says a
        retry cannot help), transient_failed_steps (failed steps whose error
        was a passing network problem, the only ones a retry can fix),
        agent_trace and telemetry.
    """
    registry = ToolRegistry()
    extractor = RulesExtractor()  # handles LLM unavailability internally

    provenance: list[dict] = list(state.get("provenance", []))
    failed_steps: list[str] = list(state.get("failed_steps", []))
    migration_failed_steps: list[str] = list(
        state.get("migration_analysis_failed_steps", [])
    )
    migration_checks_total = 0
    migration_checks_complete = 0
    trace: list[dict] = list(state.get("agent_trace", []))
    telemetry = dict(state.get("telemetry") or {})

    def record_migration_check(step: str, status: str) -> None:
        """Count one migration-related check toward the migration completeness score.

        "skipped" is not counted at all. "ok", "up_to_date" and
        "no_notes_available" count as complete; any other status counts as
        failed and adds the step name to the migration failed-steps list.
        """
        nonlocal migration_checks_total, migration_checks_complete
        if status == "skipped":
            return
        migration_checks_total += 1
        # Non-error outcomes (including empty/up-to-date notes) count as complete.
        if status in {"ok", "up_to_date", "no_notes_available"}:
            migration_checks_complete += 1
        elif step not in migration_failed_steps:
            migration_failed_steps.append(step)

    # ------------------------------------------------------------------
    # Step 1: V1 pipeline (repo metrics, dependency counts, security)
    # ------------------------------------------------------------------
    config_version = state.get("config_version", "config/scoring_v1.yaml")
    pipeline_result = registry.run_v1_pipeline(state["repo_url"], config_version)
    provenance.append(
        {
            "source": "v1_pipeline",
            "timestamp": _now_iso(),
            "status": pipeline_result.get("status", "ok"),
        }
    )
    if pipeline_result.get("status") == "error":
        failed_steps.append("v1_pipeline")

    # Merge any failed steps reported by the V1 pipeline itself
    for step in pipeline_result.get("failed_steps", []):
        if step not in failed_steps:
            failed_steps.append(step)
    failed_reasons: dict[str, str] = dict(pipeline_result.get("failed_reasons") or {})
    if pipeline_result.get("status") == "error":
        failed_reasons["v1_pipeline"] = str(pipeline_result.get("error", ""))
    permanent_failure = bool(pipeline_result.get("permanent_failure", False))
    transient_failed_steps: list[str] = list(
        pipeline_result.get("transient_failed_steps") or []
    )

    def record_failure(step: str, result: dict) -> None:
        """Add a failed step with its error message, and note it as retryable when the tool said so."""
        if step not in failed_steps:
            failed_steps.append(step)
        if result.get("error"):
            failed_reasons[step] = str(result["error"])
        if result.get("transient") and step not in transient_failed_steps:
            transient_failed_steps.append(step)

    # A bad link or a repository GitHub does not know will fail every
    # network step the same way, so none of them is tried.
    if permanent_failure:
        skip_reason = "; ".join(
            f"{step}: {reason}" for step, reason in failed_reasons.items()
        ) or "permanent failure"
        for source in ("list_dependencies", "clone_repo"):
            provenance.append(
                {
                    "source": source,
                    "timestamp": _now_iso(),
                    "status": "skipped",
                    "reason": skip_reason,
                }
            )

    # ------------------------------------------------------------------
    # Step 2: Fetch dependency names for per-dependency release notes
    # ------------------------------------------------------------------
    if permanent_failure:
        dep_names_result: dict = {"status": "skipped", "dependencies": []}
    else:
        dep_names_result = registry.list_dependencies(state["repo_url"])
        provenance.append(
            {
                "source": "list_dependencies",
                "timestamp": _now_iso(),
                "status": dep_names_result.get("status", "ok"),
            }
        )
        if dep_names_result.get("status") == "error":
            record_failure("list_dependencies", dep_names_result)
    record_migration_check(
        "list_dependencies", dep_names_result.get("status", "ok")
    )
    dependencies: list[dict] = dep_names_result.get("dependencies", [])
    dependency_names = [item["name"] for item in dependencies]

    # ------------------------------------------------------------------
    # Step 3: Per-dependency release notes + LLM rule extraction + changelog analysis
    # ------------------------------------------------------------------
    combined_rules: dict = {}
    api_rules: dict = {}
    api_diff_runs = 0
    breaking_changes_list: list[dict] = []

    for dep in dependencies:
        name = dep["name"]
        version = dep.get("version")
        notes_result = registry.fetch_dependency_release_notes(name, version)
        provenance.append(
            {
                "source": f"release_notes:{name}",
                "timestamp": _now_iso(),
                "status": notes_result.get("status", "ok"),
            }
        )
        record_migration_check(
            f"release_notes:{name}", notes_result.get("status", "ok")
        )

        # Compare the old and new versions' code directly. This needs no
        # LLM and catches removals the release notes never mention. It does
        # not count toward migration completeness: it adds evidence, and a
        # package whose compiled code cannot be read should not look like a
        # failed step.
        api_from = notes_result.get("from_version")
        api_to = notes_result.get("to_version") or notes_result.get("latest_version")
        if notes_result.get("status") in ("ok", "no_notes_available") and api_from and api_to:
            if api_diff_runs >= MAX_API_DIFF_PACKAGES:
                api_result: dict = {
                    "status": "skipped",
                    "reason": f"only {MAX_API_DIFF_PACKAGES} packages are compared per run",
                }
            else:
                api_diff_runs += 1
                api_result = registry.compare_package_apis(name, api_from, api_to)
                if not isinstance(api_result, dict):
                    api_result = {"status": "skipped", "reason": "no comparison result"}
            api_entry = {
                "source": f"api_diff:{name}",
                "timestamp": _now_iso(),
                "status": str(api_result.get("status", "error")),
                "from_version": str(api_from),
                "to_version": str(api_to),
                "change_count": int(api_result.get("change_count") or 0),
            }
            if api_result.get("reason"):
                api_entry["reason"] = str(api_result["reason"])
            provenance.append(api_entry)
            if isinstance(api_result.get("rules"), dict):
                api_rules.update(api_result["rules"])

        notes_text = notes_result.get("notes_text", "")
        if not notes_text:
            continue

        # LLM extracts deprecation rules and exposes whether an empty result was verified.
        # An odd LLM reply must not stop the run, so any error here only
        # costs this package its rules.
        # "partial" means some rules came back but names may be missing
        # (a cut-off answer, or notes too long to read in full).
        extraction_error = ""
        extraction_warning = ""
        try:
            pkg_rules = extractor.build_rules_dict(name, notes_text)
            extraction_status = extractor.last_extraction_status
            extraction_error = getattr(extractor, "last_extraction_error", "")
            extraction_warning = getattr(extractor, "last_extraction_warning", "")
        except Exception as exc:  # noqa: BLE001
            pkg_rules = {}
            extraction_status = "error"
            extraction_error = str(exc)
        if extraction_status not in {"ok", "partial", "unavailable", "error", "skipped"}:
            extraction_status = "ok"
        extraction_entry = {
            "source": f"rules_extraction:{name}",
            "timestamp": _now_iso(),
            "status": extraction_status,
        }
        if isinstance(extraction_error, str) and extraction_error and extraction_status == "error":
            extraction_entry["error"] = extraction_error
        if isinstance(extraction_warning, str) and extraction_warning and extraction_status == "partial":
            extraction_entry["warning"] = extraction_warning
        provenance.append(extraction_entry)
        record_migration_check(f"rules_extraction:{name}", extraction_status)
        if pkg_rules:
            combined_rules.update(pkg_rules)

        # Deterministic changelog analysis for breaking changes
        changelog_result = registry.analyze_changelog(
            notes_text,
            name,
            from_version=notes_result.get("from_version") or "unknown",
            to_version=(
                notes_result.get("to_version")
                or notes_result.get("latest_version")
                or "latest"
            ),
        )
        provenance.append(
            {
                "source": f"changelog:{name}",
                "timestamp": _now_iso(),
                "status": changelog_result.get("status", "ok"),
            }
        )
        record_migration_check(
            f"changelog:{name}", changelog_result.get("status", "ok")
        )
        if changelog_result.get("status") == "ok":
            breaking_changes_list.append(changelog_result)

    # ------------------------------------------------------------------
    # Step 4: Deprecated API scan (auto-clone if repo_path not provided)
    # ------------------------------------------------------------------
    deprecated_findings: list[dict] = []
    repo_path: str = state.get("repo_path") or ""
    cloned_tmp: str | None = None

    if not repo_path and not permanent_failure:
        clone_result = registry.clone_repo(state["repo_url"])
        provenance.append(
            {
                "source": "clone_repo",
                "timestamp": _now_iso(),
                "status": clone_result.get("status", "ok"),
            }
        )
        if clone_result.get("status") == "ok":
            repo_path = clone_result["repo_path"]
            cloned_tmp = repo_path
        else:
            record_failure("clone_repo", clone_result)
            record_migration_check("deprecated_api_scan", "error")

    if repo_path:
        try:
            # Use LLM-extracted rules when present; empty dict means "no rules
            # found" — do NOT fall back to the static stub JSON.
            scan_result = registry.scan_deprecated_apis(
                repo_path,
                rules=merge_rules(combined_rules, api_rules) if api_rules else combined_rules,
            )
            scan_entry = {
                "source": "deprecated_api_scan",
                "timestamp": _now_iso(),
                "status": scan_result.get("status", "ok"),
                "rules_source": scan_result.get("rules_source", "unknown"),
            }
            if isinstance(scan_result.get("rule_sources"), list):
                scan_entry["rule_sources"] = list(scan_result["rule_sources"])
            if scan_result.get("skipped_files"):
                scan_entry["skipped_files"] = list(scan_result["skipped_files"])
            provenance.append(scan_entry)
            if scan_result.get("status") == "ok":
                deprecated_findings = scan_result.get("findings", [])
            else:
                record_failure("deprecated_api_scan", scan_result)
            record_migration_check(
                "deprecated_api_scan", scan_result.get("status", "ok")
            )
        except Exception as exc:
            record_failure("deprecated_api_scan", {"error": str(exc)})
            record_migration_check("deprecated_api_scan", "error")
            provenance.append(
                {
                    "source": "deprecated_api_scan",
                    "timestamp": _now_iso(),
                    "status": "error",
                    "error": str(exc),
                }
            )
        finally:
            if cloned_tmp:
                shutil.rmtree(cloned_tmp, ignore_errors=True)

    # ------------------------------------------------------------------
    # Step 5: Aggregate breaking change analysis
    # ------------------------------------------------------------------
    breaking_change_analysis = {
        "packages": breaking_changes_list,
        "findings": [
            {
                **finding,
                "package": pkg_result.get("package", "unknown"),
                "from_version": pkg_result.get("from_version"),
                "to_version": pkg_result.get("to_version"),
            }
            for pkg_result in breaking_changes_list
            for finding in pkg_result.get("findings", [])
        ],
        "total_packages_analyzed": len(breaking_changes_list),
    }

    # ------------------------------------------------------------------
    # Step 6: Migration plan
    # ------------------------------------------------------------------
    migration_result = registry.generate_migration_plan(
        deprecated_findings, breaking_change_analysis
    )
    provenance.append(
        {
            "source": "migration_planner",
            "timestamp": _now_iso(),
            "status": migration_result.get("status", "ok"),
        }
    )
    if migration_result.get("status") == "error":
        record_failure("migration_planner", migration_result)
    record_migration_check("migration_planner", migration_result.get("status", "ok"))
    migration_plan = migration_result if migration_result.get("status") == "ok" else {}

    filter_result = filter_migration_plan(
        repo_url=state["repo_url"],
        migration_plan=migration_plan,
        telemetry=telemetry,
    )
    telemetry = filter_result["telemetry"]
    provenance.append(
        {
            "source": "migration_filter",
            "timestamp": _now_iso(),
            "status": filter_result.get("status", "ok"),
            "reason": filter_result.get("reason", ""),
            "candidate_count": filter_result.get("candidate_count", 0),
            "kept_count": filter_result.get("kept_count", 0),
            "dropped_count": filter_result.get("dropped_count", 0),
        }
    )
    if filter_result.get("status") == "error":
        record_migration_check("migration_filter", "error")
    else:
        record_migration_check("migration_filter", "skipped" if filter_result.get("status") == "skipped" else "ok")
    migration_plan = filter_result["migration_plan"]
    migration_completeness = (
        round(migration_checks_complete / migration_checks_total, 2)
        if migration_checks_total
        else 1.0
    )

    trace.append(
        {
            "node": "evidence",
            "status": "complete",
            "tools_run": len(provenance),
            "deps_analyzed": len(dependency_names),
            "failed_steps": list(failed_steps),
            "migration_analysis_completeness": migration_completeness,
            "migration_analysis_failed_steps": list(migration_failed_steps),
        }
    )

    # One shared RulesExtractor client may make many calls — merge its totals once.
    if extractor.llm is not None:
        telemetry = merge_llm_usage(telemetry, extractor.llm)

    return {
        "repo_metrics": pipeline_result.get("repo_metrics", {}),
        "dependency_metrics": pipeline_result.get("dependency_metrics", {}),
        "security_metrics": pipeline_result.get("security_metrics", {}),
        "deprecated_findings": deprecated_findings,
        "breaking_change_analysis": breaking_change_analysis,
        "migration_plan": migration_plan,
        "migration_analysis_completeness": migration_completeness,
        "migration_analysis_failed_steps": migration_failed_steps,
        "provenance": provenance,
        "failed_steps": failed_steps,
        "failed_reasons": failed_reasons,
        "permanent_failure": permanent_failure,
        "transient_failed_steps": transient_failed_steps,
        "agent_trace": trace,
        "telemetry": telemetry,
    }
