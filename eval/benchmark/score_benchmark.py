"""Score a raw benchmark results file and write the numbers to a JSON file.

Reads results/raw_<mode>.jsonl (from run_benchmark.py) and the answer key,
scores every tier of findings (confirmed; confirmed+possible; all hints),
with and without Netflix dispatch, and writes results/scores_<mode>.json
plus a short table on screen. The matching rule is in scoring.py. The scores
file is large and can be made again from the raw file, so git ignores it.

Usage:
    python3 eval/benchmark/score_benchmark.py --mode no_key
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from eval.benchmark.scoring import TIERS, load_review, score_run  # noqa: E402

DATASET = HERE / "real_upgrades.jsonl"
RESULTS_DIR = HERE / "results"


def load_raw(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def ai_totals(raw: list[dict]) -> dict | None:
    """Tokens and estimated cost over all rows of an AI run, or None for the no-AI mode. An unknown price gives a None cost."""
    used = [r["ai_usage"] for r in raw if r.get("ai_usage")]
    if not used:
        return None
    costs = [u.get("estimated_cost_usd") for u in used]
    return {
        "input_tokens": sum(u.get("input_tokens", 0) for u in used),
        "output_tokens": sum(u.get("output_tokens", 0) for u in used),
        "estimated_cost_usd": None if None in costs else round(sum(costs), 4),
    }


def build_report(cases: list[dict], raw: list[dict], review: dict[str, str]) -> dict:
    by_id = {r["case_id"]: r for r in raw}
    ran_ok = {cid: r for cid, r in by_id.items() if r.get("status") == "ok"}
    findings = {cid: r.get("findings", []) for cid, r in ran_ok.items()}
    report: dict = {
        "meta": {k: raw[0].get(k) for k in ("prompts_version", "versionpilot_commit", "app_commit", "griffe_version", "ran_at", "mode", "provider", "model")} if raw else {},
        "ai_usage": ai_totals(raw),
        "cases_run": len(ran_ok),
        "cases_failed": [
            {"case_id": cid, "status": r.get("status"), "errors": r.get("errors")}
            for cid, r in by_id.items()
            if r.get("status") != "ok"
        ],
        "cases_missing": [c["id"] for c in cases if c["id"] not in by_id],
        # Scored, but the AI read only part of what it was given, or had no notes to read.
        "cases_ai_incomplete": [
            {"case_id": cid, "ai_status": r["ai_status"], "warning": r.get("ai_warning")}
            for cid, r in ran_ok.items()
            if r.get("ai_status", "ok") != "ok"
        ],
        "tiers": {},
    }
    for tier in TIERS:
        scored, with_dispatch, without_dispatch = score_run(cases, findings, tier, review)
        report["tiers"][tier] = {
            "with_dispatch": with_dispatch,
            "without_dispatch": without_dispatch,
            "cases": [
                {k: v for k, v in s.items() if k != "unmatched_findings"}
                | {
                    "unmatched_symbols": Counter(f.get("symbol", "") for f in s["unmatched_findings"]).most_common(10),
                }
                for s in scored
            ],
        }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", default="no_key")
    parser.add_argument("--raw", type=Path)
    parser.add_argument("--review", type=Path, default=RESULTS_DIR / "false_alarm_review.json")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)

    cases = load_raw(DATASET)
    raw = load_raw(args.raw or RESULTS_DIR / f"raw_{args.mode}.jsonl")
    report = build_report(cases, raw, load_review(args.review))
    output = args.output or RESULTS_DIR / f"scores_{args.mode}.json"
    output.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")

    print(f"cases run: {report['cases_run']}, failed: {len(report['cases_failed'])}, not run: {len(report['cases_missing'])}")
    left_out = [f"{c['case_id']} ({c['status']})" for c in report["cases_failed"]] + report["cases_missing"]
    if left_out:
        print(f"WARNING: every break in these cases counts as missed below: {', '.join(left_out)}")
    usage = report["ai_usage"]
    if usage:
        cost = usage["estimated_cost_usd"]
        print(
            f"AI: {report['meta'].get('provider')}, {report['meta'].get('model')}, "
            f"{usage['input_tokens']:,} input + {usage['output_tokens']:,} output tokens, "
            + ("cost unknown for this model" if cost is None else f"about ${cost:.2f}")
        )
        for c in report["cases_ai_incomplete"]:
            print(f"  {c['case_id']}: {c['ai_status']} {c['warning'] or ''}".rstrip())
    for tier, body in report["tiers"].items():
        w, wo = body["with_dispatch"]["overall"], body["without_dispatch"]["overall"]
        print(
            f"{tier:20s} in-scope {_pct(w['in_scope_recall'])} ({w['in_scope_caught']}/{w['in_scope_sites']}), "
            f"without dispatch {_pct(wo['in_scope_recall'])} ({wo['in_scope_caught']}/{wo['in_scope_sites']}), "
            f"overall {_pct(w['overall_recall'])}, findings {w['findings']}, false alarms {w['false_alarms']}, "
            f"precision {_pct(w['precision'])}"
        )
    print(f"wrote {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
