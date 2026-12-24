"""The one answer shape for a breakage finding, and the check every model-judged finding goes through.

A breakage says that one line of the project will break after an upgrade.
Whoever judges it (the client's model through MCP sampling, VersionPilot's
own LLM in server-judge mode, or the calling agent following check_upgrade's
instructions) is asked to answer in this shape:

    file, line, old_api, reason, release_note_line, replacement, confidence

The prompt text that describes it is prompts.BREAKAGE_ANSWER_FORMAT, and
BREAKAGE_JSON_SCHEMA is the same shape as a JSON Schema for clients that read
one. validate_breakages keeps only findings that are well formed, point at a
line that is in the evidence, and quote a release-note line that really is in
the evidence. Everything else is dropped with a reason, so answers can be
checked and scored. Plain Python only: no model calls and no MCP SDK.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any, Iterable

CONFIDENCE_LEVELS = ("high", "medium", "low")
DEFAULT_CONFIDENCE = "medium"

BREAKAGE_FIELDS = (
    "file",
    "line",
    "old_api",
    "reason",
    "release_note_line",
    "replacement",
    "confidence",
)

# A quoted release-note line must be at least this long, after cleanup, so a
# quote such as "removed" cannot match almost any note.
MIN_QUOTE_CHARS = 12

BREAKAGE_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": list(BREAKAGE_FIELDS),
    "additionalProperties": True,
    "properties": {
        "file": {"type": "string", "description": "File path as given in the usage sites."},
        "line": {"type": "integer", "description": "Line number as given in the usage sites."},
        "old_api": {"type": "string", "description": "The removed, renamed or changed API the line uses."},
        "reason": {"type": "string", "description": "One short sentence on why the line breaks."},
        "release_note_line": {
            "type": "string",
            "description": "The release-note line relied on, copied word for word from the evidence.",
        },
        "replacement": {
            "type": "string",
            "description": "The suggested change (new API or code), or \"\" if the notes do not say.",
        },
        "confidence": {"type": "string", "enum": list(CONFIDENCE_LEVELS)},
    },
}


@dataclass(frozen=True)
class Breakage:
    """One line of the project that breaks after an upgrade, with the release-note line behind it.

    Attributes:
        file: Path of the file, relative to the project, as in the usage sites.
        line: 1-based line number.
        old_api: The API the line uses that was removed, renamed or changed.
        reason: Short explanation of why the line breaks.
        release_note_line: The release-note line the judgment rests on, as
            found in the evidence.
        replacement: The suggested change, or "" when the notes give none.
        confidence: "high", "medium" or "low".
    """

    file: str
    line: int
    old_api: str
    reason: str
    release_note_line: str
    replacement: str
    confidence: str

    def to_dict(self) -> dict[str, Any]:
        """Return the finding as a plain dict with the BREAKAGE_FIELDS keys."""
        return asdict(self)


class BreakageRejected(ValueError):
    """Raised by check_breakage when a finding does not meet the schema; the message says why."""


_BULLET = re.compile(r"^[\s\-*+\u2022>#]+")
_QUOTES = "`\"'\u201c\u201d\u2018\u2019"


def _clean(text: str) -> str:
    """Lower-case a note line and drop bullets, backticks, quotes and extra spaces, for comparing quotes."""
    text = _BULLET.sub("", str(text))
    text = text.translate({ord(c): None for c in _QUOTES})
    text = re.sub(r"\s+", " ", text).strip().lower()
    return text.rstrip(".;:, ")


def match_note_line(quote: str, note_lines: Iterable[str]) -> str | None:
    """Find the evidence line a quoted release-note line came from, or None.

    A quote matches a line when, after _clean, it is part of that line or the
    line is part of it (models sometimes add a word or two). Short quotes
    (under MIN_QUOTE_CHARS) never match. When the quote spans more than one
    note line it is checked against all the lines joined together, and the
    quote itself is returned.

    Returns:
        The evidence line as it appears in the notes, or the quote for a
        multi-line match, or None when the evidence does not contain it.
    """
    wanted = _clean(quote)
    if len(wanted) < MIN_QUOTE_CHARS:
        return None
    lines = [str(line) for line in note_lines if str(line).strip()]
    for line in lines:
        have = _clean(line)
        if wanted in have or (len(have) >= MIN_QUOTE_CHARS and have in wanted):
            return line.strip()
    if wanted in _clean(" ".join(lines)):
        return str(quote).strip()
    return None


def check_breakage(
    item: Any,
    note_lines: Iterable[str],
    known_sites: set[tuple[str, int]] | None = None,
) -> Breakage:
    """Turn one judged finding into a Breakage, or raise BreakageRejected saying why not.

    Args:
        item: One finding, as a dict with the BREAKAGE_FIELDS keys.
        note_lines: The release-note lines that were in the evidence.
        known_sites: The (file, line) pairs the judge was shown. When given,
            a finding must point at one of them; None skips that check (used
            when the line comes from VersionPilot's own code scan).

    Raises:
        BreakageRejected: The item is not an object, has no usable file and
            line, points at a line that was not in the evidence, names no
            old_api, or its release_note_line is missing or not in the
            evidence.
    """
    if not isinstance(item, dict):
        raise BreakageRejected("not a JSON object")
    try:
        file, line = str(item["file"]), int(item["line"])
    except (KeyError, TypeError, ValueError):
        raise BreakageRejected("no usable file and line") from None
    if known_sites is not None and (file, line) not in known_sites:
        raise BreakageRejected("file and line are not one of the usage sites")
    old_api = str(item.get("old_api") or "").strip()
    if not old_api:
        raise BreakageRejected("no old_api")
    quote = str(item.get("release_note_line") or "").strip()
    if not quote:
        raise BreakageRejected("no release_note_line")
    cited = match_note_line(quote, note_lines)
    if cited is None:
        raise BreakageRejected("release_note_line is not in the evidence")
    confidence = str(item.get("confidence") or DEFAULT_CONFIDENCE).strip().lower()
    return Breakage(
        file=file,
        line=line,
        old_api=old_api,
        reason=str(item.get("reason") or "").strip(),
        release_note_line=cited,
        replacement=str(item.get("replacement") or "").strip(),
        confidence=confidence if confidence in CONFIDENCE_LEVELS else DEFAULT_CONFIDENCE,
    )


def validate_breakages(
    items: Iterable[Any],
    note_lines: Iterable[str],
    known_sites: set[tuple[str, int]] | None = None,
) -> tuple[list[Breakage], list[dict[str, Any]]]:
    """Check a judge's findings against the schema and the evidence; keep the good ones.

    Each item goes through check_breakage. Only the first valid finding for a
    given file and line is kept.

    Returns:
        A pair: the kept Breakages in the order given, and the dropped
        findings as {"file", "line", "why"} dicts (file and line are None
        when the item had none).
    """
    note_lines = list(note_lines)
    kept: list[Breakage] = []
    dropped: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for item in items:
        try:
            breakage = check_breakage(item, note_lines, known_sites)
        except BreakageRejected as exc:
            file = item.get("file") if isinstance(item, dict) else None
            line = item.get("line") if isinstance(item, dict) else None
            dropped.append({"file": file, "line": line, "why": str(exc)})
            continue
        key = (breakage.file, breakage.line)
        if key in seen:
            dropped.append({"file": breakage.file, "line": breakage.line, "why": "same line listed twice"})
            continue
        seen.add(key)
        kept.append(breakage)
    return kept, dropped
