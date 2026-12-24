"""Run VersionPilot on the real-upgrade benchmark and save the raw findings.

For each case in real_upgrades.jsonl it fetches the project at the commit
just before the developers' fix (a shallow fetch of that one commit), works
out exact package versions from PyPI, runs VersionPilot for that one
upgrade, and writes one JSON line per case to the results file. Scoring is
a separate step (score_benchmark.py).

Modes:
- no_key (default): no AI. The old-vs-new API comparison (griffe) turned
  into scanner rules, plus release-note hints: usage lines whose API a
  breaking-change or deprecation line in the notes names (keyword matching).
  Findings carry certainty "confirmed", "possible" or "notes_hint".
- llm_rules: the no_key findings plus VersionPilot's LLM rules extraction
  from the release notes. Needs a key in the environment
  (VERSIONPILOT_LLM_API_KEY, OPENAI_API_KEY or ANTHROPIC_API_KEY).
- plain_ai: the baseline. A plain model is shown the project's files that
  import the package and asked which lines break. Needs a key the same way.

The cloned projects are only read and parsed, never imported or run.

Clones and package downloads are kept in a cache folder
(~/.cache/versionpilot-bench by default, or VERSIONPILOT_BENCH_CACHE, or
--cache-dir) and reused on later runs; --clear-cache starts it over.

Usage:
    python3 eval/benchmark/run_benchmark.py --mode no_key
    python3 eval/benchmark/run_benchmark.py --mode no_key --cases numpy-case-id other-id
    python3 eval/benchmark/run_benchmark.py --mode no_key --clear-cache
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from packaging.version import InvalidVersion, Version  # noqa: E402

from app import prompts  # noqa: E402
from app.analysis import api_diff  # noqa: E402
from app.analysis.changelog_analyzer import ChangelogAnalyzer  # noqa: E402
from app.analysis.deprecated_api_scanner import DeprecatedAPIScanner  # noqa: E402
from app.analysis.release_notes_fetcher import (  # noqa: E402
    ReleaseNotesFetcherError,
    fetch_release_notes_for_range,
)
from app.core.http import USER_AGENT  # noqa: E402
from app.mcp_server import judging  # noqa: E402
from app.mcp_server.project import (  # noqa: E402
    find_import_sites,
    find_usage_sites,
    list_python_files,
    package_matcher,
    relative_path,
)

DATASET = HERE / "real_upgrades.jsonl"
RESULTS_DIR = HERE / "results"
# Reruns reuse one cache folder: repos/ holds a shallow clone of each case at
# its before-fix commit, and packages/ the old and new package versions the
# API comparison downloads (with its saved comparisons). Set
# VERSIONPILOT_BENCH_CACHE or --cache-dir to move it; --clear-cache empties it.
DEFAULT_CACHE_DIR = Path(
    os.environ.get("VERSIONPILOT_BENCH_CACHE", Path.home() / ".cache" / "versionpilot-bench")
)
MODES = ("no_key", "llm_rules", "plain_ai")
KEY_VARS = ("VERSIONPILOT_LLM_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
CERTAINTY_RANK = {"confirmed": 3, "possible": 2, "notes_hint": 1}


# ----------------------------------------------------------------------
# Cases, versions and checkouts
# ----------------------------------------------------------------------


def load_cases(path: Path = DATASET) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


_RELEASES_CACHE: dict[str, list[Version]] = {}


def published_versions(package: str) -> list[Version]:
    """Final, non-yanked releases of a package on PyPI, oldest first."""
    if package in _RELEASES_CACHE:
        return _RELEASES_CACHE[package]
    req = urllib.request.Request(f"https://pypi.org/pypi/{package}/json", headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - fixed https host
        data = json.load(resp)
    versions = []
    for text, files in (data.get("releases") or {}).items():
        try:
            v = Version(text)
        except InvalidVersion:
            continue
        if v.is_prerelease or v.is_devrelease or not files or all(f.get("yanked") for f in files):
            continue
        versions.append(v)
    versions.sort()
    _RELEASES_CACHE[package] = versions
    return versions


def _series(label: str) -> tuple[int, ...] | None:
    """'1.26' -> (1, 26), '2.x' -> (2,), '0.0.350' -> (0, 0, 350)."""
    parts = label.strip().lower().removesuffix(".x").split(".")
    try:
        return tuple(int(p) for p in parts)
    except ValueError:
        return None


def _in_series(v: Version, series: tuple[int, ...]) -> bool:
    return tuple(v.release[: len(series)]) == series


def resolve_versions(from_label: str, to_label: str, versions: list[Version]) -> tuple[str, str]:
    """Turn the dataset's release labels into exact PyPI versions.

    from: the newest release in that series (the last one where the old API
    worked). to: the first release in that series (the one that changed it).

    Raises:
        ValueError: when either side has no matching release on PyPI.
    """
    f_series, t_series = _series(from_label), _series(to_label)
    if f_series is None or t_series is None:
        raise ValueError(f"cannot read version labels {from_label!r} / {to_label!r}")
    old = [v for v in versions if _in_series(v, f_series)]
    new = [v for v in versions if _in_series(v, t_series)]
    if not old:
        raise ValueError(f"no release of the {from_label} series on PyPI")
    if not new:
        raise ValueError(f"no release of the {to_label} series on PyPI yet")
    return str(old[-1]), str(new[0])


def checkout(case: dict[str, Any], repos_dir: Path) -> Path:
    """Fetch one commit of the case's project (depth 1) and return the folder. Reuses an existing checkout."""
    sha = case["base_commit"]["sha"]
    dest = repos_dir / case["id"]
    # A cache on a shared or network drive can belong to another user id,
    # which git refuses as "dubious ownership"; this allows only that clone.
    git = ["git", "-c", f"safe.directory={dest.resolve()}"]
    if dest.is_dir():
        head = subprocess.run([*git, "-C", str(dest), "rev-parse", "HEAD"], capture_output=True, text=True)
        if head.returncode == 0 and head.stdout.strip() == sha:
            return dest
        raise RuntimeError(f"{dest} exists but is not at {sha}; remove it and run again")
    dest.mkdir(parents=True)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for cmd in (
        [*git, "init", "-q"],
        [*git, "remote", "add", "origin", case["repo_url"]],
        [*git, "fetch", "-q", "--depth", "1", "origin", sha],
        [*git, "-c", "advice.detachedHead=false", "checkout", "-q", "FETCH_HEAD"],
    ):
        done = subprocess.run(cmd, cwd=dest, capture_output=True, text=True, timeout=900, env=env)
        if done.returncode != 0:
            shutil.rmtree(dest, ignore_errors=True)  # so the next run starts this clone over
            raise RuntimeError(f"{' '.join(cmd[3:5])} failed: {done.stderr.strip()[:300]}")
    return dest


# ----------------------------------------------------------------------
# Finding sources
# ----------------------------------------------------------------------


def _scan(root: Path, rules: dict) -> list[dict[str, Any]]:
    if not rules:
        return []
    scanner = DeprecatedAPIScanner(rules=rules)
    out = []
    for item in scanner.scan_repository_path(str(root)):
        out.append(
            {
                "file": relative_path(root, item.file_path),
                "line": item.line,
                "symbol": item.symbol,
                "certainty": item.certainty,
                "source": item.source,
                "severity": item.severity,
            }
        )
    return out


def notes_hints(root: Path, package: str, notes: dict[str, Any]) -> list[dict[str, Any]]:
    """Usage lines whose API a breaking or deprecation line in the release notes names (no AI)."""
    analysis = ChangelogAnalyzer().analyze_release_notes(
        package_name=package,
        from_version=str(notes.get("from_version") or "unknown"),
        to_version=str(notes.get("to_version") or "latest"),
        notes_text=str(notes.get("notes_text") or ""),
    )
    breaking = [f["text"] for f in analysis["findings"] if f["category"] == "breaking_change"]
    deprecations = [f["text"] for f in analysis["findings"] if f["category"] == "deprecation"]
    named = judging.names_in_notes(breaking, deprecations, package_matcher(package))
    sites = judging.flag_usage_sites(find_usage_sites(root, package), named)
    return [
        {
            "file": s["file"],
            "line": s["line"],
            "symbol": ",".join(s.get("symbols", [])),
            "certainty": "notes_hint",
            "source": "release_notes",
            "note_kind": s.get("note_kind"),
        }
        for s in sites
        if s.get("mentioned_in_notes")
    ]


def dedupe(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One finding per (file, line, symbol); a line flagged by a stronger source drops weaker hints on it."""
    best_on_line: dict[tuple[str, int], int] = {}
    for f in findings:
        key = (f["file"], f["line"])
        best_on_line[key] = max(best_on_line.get(key, 0), CERTAINTY_RANK.get(f["certainty"], 0))
    seen, out = set(), []
    for f in findings:
        key = (f["file"], f["line"])
        if f["certainty"] == "notes_hint" and best_on_line[key] > CERTAINTY_RANK["notes_hint"]:
            continue
        k = (f["file"], f["line"], f["symbol"], f["certainty"])
        if k not in seen:
            seen.add(k)
            out.append(f)
    return sorted(out, key=lambda f: (f["file"], f["line"]))


def require_key() -> None:
    if not any(os.environ.get(v) for v in KEY_VARS):
        raise SystemExit(
            "This mode needs an AI key in the environment: set VERSIONPILOT_LLM_API_KEY "
            "(with VERSIONPILOT_LLM_PROVIDER) or OPENAI_API_KEY / ANTHROPIC_API_KEY."
        )


def llm_rule_findings(root: Path, package: str, notes_text: str, api_rules: dict) -> tuple[list[dict], str]:
    """VersionPilot's LLM rules extraction from the notes, merged with the API comparison's rules."""
    from app.tools.rules_extractor import RulesExtractor

    extractor = RulesExtractor()
    rules = extractor.build_rules_dict(package, notes_text) or {}
    merged = api_diff.merge_rules(rules, api_rules)
    return _scan(root, merged), str(extractor.last_extraction_status)


PLAIN_AI_SYSTEM = (
    "You review Python code for a dependency upgrade. Reply with only a JSON array. "
    'Each item is {"file": path, "line": number, "api": the API used, "reason": short text} '
    "for one line that breaks or uses a deprecated API after the upgrade. Reply [] if none."
)
PLAIN_AI_CHUNK_CHARS = 60_000


def plain_ai_findings(root: Path, package: str, from_version: str, to_version: str) -> list[dict]:
    """Baseline: ask a plain model to find the breaking lines in the files that import the package."""
    from app.agents.llm_client import LLMClient

    llm = LLMClient()
    files = sorted({s["file"] for s in find_import_sites(root, package)})
    chunks, current = [], ""
    for rel in files:
        text = (root / rel).read_text(encoding="utf-8", errors="replace")
        numbered = "\n".join(f"{i}: {line}" for i, line in enumerate(text.splitlines(), 1))
        block = f"### {rel}\n{numbered}\n"
        if current and len(current) + len(block) > PLAIN_AI_CHUNK_CHARS:
            chunks.append(current)
            current = ""
        current += block[:PLAIN_AI_CHUNK_CHARS]
    if current:
        chunks.append(current)
    out: list[dict] = []
    for chunk in chunks:
        user = (
            f"Find the code that breaks when upgrading {package} from {from_version} to {to_version}.\n\n{chunk}"
        )
        reply = llm.call(PLAIN_AI_SYSTEM, user, max_tokens=4000)
        match = re.search(r"\[.*\]", reply or "", re.S)
        try:
            items = json.loads(match.group(0)) if match else []
        except json.JSONDecodeError:
            items = []
        for item in items:
            if isinstance(item, dict) and item.get("file") and str(item.get("line", "")).isdigit():
                out.append(
                    {
                        "file": str(item["file"]),
                        "line": int(item["line"]),
                        "symbol": str(item.get("api", "")),
                        "certainty": "confirmed",
                        "source": "plain_ai",
                    }
                )
    return out


# ----------------------------------------------------------------------
# One case
# ----------------------------------------------------------------------


def run_case(case: dict[str, Any], mode: str, repos_dir: Path) -> dict[str, Any]:
    started = time.time()
    row: dict[str, Any] = {
        "case_id": case["id"],
        "mode": mode,
        "package": case["package"],
        "from_label": case["from_version"],
        "to_label": case["to_version"],
        "status": "ok",
        "errors": [],
        "findings": [],
    }
    try:
        row["from_version"], row["to_version"] = resolve_versions(
            case["from_version"], case["to_version"], published_versions(case["package"])
        )
    except Exception as exc:  # noqa: BLE001
        row.update(status="version_error", errors=[str(exc)])
        return _finish(row, started)
    try:
        root = checkout(case, repos_dir)
    except Exception as exc:  # noqa: BLE001
        row.update(status="clone_failed", errors=[str(exc)])
        return _finish(row, started)
    row["python_files"] = len(list_python_files(root))

    findings: list[dict[str, Any]] = []
    if mode in ("no_key", "llm_rules"):
        result = api_diff.compare_package_versions(case["package"], row["from_version"], row["to_version"])
        row["api_diff"] = {
            "status": result.get("status"),
            "reason": str(result.get("reason") or "")[:500],
            "change_count": result.get("change_count", 0),
            "rule_count": sum(
                len(body.get("deprecated_symbols", {})) for body in (result.get("rules") or {}).values()
            ),
            "compiled_modules": len(result.get("compiled_modules") or []),
        }
        api_rules = result.get("rules") or {}
        findings += _scan(root, api_rules)

        try:
            notes = fetch_release_notes_for_range(case["package"], row["from_version"], row["to_version"])
            row["notes"] = {
                "status": notes.get("status"),
                "source": notes.get("source"),
                "chars": len(notes.get("notes_text") or ""),
                "versions_in_range": [str(v) for v in notes.get("versions_in_range", [])][:20],
                "versions_without_notes": [str(v) for v in notes.get("versions_without_notes", [])][:20],
                "fetch_errors": [str(e)[:200] for e in notes.get("fetch_errors", [])][:5],
            }
            findings += notes_hints(root, case["package"], notes)
        except ReleaseNotesFetcherError as exc:
            notes = {"notes_text": ""}
            row["notes"] = {"status": "error", "reason": str(exc)[:300]}
            row["errors"].append(f"release notes: {exc}")

        if mode == "llm_rules":
            llm_found, status = llm_rule_findings(root, case["package"], notes.get("notes_text") or "", api_rules)
            row["rules_status"] = status
            findings += llm_found
    elif mode == "plain_ai":
        findings = plain_ai_findings(root, case["package"], row["from_version"], row["to_version"])

    row["findings"] = dedupe(findings)
    return _finish(row, started)


def _finish(row: dict[str, Any], started: float) -> dict[str, Any]:
    row["seconds"] = round(time.time() - started, 1)
    return row


def _git(*args: str) -> str:
    done = subprocess.run(["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else "unknown"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=MODES, default="no_key")
    parser.add_argument("--cases", nargs="*", help="only these case ids")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR,
                        help="where clones and package downloads are kept between runs")
    parser.add_argument("--repos-dir", type=Path, help="clones only (default <cache-dir>/repos)")
    parser.add_argument("--clear-cache", action="store_true", help="delete the cache folder first")
    parser.add_argument("--output", type=Path, help="results file (default results/raw_<mode>.jsonl)")
    args = parser.parse_args(argv)

    cache_dir = args.cache_dir.expanduser()
    if args.clear_cache and cache_dir.exists():
        shutil.rmtree(cache_dir)
        print(f"cleared {cache_dir}")
    repos_dir = (args.repos_dir or cache_dir / "repos").expanduser()
    repos_dir.mkdir(parents=True, exist_ok=True)
    # The API comparison keeps its downloads in $VERSIONPILOT_CACHE_DIR/packages.
    os.environ["VERSIONPILOT_CACHE_DIR"] = str(cache_dir)

    if args.mode == "no_key":
        # Make sure nothing in this run can reach an AI.
        for var in KEY_VARS:
            os.environ.pop(var, None)
    else:
        require_key()
    if not api_diff.griffe_available():
        raise SystemExit('griffe is missing: pip install -e ".[api-diff]"')

    cases = load_cases()
    if args.cases:
        cases = [c for c in cases if c["id"] in set(args.cases)]
    output = args.output or RESULTS_DIR / f"raw_{args.mode}.jsonl"
    output.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "prompts_version": prompts.PROMPTS_VERSION,
        "versionpilot_commit": _git("rev-parse", "HEAD"),
        # The last commit that changed VersionPilot's own code (app/), which
        # is what the scores describe; eval-only commits don't change it.
        "app_commit": _git("log", "-1", "--format=%H", "--", "app"),
        "griffe_version": api_diff._griffe_version(),
        "ran_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }
    with output.open("w", encoding="utf-8") as fh:
        for case in cases:
            row = {**run_case(case, args.mode, repos_dir), **meta}
            fh.write(json.dumps(row) + "\n")
            fh.flush()
            counts = {c: sum(f["certainty"] == c for f in row["findings"]) for c in CERTAINTY_RANK}
            print(f"{row['case_id']:45s} {row['status']:14s} {row['seconds']:>6}s {counts}", flush=True)
    print(f"wrote {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
