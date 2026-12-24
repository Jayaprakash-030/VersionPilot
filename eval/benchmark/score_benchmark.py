"""Score a raw benchmark results file and write the numbers to a JSON file.

Reads results/raw_<mode>.jsonl (from run_benchmark.py) and the answer key,
scores every tier of findings (confirmed; confirmed+possible; all hints),
with and without Netflix dispatch, and writes results/scores_<mode>.json
plus a short table on screen. The matching rule is in scoring.py.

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


def build_report(cases: list[dict], raw: list[dict], review: dict[str, str]) -> dict:
    by_id = {r["case_id"]: r for r in raw}
    ran_ok = {cid: r for cid, r in by_id.items() if r.get("status") == "ok"}
    findings = {cid: r.get("findings", []) for cid, r in ran_ok.items()}
    report: dict = {
        "meta": {k: raw[0].get(k) for k in ("prompts_version", "versionpilot_commit", "app_commit", "griffe_version", "ran_at", "mode")} if raw else {},
        "cases_run": len(ran_ok),
        "cases_failed": [
            {"case_id": cid, "status": r.get("status"), "errors": r.get("errors")}
            for cid, r in by_id.items()
            if r.get("status") != "ok"
        ],
        "cases_missing": [c["id"] for c in cases if c["id"] not in by_id],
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

    print(f"cases run: {report['cases_run']}, failed: {len(report['cases_failed'])}")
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
