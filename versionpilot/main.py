"""The command-line entry point for VersionPilot: reads the arguments, runs a check and saves the report.

CLI means command-line interface, the commands typed in a terminal. A local
folder goes to local_scan.analyze_local_project; a GitHub link runs either
the basic pipeline (core/pipeline.run_pipeline) or the agent pipeline
(agents/graph.run_graph, built with LangGraph, a library that wires AI agent
steps into a graph). Each run saves a JSON report under artifacts/.
Settings from a .env file are loaded when this file is imported. Main entry
point: main.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import traceback
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

from .core.pipeline import build_run_id, run_pipeline
from .core.risk_scoring import _resolve_config_path, load_scoring_config
from .agents.graph import run_graph
from .agents.llm_client import LLMClient, configured_model, configured_provider
from .core.dependency_parser import DependencyParserError
from .local_scan import analyze_local_project, is_remote_target


DEFAULT_CONFIG_ARG = "config/scoring_v1.yaml"


def parse_args() -> argparse.Namespace:
    """Read the command-line arguments.

    The arguments are: the target (a GitHub link or a local folder, default
    the current folder), ``--mode`` (basic or agent), ``--config`` (scoring
    config file), ``--repo-path`` (a local copy for code scans in agent
    mode), ``--output``, ``--force``, ``--json``, ``--api-diff`` and
    ``--debug``.

    Returns:
        The parsed arguments; the target is stored as ``repo_url``.
    """
    parser = argparse.ArgumentParser(
        prog="versionpilot",
        description=(
            "VersionPilot: check a project's dependencies before an upgrade "
            "and report what may break"
        ),
    )
    parser.add_argument(
        "repo_url",
        nargs="?",
        default=".",
        metavar="TARGET",
        help="GitHub repository URL, or a local project folder (default: current folder)",
    )
    parser.add_argument(
        "--mode",
        choices=["basic", "agent"],
        default="basic",
        help="Execution mode: deterministic basic pipeline or agentic orchestrator",
    )
    parser.add_argument(
        "--config",
        default=DEFAULT_CONFIG_ARG,
        help="Path to scoring config file",
    )
    parser.add_argument(
        "--repo-path",
        default="",
        help="Local repository path for code-level scans in agent mode",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Output file path. Defaults to artifacts/<run_id>.json",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Recompute and overwrite output even if artifact already exists",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print report JSON to stdout",
    )
    parser.add_argument(
        "--api-diff",
        action="store_true",
        help=(
            "Local folders only: compare each outdated package's current and latest "
            "code (no AI key needed) and list the lines that would break"
        ),
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Print full tracebacks to stderr on agent mode failure",
    )
    return parser.parse_args()


def resolve_output_path(run_id: str, output_arg: str, mode: str = "basic") -> Path:
    """Decide where to save the JSON report and make sure its folder exists.

    Uses ``--output`` when given. Otherwise saves to
    artifacts/<run_id>.json, with "-agent" or "-local" added to the name for
    those modes.

    Args:
        run_id: The run's short id, used as the file name.
        output_arg: The ``--output`` value, or "" for the default.
        mode: "basic", "agent" or "local".

    Returns:
        The path to write the report to.
    """
    if output_arg:
        output_path = Path(output_arg)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        return output_path

    artifacts_dir = Path("artifacts")
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    suffix = {"agent": "-agent", "local": "-local"}.get(mode, "")
    return artifacts_dir / f"{run_id}{suffix}.json"


def run_local(args: argparse.Namespace) -> int:
    """Check a local project folder, save the report and print a short summary.

    Only basic mode works here; agent mode prints a message and stops. With
    ``--api-diff`` the report also has an "api_diff" section: for each
    outdated package, what changed between its current and latest code,
    and the lines in the folder that break because of it. If
    the default config path does not exist (for example when run inside
    another project), the config bundled with VersionPilot is used. Unlike
    GitHub runs, a local run always recomputes and overwrites its report.
    Calls local_scan.analyze_local_project.

    Args:
        args: The parsed command-line arguments.

    Returns:
        The exit code: 0 on success, 1 if no dependency file or config could
        be read, 2 if agent mode was asked for.
    """
    if args.mode == "agent":
        print(
            "[VersionPilot] agent mode needs a GitHub URL for now. Run without "
            "--mode agent to check a local folder, or pass the GitHub URL with "
            "--repo-path pointing at the local checkout.",
            file=sys.stderr,
        )
        return 2

    # The default config path is relative to the VersionPilot checkout; when the
    # command runs inside another project, use the bundled config instead.
    config_path: str | None = args.config
    if args.config == DEFAULT_CONFIG_ARG and not Path(args.config).exists():
        config_path = None
    try:
        payload = analyze_local_project(
            args.repo_url,
            config_path=config_path,
            compare_apis=bool(getattr(args, "api_diff", False)),
        )
    except DependencyParserError as exc:
        print(f"[VersionPilot] {exc}", file=sys.stderr)
        return 1
    except FileNotFoundError as exc:
        print(f"[VersionPilot] scoring config not found: {exc.filename}", file=sys.stderr)
        return 1

    output_path = resolve_output_path(payload["run_id"], args.output, mode="local")
    output_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        outdated = [d for d in payload["dependencies"] if d["outdated"]]
        print(f"Project: {payload['project_path']}")
        print(f"Dependency files: {', '.join(payload['dependency_files'])}")
        print(
            f"Dependencies: {payload['dependency_metrics']['total_dependencies']} "
            f"({len(outdated)} outdated)"
        )
        for dep in outdated:
            print(f"  {dep['name']} {dep['version']} -> {dep['latest_version']}")
        if "api_diff" in payload:
            _print_api_diff(payload["api_diff"])
        print(f"Health Score: {payload['health_score']}")
        print(f"Risk Level: {payload['risk_level']}")
        print(f"Saved report: {output_path}")
    return 0


def _print_api_diff(section: dict) -> None:
    """Print the --api-diff part of a local report: each package's comparison and the lines that break."""
    for item in section.get("packages", []):
        detail = f"{item.get('change_count', 0)} API change(s)" if item.get("status") in ("ok", "partial") else ""
        reason = f" ({item['reason']})" if item.get("reason") else ""
        print(f"API comparison {item['package']}: {item.get('status')} {detail}{reason}".rstrip())
    findings = section.get("findings", [])
    confirmed = [f for f in findings if f.get("certainty") != "possible"]
    possible = [f for f in findings if f.get("certainty") == "possible"]
    for title, group in (
        ("Lines that break (from the API comparison)", confirmed),
        ("Possible breaks to check (method name matches, object type unknown)", possible),
    ):
        if not group and group is possible:
            continue
        print(f"{title}: {len(group)}")
        for finding in group[:20]:
            print(f"  {finding['file_path']}:{finding['line']} {finding['symbol']}: {finding['note']}")
        if len(group) > 20:
            print(f"  ... and {len(group) - 20} more in the saved report")


def build_cache_key(args: argparse.Namespace) -> str:
    """Return a fingerprint of everything that decides a GitHub run's result.

    That is the repo link, the mode, the local copy given with
    ``--repo-path`` (as a full path), the scoring config file's contents (not
    just its version line) and, in agent mode, the LLM provider and model in
    use. A saved report is only reused when its stored key matches this one.
    """
    try:
        config_bytes = _resolve_config_path(args.config).read_bytes()
    except OSError:
        config_bytes = b""
    llm = ""
    if args.mode == "agent":
        try:
            if LLMClient.is_available():
                provider = configured_provider()
                llm = f"{provider}:{configured_model(provider)}"
        except ValueError as exc:
            llm = f"invalid:{exc}"
    parts = {
        "repo_url": args.repo_url,
        "mode": args.mode,
        "repo_path": str(Path(args.repo_path).resolve()) if args.repo_path else "",
        "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
        "llm": llm,
    }
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode("utf-8")).hexdigest()


def load_cached_report(path: Path, cache_key: str) -> dict | None:
    """Return the report saved at path if it can be reused for this run, else None.

    It is reused only when it is a JSON object saved by a run with the same
    cache key (see build_cache_key), no step of that run failed, and it is
    not a basic report saved after agent mode failed. Anything else (a
    missing, unreadable or foreign file, a folder, a stale key) means the
    check runs again.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or data.get("cache_key") != cache_key:
        return None
    failed = data.get("failed_steps") or (data.get("data_quality") or {}).get("failed_steps")
    if failed or data.get("agent_fallback"):
        return None
    return data


GITHUB_TOKEN_WARNING = (
    "[VersionPilot] GITHUB_TOKEN is not set. GitHub checks run unauthenticated "
    "(60 requests an hour) and may come back with no data, which leaves the "
    "risk level Unknown. Set GITHUB_TOKEN in your shell or a .env file."
)


def warn_if_no_github_token() -> bool:
    """Warn on the error output when GITHUB_TOKEN is not set, since GitHub then allows only 60 requests an hour; return True if it warned."""
    if os.environ.get("GITHUB_TOKEN"):
        return False
    print(GITHUB_TOKEN_WARNING, file=sys.stderr)
    return True


def note_llm_for_agent_mode() -> str:
    """Say on the error output which LLM agent mode will use, or that it will use its built-in rules, and return that line.

    Agent mode works without an LLM (large language model): the critic and
    report steps then use fixed rules and a template. This line makes it
    clear which of the two a run used. The provider comes from
    VERSIONPILOT_LLM_PROVIDER or whichever key is set (see
    versionpilot/agents/llm_client.py); an unknown provider name is reported here
    instead of failing the run.
    """
    try:
        provider = configured_provider()
    except ValueError as exc:
        line = f"[VersionPilot] {exc}. Agent mode will use its built-in rules instead of an LLM."
    else:
        if LLMClient.is_available():
            line = f"[VersionPilot] Agent mode is using {provider} model {configured_model(provider)}."
        else:
            line = (
                "[VersionPilot] No LLM key set (OPENAI_API_KEY, ANTHROPIC_API_KEY, "
                "GEMINI_API_KEY or VERSIONPILOT_LLM_API_KEY), so agent mode will use its built-in rules."
            )
    print(line, file=sys.stderr)
    return line


def main() -> None:
    """Run VersionPilot from the command line: pick the kind of check, run it, save and print the result.

    Flow: a local folder goes to run_local. For a GitHub link, it warns if
    GITHUB_TOKEN is missing and builds the run id from the link and config
    version. Without ``--output`` or ``--force``, a report saved earlier in
    artifacts/ is printed instead of running again, but only when its
    stored cache key matches this run (same link, mode, ``--repo-path``,
    config file contents and LLM) and none of its steps failed (see
    load_cached_report); a file named with ``--output`` is never reused. Agent mode
    first says which LLM provider and model it will use, or that it will run
    on its built-in rules (note_llm_for_agent_mode), then runs the five-node
    agent graph (run_graph), passing the config file path as its
    ``config_version``; if that raises an error it
    falls back to the basic pipeline and saves that report under the basic
    file name (or ``--output`` when given), so a later agent run does not
    mistake it for a cached agent report; that report says so with
    "agent_fallback": true and the error in "agent_error". Every report
    records its "mode" and its cache key. Basic mode runs run_pipeline. The report is
    written as JSON and either printed in full (``--json``) or summarized as
    health score and risk level. It calls sys.exit with an error code only
    when a local run fails; errors in the basic pipeline are not caught.
    """
    args = parse_args()
    if not is_remote_target(args.repo_url):
        exit_code = run_local(args)
        if exit_code:
            sys.exit(exit_code)
        return

    warn_if_no_github_token()
    config = load_scoring_config(args.config)
    run_id = build_run_id(repo_url=args.repo_url, config_version=config.version)
    output_path = resolve_output_path(run_id, args.output, mode=args.mode)
    cache_key = build_cache_key(args)

    # Only the default artifacts file is a cache; a file named with --output
    # is always written fresh, whatever is there now.
    existing = None if (args.output or args.force) else load_cached_report(output_path, cache_key)
    if existing is not None:
        if args.json:
            print(json.dumps(existing, indent=2))
        else:
            print(f"Health Score: {existing.get('health_score')}")
            print(f"Risk Level: {existing.get('risk_level')}")
            print(f"Using existing report: {output_path}")
        return

    if args.mode == "agent":
        note_llm_for_agent_mode()
        try:
            final_state = run_graph(
                repo_url=args.repo_url,
                repo_path=args.repo_path or "",
                config_version=args.config,
                run_id=run_id,
            )
            payload = dict(final_state.get("final_report") or {})
            if final_state.get("telemetry"):
                payload["telemetry"] = final_state["telemetry"]
            payload["mode"] = "agent"
            payload["agent_fallback"] = False
            health_score = payload.get("health_score")
            risk_level = payload.get("risk_level")
        except Exception as exc:
            print(f"[VersionPilot] agent mode failed: {exc}", file=sys.stderr)
            if args.debug:
                traceback.print_exc(file=sys.stderr)
            print("[VersionPilot] falling back to basic pipeline", file=sys.stderr)
            if not args.output:
                output_path = resolve_output_path(run_id, "", mode="basic")
            report = run_pipeline(repo_url=args.repo_url, config_path=args.config)
            payload = report.to_dict()
            payload["mode"] = "basic"
            payload["agent_fallback"] = True
            payload["agent_error"] = str(exc)
            health_score = report.health_score
            risk_level = report.risk_level
    else:
        report = run_pipeline(repo_url=args.repo_url, config_path=args.config)
        payload = report.to_dict()
        payload["mode"] = "basic"
        health_score = report.health_score
        risk_level = report.risk_level

    payload["cache_key"] = cache_key
    try:
        output_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"[VersionPilot] could not write the report to {output_path}: {exc}", file=sys.stderr)
        sys.exit(1)

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Health Score: {health_score}")
        print(f"Risk Level: {risk_level}")
        print(f"Saved report: {output_path}")


if __name__ == "__main__":
    main()
