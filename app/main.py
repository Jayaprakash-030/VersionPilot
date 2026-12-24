from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

from .core.pipeline import build_run_id, run_pipeline
from .core.risk_scoring import load_scoring_config
from .agents.graph import run_graph
from .core.dependency_parser import DependencyParserError
from .local_scan import analyze_local_project, is_remote_target


DEFAULT_CONFIG_ARG = "config/scoring_v1.yaml"


def parse_args() -> argparse.Namespace:
    """Parse VersionPilot CLI arguments for basic or agent mode runs."""
    parser = argparse.ArgumentParser(
        description="Deterministic AI Health Inspector (Step 1 scaffold)"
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
        "--notes-file",
        default="",
        help="Local changelog/release-notes text file for breaking change analysis in agent mode",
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
        "--debug",
        action="store_true",
        help="Print full tracebacks to stderr on agent mode failure",
    )
    return parser.parse_args()


def resolve_output_path(run_id: str, output_arg: str, mode: str = "basic") -> Path:
    """Resolve the JSON artifact path, defaulting under artifacts/ by run id."""
    if output_arg:
        output_path = Path(output_arg)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        return output_path

    artifacts_dir = Path("artifacts")
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    suffix = {"agent": "-agent", "local": "-local"}.get(mode, "")
    return artifacts_dir / f"{run_id}{suffix}.json"


def run_local(args: argparse.Namespace) -> int:
    """Analyze a local project folder (basic mode only) and write the report."""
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
        payload = analyze_local_project(args.repo_url, config_path=config_path)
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
        print(f"Health Score: {payload['health_score']}")
        print(f"Risk Level: {payload['risk_level']}")
        print(f"Saved report: {output_path}")
    return 0


GITHUB_TOKEN_WARNING = (
    "[VersionPilot] GITHUB_TOKEN is not set. GitHub checks run unauthenticated "
    "(60 requests an hour) and may come back with no data, which leaves the "
    "risk level Unknown. Set GITHUB_TOKEN in your shell or a .env file."
)


def warn_if_no_github_token() -> bool:
    """Print a warning to stderr when GITHUB_TOKEN is missing; return True if warned."""
    if os.environ.get("GITHUB_TOKEN"):
        return False
    print(GITHUB_TOKEN_WARNING, file=sys.stderr)
    return True


def main() -> None:
    """CLI entry point: run basic or agent analysis and write the report."""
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

    if output_path.exists() and not args.force:
        existing = json.loads(output_path.read_text(encoding="utf-8"))
        if args.json:
            print(json.dumps(existing, indent=2))
        else:
            print(f"Health Score: {existing.get('health_score')}")
            print(f"Risk Level: {existing.get('risk_level')}")
            print(f"Using existing report: {output_path}")
        return

    if args.mode == "agent":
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
            health_score = payload.get("health_score")
            risk_level = payload.get("risk_level")
        except Exception as exc:
            print(f"[VersionPilot] agent mode failed: {exc}", file=sys.stderr)
            if args.debug:
                traceback.print_exc(file=sys.stderr)
            print("[VersionPilot] falling back to basic pipeline", file=sys.stderr)
            report = run_pipeline(repo_url=args.repo_url, config_path=args.config)
            payload = report.to_dict()
            health_score = report.health_score
            risk_level = report.risk_level
    else:
        report = run_pipeline(repo_url=args.repo_url, config_path=args.config)
        payload = report.to_dict()
        health_score = report.health_score
        risk_level = report.risk_level

    output_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Health Score: {health_score}")
        print(f"Risk Level: {risk_level}")
        print(f"Saved report: {output_path}")


if __name__ == "__main__":
    main()
