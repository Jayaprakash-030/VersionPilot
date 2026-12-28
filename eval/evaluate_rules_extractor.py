from __future__ import annotations

import argparse
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from versionpilot.tools.rules_extractor import RulesExtractor

RuleKey = str


def _load_json(path: Path) -> Any:
    """Load and parse a JSON file from disk."""
    return json.loads(path.read_text(encoding="utf-8"))


def _normalize_rule(rule: dict[str, Any]) -> dict[str, str]:
    """Normalize a single rule dict to stripped string fields."""
    return {
        "symbol": str(rule.get("symbol", "")).strip(),
        "replacement": str(rule.get("replacement", "")).strip(),
        "severity": str(rule.get("severity", "")).strip().lower(),
    }


def _normalize_rules(rules: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    """Normalize a sequence of rules, dropping entries without a symbol."""
    return [
        normalized
        for rule in rules
        if isinstance(rule, dict)
        for normalized in [_normalize_rule(rule)]
        if normalized["symbol"]
    ]


def _symbol_metrics(
    actual: Iterable[dict[str, str]],
    expected: Iterable[dict[str, str]],
) -> dict[str, int | float]:
    """Compute precision, recall, and F1 over rule symbol sets."""
    actual_symbols = {rule["symbol"] for rule in actual}
    expected_symbols = {rule["symbol"] for rule in expected}

    true_positives = len(actual_symbols & expected_symbols)
    false_positives = len(actual_symbols - expected_symbols)
    false_negatives = len(expected_symbols - actual_symbols)

    precision = (
        true_positives / (true_positives + false_positives)
        if true_positives + false_positives
        else 0.0
    )
    recall = (
        true_positives / (true_positives + false_negatives)
        if true_positives + false_negatives
        else 0.0
    )
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0

    return {
        "true_positives": true_positives,
        "false_positives": false_positives,
        "false_negatives": false_negatives,
        "precision": precision,
        "recall": recall,
        "f1": f1,
    }


def _field_accuracy(
    actual: Iterable[dict[str, str]],
    expected: Iterable[dict[str, str]],
    field: str,
) -> float:
    """Return the fraction of matched symbols with an identical field value."""
    actual_by_symbol = {rule["symbol"]: rule for rule in actual}
    expected_by_symbol = {rule["symbol"]: rule for rule in expected}
    matched_symbols = set(actual_by_symbol) & set(expected_by_symbol)
    if not matched_symbols:
        return 0.0

    correct = sum(
        actual_by_symbol[symbol].get(field, "") == expected_by_symbol[symbol].get(field, "")
        for symbol in matched_symbols
    )
    return correct / len(matched_symbols)


def _is_valid_rule_list(raw_rules: object) -> bool:
    """Return True when raw_rules is a list of dicts with string rule fields."""
    if not isinstance(raw_rules, list):
        return False
    return all(
        isinstance(rule, dict)
        and isinstance(rule.get("symbol"), str)
        and isinstance(rule.get("replacement", ""), str)
        and isinstance(rule.get("severity", ""), str)
        for rule in raw_rules
    )


def _rules_signature(rules: Iterable[dict[str, str]]) -> tuple[tuple[str, str, str], ...]:
    """Return a sorted signature used to compare rule sets across runs."""
    return tuple(
        sorted(
            (
                rule["symbol"],
                rule.get("replacement", ""),
                rule.get("severity", ""),
            )
            for rule in rules
        )
    )


def evaluate_fixture(
    fixture_path: str | Path,
    extractor: RulesExtractor | None = None,
) -> dict[str, object]:
    """Run RulesExtractor against one release-note fixture."""
    fixture = Path(fixture_path)
    metadata = _load_json(fixture / "metadata.json")
    package_name = metadata["package"]
    notes_text = (fixture / "release_notes.txt").read_text(encoding="utf-8")
    expected_raw = _load_json(fixture / "expected.json")

    extractor = extractor or RulesExtractor()
    actual_raw = extractor.extract_rules(package_name, notes_text)
    actual = _normalize_rules(actual_raw)
    expected = _normalize_rules(expected_raw)
    metrics = _symbol_metrics(actual, expected)

    valid_schema = extractor.last_extraction_status == "ok" and _is_valid_rule_list(actual_raw)

    return {
        "fixture": fixture.name,
        "package": package_name,
        "status": extractor.last_extraction_status,
        "error": extractor.last_extraction_error,
        "valid_schema": valid_schema,
        "correct_empty_result": not actual and not expected,
        "actual": actual,
        "expected": expected,
        "passed": set(rule["symbol"] for rule in actual)
        == set(rule["symbol"] for rule in expected)
        and _field_accuracy(actual, expected, "replacement") == (1.0 if expected else 0.0)
        and _field_accuracy(actual, expected, "severity") == (1.0 if expected else 0.0),
        "metrics": metrics,
        "replacement_accuracy": _field_accuracy(actual, expected, "replacement"),
        "severity_accuracy": _field_accuracy(actual, expected, "severity"),
    }


def _aggregate_results(
    results: list[dict[str, object]],
    fixture_names: list[str],
    runs_per_fixture: int,
) -> dict[str, object]:
    """Aggregate per-run fixture results into suite-level metrics."""
    actual: list[dict[str, str]] = []
    expected: list[dict[str, str]] = []
    for result in results:
        fixture_name = str(result["fixture"])
        actual.extend(
            {**rule, "symbol": f"{fixture_name}/{rule['symbol']}"}
            for rule in result["actual"]  # type: ignore[index]
        )
        expected.extend(
            {**rule, "symbol": f"{fixture_name}/{rule['symbol']}"}
            for rule in result["expected"]  # type: ignore[index]
        )

    matched_results = [
        result
        for result in results
        if result["metrics"]["true_positives"]  # type: ignore[index]
    ]
    replacement_accuracies = [
        float(result["replacement_accuracy"]) for result in matched_results
    ]
    severity_accuracies = [
        float(result["severity_accuracy"]) for result in matched_results
    ]
    passed_fixture_count = sum(
        all(result["passed"] for result in results if result["fixture"] == fixture_name)
        for fixture_name in fixture_names
    )
    failed_fixtures = [
        fixture_name
        for fixture_name in fixture_names
        if any(
            not result["passed"]
            for result in results
            if result["fixture"] == fixture_name
        )
    ]
    consistency_by_fixture = {}
    for fixture_name in fixture_names:
        fixture_results = [
            result for result in results if result["fixture"] == fixture_name
        ]
        signatures = {
            _rules_signature(result["actual"])  # type: ignore[arg-type]
            for result in fixture_results
        }
        consistency_by_fixture[fixture_name] = len(signatures) <= 1
    inconsistent_fixtures = [
        fixture_name
        for fixture_name, is_consistent in consistency_by_fixture.items()
        if not is_consistent
    ]

    return {
        "fixture_count": len(fixture_names),
        "runs_per_fixture": runs_per_fixture,
        "run_count": len(results),
        "passed_fixture_count": passed_fixture_count,
        "passed_run_count": sum(bool(result["passed"]) for result in results),
        "failed_fixtures": failed_fixtures,
        "consistent_fixture_count": sum(consistency_by_fixture.values()),
        "consistency_rate": (
            sum(consistency_by_fixture.values()) / len(fixture_names)
            if fixture_names
            else 0.0
        ),
        "inconsistent_fixtures": inconsistent_fixtures,
        "valid_schema_rate": (
            sum(bool(result["valid_schema"]) for result in results) / len(results)
            if results
            else 0.0
        ),
        "correct_empty_result_rate": (
            sum(bool(result["correct_empty_result"]) for result in results)
            / sum(not result["expected"] for result in results)
            if any(not result["expected"] for result in results)
            else 0.0
        ),
        "metrics": _symbol_metrics(actual, expected),
        "replacement_accuracy": (
            sum(replacement_accuracies) / len(replacement_accuracies)
            if replacement_accuracies
            else 0.0
        ),
        "severity_accuracy": (
            sum(severity_accuracies) / len(severity_accuracies)
            if severity_accuracies
            else 0.0
        ),
        "fixtures": results,
    }


def evaluate_fixture_runs(
    fixture_path: str | Path,
    extractor: RulesExtractor | None = None,
    runs_per_fixture: int = 1,
) -> dict[str, object]:
    """Evaluate one fixture multiple times and return aggregate metrics."""
    fixture = Path(fixture_path)
    extractor = extractor or RulesExtractor()
    results = [
        {
            **evaluate_fixture(fixture, extractor=extractor),
            "run_index": run_index,
        }
        for run_index in range(1, runs_per_fixture + 1)
    ]
    return _aggregate_results(results, [fixture.name], runs_per_fixture)


def evaluate_suite(
    fixtures_path: str | Path,
    extractor: RulesExtractor | None = None,
    runs_per_fixture: int = 1,
) -> dict[str, object]:
    """Evaluate every rules-extractor fixture and return aggregate metrics."""
    root = Path(fixtures_path)
    fixture_paths = sorted(fixture for fixture in root.iterdir() if fixture.is_dir())
    extractor = extractor or RulesExtractor()
    results = [
        {
            **evaluate_fixture(fixture, extractor=extractor),
            "run_index": run_index,
        }
        for fixture in fixture_paths
        for run_index in range(1, runs_per_fixture + 1)
    ]
    return _aggregate_results(
        results,
        [fixture.name for fixture in fixture_paths],
        runs_per_fixture,
    )


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for the rules-extractor evaluation runner."""
    parser = argparse.ArgumentParser(description="Evaluate rules-extractor fixtures")
    parser.add_argument("fixtures_path", help="Path to one fixture or a fixture root")
    parser.add_argument("--output", help="Optional path to write the JSON report")
    parser.add_argument(
        "--runs-per-fixture",
        type=int,
        default=1,
        help="Number of live extraction attempts per fixture",
    )
    return parser.parse_args()


def main() -> None:
    """Run rules-extractor evaluation for a fixture or fixture suite."""
    args = parse_args()
    if args.runs_per_fixture < 1:
        raise SystemExit("--runs-per-fixture must be at least 1")

    path = Path(args.fixtures_path)
    if (path / "release_notes.txt").exists() and args.runs_per_fixture == 1:
        result = evaluate_fixture(path)
    elif (path / "release_notes.txt").exists():
        result = evaluate_fixture_runs(path, runs_per_fixture=args.runs_per_fixture)
    else:
        result = evaluate_suite(path, runs_per_fixture=args.runs_per_fixture)
    output = json.dumps(result, indent=2)
    if args.output:
        Path(args.output).write_text(output + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
