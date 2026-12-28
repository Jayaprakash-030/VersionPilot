"""The read-only checks the MCP server offers to AI coding agents.

Tools: health_report, scan_project, get_breaking_changes, check_upgrade and
suggest_fix, plus upgrade_plan_prompt. Each returns a plain dict with "status"
"ok", or "error" with an "error" message and a "next_step" hint, so an agent
always knows what to do next. None writes files, installs packages or runs
project code; they read the project folder and query PyPI (the Python package
index), OSV (a public database of known vulnerabilities) and GitHub release notes.

None of them needs an LLM key. check_upgrade and get_breaking_changes also
compare the old and new versions' code directly (versionpilot/analysis/api_diff.py,
no AI involved) so removed functions and changed arguments show up even when
the release notes say nothing; check_upgrade lists the project lines those
changes break in api_diff_breakages. check_upgrade and suggest_fix return evidence
and instructions so the calling AI does the judging; see judging.py for who
judges and sampling.py for asking the client's model through MCP sampling.
The instruction and hint wording comes from versionpilot/prompts.py, and judged
breakages follow the answer shape in versionpilot/breakage_schema.py.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from packaging.version import InvalidVersion, Version

from versionpilot.analysis import api_diff
from versionpilot.analysis.changelog_analyzer import ChangelogAnalyzer
from versionpilot.analysis.deprecated_api_scanner import DeprecatedAPIScanner
from versionpilot.analysis.release_notes_fetcher import (
    ReleaseNotesFetcherError,
    fetch_release_notes_for_range,
    resolve_pin_lower_bound,
)
from versionpilot.core.dependency_freshness import (
    DependencyFreshnessError,
    check_dependency_freshness,
)
from versionpilot.core.dependency_parser import DependencyParserError
from versionpilot.core.models import DependencySpec
from versionpilot.local_scan import analyze_local_project
from versionpilot.core.retry import RetryError, run_with_retry
from versionpilot.core.vulnerability_scanner import (
    _SEVERITY_RANK,
    _dependency_to_osv_query,
    classify_vulnerability,
)

from versionpilot import prompts
from versionpilot.breakage_schema import BREAKAGE_JSON_SCHEMA, validate_breakages

from . import judging
from .project import (
    MAX_FILE_BYTES,
    NoDependencyFilesError,
    ProjectPathError,
    WalkStats,
    clip_line,
    file_inside_project,
    find_import_sites,
    find_usage_sites,
    list_python_files,
    load_dependencies,
    package_matcher,
    read_context,
    relative_path,
    require_dependency_file,
    resolve_project_path,
)

MAX_DEPENDENCIES = 100
MAX_LIST_ITEMS = 25
NOTES_EXCERPT_CHARS = 3000
# Version lists keep the first and last MAX_VERSIONS_EACH_END releases.
MAX_VERSIONS_EACH_END = 20
# Upper bound for one tool reply, in bytes of JSON.
MAX_REPLY_BYTES = 100_000
MAX_NOTE_CHARS = 1000

# check_upgrade and get_breaking_changes fields that quote release notes or
# project code, named in the reply so the calling agent treats them as data.
CHECK_UPGRADE_UNTRUSTED_FIELDS = [
    "evidence.breaking_changes",
    "evidence.deprecations",
    "evidence.names_in_notes",
    "evidence.release_notes_excerpt",
    "evidence.usage_sites[].code",
    "evidence.usage_sites[].context",
    "evidence.usage_sites[].note_lines",
    "breakages[].reason",
    "breakages[].release_note_line",
    "breakages[].replacement",
    "api_diff.changes",
    "api_diff_breakages[].reason",
    "evidence.api_changes",
    "evidence.possible_breakages[].code",
    "evidence.possible_breakages[].context",
    "evidence.possible_breakages[].reason",
]
BREAKING_CHANGES_UNTRUSTED_FIELDS = [
    "breaking_changes",
    "deprecations",
    "names_in_notes",
    "notes_excerpt",
    "api_diff.changes",
]
SUGGEST_FIX_UNTRUSTED_FIELDS = ["before", "context", "note", "replacement"]

# How the old and new versions are compared: a function taking (package,
# from_version, to_version) and returning api_diff.compare_package_versions'
# result dict. Tests swap it with set_api_diff_function.
ApiDiffFunction = Callable[[str, Any, Any], dict]
_api_diff_function: ApiDiffFunction = api_diff.compare_package_versions
MAX_API_CHANGES_LISTED = 25


def set_api_diff_function(function: ApiDiffFunction | None) -> None:
    """Swap how two package versions are compared (None restores api_diff.compare_package_versions)."""
    global _api_diff_function
    _api_diff_function = function or api_diff.compare_package_versions


def _compare_apis(package: str, from_version: Any, to_version: Any) -> dict[str, Any]:
    """Run the old-vs-new API comparison, turning any error into an "error" result."""
    try:
        result = _api_diff_function(package, from_version, to_version)
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "reason": str(exc), "changes": [], "rules": {}}
    return result if isinstance(result, dict) else {"status": "error", "reason": "no result", "changes": [], "rules": {}}


def _api_diff_summary(result: dict[str, Any]) -> dict[str, Any]:
    """The part of an API comparison result that goes into a tool reply: status, counts and the first changes."""
    changes = [c for c in result.get("changes") or [] if isinstance(c, dict)]
    summary: dict[str, Any] = {
        "source": api_diff.SOURCE,
        "status": result.get("status"),
        "from_version": result.get("from_version"),
        "to_version": result.get("to_version"),
        "change_count": len(changes),
        "changes": [
            {
                "symbol": clip_line(str(c.get("symbol", ""))),
                "kind": str(c.get("kind", "")).lower(),
                "severity": c.get("severity"),
                "description": clip_line(str(c.get("description", "")), MAX_NOTE_CHARS),
                **({"replacement": clip_line(str(c["replacement"]))} if c.get("replacement") else {}),
            }
            for c in _rank_changes(changes)[:MAX_API_CHANGES_LISTED]
        ],
        "changes_truncated": len(changes) > MAX_API_CHANGES_LISTED,
    }
    if result.get("reason"):
        summary["reason"] = clip_line(str(result["reason"]), MAX_NOTE_CHARS)
    return summary


def _rank_changes(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Put the changes users are most likely to hit first: serious ones, then short (top-level) names."""
    rank = {"high": 0, "medium": 1, "low": 2}
    return sorted(
        changes,
        key=lambda c: (
            rank.get(str(c.get("severity")), 3),
            min((str(p).count(".") for p in c.get("public_paths") or [c.get("symbol", "")]), default=9),
            str(c.get("symbol", "")),
        ),
    )


# Rules extractor factory: returns an object with
# build_rules_dict(package, notes_text) and last_extraction_status.
# Only used when VERSIONPILOT_MCP_JUDGE=server. The default imports the
# LLM-backed RulesExtractor lazily, because it needs a provider package and
# key; tests swap it out.
RulesExtractorFactory = Callable[[], Any]


def _default_rules_extractor() -> Any:
    """Create the standard RulesExtractor, which asks an LLM (large language model) for deprecated APIs.

    The import happens here, on first use, because RulesExtractor needs an
    LLM provider and key (OpenAI, Anthropic or Gemini, see versionpilot/agents/llm_client.py);
    without one it reports "unavailable".
    """
    from versionpilot.tools.rules_extractor import RulesExtractor

    return RulesExtractor()


_rules_extractor_factory: RulesExtractorFactory = _default_rules_extractor


def set_rules_extractor_factory(factory: RulesExtractorFactory | None) -> None:
    """Swap how deprecation rules are extracted (None restores the default).

    Tests use this to plug in a fake extractor so no real LLM is called.

    Args:
        factory: A function with no arguments that returns an object with
            build_rules_dict(package, notes_text) and last_extraction_status,
            or None to go back to _default_rules_extractor.
    """
    global _rules_extractor_factory
    _rules_extractor_factory = factory or _default_rules_extractor


# ----------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------


def _error(message: str, next_step: str) -> dict[str, Any]:
    """Build the standard error reply: status "error", the message, and a hint for what to try next."""
    return {"status": "error", "error": message, "next_step": next_step}


def _project_error(exc: Exception) -> dict[str, Any]:
    """Turn a problem with the project folder into an error reply with a fitting next-step hint.

    Handles a bad path, a folder with no dependency files and a dependency
    file that cannot be read. Anything else gets a general "try again, or
    report a bug" hint.
    """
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
    """Return the version the project is on now (the lowest version its pin allows), or None if unpinned."""
    return resolve_pin_lower_bound(spec.version)


def _query_osv(dependencies: list[DependencySpec], timeout_seconds: int = 8) -> list[dict]:
    """Run one OSV batch query (read-only) and return its per-dependency results.

    Sends every dependency's name and version to OSV in a single request and
    retries temporary failures through run_with_retry. Called by
    _vulnerabilities_by_package.

    Returns:
        One result per dependency, in the same order as ``dependencies``
        ([] when there are none or the reply has no results list).

    Raises:
        RetryError, HTTPError, URLError or TimeoutError when the lookup fails.
    """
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
        """Send the prepared request once and return the decoded JSON reply; run_with_retry calls this for each try."""
        with urlopen(request, timeout=timeout_seconds) as response:
            return json.loads(response.read().decode("utf-8"))

    data = run_with_retry(_operation)
    results = data.get("results", []) if isinstance(data, dict) else []
    return results if isinstance(results, list) else []


def _vulnerabilities_by_package(
    dependencies: list[DependencySpec],
) -> tuple[dict[str, dict[str, Any]], str | None]:
    """Map package name to {severity, ids} for packages with known vulnerabilities.

    Asks OSV once (_query_osv). For each package with vulnerabilities it keeps
    the highest severity found (low, medium, high or critical, from
    classify_vulnerability) and up to 10 vulnerability ids. Packages with
    none are left out. Used by health_report.

    Returns:
        A pair: the mapping, and an error message or None. A failed OSV lookup
        gives ({}, message) instead of raising, so the report can still be built.
    """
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
    """Return where a person can read the package's release history: its GitHub releases page if known, else its PyPI history page."""
    if upstream_repo_url:
        return f"{upstream_repo_url}/releases"
    return f"https://pypi.org/project/{package}/#history"


def _fetch_notes(
    package: str, from_version: str | None, to_version: str | None
) -> dict[str, Any]:
    """Fetch the release notes for every version between from_version and to_version (None means latest).

    Uses fetch_release_notes_for_range, which reads GitHub releases, changelog
    files and PyPI for each version the upgrade crosses, so a big jump such as
    1.10 to 2.0 includes the notes of every release in between. Used by
    get_breaking_changes and check_upgrade.

    Returns:
        The fetcher's dict, with keys such as status ("ok", "up_to_date",
        "not_found" or "no_notes_available"), from_version, to_version,
        latest_version, upstream_repo_url, source, notes_text,
        versions_in_range, versions_without_notes and versions_truncated.

    Raises:
        ReleaseNotesFetcherError: If PyPI cannot be reached or gives a bad reply.
    """
    return fetch_release_notes_for_range(package, from_version, to_version)


def _shorten_versions(versions: list[Any]) -> tuple[list[str], int]:
    """Keep the first and last MAX_VERSIONS_EACH_END versions of a long list, and return its full length."""
    items = [clip_line(v, 40) for v in versions]
    keep = MAX_VERSIONS_EACH_END
    if len(items) > 2 * keep:
        items = items[:keep] + items[-keep:]
    return items, len(versions)


def _range_coverage(notes: dict[str, Any]) -> dict[str, Any]:
    """Say which versions in the upgrade range had notes, so the reader knows what the evidence covers.

    A list longer than 2 * MAX_VERSIONS_EACH_END keeps only its first and
    last releases; "<key>_count" then gives the full number, so one call on a
    package with thousands of releases stays small.

    Returns:
        versions_in_range (the releases the upgrade crosses),
        versions_without_notes (releases no source had notes for) and
        versions_truncated (releases left out to keep the notes short),
        plus a count for each list that was shortened.
    """
    coverage: dict[str, Any] = {}
    for key in ("versions_in_range", "versions_without_notes", "versions_truncated"):
        items, total = _shorten_versions(list(notes.get(key) or []))
        coverage[key] = items
        if total > len(items):
            coverage[f"{key}_count"] = total
            coverage.setdefault("version_lists_shortened", True)
    return coverage


def _clip_lines(lines: list[Any]) -> list[str]:
    """Cut each release-note line to MAX_LINE_CHARS (see project.clip_line)."""
    return [clip_line(line) for line in lines]


def _clip_excerpt(text: str) -> str:
    """Return the first NOTES_EXCERPT_CHARS of the notes with each line cut to MAX_LINE_CHARS."""
    return "\n".join(clip_line(line) for line in text[:NOTES_EXCERPT_CHARS].splitlines())


def _reply_size(result: dict[str, Any]) -> int:
    """Size of a tool reply in bytes of JSON."""
    return len(json.dumps(result, default=str).encode("utf-8"))


def fit_reply(result: dict[str, Any], limit: int = MAX_REPLY_BYTES) -> dict[str, Any]:
    """Shrink a check_upgrade reply until it is at most ``limit`` bytes of JSON.

    Takes away, in order and only as far as needed: the code context of the
    usage sites (from the last site back), usage sites themselves (keeping
    the flagged ones, which are sorted first), breakages past the first ten,
    and the release-notes excerpt. Each step is recorded in
    "reply_truncated" so the caller knows the answer is partial. Changes the
    dict in place and also returns it.
    """
    if _reply_size(result) <= limit:
        return result
    cuts: list[str] = []
    evidence = result.get("evidence") or {}
    sites = evidence.get("usage_sites") or []
    for site in reversed(sites):
        if _reply_size(result) <= limit:
            break
        if site.pop("context", None) is not None:
            if "usage site context" not in cuts:
                cuts.append("usage site context")
    while sites and _reply_size(result) > limit and len(sites) > 1:
        sites.pop()
        evidence["usage_sites_truncated"] = True
        if "usage sites" not in cuts:
            cuts.append("usage sites")
    breakages = result.get("breakages") or []
    if _reply_size(result) > limit and len(breakages) > 10:
        del breakages[10:]
        cuts.append("breakages past the first 10")
    possible = evidence.get("possible_breakages") or []
    for entry in reversed(possible):
        if _reply_size(result) <= limit:
            break
        if entry.pop("context", None) is not None and "possible breakage context" not in cuts:
            cuts.append("possible breakage context")
    if _reply_size(result) > limit and len(possible) > 10:
        del possible[10:]
        cuts.append("possible_breakages past the first 10")
    api_hits = result.get("api_diff_breakages") or []
    if _reply_size(result) > limit and len(api_hits) > 10:
        del api_hits[10:]
        cuts.append("api_diff_breakages past the first 10")
    api_changes = (result.get("api_diff") or {}).get("changes") or []
    if _reply_size(result) > limit and len(api_changes) > 5:
        del api_changes[5:]
        result["api_diff"]["changes_truncated"] = True
        cuts.append("api_diff changes past the first 5")
    if _reply_size(result) > limit and evidence.get("release_notes_excerpt"):
        evidence["release_notes_excerpt"] = ""
        evidence["release_notes_truncated"] = True
        cuts.append("release notes excerpt")
    if cuts:
        result["reply_truncated"] = (
            f"Reply cut to stay under {limit // 1000} KB; removed: {', '.join(cuts)}."
        )
    return result


def _changelog_findings(package: str, notes: dict[str, Any]) -> dict[str, Any]:
    """Pick out the breaking-change and deprecation lines from fetched release notes.

    Uses ChangelogAnalyzer, which matches keywords in the text (no LLM).

    Returns:
        {"breaking_changes": [...], "deprecations": [...]}, each a list of
        text lines from the notes, each cut to MAX_LINE_CHARS.
    """
    analysis = ChangelogAnalyzer().analyze_release_notes(
        package_name=package,
        from_version=str(notes.get("from_version") or "unknown"),
        to_version=str(notes.get("to_version") or "latest"),
        notes_text=str(notes.get("notes_text") or ""),
    )
    breaking = [f["text"] for f in analysis["findings"] if f["category"] == "breaking_change"]
    deprecations = [f["text"] for f in analysis["findings"] if f["category"] == "deprecation"]
    return {"breaking_changes": _clip_lines(breaking), "deprecations": _clip_lines(deprecations)}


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
    walk = WalkStats()
    files: list | None = None
    for row in rows:
        if row["status"] == "lookup_failed":
            lookup_failed.append(row["name"])
        if row["status"] != "ok" or row["gap_level"] not in wanted:
            continue
        if files is None:
            files = list_python_files(root, walk)
        sites = find_import_sites(root, row["name"], files=files, stats=walk)
        importing = sorted({s["file"] for s in sites})
        candidates.append(
            {
                "package": row["name"],
                "declared": row["current_version"],
                "latest": row["latest_version"],
                "gap": row["gap_level"],
                "files_importing": len(importing),
                "import_sites": len(sites),
                "sample_files": importing[:5],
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
    warnings = walk.warnings()
    if lookup_failed:
        warnings.insert(0, f"PyPI lookup failed for: {', '.join(lookup_failed[:10])}")
    if warnings:
        result["warnings"] = warnings
    return result


def get_breaking_changes(
    package: str, from_version: str, to_version: str | None = None
) -> dict[str, Any]:
    """Breaking changes and deprecations in a package's release notes between two versions.

    The notes cover every release from from_version up to to_version (the
    latest when None), and the reply lists which of those releases had no
    notes (versions_without_notes) or were cut to keep the notes short
    (versions_truncated). The "api_diff" field adds what changed in the
    code itself between the two versions (removed names, changed
    arguments), found by comparing them directly with no AI; the notes'
    findings are the "changelog" source and api_diff's are "api_diff".
    """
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
    named = judging.names_in_notes(
        findings["breaking_changes"], findings["deprecations"], package_matcher(package)
    )
    text = str(notes.get("notes_text") or "")
    result = {
        "status": "ok",
        "package": package,
        "from_version": notes.get("from_version"),
        "to_version": notes.get("to_version"),
        "notes_source": notes.get("source"),
        "source_link": _releases_link(notes.get("upstream_repo_url"), package),
        **_range_coverage(notes),
        "breaking_changes": findings["breaking_changes"][:MAX_LIST_ITEMS],
        "deprecations": findings["deprecations"][:MAX_LIST_ITEMS],
        "names_in_notes": {kind: sorted(names)[:MAX_LIST_ITEMS] for kind, names in named.items()},
        "confidence": "regex_heuristic",
        "notes_excerpt": _clip_excerpt(text),
        "notes_truncated": len(text) > NOTES_EXCERPT_CHARS,
        "api_diff": _api_diff_summary(
            _compare_apis(package, notes.get("from_version"), notes.get("to_version"))
        ),
        "untrusted_fields": BREAKING_CHANGES_UNTRUSTED_FIELDS,
        "untrusted_data_notice": prompts.UNTRUSTED_EVIDENCE_NOTICE,
    }
    if not text.strip():
        result["next_step"] = (
            "No release notes were found for this range. Read the package's changelog "
            "or migration guide at source_link before upgrading"
            + (", and check the API changes listed in api_diff." if result["api_diff"]["change_count"] else ".")
        )
    return result


MAX_USAGE_SITES = 60


def _note_line_naming(symbol: str, note_lines: list[str]) -> tuple[str, bool] | None:
    """Find the release-note line that names an API, for server-judge mode's citation.

    Looks for the full dotted name first, then its last part as a whole word
    (only when that part is at least judging.MIN_BARE_NAME_LENGTH letters).

    Returns:
        (the line, True when it names the full API), or None when no line names it.
    """
    for line in note_lines:
        if symbol in line:
            return line.strip(), True
    last = symbol.rsplit(".", 1)[-1]
    if len(last) >= judging.MIN_BARE_NAME_LENGTH:
        word = re.compile(rf"(?<![\w.]){re.escape(last)}(?!\w)")
        for line in note_lines:
            if word.search(line):
                return line.strip(), False
    return None


def _api_diff_hits(
    root: Any, rules: dict, files: list | None, source_link: str
) -> list[dict[str, Any]]:
    """Scan the project with rules and return each hit as a breakage-like dict with its source.

    Used for the API comparison's rules, whose findings need no release-note
    line: the two versions' code shows the change. Each hit has file, line,
    old_api, reason, replacement, severity, confidence ("high" for removed
    names and broken calls, "medium" for a changed default), source and
    source_link.
    """
    if not rules:
        return []
    scanner = DeprecatedAPIScanner(rules=rules)
    hits: list[dict[str, Any]] = []
    for file_path in files if files is not None else list_python_files(root):
        try:
            if file_path.stat().st_size > MAX_FILE_BYTES:
                continue
            found = scanner.scan_python_file(str(file_path))
        except Exception:  # noqa: BLE001
            continue
        for item in found:
            hits.append(
                {
                    "file": relative_path(root, item.file_path),
                    "line": item.line,
                    "old_api": item.symbol,
                    "reason": clip_line(item.note, MAX_NOTE_CHARS),
                    "replacement": item.replacement,
                    "severity": item.severity,
                    "confidence": "medium" if item.severity == "low" else "high",
                    "source": item.source,
                    "certainty": item.certainty,
                    "judged_by": "api_diff",
                    "source_link": source_link,
                }
            )
    hits.sort(key=lambda h: (h["file"], h["line"]))
    return hits


MAX_POSSIBLE_LISTED = 30


def _possible_entries(root: Any, hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turn "possible" scan hits into evidence for the judge: the line, the API it may use, why, and the code around it."""
    entries: list[dict[str, Any]] = []
    for hit in hits[:MAX_POSSIBLE_LISTED]:
        try:
            path = file_inside_project(root, hit["file"])
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            code = clip_line(lines[hit["line"] - 1].strip()) if 0 < hit["line"] <= len(lines) else ""
            context = read_context(path, hit["line"])
        except Exception:  # noqa: BLE001
            code, context = "", ""
        entries.append(
            {
                "file": hit["file"],
                "line": hit["line"],
                "code": code,
                "old_api": hit["old_api"],
                "reason": hit["reason"],
                "replacement": hit.get("replacement", ""),
                "source": hit.get("source"),
                "certainty": "possible",
                "context": context,
            }
        )
    return entries


def _add_possible_sites(sites: list[dict[str, Any]], possible: list[dict[str, Any]]) -> None:
    """Make each possible line a usage site too, so a judge may name it in a breakage."""
    by_key = {(s.get("file"), s.get("line")): s for s in sites}
    for entry in possible:
        key = (entry["file"], entry["line"])
        site = by_key.get(key)
        if site is None:
            site = {
                "file": entry["file"],
                "line": entry["line"],
                "code": entry["code"],
                "symbols": [entry["old_api"]],
                "context": entry["context"],
                "mentioned_in_notes": False,
            }
            sites.append(site)
            by_key[key] = site
        site["possible_api_change"] = entry["reason"]


def _server_breakages(
    root: Any,
    package: str,
    notes_text: str,
    source_link: str,
    files: list | None = None,
    api_rules: dict | None = None,
    possible_out: list | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """Find breaking lines with VersionPilot's own LLM, used only when VERSIONPILOT_MCP_JUDGE=server.

    The LLM extracts deprecated APIs from the notes (RulesExtractor) and an
    AST scan (DeprecatedAPIScanner) finds them in the code. Each hit becomes
    a breakage in the shared answer shape (versionpilot/breakage_schema.py): its
    release_note_line is the note line that names the API, and confidence is
    "high" when that line names the full API, "medium" when only its last
    part. A hit whose API no note line names is dropped, so an API the LLM
    made up cannot reach the result. Hits keep the rule's severity and
    method "ast_scan" as extra keys.

    api_rules (from the old-vs-new API comparison) are merged in with
    api_diff.merge_rules: a symbol both name keeps the LLM's replacement
    and note and gets source "changelog+api_diff". Hits from api_diff-only
    rules are left out here; check_upgrade reports them in
    api_diff_breakages. Hits that match only by method name ("possible")
    are not breakages; they are added to possible_out, when given, for the
    judge to confirm.

    Returns:
        The kept breakages, the dropped ones as {"file", "line", "why"}
        dicts, and the extraction status ("ok", "partial" when some API
        names may be missing, "unavailable", "skipped" or "error: ...").
    """
    if not notes_text.strip():
        return [], [], "skipped"
    try:
        extractor = _rules_extractor_factory()
        rules = extractor.build_rules_dict(package, notes_text) or {}
        status = str(getattr(extractor, "last_extraction_status", "ok"))
        if rules and api_rules:
            merged = api_diff.merge_rules(rules, api_rules)
            rules = {
                pkg: {
                    "deprecated_symbols": {
                        symbol: meta
                        for symbol, meta in body["deprecated_symbols"].items()
                        if meta.get("source") != api_diff.SOURCE
                    }
                }
                for pkg, body in merged.items()
            }
    except ImportError:
        return [], [], "unavailable"
    except Exception as exc:  # noqa: BLE001
        return [], [], f"error: {exc}"

    note_lines = [line for line in notes_text.splitlines() if line.strip()]
    candidates: list[dict[str, Any]] = []
    possible: list[dict[str, Any]] = []
    severity: dict[tuple[str, int], str] = {}
    sources: dict[tuple[str, int], str] = {}
    if rules:
        scanner = DeprecatedAPIScanner(rules=rules)
        for file_path in files if files is not None else list_python_files(root):
            try:
                if file_path.stat().st_size > MAX_FILE_BYTES:
                    continue
                found = scanner.scan_python_file(str(file_path))
            except Exception:  # noqa: BLE001
                continue
            for item in found:
                file = relative_path(root, item.file_path)
                if item.certainty == "possible":
                    possible.append(
                        {
                            "file": file,
                            "line": item.line,
                            "old_api": item.symbol,
                            "reason": clip_line(item.note, MAX_NOTE_CHARS),
                            "replacement": item.replacement,
                            "source": item.source,
                        }
                    )
                    continue
                cited = _note_line_naming(item.symbol, note_lines)
                candidates.append(
                    {
                        "file": file,
                        "line": item.line,
                        "old_api": item.symbol,
                        "reason": item.note,
                        "release_note_line": cited[0] if cited else "",
                        "replacement": item.replacement,
                        "confidence": "high" if cited and cited[1] else "medium",
                    }
                )
                severity[(file, item.line)] = item.severity
                sources[(file, item.line)] = item.source
    if possible_out is not None:
        possible_out.extend(possible)
    kept, dropped = validate_breakages(candidates, note_lines)
    breakages = [
        {
            **b.to_dict(),
            "severity": severity.get((b.file, b.line)),
            "source": sources.get((b.file, b.line), api_diff.CHANGELOG_SOURCE),
            "method": "ast_scan",
            "source_link": source_link,
            "judged_by": "server_llm",
        }
        for b in kept
    ]
    return breakages, dropped, status


def check_upgrade(
    project_path: str, package: str, target_version: str | None = None
) -> dict[str, Any]:
    """Gather the evidence on which lines of this project would break if ``package`` moved to ``target_version``.

    Needs no LLM key. It returns an evidence pack the calling AI judges from:
    the breaking-change and deprecation lines in the release notes, an
    excerpt of the notes, the API names those lines mention, and every place
    the project imports or uses the package, with the code around it and a
    mention_in_notes flag. It also returns plain scores (version gap, counts
    and an evidence-only upgrade risk) and short instructions telling the
    calling AI how to judge, with the answer format to use (answer_schema,
    see versionpilot/breakage_schema.py). "breakages" starts empty and "judged_by" is
    "calling_agent"; the MCP server may fill them in from the client's model
    (sampling), and VERSIONPILOT_MCP_JUDGE=server fills them with
    VersionPilot's own LLM instead.

    It also compares the old and new versions' code (api_diff, no AI). The
    "api_diff" field summarises what changed and "api_diff_breakages" lists
    the project lines those changes break, each with source "api_diff";
    usage sites on those lines get an "api_change" note. Breakages judged
    from the release notes carry source "changelog". Lines that match only
    by method name, where the object's class could not be worked out, are
    not counted as breakages: they go to evidence.possible_breakages, with
    the code around them, for the calling AI (or the client's model) to
    confirm by reading the code, and are added to usage_sites with a
    "possible_api_change" note so a judge can name them.

    Returns:
        A dict with status, project_path, package, from_version, to_version,
        source_link, notes_source, judged_by, instructions, answer_schema,
        prompts_version, breakages,
        breakage_count, api_diff, api_diff_breakages, api_diff_breakage_count, evidence (which also lists versions_in_range,
        versions_without_notes and versions_truncated, so the caller knows
        which releases the notes cover), scores and next_step; or an error
        dict.
    """
    try:
        root = resolve_project_path(project_path)
        specs = load_dependencies(str(root))
    except Exception as exc:  # noqa: BLE001
        return _project_error(exc)
    if not package or not package.strip():
        return _error("package is empty", "Pass a PyPI package name, e.g. 'pydantic'.")
    package = package.strip()

    def _norm(name: str) -> str:
        """Normalize a package name so "My_Package" and "my-package" compare equal (PyPI's naming rule)."""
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
        return {**base, "up_to_date": True, "breakages": [], "breakage_count": 0}

    notes_text = str(notes.get("notes_text") or "")
    findings = _changelog_findings(package, notes)
    belongs = package_matcher(package)
    named = judging.names_in_notes(
        findings["breaking_changes"], findings["deprecations"], belongs
    )

    walk = WalkStats()
    files = list_python_files(root, walk)
    sites = judging.flag_usage_sites(
        find_usage_sites(root, package, files=files, stats=walk), named
    )
    api_result = _compare_apis(package, current, to_version)
    api_rules = api_result.get("rules") if isinstance(api_result.get("rules"), dict) else {}
    all_api_hits = _api_diff_hits(root, api_rules, files, source_link)
    api_hits = [h for h in all_api_hits if h.get("certainty") != "possible"]
    possible_hits = [h for h in all_api_hits if h.get("certainty") == "possible"]
    api_by_site = {(h["file"], h["line"]): h["reason"] for h in api_hits}
    for site in sites:
        note = api_by_site.get((site.get("file"), site.get("line")))
        if note:
            site["api_change"] = note
    sites.sort(key=lambda s: (not s["mentioned_in_notes"], s["file"], s["line"]))
    flagged = sum(1 for s in sites if s["mentioned_in_notes"])
    import_count = len(find_import_sites(root, package, files=files))

    gap = judging.version_gap(current, to_version)
    risk, reason = judging.upgrade_risk(
        gap, len(findings["breaking_changes"]), sites, bool(notes_text.strip())
    )

    result: dict[str, Any] = {
        **base,
        "notes_source": notes.get("source"),
        "judged_by": "calling_agent",
        "instructions": prompts.CHECK_UPGRADE_INSTRUCTIONS,
        "answer_schema": BREAKAGE_JSON_SCHEMA,
        "prompts_version": prompts.PROMPTS_VERSION,
        "untrusted_fields": CHECK_UPGRADE_UNTRUSTED_FIELDS,
        "untrusted_data_notice": prompts.UNTRUSTED_EVIDENCE_NOTICE,
        "breakages": [],
        "breakage_count": 0,
        "api_diff": _api_diff_summary(api_result),
        "api_diff_breakages": api_hits[: MAX_LIST_ITEMS * 2],
        "api_diff_breakage_count": len(api_hits),
        "evidence": {
            "breaking_changes": findings["breaking_changes"][:MAX_LIST_ITEMS],
            "deprecations": findings["deprecations"][:MAX_LIST_ITEMS],
            "names_in_notes": {
                kind: sorted(names)[: MAX_LIST_ITEMS * 2] for kind, names in named.items()
            },
            "release_notes_excerpt": _clip_excerpt(notes_text),
            "release_notes_truncated": len(notes_text) > NOTES_EXCERPT_CHARS,
            **_range_coverage(notes),
            "api_changes": [c["description"] for c in _api_diff_summary(api_result)["changes"]],
            "possible_breakages": [],
            "usage_sites": sites[:MAX_USAGE_SITES],
            "usage_sites_truncated": len(sites) > MAX_USAGE_SITES,
            "usage_site_count": len(sites),
            "flagged_site_count": flagged,
            "import_site_count": import_count,
        },
        "scores": {
            "version_gap": gap,
            "breaking_change_count": len(findings["breaking_changes"]),
            "deprecation_count": len(findings["deprecations"]),
            "usage_site_count": len(sites),
            "flagged_site_count": flagged,
            "upgrade_risk": risk,
            "risk_reason": reason,
        },
    }

    possible_from_notes: list[dict[str, Any]] = []
    if judging.judge_mode() == "server":
        breakages, dropped, rules_status = _server_breakages(
            root, package, notes_text, source_link, files, api_rules, possible_from_notes
        )
        result["rules_status"] = rules_status
        if rules_status == "partial":
            result["rules_status_note"] = prompts.RULES_PARTIAL_NOTE
        if breakages:
            result["breakages"] = breakages[: MAX_LIST_ITEMS * 2]
            result["breakage_count"] = len(breakages)
            result["judged_by"] = "server_llm"
            result["instructions"] = prompts.SERVER_LLM_INSTRUCTIONS
            judged = {(b["file"], b["line"]) for b in breakages}
            api_hits = [h for h in api_hits if (h["file"], h["line"]) not in judged]
            result["api_diff_breakages"] = api_hits[: MAX_LIST_ITEMS * 2]
            result["api_diff_breakage_count"] = len(api_hits)
        if dropped:
            result["server_llm_dropped"] = dropped[: judging.MAX_DROPPED_LISTED]
            result["server_llm_dropped_count"] = len(dropped)

    seen_possible = {(b["file"], b["line"]) for b in result["breakages"]} | {
        (h["file"], h["line"]) for h in api_hits
    }
    possible_all = []
    for hit in possible_hits + possible_from_notes:
        key = (hit["file"], hit["line"])
        if key not in seen_possible:
            seen_possible.add(key)
            possible_all.append(hit)
    possible = _possible_entries(root, possible_all)
    evidence = result["evidence"]
    evidence["possible_breakages"] = possible
    evidence["possible_breakage_count"] = len(possible_all)
    _add_possible_sites(sites, possible)
    sites.sort(
        key=lambda s: (
            not (s.get("mentioned_in_notes") or s.get("api_change") or s.get("possible_api_change")),
            s["file"],
            s["line"],
        )
    )
    evidence["usage_sites"] = sites[:MAX_USAGE_SITES]
    evidence["usage_sites_truncated"] = len(sites) > MAX_USAGE_SITES

    if result["breakages"] or api_hits:
        result["next_step"] = prompts.NEXT_STEPS["fix_each_breakage"]
    elif not sites:
        result["next_step"] = prompts.NEXT_STEPS["package_not_imported"]
    elif not notes_text.strip():
        result["next_step"] = prompts.NEXT_STEPS["no_notes"]
    else:
        result["next_step"] = prompts.NEXT_STEPS["judge_evidence"]
    if walk.warnings():
        result["warnings"] = walk.warnings()
    return fit_reply(result)


_FROM_IMPORT = re.compile(r"^(\s*)from\s+([\w.]+)\s+import\s+([\w]+)(\s+as\s+\w+)?\s*(#.*)?$")


def _rewrite_line(before: str, old_api: str, replacement: str) -> str | None:
    """Rewrite one line only when it is clearly safe; otherwise return None.

    Safe cases: ``old_api`` appears in the line as a whole name that does not
    follow a dot (the first match is swapped for ``replacement``), or the line
    is ``from <module> import <name>`` for that symbol. A name reached through
    an object, like ``obj.append``, is never swapped, because it may not be the
    deprecated API at all. A replacement that contains a space is refused.
    For the import form, the old name is kept as an alias (``as old_name``)
    when the new name differs, so the rest of the file still works, and any
    end-of-line comment is kept. Called by suggest_fix.

    Args:
        before: The original line of code.
        old_api: The deprecated name, such as "pkg.module.old_func".
        replacement: The name to use instead.

    Returns:
        The rewritten line, or None when no safe rewrite exists.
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
    note: str = "",
) -> dict[str, Any]:
    """Suggest a before/after line for one breakage. Reads the file; never edits it.

    Needs no LLM key. When a plain name swap is clearly safe (_rewrite_line),
    "after" holds the new line. Otherwise "after" is null and the calling AI
    writes the change from "context" (the numbered lines around the target),
    the replacement and the release note; "instructions" says how. The MCP
    server may add "client_model_suggestion" from the client's model.

    Args:
        project_path: The project's root folder.
        file: The file from check_upgrade, relative to the project or absolute.
        line: The 1-based line number.
        old_api: The API being replaced, such as "pkg.old_func".
        replacement: What to use instead, if known.
        source_link: Where the release notes are, passed back unchanged.
        note: The release-note line or reason behind the breakage, if known.
    """
    try:
        root = resolve_project_path(project_path)
        require_dependency_file(root)
        path = file_inside_project(root, file)
    except Exception as exc:  # noqa: BLE001
        return _project_error(exc)

    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return _error(
                f"{file} is larger than {MAX_FILE_BYTES // 1_000_000} MB",
                "Edit this file by hand from the check_upgrade evidence.",
            )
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
        "before": clip_line(before, MAX_NOTE_CHARS),
        "after": after if after != before else None,
        "old_api": clip_line(old_api),
        "replacement": clip_line(replacement),
        "note": clip_line(note, MAX_NOTE_CHARS) if note else None,
        "source_link": clip_line(source_link) if source_link else None,
        "context": read_context(path, line, context_lines=5),
        "judged_by": "calling_agent",
        "instructions": prompts.SUGGEST_FIX_INSTRUCTIONS,
        "prompts_version": prompts.PROMPTS_VERSION,
        "untrusted_fields": SUGGEST_FIX_UNTRUSTED_FIELDS,
        "untrusted_data_notice": prompts.UNTRUSTED_EVIDENCE_NOTICE,
    }
    if result["after"] is None:
        result["confidence"] = "manual"
        result["next_step"] = prompts.NEXT_STEPS["write_fix_yourself"]
    else:
        result["confidence"] = "text_substitution"
        result["next_step"] = prompts.NEXT_STEPS["review_rewrite"]
    return result


def upgrade_plan_prompt(project_path: str, package: str, target_version: str = "") -> str:
    """Fill in the upgrade_plan prompt text (prompts.UPGRADE_PLAN_PROMPT) for one package.

    Called by the MCP server's upgrade_plan prompt. An empty target_version
    reads "to its latest version".

    Returns:
        Step-by-step instructions telling an agent which VersionPilot tools
        to call, in order, to upgrade the package.
    """
    target = f" to {target_version}" if target_version else " to its latest version"
    return prompts.UPGRADE_PLAN_PROMPT.format(
        package=package, target=target, project_path=project_path
    )
