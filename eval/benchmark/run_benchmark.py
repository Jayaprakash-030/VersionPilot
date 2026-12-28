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
  (VERSIONPILOT_LLM_API_KEY, OPENAI_API_KEY, ANTHROPIC_API_KEY or
  GEMINI_API_KEY).
- plain_ai: the baseline. A plain model is shown the project's files that
  import the package and asked which lines break. Needs a key the same way.

The cloned projects are only read and parsed, never imported or run.

The two AI modes cost money, so their runs can be stopped and continued:
each finished case is saved right away, and running the same command again
keeps the finished cases and does only the rest. --fresh starts over. Every
row records the model, the tokens used and an estimated cost. llm_rules also
needs GITHUB_TOKEN, because GitHub's limit without one runs out after a few
cases and the AI would then get no release notes to read.

Clones and package downloads are kept in a cache folder
(~/.cache/versionpilot-bench by default, or VERSIONPILOT_BENCH_CACHE, or
--cache-dir) and reused on later runs; --clear-cache starts it over.

Usage:
    python3 eval/benchmark/run_benchmark.py --mode no_key
    python3 eval/benchmark/run_benchmark.py --mode no_key --cases numpy-case-id other-id
    python3 eval/benchmark/run_benchmark.py --mode no_key --clear-cache
    python3 eval/benchmark/run_benchmark.py --mode llm_rules
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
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

from versionpilot import prompts  # noqa: E402
from versionpilot.agents.llm_client import LLMClient  # noqa: E402 - also loads a .env file, if there is one
from versionpilot.analysis import api_diff  # noqa: E402
from versionpilot.analysis.changelog_analyzer import ChangelogAnalyzer  # noqa: E402
from versionpilot.analysis.deprecated_api_scanner import DeprecatedAPIScanner  # noqa: E402
from versionpilot.analysis.release_notes_fetcher import (  # noqa: E402
    ReleaseNotesFetcherError,
    fetch_release_notes_for_range,
)
from versionpilot.core.http import USER_AGENT  # noqa: E402
from versionpilot.mcp_server import judging  # noqa: E402
from versionpilot.mcp_server.project import (  # noqa: E402
    find_import_sites,
    find_usage_sites,
    list_python_files,
    package_matcher,
    relative_path,
)
from versionpilot.tools.rules_extractor import RulesExtractor, parse_rules_reply  # noqa: E402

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
KEY_VARS = ("VERSIONPILOT_LLM_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY")
CERTAINTY_RANK = {"confirmed": 3, "possible": 2, "notes_hint": 1}
# Two cases in a row with no answer from the AI means a spent limit or an
# outage, so the run stops instead of failing every case that is left.
MAX_AI_FAILURES_IN_A_ROW = 2


class BenchmarkLLMClient(LLMClient):
    """The usual LLM client with more patience, so a per-minute rate limit doesn't lose a case."""

    MAX_RETRIES = 6
    RETRY_BASE_DELAY = 2.0
    REQUEST_TIMEOUT = 180.0


class AIUnavailableError(Exception):
    """The AI gave no answer for a case, so the case has to be run again."""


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
    # Fetched under another name and renamed at the end, so a run stopped
    # halfway never leaves a broken clone behind.
    partial = repos_dir / f"{case['id']}.partial"
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(parents=True)
    git = ["git", "-c", f"safe.directory={partial.resolve()}", "-c", "core.longpaths=true"]
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for cmd in (
        [*git, "init", "-q"],
        [*git, "remote", "add", "origin", case["repo_url"]],
        [*git, "fetch", "-q", "--depth", "1", "origin", sha],
        [*git, "-c", "advice.detachedHead=false", "checkout", "-q", "FETCH_HEAD"],
    ):
        done = subprocess.run(cmd, cwd=partial, capture_output=True, text=True, timeout=900, env=env)
        if done.returncode != 0:
            shutil.rmtree(partial, ignore_errors=True)
            raise RuntimeError(f"git {cmd[len(git)]} failed: {done.stderr.strip()[:300]}")
    partial.rename(dest)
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


def require_ai(mode: str) -> dict[str, str]:
    """Check that an AI run can work before any case starts, and return the provider and model it will use.

    Prints the provider and model before anything is sent, so a run on the
    wrong one can be stopped. Then sends one tiny question, so a wrong key, a wrong model name or an
    account with no credit stops the run here with the provider's own message.

    Raises:
        SystemExit: when something is missing or the test question fails.
    """
    if not LLMClient.is_available():
        raise SystemExit(
            "This mode needs an AI key in the environment: set VERSIONPILOT_LLM_API_KEY "
            "(with VERSIONPILOT_LLM_PROVIDER) or OPENAI_API_KEY / ANTHROPIC_API_KEY / GEMINI_API_KEY."
        )
    if mode == "llm_rules" and not os.environ.get("GITHUB_TOKEN"):
        raise SystemExit(
            "llm_rules needs GITHUB_TOKEN in the environment: without it GitHub allows 60 requests "
            "an hour, and most cases would run without their release notes."
        )
    llm = LLMClient()
    print(f"AI: {llm.provider}, {llm.model}", flush=True)
    try:
        llm.call("Reply with the word OK.", "OK?", max_tokens=64)
    except RuntimeError as exc:
        raise SystemExit(f"The AI didn't answer a test question, so nothing was run. {exc}") from exc
    return {"provider": llm.provider, "model": llm.model}


def ai_usage(llm: LLMClient) -> dict[str, Any]:
    """The tokens one case used and their estimated cost, or None as the cost when the model's price isn't known."""
    priced = llm.model in LLMClient.PRICES_USD_PER_1M or (
        os.environ.get("VERSIONPILOT_LLM_INPUT_USD_PER_1M") and os.environ.get("VERSIONPILOT_LLM_OUTPUT_USD_PER_1M")
    )
    return {
        "input_tokens": llm.total_input_tokens,
        "output_tokens": llm.total_output_tokens,
        "estimated_cost_usd": round(llm.total_cost_usd, 6) if priced else None,
    }


def notes_problem(notes: dict[str, Any]) -> str:
    """Why these release notes can't be trusted for an AI run, or "" when they can.

    When GitHub refuses the releases list (rate limit, no access, outage),
    the fetcher falls back to PyPI's project description, which looks like a
    normal result but says nothing about the upgrade. A 404 is different:
    the project simply has no releases there, and asking again won't help.
    """
    for error in notes.get("fetch_errors", []):
        if str(error).startswith("github releases") and "HTTP 404" not in str(error):
            return str(error)
    return ""


def llm_rule_findings(
    root: Path, package: str, notes_text: str, api_rules: dict, llm: LLMClient
) -> tuple[list[dict], str, str]:
    """VersionPilot's LLM rules extraction from the notes, merged with the API comparison's rules.

    Returns:
        (findings, extraction status, warning). The status is "ok",
        "partial" (some of the notes were not read) or "skipped" (no notes).

    Raises:
        AIUnavailableError: when no part of the notes got a usable answer.
    """
    extractor = RulesExtractor(llm_client=llm)
    rules = extractor.build_rules_dict(package, notes_text) or {}
    if extractor.last_extraction_status == "error":
        raise AIUnavailableError(extractor.last_extraction_error)
    merged = api_diff.merge_rules(rules, api_rules)
    return _scan(root, merged), extractor.last_extraction_status, extractor.last_extraction_warning


PLAIN_AI_SYSTEM = (
    "You review Python code for a dependency upgrade. Reply with only a JSON array. "
    'Each item is {"file": path, "line": number, "api": the API used, "reason": short text} '
    "for one line that breaks or uses a deprecated API after the upgrade. Reply [] if none."
)
PLAIN_AI_CHUNK_CHARS = 60_000
PLAIN_AI_ANSWER_TOKENS = 8_000


def plain_ai_chunks(root: Path, files: list[str]) -> list[str]:
    """Join the files, with line numbers, into parts of about PLAIN_AI_CHUNK_CHARS; a longer file is split between lines."""
    blocks: list[str] = []
    for rel in files:
        text = (root / rel).read_text(encoding="utf-8", errors="replace")
        block = f"### {rel}\n"
        for number, line in enumerate(text.splitlines(), 1):
            if len(block) + len(line) > PLAIN_AI_CHUNK_CHARS:
                blocks.append(block)
                block = f"### {rel} (continued)\n"
            block += f"{number}: {line}\n"
        blocks.append(block)
    chunks: list[str] = []
    for block in blocks:
        if chunks and len(chunks[-1]) + len(block) <= PLAIN_AI_CHUNK_CHARS:
            chunks[-1] += block
        else:
            chunks.append(block)
    return chunks


def plain_ai_findings(
    root: Path, package: str, from_version: str, to_version: str, llm: LLMClient
) -> tuple[list[dict], str, str]:
    """Baseline: ask a plain model to find the breaking lines in the files that import the package.

    Returns:
        (findings, "ok" or "partial", warning). "partial" means some answers
        were cut off or unreadable; what could be read is kept.

    Raises:
        AIUnavailableError: when a part of the code got no answer.
    """
    chunks = plain_ai_chunks(root, sorted({s["file"] for s in find_import_sites(root, package)}))
    out: list[dict] = []
    broken = 0
    for chunk in chunks:
        user = (
            f"Find the code that breaks when upgrading {package} from {from_version} to {to_version}.\n\n{chunk}"
        )
        try:
            reply = llm.call(PLAIN_AI_SYSTEM, user, max_tokens=PLAIN_AI_ANSWER_TOKENS)
        except RuntimeError as exc:
            raise AIUnavailableError(str(exc)) from exc
        items, complete = parse_rules_reply(reply)
        if items is None or not complete:
            broken += 1
        for item in items or []:
            if isinstance(item, dict) and item.get("file") and str(item.get("line", "")).isdigit():
                out.append(
                    {
                        "file": str(item["file"]).removesuffix(" (continued)"),
                        "line": int(item["line"]),
                        "symbol": str(item.get("api", "")),
                        "certainty": "confirmed",
                        "source": "plain_ai",
                    }
                )
    if broken:
        return out, "partial", f"{broken} of {len(chunks)} answers were cut off or unreadable"
    return out, "ok", ""


# ----------------------------------------------------------------------
# One case
# ----------------------------------------------------------------------


def run_case(case: dict[str, Any], mode: str, repos_dir: Path) -> dict[str, Any]:
    """Run one case and return its result row; never raises.

    "status" is "ok" when the case can be scored. "version_error",
    "clone_failed", "notes_failed" (GitHub refused the release notes, so the
    AI wasn't asked), "ai_error" and "error" mean it has to be run again.
    """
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
    llm = None if mode == "no_key" else BenchmarkLLMClient()
    try:
        _analyze(case, mode, root, row, llm)
    except AIUnavailableError as exc:
        row.update(status="ai_error", findings=[], errors=[*row["errors"], str(exc)[:500]])
    except Exception as exc:  # noqa: BLE001 - one bad case must not lose the others
        row.update(status="error", findings=[], errors=[*row["errors"], f"{type(exc).__name__}: {exc}"[:500]])
    if llm is not None:
        row["ai_usage"] = ai_usage(llm)
    return _finish(row, started)


def _analyze(case: dict[str, Any], mode: str, root: Path, row: dict[str, Any], llm: LLMClient | None) -> None:
    """Fill the row with the mode's findings for one checked-out project."""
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
            problem = notes_problem(notes)
        except ReleaseNotesFetcherError as exc:
            notes = {"notes_text": ""}
            row["notes"] = {"status": "error", "reason": str(exc)[:300]}
            problem = str(exc)[:300]
        if problem:
            row["errors"].append(f"release notes: {problem}")

        if mode == "llm_rules":
            if problem:
                row["status"] = "notes_failed"
                return
            llm_found, row["ai_status"], row["ai_warning"] = llm_rule_findings(
                root, case["package"], notes.get("notes_text") or "", api_rules, llm
            )
            findings += llm_found
    elif mode == "plain_ai":
        findings, row["ai_status"], row["ai_warning"] = plain_ai_findings(
            root, case["package"], row["from_version"], row["to_version"], llm
        )

    row["findings"] = dedupe(findings)


def _finish(row: dict[str, Any], started: float) -> dict[str, Any]:
    row["seconds"] = round(time.time() - started, 1)
    return row


def _git(*args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args], capture_output=True, encoding="utf-8", errors="replace"
    )
    return done.stdout.strip() if done.returncode == 0 else "unknown"


def app_version() -> str:
    """The last commit that changed VersionPilot's own code (versionpilot/), plus a mark for changes not committed yet."""
    changes = _git("diff", "HEAD", "--", "versionpilot")
    commit = _git("log", "-1", "--format=%H", "--", "versionpilot")
    return f"{commit}+{hashlib.sha256(changes.encode()).hexdigest()[:8]}" if changes else commit


# ----------------------------------------------------------------------
# Saving and continuing a run
# ----------------------------------------------------------------------


def run_identity(row: dict[str, Any]) -> tuple:
    """What must be the same for two rows to belong to one run. The plain AI doesn't use VersionPilot's code or prompts."""
    keys = ["mode", "provider", "model"]
    if row.get("mode") != "plain_ai":
        keys += ["app_commit", "prompts_version"]
    return tuple(row.get(k) for k in keys)


def load_finished(output: Path, meta: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Rows of an earlier, unfinished run of the same mode, model and code, by case id.

    Raises:
        SystemExit: when the file came from another model or version of the
            code, since mixing the two would give a score that means nothing.
    """
    if not output.is_file():
        return {}
    rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines() if line.strip()]
    if any(run_identity(r) != run_identity(meta) for r in rows):
        raise SystemExit(
            f"{output} holds results from another model or another version of the code. "
            "Add --fresh to replace it, or --output to write somewhere else."
        )
    return {r["case_id"]: r for r in rows}


def save_rows(output: Path, rows: dict[str, dict[str, Any]], order: list[str]) -> None:
    """Write all rows in dataset order, replacing the file in one step so a crash can't leave half of it."""
    partial = output.with_name(output.name + ".partial")
    text = "".join(json.dumps(rows[cid]) + "\n" for cid in order if cid in rows)
    partial.write_text(text, encoding="utf-8")
    partial.replace(output)


def usage_line(rows: list[dict[str, Any]]) -> str:
    """Total tokens and estimated cost of the rows, as one line for the screen."""
    used = [r["ai_usage"] for r in rows if r.get("ai_usage")]
    tokens = f"{sum(u['input_tokens'] for u in used):,} input + {sum(u['output_tokens'] for u in used):,} output tokens"
    costs = [u["estimated_cost_usd"] for u in used]
    if None in costs:
        return f"{tokens}, cost unknown for this model"
    return f"{tokens}, about ${sum(costs):.4f}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=MODES, default="no_key")
    parser.add_argument("--cases", nargs="*", help="only these case ids")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR,
                        help="where clones and package downloads are kept between runs")
    parser.add_argument("--repos-dir", type=Path, help="clones only (default <cache-dir>/repos)")
    parser.add_argument("--clear-cache", action="store_true", help="delete the cache folder first")
    parser.add_argument("--output", type=Path, help="results file (default results/raw_<mode>.jsonl)")
    parser.add_argument("--fresh", action="store_true",
                        help="AI modes: drop earlier results and pay for every case again")
    args = parser.parse_args(argv)

    cache_dir = args.cache_dir.expanduser()
    if args.clear_cache and cache_dir.exists():
        shutil.rmtree(cache_dir)
        print(f"cleared {cache_dir}")
    repos_dir = (args.repos_dir or cache_dir / "repos").expanduser()
    repos_dir.mkdir(parents=True, exist_ok=True)
    # The API comparison keeps its downloads in $VERSIONPILOT_CACHE_DIR/packages.
    os.environ["VERSIONPILOT_CACHE_DIR"] = str(cache_dir)

    cases = load_cases()
    order = [c["id"] for c in cases]
    if args.cases:
        unknown = sorted(set(args.cases) - set(order))
        if unknown:
            raise SystemExit(f"no such case: {', '.join(unknown)}")
        cases = [c for c in cases if c["id"] in set(args.cases)]
    if not api_diff.griffe_available():
        raise SystemExit('griffe is missing: pip install -e ".[api-diff]"')
    ai: dict[str, str] = {}
    if args.mode == "no_key":
        # Make sure nothing in this run can reach an AI.
        for var in KEY_VARS:
            os.environ.pop(var, None)
    output = args.output or RESULTS_DIR / f"raw_{args.mode}.jsonl"
    output.parent.mkdir(parents=True, exist_ok=True)
    if args.mode != "no_key":
        ai = require_ai(args.mode)
    meta = {
        **ai,
        "prompts_version": prompts.PROMPTS_VERSION,
        "versionpilot_commit": _git("rev-parse", "HEAD"),
        # What the scores describe; eval-only commits don't change it.
        "app_commit": app_version(),
        "griffe_version": api_diff._griffe_version(),
        "ran_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }
    rows: dict[str, dict[str, Any]] = {}
    if args.mode != "no_key" and not args.fresh:
        rows = load_finished(output, {**meta, "mode": args.mode})

    ai_failures = 0
    for case in cases:
        if rows.get(case["id"], {}).get("status") == "ok":
            print(f"{case['id']:45s} already done", flush=True)
            continue
        row = {**run_case(case, args.mode, repos_dir), **meta}
        rows[case["id"]] = row
        save_rows(output, rows, order)
        counts = {c: sum(f["certainty"] == c for f in row["findings"]) for c in CERTAINTY_RANK}
        print(f"{row['case_id']:45s} {row['status']:14s} {row['seconds']:>6}s {counts}", flush=True)
        for problem in [*row["errors"], row.get("ai_warning")]:
            if problem and args.mode != "no_key":
                print(f"    {problem}", flush=True)
        if args.mode != "no_key":
            print(f"    so far: {usage_line(list(rows.values()))}", flush=True)
        ai_failures = ai_failures + 1 if row["status"] == "ai_error" else 0
        if ai_failures >= MAX_AI_FAILURES_IN_A_ROW:
            print("The AI stopped answering, so the run stops here.", flush=True)
            break

    print(f"wrote {output}")
    unfinished = [c["id"] for c in cases if rows.get(c["id"], {}).get("status") != "ok"]
    if unfinished:
        print(f"{len(unfinished)} of {len(cases)} cases not finished: {', '.join(unfinished)}")
        if args.mode != "no_key":
            print("Run the same command again to do only these.")
    return 1 if unfinished else 0


if __name__ == "__main__":
    sys.exit(main())
