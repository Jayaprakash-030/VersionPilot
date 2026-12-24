"""Score benchmark findings against the real-upgrade answer key.

A finding is a dict with at least "file" (path relative to the project root,
forward slashes) and "line". A ground-truth site has "file" and
"before_lines" ([first, last]). The matching rule:

    a finding matches a site when the files are the same and the finding's
    line falls inside the site's before_lines, widened by LINE_TOLERANCE
    lines on each side.

A site is caught when at least one finding matches it. A finding that
matches no site at all, in scope or not, is "unmatched". Unmatched findings
count as false alarms unless the case's answer key is incomplete
(ground_truth_complete false) or a reviewer marked the finding as a real
use of a removed or deprecated API that is still in the code (see
load_review). Nothing here touches the network.
"""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

LINE_TOLERANCE = 2

# Findings are scored in tiers, each one adding to the one before.
TIERS: dict[str, tuple[str, ...]] = {
    "confirmed": ("confirmed",),
    "confirmed+possible": ("confirmed", "possible"),
    "all_hints": ("confirmed", "possible", "notes_hint"),
}

# The one project that holds 168 of the 422 in-scope sites.
DISPATCH_CASE = "dispatch-pydantic2"


def _norm_path(path: str) -> str:
    return str(path).replace("\\", "/").lstrip("./")


def finding_matches_site(finding: dict[str, Any], site: dict[str, Any], tolerance: int = LINE_TOLERANCE) -> bool:
    """Say whether a finding points at a ground-truth site (same file, line inside the widened range)."""
    if _norm_path(finding.get("file", "")) != _norm_path(site.get("file", "")):
        return False
    try:
        line = int(finding["line"])
        first, last = (int(x) for x in site["before_lines"])
    except (KeyError, TypeError, ValueError):
        return False
    return first - tolerance <= line <= last + tolerance


def finding_key(case_id: str, finding: dict[str, Any]) -> str:
    """A stable name for one finding, used by the false-alarm review file."""
    return f"{case_id}|{_norm_path(finding.get('file', ''))}|{finding.get('line')}|{finding.get('symbol', '')}"


def load_review(path: str | Path | None) -> dict[str, str]:
    """Read a review file: {finding_key: "real_use" | "false_alarm"}. Missing file gives {}."""
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    data = json.loads(p.read_text(encoding="utf-8"))
    return {str(k): str(v.get("verdict") if isinstance(v, dict) else v) for k, v in data.items()}


def select_tier(findings: Iterable[dict[str, Any]], tier: str) -> list[dict[str, Any]]:
    """Keep the findings whose certainty belongs to the tier."""
    wanted = TIERS[tier]
    return [f for f in findings if f.get("certainty", "confirmed") in wanted]


def score_case(
    case: dict[str, Any],
    findings: list[dict[str, Any]],
    review: dict[str, str] | None = None,
    tolerance: int = LINE_TOLERANCE,
) -> dict[str, Any]:
    """Score one case's findings against its answer key.

    Returns a dict with per-site results ("sites": each with caught True or
    False), counts for in-scope and all sites, matched and unmatched
    findings, false alarms, and the unmatched findings themselves.
    """
    review = review or {}
    sites = case.get("ground_truth") or []
    caught = [False] * len(sites)
    matched_findings = 0
    unmatched: list[dict[str, Any]] = []
    for f in findings:
        hit = False
        for i, site in enumerate(sites):
            if finding_matches_site(f, site, tolerance):
                caught[i] = True
                hit = True
        if hit:
            matched_findings += 1
        else:
            unmatched.append(f)

    complete = bool(case.get("ground_truth_complete", True))
    false_alarms = 0
    real_uses = 0
    if complete:
        for f in unmatched:
            if review.get(finding_key(case["id"], f)) == "real_use":
                real_uses += 1
            else:
                false_alarms += 1

    site_rows = [
        {
            "file": s.get("file"),
            "before_lines": s.get("before_lines"),
            "old_api": s.get("old_api"),
            "change_type": s.get("change_type"),
            "in_scope": bool(s.get("in_scope")),
            "is_test": bool(s.get("is_test")),
            "caught": caught[i],
        }
        for i, s in enumerate(sites)
    ]
    in_scope = [r for r in site_rows if r["in_scope"]]
    return {
        "case_id": case["id"],
        "package": case.get("package"),
        "change_kind": case.get("change_kind"),
        "ground_truth_complete": complete,
        "sites": site_rows,
        "site_count": len(site_rows),
        "caught_count": sum(r["caught"] for r in site_rows),
        "in_scope_count": len(in_scope),
        "in_scope_caught": sum(r["caught"] for r in in_scope),
        "finding_count": len(findings),
        "matched_findings": matched_findings,
        "unmatched_findings": unmatched,
        "false_alarms": false_alarms,
        "real_unlabelled_uses": real_uses,
    }


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def summarize(case_scores: list[dict[str, Any]], exclude: Iterable[str] = ()) -> dict[str, Any]:
    """Add up case scores into recall, false alarms and precision, overall and by group.

    Precision only counts findings from cases with a complete answer key,
    since findings in other cases can't be judged.
    """
    skip = set(exclude)
    scores = [s for s in case_scores if s["case_id"] not in skip]

    def totals(rows: list[dict[str, Any]], site_filter=lambda r: True) -> dict[str, Any]:
        sites = [r for s in rows for r in s["sites"] if site_filter(r)]
        in_scope = [r for r in sites if r["in_scope"]]
        return {
            "in_scope_sites": len(in_scope),
            "in_scope_caught": sum(r["caught"] for r in in_scope),
            "in_scope_recall": _ratio(sum(r["caught"] for r in in_scope), len(in_scope)),
            "sites": len(sites),
            "caught": sum(r["caught"] for r in sites),
            "overall_recall": _ratio(sum(r["caught"] for r in sites), len(sites)),
        }

    overall = totals(scores)
    complete = [s for s in scores if s["ground_truth_complete"]]
    judged_findings = sum(s["finding_count"] for s in complete)
    judged_matched = sum(s["matched_findings"] for s in complete)
    overall.update(
        {
            "cases": len(scores),
            "findings": sum(s["finding_count"] for s in scores),
            "false_alarms": sum(s["false_alarms"] for s in scores),
            "real_unlabelled_uses": sum(s["real_unlabelled_uses"] for s in scores),
            "precision": _ratio(judged_matched + sum(s["real_unlabelled_uses"] for s in complete), judged_findings),
        }
    )

    by_package: dict[str, list] = defaultdict(list)
    by_kind: dict[str, list] = defaultdict(list)
    for s in scores:
        by_package[s["package"]].append(s)
        by_kind[s["change_kind"]].append(s)
    change_types = sorted({r["change_type"] for s in scores for r in s["sites"]})
    return {
        "overall": overall,
        "test_sites": totals(scores, lambda r: r["is_test"]),
        "non_test_sites": totals(scores, lambda r: not r["is_test"]),
        "by_package": {
            pkg: {**totals(rows), "false_alarms": sum(s["false_alarms"] for s in rows)}
            for pkg, rows in sorted(by_package.items())
        },
        "by_change_kind": {k: totals(rows) for k, rows in sorted(by_kind.items())},
        "by_change_type": {
            ct: totals(scores, lambda r, ct=ct: r["change_type"] == ct) for ct in change_types
        },
    }


def score_run(
    cases: list[dict[str, Any]],
    results: dict[str, list[dict[str, Any]]],
    tier: str,
    review: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Score every case for one tier.

    results maps case id to that case's raw findings; a case missing from it
    (it failed to run) is scored with no findings, so its sites count as
    missed.

    Returns (case scores, summary with Netflix dispatch, summary without it).
    """
    scored = [score_case(c, select_tier(results.get(c["id"], []), tier), review) for c in cases]
    return scored, summarize(scored), summarize(scored, exclude=[DISPATCH_CASE])
