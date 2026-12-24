"""Find breaking changes and deprecations in a library's release notes using text patterns.

A changelog is a library's list of changes per release; release notes are the
same idea, posted with each release. This file reads that text line by line
and flags lines that mention removals, incompatible changes or deprecations.
It runs after release_notes_fetcher.py has fetched the text, and its findings
feed migration_planner.py. Called from the tool registry (analyze_changelog)
and the MCP server (Model Context Protocol, a standard way for AI assistants
to call tools). Main entry point: ChangelogAnalyzer.analyze_release_notes.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any, Dict, List


@dataclass(frozen=True)
class BreakingChangeFinding:
    """One line from release notes that looks like a breaking change or a deprecation.

    Attributes:
        category: "breaking_change" or "deprecation".
        text: The line itself, with any bullet marker ("-", "*", "1.") removed.
        severity: "high" for breaking changes, "medium" for deprecations.
        confidence: How the finding was made; always "regex_heuristic" here,
            meaning a text pattern matched, not that the change was confirmed.
    """

    category: str
    text: str
    severity: str
    confidence: str = "regex_heuristic"

    def to_dict(self) -> Dict[str, Any]:
        """Turn this finding into a plain dictionary so it can be saved as JSON."""
        return asdict(self)


class ChangelogAnalyzer:
    """Scan release-note text for breaking changes and deprecations with regex patterns.

    Regex means regular expressions, small text patterns such as "the word
    removed". The analyzer is deterministic (same input, same output; no AI
    model involved) and deliberately cautious: patterns alone would also match
    headings and general prose, so it keeps only lines that look like real
    changelog bullets, or long lines with a concrete detail such as a code
    name or version number. It also remembers the heading a bullet sits
    under, so bullets in a "Breaking changes" or "Deprecations" section count
    even when they do not repeat those words. Findings are labeled ``regex_heuristic`` because
    the text is not truly understood; treat them as hints to review, not proof.
    """

    _BREAKING_PATTERNS = [
        # "Breaking:", "BREAKING CHANGE", "breaking changes", "breaking-change", "[breaking]"
        re.compile(r"\bbreaking(?:[\s_-]+changes?\b|\s*[:!\]])", re.IGNORECASE),
        # Conventional-commit style "feat!: ..." or "refactor(api)!: ..."
        re.compile(r"^\w+(?:\([^)]*\))?!:", re.IGNORECASE),
        re.compile(r"\bremoved\b", re.IGNORECASE),
        re.compile(r"\bincompatible\b", re.IGNORECASE),
        re.compile(r"\bno longer (?:supported|available|accepted|allowed|works?)\b", re.IGNORECASE),
        re.compile(r"\bdrop(?:ped|s)? support\b", re.IGNORECASE),
    ]
    # A removal that has not happened yet is a deprecation, even though the
    # line contains "removed" ("X is deprecated and will be removed in 3.0").
    _FUTURE_REMOVAL_PATTERNS = [
        re.compile(
            r"\b(?:will|would|is going to|are going to)\s+be\s+(?:removed|dropped)\b",
            re.IGNORECASE,
        ),
        re.compile(r"\b(?:scheduled|slated|marked)\s+for\s+removal\b", re.IGNORECASE),
        re.compile(r"\b(?:to be|pending)\s+(?:removed|removal)\b", re.IGNORECASE),
        re.compile(r"\bremoved in (?:a )?(?:future|later|upcoming|next)\b", re.IGNORECASE),
    ]
    _DEPRECATION_PATTERNS = [
        re.compile(r"\bdeprecat(?:e|ed|es|ing|ion|ions)\b", re.IGNORECASE),
    ]
    # Bullets that start like this are fixes or chores, even inside a
    # "Breaking changes" section, so the section alone does not flag them.
    _ROUTINE_BULLET = re.compile(
        r"^(?:fix(?:e[sd])?|bump(?:ed)?|docs?|typo|test(?:s|ed)?|ci|chore)\b", re.IGNORECASE
    )
    _WARNING_FIX = re.compile(
        r"\b(?:fix|fixe[sd]|silenc\w*|suppress\w*|avoid\w*|address\w*)\b.*\bdeprecation\s*warnings?\b"
        r"|\bdeprecationwarnings?\b",
        re.IGNORECASE,
    )
    _BREAKING_SECTION = re.compile(
        r"^(?:breaking|incompatible|backwards?[- ]incompatible|removed|removals?)\b", re.IGNORECASE
    )
    _DEPRECATION_SECTION = re.compile(r"^deprecat", re.IGNORECASE)
    _BULLET_PREFIX = re.compile(r"^(?:[-*]|\d+[.)])\s+")
    _MARKDOWN_HEADING = re.compile(r"^#{1,6}\s+")
    _BOLD_HEADING = re.compile(r"^\*\*[^*].*[^*]\*\*:?\s*$")
    _SECTION_TITLE = re.compile(
        r"^(?:"
        r"breaking(?:\s+changes?)?(?:\s+vs\.?\s+[\w.]+)?"
        r"|incompatible(?:\s+changes?)?"
        r"|removed"
        r"|deprecations?(?:\s+and\s+removals?)?"
        r"|changes?"
        r"|what's\s+changed"
        r"|security"
        r"|features?"
        r"|bugfixes?"
        r")\.?:?$",
        re.IGNORECASE,
    )
    # Concrete signal: code ticks, call-like tokens, version/runtime mentions.
    _CONCRETE_SIGNAL = re.compile(
        r"`[^`]+`"
        r"|\b\w+\.\w+\("
        r"|\bPython\s+\d"
        r"|\bPyPy"
        r"|\bv?\d+\.\d+"
        r"|https?://",
        re.IGNORECASE,
    )
    _MIN_BULLET_LEN = 28
    _MIN_NON_BULLET_LEN = 48

    def analyze_release_notes(
        self,
        package_name: str,
        from_version: str,
        to_version: str,
        notes_text: str,
    ) -> Dict[str, Any]:
        """Read one package's release notes and return its breaking-change and deprecation findings.

        The package name and versions are only copied into the result as
        labels; they do not affect which lines are found.

        Args:
            package_name: The library the notes belong to.
            from_version: The version the project uses now.
            to_version: The version it would upgrade to.
            notes_text: The release-note text to scan.

        Returns:
            A dict with the package and versions, ``finding_count``,
            ``severity_counts`` (how many high, medium and low findings),
            ``findings`` (each finding as a dict) and ``analysis_method``
            ("regex_heuristic").
        """
        findings = self._extract_findings(notes_text)

        severity_counts = {"high": 0, "medium": 0, "low": 0}
        for finding in findings:
            severity_counts[finding.severity] += 1

        return {
            "package": package_name,
            "from_version": from_version,
            "to_version": to_version,
            "finding_count": len(findings),
            "severity_counts": severity_counts,
            "findings": [f.to_dict() for f in findings],
            "analysis_method": "regex_heuristic",
        }

    def _extract_findings(self, notes_text: str) -> List[BreakingChangeFinding]:
        """Go through the notes line by line and collect the lines that look like findings.

        Each line is skipped if it is empty, a heading or section label, or
        too short or vague (see _is_actionable_body). Repeated lines (same
        text ignoring case and spacing) are kept once. Each remaining line is
        sorted by _classify: a removal still to come ("will be removed") is a
        "deprecation" (medium); a breaking signal ("Breaking:", "BREAKING
        CHANGE", "removed", "incompatible", "dropped support") makes a
        "breaking_change" (high); a "deprecated" mention is a "deprecation".
        A bullet with none of these words still counts when it sits under a
        heading such as "Breaking changes", "Removed" or "Deprecations",
        unless it reads like a fix or chore.
        """
        findings: List[BreakingChangeFinding] = []
        seen: set[str] = set()
        section: str | None = None

        for raw_line in notes_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if self._is_noise_line(line):
                section = self._section_category(line)
                continue

            is_bullet = bool(self._BULLET_PREFIX.match(line))
            body = self._BULLET_PREFIX.sub("", line).strip()
            if not self._is_actionable_body(body, is_bullet=is_bullet):
                continue

            normalized = re.sub(r"\s+", " ", body).casefold()
            if normalized in seen:
                continue

            category = self._classify(body)
            if category is None and is_bullet and section and not self._ROUTINE_BULLET.match(body):
                category = section
            if category is None:
                continue

            seen.add(normalized)
            findings.append(
                BreakingChangeFinding(
                    category=category,
                    text=body,
                    severity="high" if category == "breaking_change" else "medium",
                    confidence="regex_heuristic",
                )
            )

        return findings

    def _classify(self, body: str) -> str | None:
        """Decide from a line's own words whether it is a "breaking_change", a "deprecation", or neither (None).

        Future removals are checked first, so "deprecated and will be
        removed" is a deprecation, while "Removed the deprecated X" (the
        removal already happened) is a breaking change. A fix for a
        deprecation warning ("Fix deprecation warning in ...", "Silence
        DeprecationWarning from ...") is not itself a deprecation.
        """
        if self._matches_any(body, self._FUTURE_REMOVAL_PATTERNS):
            return "deprecation"
        if self._matches_any(body, self._BREAKING_PATTERNS):
            return "breaking_change"
        if self._matches_any(body, self._DEPRECATION_PATTERNS) and not (
            self._ROUTINE_BULLET.match(body) or self._WARNING_FIX.search(body)
        ):
            return "deprecation"
        return None

    def _section_category(self, heading_line: str) -> str | None:
        """Say what kind of section a heading opens: "breaking_change", "deprecation", or None for any other heading.

        Any new heading ends the previous section, so a "### Fixes" heading
        after "### Breaking changes" turns the section context off again.
        """
        text = re.sub(r"^#{1,6}\s+", "", heading_line)
        text = self._BULLET_PREFIX.sub("", text).strip().strip("*").strip(":").strip()
        text = re.sub(r"^[^\w]+", "", text)  # leading emoji or symbols, e.g. "💥 Breaking"
        if self._BREAKING_SECTION.match(text):
            return "breaking_change"
        if self._DEPRECATION_SECTION.match(text):
            return "deprecation"
        return None

    def _is_noise_line(self, line: str) -> bool:
        """Return True for lines to ignore: markdown headings ("## ..."), bold-only lines ("**...**") and bare section titles like "Breaking changes:"."""
        if self._MARKDOWN_HEADING.match(line):
            return True
        if self._BOLD_HEADING.match(line):
            return True
        body = self._BULLET_PREFIX.sub("", line).strip().strip("*").strip(":").strip()
        return bool(self._SECTION_TITLE.match(body))

    def _is_actionable_body(self, body: str, *, is_bullet: bool) -> bool:
        """Decide whether a line has enough detail to be worth reporting.

        Bullet lines are kept when the text is at least 28 characters long.
        Other lines need at least 48 characters and a concrete detail: text
        in backticks, a call like ``mod.func(``, a Python or PyPy mention, a
        version number, or a web link. Bare section titles are always dropped.
        """
        if self._SECTION_TITLE.match(body.strip("*").strip(":").strip()):
            return False
        if is_bullet:
            return len(body) >= self._MIN_BULLET_LEN
        if len(body) < self._MIN_NON_BULLET_LEN:
            return False
        return bool(self._CONCRETE_SIGNAL.search(body))

    def _matches_any(self, text: str, patterns: List[re.Pattern[str]]) -> bool:
        """Return True if any of the given regex patterns is found anywhere in the text."""
        return any(pattern.search(text) for pattern in patterns)
