"""Turn upgrade findings into an ordered to-do list (a migration plan) for the developer.

It combines two inputs: deprecated API uses found in the code by
deprecated_api_scanner.py, and breaking changes and deprecations found in
release notes by changelog_analyzer.py. It runs at the end of the evidence step in the agent
pipeline (through the tool registry's generate_migration_plan), and the plan
goes into the final report. Main entry point: MigrationPlanner.generate_plan.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List


class MigrationPlanner:
    """Build a short, ordered migration plan from scanner and changelog findings using fixed rules (no AI model).

    Code fixes come first (priority 1), then breaking changes to review
    (priority 2), then deprecations to plan for (priority 3): APIs that still
    work after the upgrade but are on their way out. Limits keep the plan
    readable: at most 8 breaking-change steps in total and 3 per package, at
    most 5 deprecation steps in total and 2 per package, and at most 3
    example locations shown per code fix.
    """

    _MAX_BREAKING_STEPS = 8
    _MAX_BREAKING_PER_PACKAGE = 3
    _MAX_DEPRECATION_STEPS = 5
    _MAX_DEPRECATION_PER_PACKAGE = 2
    _MAX_SAMPLE_LOCATIONS = 3

    def generate_plan(
        self,
        deprecated_findings: list[dict[str, Any]],
        breaking_change_analysis: dict[str, Any],
    ) -> Dict[str, Any]:
        """Build the migration plan: deprecated-API fixes, then breaking changes to review, then deprecations to plan for.

        Changelog findings are ranked by _breaking_rank, repeated texts are
        dropped, and the per-package and total limits are applied. A
        changelog deprecation that names an API the code scan already
        flagged is left out, since the code-fix step covers it. The effort
        level counts only code fixes and breaking changes, because a
        deprecation does not break anything yet.

        Args:
            deprecated_findings: Finding dicts from the deprecated API scanner.
            breaking_change_analysis: A dict whose "findings" list holds
                changelog findings, each tagged with its package and versions.

        Returns:
            A dict with ``total_steps``, ``effort_level`` ("low", "medium" or
            "high") and ``steps`` (the ordered list of step dicts).
        """
        steps: List[Dict[str, Any]] = []
        steps.extend(self._build_deprecated_steps(deprecated_findings))

        # Step 2: changelog heuristic hits (review hints, not proven code impact).
        findings = [
            item
            for item in breaking_change_analysis.get("findings", [])
            if str(item.get("category", "")) == "breaking_change"
        ]
        findings.sort(key=self._breaking_rank, reverse=True)

        breaking_steps: List[Dict[str, Any]] = []
        seen_actions: set[str] = set()
        per_package: dict[str, int] = {}

        for item in findings:
            package = str(item.get("package") or "unknown")
            if per_package.get(package, 0) >= self._MAX_BREAKING_PER_PACKAGE:
                continue

            action = str(item.get("text", "")).strip()
            if not action:
                action = "Review breaking change in release notes"
            action_key = " ".join(action.casefold().split())
            if action_key in seen_actions:
                continue
            seen_actions.add(action_key)

            from_version = item.get("from_version")
            to_version = item.get("to_version")
            version_span = ""
            if from_version and to_version:
                version_span = f"{from_version}→{to_version}"

            breaking_steps.append(
                {
                    "priority": 2,
                    "type": "breaking_change_review",
                    "package": package,
                    "action": action,
                    "severity": str(item.get("severity", "high")),
                    "confidence": str(item.get("confidence") or "regex_heuristic"),
                    "version_span": version_span or None,
                }
            )
            per_package[package] = per_package.get(package, 0) + 1
            if len(breaking_steps) >= self._MAX_BREAKING_STEPS:
                break

        steps.extend(breaking_steps)
        effort_level = self._estimate_effort(len(steps))
        steps.extend(
            self._build_changelog_deprecation_steps(
                breaking_change_analysis.get("findings", []),
                covered_symbols={str(f.get("symbol") or "") for f in deprecated_findings},
            )
        )

        return {
            "total_steps": len(steps),
            "effort_level": effort_level,
            "steps": steps,
        }

    def _build_changelog_deprecation_steps(
        self,
        findings: list[dict[str, Any]],
        covered_symbols: set[str],
    ) -> list[dict[str, Any]]:
        """Turn changelog "deprecation" findings into plan steps (type "deprecation_review", priority 3).

        Each step asks the developer to move off the deprecated API before a
        later release removes it. Findings whose text names an API the code
        scan already found (by its last name part, such as "parse_obj") are
        skipped. At most 5 steps in total and 2 per package.
        """
        short_names = {symbol.rsplit(".", 1)[-1] for symbol in covered_symbols if symbol}
        candidates = [item for item in findings if str(item.get("category", "")) == "deprecation"]
        candidates.sort(key=self._breaking_rank, reverse=True)

        steps: list[dict[str, Any]] = []
        seen_actions: set[str] = set()
        per_package: dict[str, int] = {}
        for item in candidates:
            package = str(item.get("package") or "unknown")
            text = str(item.get("text", "")).strip()
            if not text or per_package.get(package, 0) >= self._MAX_DEPRECATION_PER_PACKAGE:
                continue
            if any(re.search(rf"\b{re.escape(name)}\b", text) for name in short_names):
                continue
            key = " ".join(text.casefold().split())
            if key in seen_actions:
                continue
            seen_actions.add(key)

            from_version = item.get("from_version")
            to_version = item.get("to_version")
            steps.append(
                {
                    "priority": 3,
                    "type": "deprecation_review",
                    "package": package,
                    "action": f"Plan to move off a deprecated API before it is removed: {text}",
                    "severity": "medium",
                    "confidence": str(item.get("confidence") or "regex_heuristic"),
                    "version_span": f"{from_version}→{to_version}" if from_version and to_version else None,
                }
            )
            per_package[package] = per_package.get(package, 0) + 1
            if len(steps) >= self._MAX_DEPRECATION_STEPS:
                break
        return steps

    def _build_deprecated_steps(
        self, deprecated_findings: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Merge scanner findings that share package, deprecated name and replacement into one step each.

        Each step lists how many distinct places use the name, up to 3 sample
        locations ("file:line"), and keeps the file and line of the first one.
        Steps come out in the order their first finding appeared. Findings
        marked "possible" (matched by method name only) get no step.
        """
        groups: dict[tuple[str, str, str], dict[str, Any]] = {}
        order: list[tuple[str, str, str]] = []

        for finding in deprecated_findings:
            if finding.get("certainty") == "possible":
                continue  # matched by method name only; the report lists these for checking
            package = str(finding.get("package") or "unknown")
            symbol = str(finding.get("symbol") or "unknown")
            replacement = finding.get("replacement")
            replacement_text = (
                str(replacement).strip()
                if isinstance(replacement, str) and replacement.strip()
                else ""
            )
            key = (package, symbol, replacement_text)
            file_path = str(finding.get("file_path") or "<unknown>")
            line = finding.get("line", 0)
            line_num = line if isinstance(line, int) else 0
            location = self._format_location(file_path, line_num)

            if key not in groups:
                groups[key] = {
                    "package": package,
                    "symbol": symbol,
                    "replacement": replacement_text,
                    "severity": finding.get("severity", "medium"),
                    "source": str(finding.get("source") or "changelog"),
                    "locations": [],
                    "file_path": file_path,
                    "line": line_num,
                }
                order.append(key)

            group = groups[key]
            if location and location not in group["locations"]:
                group["locations"].append(location)

        steps: list[dict[str, Any]] = []
        for key in order:
            group = groups[key]
            occurrence_count = len(group["locations"]) or 1
            action = self._format_deprecated_action(
                symbol=group["symbol"],
                replacement=group["replacement"],
                locations=group["locations"],
                occurrence_count=occurrence_count,
            )
            steps.append(
                {
                    "priority": 1,
                    "type": "deprecated_api_replacement",
                    "package": group["package"],
                    "symbol": group["symbol"],
                    "file_path": group["file_path"],
                    "line": group["line"],
                    "action": action,
                    "severity": group["severity"],
                    "confidence": "ast_scan",
                    "source": group["source"],
                    "occurrence_count": occurrence_count,
                    "sample_locations": group["locations"][: self._MAX_SAMPLE_LOCATIONS],
                }
            )
        return steps

    def _format_deprecated_action(
        self,
        *,
        symbol: str,
        replacement: str,
        locations: list[str],
        occurrence_count: int,
    ) -> str:
        """Write the instruction sentence for one deprecated-API step.

        With no replacement it says to review the use. With a replacement
        that is a bare name it says "Replace ... with ...". With a replacement
        that is already a sentence, it uses that sentence as is. Each version
        ends with where the uses are.
        """
        location_suffix = self._location_suffix(locations, occurrence_count)
        if not replacement:
            return (
                f"Review deprecated usage of `{symbol}`{location_suffix}; "
                "no replacement specified in extracted rules"
            )

        if self._looks_like_bare_symbol(replacement):
            return (
                f"Replace deprecated usage of `{symbol}` with `{replacement}`"
                f"{location_suffix}"
            )

        # Already a natural-language note — keep it, then add location context.
        base = replacement.rstrip(".")
        return f"{base}{location_suffix}"

    def _location_suffix(self, locations: list[str], occurrence_count: int) -> str:
        """Build the bracketed "where" text, such as " (at a/b.py:3)" or " (5 occurrences; e.g. ...)", showing at most 3 locations."""
        if not locations:
            if occurrence_count > 1:
                return f" ({occurrence_count} occurrences)"
            return ""

        samples = locations[: self._MAX_SAMPLE_LOCATIONS]
        sample_text = ", ".join(samples)
        if occurrence_count > len(samples):
            return (
                f" ({occurrence_count} occurrences; e.g. {sample_text})"
            )
        if occurrence_count == 1:
            return f" (at {sample_text})"
        return f" ({occurrence_count} occurrences: {sample_text})"

    @staticmethod
    def _format_location(file_path: str, line: int) -> str:
        """Format a location as "short/path.py:line" (no line part if the line is 0); return "" for an unknown file."""
        short = MigrationPlanner._short_path(file_path)
        if short == "<unknown>":
            return ""
        if isinstance(line, int) and line > 0:
            return f"{short}:{line}"
        return short

    @staticmethod
    def _short_path(file_path: str) -> str:
        """Keep only the last 3 parts of a file path, so long temporary-folder prefixes do not clutter the plan."""
        if not file_path or file_path == "<unknown>":
            return "<unknown>"
        parts = Path(file_path).parts
        if len(parts) <= 3:
            return str(Path(*parts)) if parts else file_path
        return str(Path(*parts[-3:]))

    @staticmethod
    def _looks_like_bare_symbol(text: str) -> bool:
        """Return True when a replacement is a bare name like ``pkg.new_func`` (no spaces), not a full instruction sentence."""
        cleaned = text.strip().strip("`")
        if not cleaned or " " in cleaned:
            return False
        lower = cleaned.casefold()
        if lower.startswith(("use ", "replace ", "migrate ", "switch ")):
            return False
        return True

    def _breaking_rank(self, item: dict[str, Any]) -> int:
        """Score a changelog finding so the most concrete ones are kept when the list is cut short.

        Points are added for code in backticks (+3), a Python or PyPy mention
        (+3), the words "method", "api" or "support" (+2) and a web link (+1);
        mentions of release assets or "github releases" lose 2. Higher is better.
        """
        text = str(item.get("text", ""))
        score = 0
        if "`" in text:
            score += 3
        lower = text.casefold()
        if "python" in lower or "pypy" in lower:
            score += 3
        if "method" in lower or "api" in lower or "support" in lower:
            score += 2
        if "http" in lower:
            score += 1
        if "asset" in lower or "github releases" in lower:
            score -= 2
        return score

    def _estimate_effort(self, step_count: int) -> str:
        """Label the effort from the number of steps: 0 to 2 is "low", 3 to 6 is "medium", more is "high"."""
        if step_count <= 2:
            return "low"
        if step_count <= 6:
            return "medium"
        return "high"
