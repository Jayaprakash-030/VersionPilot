"""VersionPilot checks exposed as read-only MCP tools.

Every function here returns a plain dict with ``"status": "ok"`` or
``"status": "error"`` plus an ``error`` and a ``next_step`` hint, so an agent
always knows what to do next. None of them writes files, installs packages or
runs project code. They read the project folder and query PyPI, OSV and
GitHub release notes over the network.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from packaging.version import InvalidVersion, Version

from app.analysis.changelog_analyzer import ChangelogAnalyzer
from app.analysis.deprecated_api_scanner import DeprecatedAPIScanner
from app.analysis.release_notes_fetcher import (
    ReleaseNotesFetcherError,
    fetch_dependency_release_notes,
    fetch_release_notes_span,
    resolve_pin_lower_bound,
)
from app.core.dependency_freshness import (
    DependencyFreshnessError,
    check_dependency_freshness,
)
from app.core.dependency_parser import DependencyParserError
from app.core.models import DependencySpec
from app.local_scan import analyze_local_project
from app.core.retry import RetryError, run_with_retry
from app.core.vulnerability_scanner import (
    _SEVERITY_RANK,
    _dependency_to_osv_query,
    classify_vulnerability,
)

from .project import (
    NoDependencyFilesError,
    ProjectPathError,
    file_inside_project,
    find_import_sites,
    iter_python_files,
    load_dependencies,
    relative_path,
    resolve_project_path,
)

MAX_DEPENDENCIES = 100
MAX_LIST_ITEMS = 25
NOTES_EXCERPT_CHARS = 3000

# Rules extractor factory: returns an object with
# build_rules_dict(package, notes_text) and last_extraction_status.
# The default imports the LLM-backed RulesExtractor lazily, because it needs
# the openai package and an OPENAI_API_KEY; tests swap it out.
RulesExtractorFactory = Callable[[], Any]


def _default_rules_extractor() -> Any:
    from app.tools.rules_extractor import RulesExtractor

    return RulesExtractor()


_rules_extractor_factory: RulesExtractorFactory = _default_rules_extractor


def set_rules_extractor_factory(factory: RulesExtractorFactory | None) -> None:
    """Swap how deprecation rules are extracted (None restores the default)."""
    global _rules_extractor_factory
    _rules_extractor_factory = factory or _default_rules_extractor


# ----------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------


def _error(message: str, next_step: str) -> dict[str, Any]:
    return {"status": "error", "error": message, "next_step": next_step}


def _project_error(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, ProjectPathError):
        return _error(str(exc), "Pass the absolute path of the project's root folder.")
    if isinstance(exc, NoDependencyFilesError):
        return _error(
            str(exc),
            "Pass the folder that holds the project's requirements.txt or pyproject.toml.",
        )
    if isinstance(exc, DependencyParserError):
        return _error(
            f"Could not read the project's dependencies: {exc}",
            "Check that requirements.txt or pyproject.toml in the project is valid.",
        )
    return _error(str(exc), "Try again, or report this as a VersionPilot bug.")


def _current_version(spec: DependencySpec) -> str | None:
    return resolve_pin_lower_bound(spec.version)


def _query_osv(dependencies: list[DependencySpec], timeout_seconds: int = 8) -> list[dict]:
    """Run one OSV batch query (read-only) and return its per-dependency results."""
    if not dependencies:
        return []
    payload = {"queries": [_dependency_to_osv_query(dep) for dep in dependencies]}
    request = Request(
        "https://api.osv.dev/v1/querybatch",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "versionpilot-mcp",
        },
        method="POST",
    )

    def _operation() -> dict:
        with urlopen(request, timeout=timeout_seconds) as response:
            return json.loads(response.read().decode("utf-8"))

    data = run_with_retry(_operation)
    results = data.get("results", []) if isinstance(data, dict) else []
    return results if isinstance(results, list) else []


def _vulnerabilities_by_package(
    dependencies: list[DependencySpec],
) -> tuple[dict[str, dict[str, Any]], str | None]:
    """Map package name to {severity, ids} for packages with known vulnerabilities."""
    try:
        results = _query_osv(dependencies)
    except (RetryError, HTTPError, URLError, TimeoutError) as exc:
        return {}, f"OSV lookup failed: {exc}"

    found: dict[str, dict[str, Any]] = {}
    for dep, result in zip(dependencies, results):
        vulns = result.get("vulns", []) if isinstance(result, dict) else []
        if not isinstance(vulns, list) or not vulns:
            continue
        highest = "low"
        ids: list[str] = []
        for vuln in vulns:
            if not isinstance(vuln, dict):
                continue
            severity = classify_vulnerability(vuln)
            if _SEVERITY_RANK[severity] > _SEVERITY_RANK[highest]:
                highest = severity
            if vuln.get("id"):
                ids.append(str(vuln["id"]))
        found[dep.name] = {"severity": highest, "ids": ids[:10]}
    return found, None


def _releases_link(upstream_repo_url: str | None, package: str) -> str:
    if upstream_repo_url:
        return f"{upstream_repo_url}/releases"
    return f"https://pypi.org/project/{package}/#history"


def _fetch_notes(
    package: str, from_version: str | None, to_version: str | None
) -> dict[str, Any]:
    """Fetch release notes between two versions (to_version None means latest)."""
    meta = fetch_dependency_release_notes(package, from_version)
    if meta.get("status") == "not_found":
        return meta

    latest = meta.get("latest_version")
    upstream = meta.get("upstream_repo_url")
    from_resolved = resolve_pin_lower_bound(from_version)
    if to_version and latest and to_version != latest and upstream and from_resolved:
        try:
            span = fetch_release_notes_span(upstream, from_resolved, to_version)
        except ReleaseNotesFetcherError:
            span = ""
        meta = {
            **meta,
            "status": "ok",
            "to_version": to_version,
            "source": "github_release_span" if span.strip() else "none",
            "notes_text": span,
        }
    return meta


def _changelog_findings(package: str, notes: dict[str, Any]) -> dict[str, Any]:
    analysis = ChangelogAnalyzer().analyze_release_notes(
        package_name=package,
        from_version=str(notes.get("from_version") or "unknown"),
        to_version=str(notes.get("to_version") or "latest"),
        notes_text=str(notes.get("notes_text") or ""),
    )
    breaking = [f["text"] for f in analysis["findings"] if f["category"] == "breaking_change"]
    deprecations = [f["text"] for f in analysis["findings"] if f["category"] == "deprecation"]
    return {"breaking_changes": breaking, "deprecations": deprecations}


# ----------------------------------------------------------------------
# Tools
# ----------------------------------------------------------------------


def health_report(project_path: str) -> dict[str, Any]:
    """Score a local project's dependencies: outdated packages and known vulnerabilities."""
    try:
        root = resolve_project_path(project_path)
        report = analyze_local_project(root)
    except Exception as exc:  # noqa: BLE001
        return _project_error(exc)

    specs = [DependencySpec(d["name"], d.get("version")) for d in report["dependencies"]]
    vulns, osv_error = _vulnerabilities_by_package(specs[:MAX_DEPENDENCIES])

    rows = []
    for dep in report["dependencies"]:
        row = {
            "package": dep["name"],
            "declared": dep.get("version"),
            "latest": dep.get("latest_version"),
            "gap": dep.get("gap_level") if dep.get("freshness_status") == "ok" else dep.get("freshness_status"),
            "outdated": dep.get("outdated", False),
        }
        if dep["name"] in vulns:
            row["vulnerability"] = vulns[dep["name"]]
        rows.append(row)

    result: dict[str, Any] = {
        "status": "ok",
        "project_path": report["project_path"],
        "health_score": report["health_score"],
        "risk_level": report["risk_level"],
        "breakdown": report["breakdown"],
        "summary": {
            "total_dependencies": report["dependency_metrics"]["total_dependencies"],
            "outdated": report["dependency_metrics"]["outdated_dependencies"],
            "vulnerabilities_by_severity": report["security_metrics"],
            "vulnerable_packages": sorted(vulns),
        },
        "dependency_files": report["dependency_files"],
        "dependencies": rows[:MAX_DEPENDENCIES],
        "confidence_score": report["confidence_score"],
        "notes": ["GitHub activity is not part of a local health score"],
    }
    warnings = list(report.get("dependency_file_errors") or [])
    warnings += [f"{k}: {v}" for k, v in (report.get("failed_reasons") or {}).items()]
    if osv_error:
        warnings.append(osv_error)
    if len(rows) > MAX_DEPENDENCIES:
        warnings.append(f"Only the first {MAX_DEPENDENCIES} dependencies are listed")
    if warnings:
        result["warnings"] = warnings
    return result


def scan_project(project_path: str, include_minor: bool = False) -> dict[str, Any]:
    """List dependencies with an upgrade waiting, ranked by how much code imports them."""
    try:
        root = resolve_project_path(project_path)
        specs = load_dependencies(str(root))
    except Exception as exc:  # noqa: BLE001
        return _project_error(exc)

    wanted = {"major", "minor"} if include_minor else {"major"}
    try:
        rows = check_dependency_freshness(specs[:MAX_DEPENDENCIES])
    except DependencyFreshnessError as exc:
        return _error(f"PyPI lookup failed: {exc}", "Check the network connection and try again.")

    candidates: list[dict[str, Any]] = []
    lookup_failed: list[str] = []
    for row in rows:
        if row["status"] == "lookup_failed":
            lookup_failed.append(row["name"])
        if row["status"] != "ok" or row["gap_level"] not in wanted:
            continue
        sites = find_import_sites(root, row["name"])
        files = sorted({s["file"] for s in sites})
        candidates.append(
            {
                "package": row["name"],
                "declared": row["current_version"],
                "latest": row["latest_version"],
                "gap": row["gap_level"],
                "files_importing": len(files),
                "import_sites": len(sites),
                "sample_files": files[:5],
            }
        )

    candidates.sort(
        key=lambda c: (c["gap"] == "major", c["files_importing"], c["import_sites"]),
        reverse=True,
    )
    result: dict[str, Any] = {
        "status": "ok",
        "project_path": str(root),
        "upgrades_waiting": candidates[:MAX_LIST_ITEMS],
        "total_waiting": len(candidates),
        "next_step": "Call check_upgrade for a package to see which lines would break.",
    }
    if lookup_failed:
        result["warnings"] = [f"PyPI lookup failed for: {', '.join(lookup_failed[:10])}"]
    return result


def get_breaking_changes(
    package: str, from_version: str, to_version: str | None = None
) -> dict[str, Any]:
    """Breaking changes and deprecations in a package's release notes between two versions."""
    if not package or not package.strip():
        return _error("package is empty", "Pass a PyPI package name, e.g. 'pydantic'.")
    if not from_version or resolve_pin_lower_bound(from_version) is None:
        return _error(
            f"Could not read from_version {from_version!r}",
            "Pass a version like '1.10.2'.",
        )
    if to_version:
        try:
            Version(to_version)
        except InvalidVersion:
            return _error(f"Could not read to_version {to_version!r}", "Pass a version like '2.5.0'.")

    package = package.strip()
    try:
        notes = _fetch_notes(package, from_version, to_version)
    except ReleaseNotesFetcherError as exc:
        return _error(str(exc), "Check the network connection and try again.")
    if notes.get("status") == "not_found":
        return _error(f"{package} is not on PyPI", "Check the package name.")
    if notes.get("status") == "up_to_date":
        return {
            "status": "ok",
            "package": package,
            "from_version": notes.get("from_version"),
            "to_version": notes.get("to_version"),
            "up_to_date": True,
            "breaking_changes": [],
            "deprecations": [],
        }

    findings = _changelog_findings(package, notes)
    text = str(notes.get("notes_text") or "")
    result = {
        "status": "ok",
        "package": package,
        "from_version": notes.get("from_version"),
        "to_version": notes.get("to_version"),
        "notes_source": notes.get("source"),
        "source_link": _releases_link(notes.get("upstream_repo_url"), package),
        "breaking_changes": findings["breaking_changes"][:MAX_LIST_ITEMS],
        "deprecations": findings["deprecations"][:MAX_LIST_ITEMS],
        "confidence": "regex_heuristic",
        "notes_excerpt": text[:NOTES_EXCERPT_CHARS],
        "notes_truncated": len(text) > NOTES_EXCERPT_CHARS,
    }
    if not text.strip():
        result["next_step"] = (
            "No release notes were found for this range. Read the package's changelog "
            "or migration guide at source_link before upgrading."
        )
    return result


def check_upgrade(
    project_path: str, package: str, target_version: str | None = None
) -> dict[str, Any]:
    """Which lines of this project would break if ``package`` moved to ``target_version``."""
    try:
        root = resolve_project_path(project_path)
        specs = load_dependencies(str(root))
    except Exception as exc:  # noqa: BLE001
        return _project_error(exc)
    if not package or not package.strip():
        return _error("package is empty", "Pass a PyPI package name, e.g. 'pydantic'.")
    package = package.strip()

    def _norm(name: str) -> str:
        return re.sub(r"[-_.]+", "-", name).lower()

    spec = next((s for s in specs if _norm(s.name) == _norm(package)), None)
    current = _current_version(spec) if spec else None
    if spec is None:
        return _error(
            f"{package} is not declared in this project's dependencies",
            "Call health_report to see the declared packages.",
        )
    if current is None:
        return _error(
            f"{package} has no version pin, so there is nothing to upgrade from",
            "Call get_breaking_changes with the installed version as from_version.",
        )

    try:
        notes = _fetch_notes(package, spec.version, target_version)
    except ReleaseNotesFetcherError as exc:
        return _error(str(exc), "Check the network connection and try again.")
    if notes.get("status") == "not_found":
        return _error(f"{package} is not on PyPI", "Check the package name.")

    to_version = notes.get("to_version") or target_version
    source_link = _releases_link(notes.get("upstream_repo_url"), package)
    base = {
        "status": "ok",
        "project_path": str(root),
        "package": package,
        "from_version": current,
        "to_version": to_version,
        "source_link": source_link,
    }
    if notes.get("status") == "up_to_date":
        return {**base, "up_to_date": True, "breakages": [], "review_hints": []}

    notes_text = str(notes.get("notes_text") or "")
    findings = _changelog_findings(package, notes)

    rules_status = "not_run"
    rules: dict[str, Any] = {}
    if notes_text.strip():
        try:
            extractor = _rules_extractor_factory()
            rules = extractor.build_rules_dict(package, notes_text) or {}
            rules_status = str(getattr(extractor, "last_extraction_status", "ok"))
        except ImportError:
            rules_status = "unavailable"
        except Exception as exc:  # noqa: BLE001
            rules_status = f"error: {exc}"

    breakages: list[dict[str, Any]] = []
    if rules:
        scanner = DeprecatedAPIScanner(rules=rules)
        for file_path in iter_python_files(root):
            try:
                found = scanner.scan_python_file(str(file_path))
            except Exception:  # noqa: BLE001
                continue
            for item in found:
                breakages.append(
                    {
                        "file": relative_path(root, item.file_path),
                        "line": item.line,
                        "old_api": item.symbol,
                        "replacement": item.replacement,
                        "severity": item.severity,
                        "note": item.note,
                        "source_link": source_link,
                        "confidence": "ast_scan",
                    }
                )

    sites = find_import_sites(root, package)
    result = {
        **base,
        "breakages": breakages[:MAX_LIST_ITEMS * 2],
        "breakage_count": len(breakages),
        "review_hints": findings["breaking_changes"][:10],
        "deprecations_in_notes": findings["deprecations"][:10],
        "rules_status": rules_status,
        "import_sites": sites[:MAX_LIST_ITEMS],
        "import_site_count": len(sites),
        "notes_source": notes.get("source"),
    }
    if not breakages:
        if rules_status == "unavailable" or rules_status.startswith("error"):
            result["next_step"] = (
                "No rules could be extracted (no LLM available), so lines were not checked. "
                "Review import_sites against review_hints."
            )
        else:
            result["next_step"] = (
                "No deprecated API calls were found in the code. Still review review_hints."
            )
    else:
        result["next_step"] = "Call suggest_fix on a breakage to get a before/after line."
    return result


_FROM_IMPORT = re.compile(r"^(\s*)from\s+([\w.]+)\s+import\s+([\w]+)(\s+as\s+\w+)?\s*(#.*)?$")


def _rewrite_line(before: str, old_api: str, replacement: str) -> str | None:
    """Rewrite one line only when it is clearly safe; otherwise return None.

    Safe cases: the full dotted ``old_api`` appears in the line, or the line is
    ``from <module> import <name>`` for that symbol. A bare method name is never
    swapped, because ``obj.append`` may not be the deprecated API at all.
    """
    if not old_api or not replacement or " " in replacement:
        return None
    full = re.compile(rf"(?<![\w.]){re.escape(old_api)}(?![\w])")
    if full.search(before):
        return full.sub(replacement, before, count=1)

    match = _FROM_IMPORT.match(before)
    if match and "." in old_api and "." in replacement:
        old_module, old_name = old_api.rsplit(".", 1)
        new_module, new_name = replacement.rsplit(".", 1)
        indent, module, name, alias, comment = match.groups()
        if module == old_module and name == old_name:
            # Keep the old local name working when the new name differs.
            if not alias and new_name != old_name:
                alias = f" as {old_name}"
            tail = f"  {comment}" if comment else ""
            return f"{indent}from {new_module} import {new_name}{alias or ''}{tail}"
    return None


def suggest_fix(
    project_path: str,
    file: str,
    line: int,
    old_api: str,
    replacement: str = "",
    source_link: str = "",
) -> dict[str, Any]:
    """Suggest a before/after line for one breakage. Reads the file; never edits it."""
    try:
        root = resolve_project_path(project_path)
        path = file_inside_project(root, file)
    except Exception as exc:  # noqa: BLE001
        return _project_error(exc)

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        return _error(f"Could not read {file}: {exc}", "Check the file path.")
    if not isinstance(line, int) or line < 1 or line > len(lines):
        return _error(f"Line {line} is outside {file}", "Pass the line from check_upgrade.")

    before = lines[line - 1]
    after = _rewrite_line(before, old_api.strip(), replacement.strip().strip("`"))

    result: dict[str, Any] = {
        "status": "ok",
        "file": relative_path(root, path),
        "line": line,
        "before": before,
        "after": after if after != before else None,
        "old_api": old_api,
        "replacement": replacement,
        "source_link": source_link or None,
    }
    if result["after"] is None:
        result["confidence"] = "manual"
        result["next_step"] = (
            "No safe one-line rewrite; apply the replacement by hand using the note and source."
        )
    else:
        result["confidence"] = "text_substitution"
        result["next_step"] = "Review the change, apply it, and run the tests."
    return result


UPGRADE_PLAN_PROMPT = """\
Upgrade {package}{target} in the project at {project_path} using VersionPilot.

1. Call check_upgrade with project_path, package and target_version.
2. For each breakage, call suggest_fix and apply the change yourself.
3. Read review_hints and check the import_sites they could affect.
4. Change the version pin, install, and run the project's tests.
5. Report what you changed and anything you could not fix.
"""


def upgrade_plan_prompt(project_path: str, package: str, target_version: str = "") -> str:
    """Text of the upgrade_plan prompt."""
    target = f" to {target_version}" if target_version else " to its latest version"
    return UPGRADE_PLAN_PROMPT.format(
        package=package, target=target, project_path=project_path
    )
