from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from versionpilot.analysis.deprecated_api_scanner import DeprecatedAPIScanner
from versionpilot.analysis.migration_planner import MigrationPlanner
from versionpilot.tools.rules_extractor import RulesExtractor


def _load_json(path: Path) -> Any:
    """Load and parse a JSON file from disk."""
    return json.loads(path.read_text(encoding="utf-8"))


def _normalize_finding(finding: dict[str, Any], project_root: Path) -> dict[str, Any]:
    """Normalize a finding dict with a project-relative file path."""
    file_path = Path(str(finding.get("file_path", "")))
    try:
        normalized_path = file_path.relative_to(project_root)
    except ValueError:
        normalized_path = file_path

    return {
        "package": str(finding.get("package", "")),
        "symbol": str(finding.get("symbol", "")),
        "file_path": str(normalized_path),
        "line": int(finding.get("line", 0)),
        "replacement": str(finding.get("replacement", "")),
        "severity": str(finding.get("severity", "")),
    }


def _finding_key(finding: dict[str, Any]) -> tuple[str, str, int]:
    """Return a comparable key for a scanner finding."""
    return (
        str(finding.get("symbol", "")),
        str(finding.get("file_path", "")),
        int(finding.get("line", 0)),
    )


def _plan_step_key(step: dict[str, Any]) -> tuple[str, str, str]:
    """Return a comparable key for a migration plan step."""
    return (
        str(step.get("type", "")),
        str(step.get("symbol", "")),
        str(step.get("action", "")),
    )


def _run_migrated_project_tests(fixture: Path) -> dict[str, object]:
    """Run pytest on a fixture migrated_project if it exists."""
    migrated_project = fixture / "migrated_project"
    if not migrated_project.exists():
        return {
            "available": False,
            "passed": None,
            "command": "",
            "stdout": "",
            "stderr": "",
        }

    command = [sys.executable, "-m", "pytest", "-q"]
    result = subprocess.run(
        command,
        cwd=migrated_project,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return {
        "available": True,
        "passed": result.returncode == 0,
        "command": " ".join(command),
        "stdout": result.stdout.strip(),
        "stderr": result.stderr.strip(),
    }


def evaluate_fixture(
    fixture_path: str | Path,
    extractor: RulesExtractor | None = None,
) -> dict[str, object]:
    """Evaluate one controlled migration case end to end."""
    fixture = Path(fixture_path)
    metadata = _load_json(fixture / "metadata.json")
    expected = _load_json(fixture / "expected.json")
    package_name = metadata["package"]
    notes_text = (fixture / "release_notes.txt").read_text(encoding="utf-8")
    project_root = fixture / "project"

    extractor = extractor or RulesExtractor()
    rules = extractor.build_rules_dict(package_name, notes_text)
    scanner = DeprecatedAPIScanner(rules=rules)
    findings = [
        _normalize_finding(finding.to_dict(), project_root)
        for finding in scanner.scan_repository_path(str(project_root))
    ]
    plan = MigrationPlanner().generate_plan(findings, {"findings": []})

    expected_findings = expected.get("findings", [])
    expected_plan_steps = expected.get("plan_steps", [])
    finding_keys = {_finding_key(finding) for finding in findings}
    expected_finding_keys = {_finding_key(finding) for finding in expected_findings}
    plan_step_keys = {_plan_step_key(step) for step in plan["steps"]}
    expected_plan_step_keys = {
        _plan_step_key(step) for step in expected_plan_steps
    }
    migrated_tests = _run_migrated_project_tests(fixture)
    tests_pass_after_fix = (
        bool(migrated_tests["passed"])
        if migrated_tests["available"]
        else None
    )

    return {
        "fixture": fixture.name,
        "package": package_name,
        "rules_extraction_status": extractor.last_extraction_status,
        "rules_extraction_error": extractor.last_extraction_error,
        "rules": rules,
        "findings": findings,
        "expected_findings": expected_findings,
        "plan": plan,
        "expected_plan_steps": expected_plan_steps,
        "issue_detected": bool(finding_keys & expected_finding_keys),
        "correct_file_line": finding_keys == expected_finding_keys,
        "useful_recommendation": expected_plan_step_keys.issubset(plan_step_keys),
        "migrated_tests": migrated_tests,
        "tests_pass_after_fix": tests_pass_after_fix,
        "passed": finding_keys == expected_finding_keys
        and expected_plan_step_keys.issubset(plan_step_keys),
    }


def evaluate_suite(
    fixtures_path: str | Path,
    extractor: RulesExtractor | None = None,
) -> dict[str, object]:
    """Evaluate every controlled migration fixture."""
    root = Path(fixtures_path)
    results = [
        evaluate_fixture(fixture, extractor=extractor)
        for fixture in sorted(root.iterdir())
        if fixture.is_dir()
    ]
    return {
        "fixture_count": len(results),
        "passed_fixture_count": sum(bool(result["passed"]) for result in results),
        "failed_fixtures": [
            result["fixture"] for result in results if not result["passed"]
        ],
        "issue_detected_count": sum(
            bool(result["issue_detected"]) for result in results
        ),
        "correct_file_line_count": sum(
            bool(result["correct_file_line"]) for result in results
        ),
        "useful_recommendation_count": sum(
            bool(result["useful_recommendation"]) for result in results
        ),
        "post_migration_test_case_count": sum(
            bool(result["migrated_tests"]["available"])  # type: ignore[index]
            for result in results
        ),
        "post_migration_tests_passed_count": sum(
            result["tests_pass_after_fix"] is True for result in results
        ),
        "fixtures": results,
    }


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for the migration evaluation runner."""
    parser = argparse.ArgumentParser(description="Evaluate controlled migration cases")
    parser.add_argument("fixtures_path", help="Path to one fixture or a fixture root")
    parser.add_argument("--output", help="Optional path to write the JSON report")
    return parser.parse_args()


def main() -> None:
    """Run migration evaluation for a fixture or fixture suite."""
    args = parse_args()
    path = Path(args.fixtures_path)
    result = (
        evaluate_fixture(path)
        if (path / "release_notes.txt").exists()
        else evaluate_suite(path)
    )
    output = json.dumps(result, indent=2)
    if args.output:
        Path(args.output).write_text(output + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
