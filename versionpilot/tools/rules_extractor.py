"""Use an LLM to pull deprecated and removed APIs out of a package's release notes.

LLM means large language model, here OpenAI's, Anthropic's or Google's, reached
through versionpilot/agents/llm_client.py. RulesExtractor turns free-text notes into "rules"
(old symbol, replacement, severity, note) that DeprecatedAPIScanner then looks
for in the code. Used by the evidence agent node and the MCP check_upgrade tool.
"""
from __future__ import annotations

import json
import re
from typing import Optional

from versionpilot import prompts
from versionpilot.agents.llm_client import LLMClient

# The wording lives in versionpilot/prompts.py with every other prompt.
_SYSTEM_PROMPT = prompts.RULES_EXTRACTOR_SYSTEM

# Release notes longer than this are sent in parts. The fetcher caps one
# version's notes at 6,000 characters, so one release section, with its
# "## <version>" heading and cut-short marker, always fits in one part.
CHUNK_CHARS = 6_500
# Most parts asked about for one package. The fetcher's default limit for
# the whole range is about 30,000 characters (5 parts), so 8 leaves room
# for a bigger range while keeping the cost of one package bounded.
MAX_CHUNKS = 8
# Answer limit for each part. A dense list of removals can need about two
# answer tokens per token of notes (around 3,000 for a full part), and on
# reasoning models the limit also covers the model's thinking.
ANSWER_MAX_TOKENS = 8_000

_HEADING = re.compile(r"^#{1,3} \S")
_SIGNAL = re.compile(
    r"deprecat|remov|breaking|renamed|no longer|dropped|replaced", re.IGNORECASE
)
_SEVERITY_RANK = {"high": 3, "medium": 2, "low": 1}


class RulesExtractor:
    """Extracts deprecation rules from package release notes via LLM.

    After each call, last_extraction_status says how it went ("not_run",
    "skipped", "unavailable", "ok", "partial" or "error").
    last_extraction_error holds the error message for "error", and
    last_extraction_warning says, for "partial", why some names may be
    missing, so callers can report it.
    """

    def __init__(self, llm_client: Optional[LLMClient] = None) -> None:
        """Create an extractor with an optional or auto-detected LLM client.

        Args:
            llm_client: The client to use. When None, a new LLMClient is made
                only if an LLM provider and key are set (see
                LLMClient.is_available); otherwise self.llm stays
                None and every extraction reports "unavailable".
        """
        self.last_extraction_status = "not_run"
        self.last_extraction_error = ""
        self.last_extraction_warning = ""
        if llm_client is not None:
            self.llm: Optional[LLMClient] = llm_client
        else:
            self.llm = LLMClient() if LLMClient.is_available() else None

    def extract_rules(self, package_name: str, notes_text: str) -> list[dict]:
        """Return a list of rule dicts, or [] if no LLM is available or nothing is found.

        Notes up to CHUNK_CHARS go to the LLM in one call. Longer notes are
        split into parts at release headings (split_notes), each part is
        sent on its own with the same system prompt, and the lists are
        merged with one rule per symbol (merge_rules). At most MAX_CHUNKS
        parts are sent; when there are more, the ones that mention
        deprecations or removals the most are kept. Each reply may use up
        to ANSWER_MAX_TOKENS tokens and should be a bare JSON array.

        Never raises. Empty notes set status "skipped" and no LLM sets
        "unavailable". When a reply is cut off or partly broken, the
        complete rules in it are kept and the status is "partial", as it is
        when some parts were left out or failed while others worked;
        last_extraction_warning says why names may be missing. When no
        part gave a usable answer, the status is "error" with the reason
        in last_extraction_error.

        Returns:
            The LLM's items, each expected to hold symbol, replacement,
            severity and note. Only the merge looks inside them; the rest
            is checked in build_rules_dict.
        """
        self.last_extraction_error = ""
        self.last_extraction_warning = ""
        if not notes_text.strip():
            self.last_extraction_status = "skipped"
            return []
        if not self.llm:
            self.last_extraction_status = "unavailable"
            return []

        chunks = split_notes(notes_text)
        sent = _pick_chunks(chunks)
        rules_per_part: list[list] = []
        cut_off: list[int] = []
        failed: list[str] = []
        for position, index in enumerate(sent, start=1):
            label = f"Part {position} of {len(sent)} of the release notes.\n" if len(sent) > 1 else ""
            user_prompt = (
                f"Package: {package_name}\n"
                f"{label}"
                f"{prompts.untrusted_block('release notes', chunks[index])}"
            )
            try:
                raw = self.llm.call(_SYSTEM_PROMPT, user_prompt, max_tokens=ANSWER_MAX_TOKENS)
                items, complete = parse_rules_reply(raw)
            except Exception as exc:  # noqa: BLE001
                failed.append(str(exc))
                continue
            if items is None:
                failed.append("LLM response was not a JSON array")
                continue
            rules_per_part.append(items)
            if not complete:
                cut_off.append(position)

        if not rules_per_part:
            self.last_extraction_status = "error"
            self.last_extraction_error = failed[0] if failed else "no part of the notes was read"
            return []

        problems: list[str] = []
        many = len(sent) > 1
        if cut_off:
            where = ", ".join(str(p) for p in cut_off)
            problems.append(
                f"the AI's answer was cut off for part {where} of {len(sent)}" if many
                else "the AI's answer was cut off"
            )
        if failed:
            problems.append(f"{len(failed)} of {len(sent)} parts got no usable answer")
        if len(sent) < len(chunks):
            problems.append(
                f"the release notes were too long, so only {len(sent)} of {len(chunks)} parts were read"
            )
        if problems:
            self.last_extraction_status = "partial"
            self.last_extraction_warning = (
                "Some deprecated or removed names may be missing: " + "; ".join(problems) + "."
            )
        else:
            self.last_extraction_status = "ok"
        if len(rules_per_part) == 1:
            return rules_per_part[0]
        return merge_rules(rules_per_part)

    def build_rules_dict(self, package_name: str, notes_text: str) -> dict:
        """Return a rules dict in the scanner rules schema for one package.

        Calls extract_rules and keeps only well-formed items: a dict whose
        "symbol" is a non-empty string (spaces trimmed). Anything else, such
        as a bare string, a number or a list in place of the symbol, is
        dropped, because one bad rule would break the code scan for every
        package. Severity is kept only when it is "high", "medium" or "low"
        (any other value becomes "medium"), and replacement and note become
        "" unless they are strings. If a symbol appears twice, the last one
        wins.

        Returns:
            {package_name: {"deprecated_symbols": {symbol: {replacement,
            severity, note}}}}, the shape DeprecatedAPIScanner expects, or {}
            when nothing usable was found.
        """
        rules = self.extract_rules(package_name, notes_text)
        if not rules:
            return {}
        deprecated_symbols: dict[str, dict] = {}
        for rule in rules:
            clean = _clean_rule(rule)
            if clean is not None:
                symbol, metadata = clean
                deprecated_symbols[symbol] = metadata
        if not deprecated_symbols:
            return {}
        return {package_name: {"deprecated_symbols": deprecated_symbols}}


_SEVERITIES = ("high", "medium", "low")


def _clean_rule(rule: object) -> tuple[str, dict] | None:
    """Turn one LLM rule into (symbol, metadata), or None when it is not usable."""
    if not isinstance(rule, dict):
        return None
    symbol = rule.get("symbol")
    if not isinstance(symbol, str) or not symbol.strip():
        return None
    severity = rule.get("severity")
    severity = severity.strip().lower() if isinstance(severity, str) else ""
    replacement = rule.get("replacement")
    note = rule.get("note")
    return symbol.strip(), {
        "replacement": replacement if isinstance(replacement, str) else "",
        "severity": severity if severity in _SEVERITIES else "medium",
        "note": note if isinstance(note, str) else "",
    }


def split_notes(notes_text: str, limit: int | None = None) -> list[str]:
    """Split release notes into parts of at most ``limit`` characters (CHUNK_CHARS when None).

    Notes that fit are returned whole as one part. Otherwise the text is cut
    into sections at markdown headings (the "## <version>" lines the
    release-notes fetcher writes) and consecutive sections are packed into
    parts. A section longer than ``limit`` is cut between lines, and each
    later piece starts again with the section's heading marked
    "(continued)", so the LLM still knows which release it is reading. A
    single line longer than ``limit`` is cut at ``limit`` characters. A part
    can run over ``limit`` by the length of one repeated heading.
    """
    limit = limit or CHUNK_CHARS
    if len(notes_text) <= limit:
        return [notes_text]
    sections: list[list[str]] = []
    for line in notes_text.splitlines():
        if _HEADING.match(line) or not sections:
            sections.append([line])
        else:
            sections[-1].append(line)

    pieces: list[str] = []
    for lines in sections:
        heading = lines[0] if _HEADING.match(lines[0]) else ""
        current: list[str] = []
        for line in lines:
            while len(line) > limit:
                line_part, line = line[:limit], line[limit:]
                if current != _continued(heading):
                    pieces.append("\n".join(current))
                pieces.append(line_part)
                current = _continued(heading)
            if current != _continued(heading) and len("\n".join(current)) + 1 + len(line) > limit:
                pieces.append("\n".join(current))
                current = _continued(heading)
            current.append(line)
        if any(x.strip() for x in current):
            pieces.append("\n".join(current))

    parts: list[str] = []
    for piece in pieces:
        if parts and len(parts[-1]) + 1 + len(piece) <= limit:
            parts[-1] = parts[-1] + "\n" + piece
        else:
            parts.append(piece)
    return [part for part in parts if part.strip()]


def _continued(heading: str) -> list[str]:
    """Return the first line of a later piece of a long section: its heading marked "(continued)"."""
    return [f"{heading} (continued)"] if heading else []


def _pick_chunks(chunks: list[str]) -> list[int]:
    """Return the indexes of the parts to send, in their original order.

    All of them when there are at most MAX_CHUNKS; otherwise the MAX_CHUNKS
    parts that mention deprecations, removals or breaking changes the most
    (the earlier part wins a tie).
    """
    if len(chunks) <= MAX_CHUNKS:
        return list(range(len(chunks)))
    ranked = sorted(range(len(chunks)), key=lambda i: (-len(_SIGNAL.findall(chunks[i])), i))
    return sorted(ranked[:MAX_CHUNKS])


def parse_rules_reply(raw: object) -> tuple[list | None, bool]:
    """Read the LLM's reply as a JSON array, keeping what it can when the reply is broken.

    A Markdown code fence around the reply is ignored. A reply that is a
    whole JSON array gives (its items, True). A reply that starts an array
    but is cut off or broken part-way gives (every complete item before the
    break, False), so one cut-off answer does not lose the rules it already
    gave. Anything else, such as a JSON object or plain text with no array,
    gives (None, True).
    """
    if not isinstance(raw, str):
        return None, True
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rsplit("```", 1)[0] if text.rstrip().endswith("```") else text
        text = text.strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    else:
        return (parsed, True) if isinstance(parsed, list) else (None, True)

    start = text.find("[")
    if start == -1:
        return None, True
    decoder = json.JSONDecoder()
    items: list = []
    pos = start + 1
    while True:
        while pos < len(text) and text[pos] in " \t\r\n,":
            pos += 1
        if pos >= len(text):
            return items, False
        if text[pos] == "]":
            # The array closed; only text after it was in the way.
            return items, True
        try:
            item, pos = decoder.raw_decode(text, pos)
        except ValueError:
            return items, False
        items.append(item)


def merge_rules(rules_per_part: list[list]) -> list:
    """Merge the rule lists of several parts into one list with one rule per symbol.

    Rules are matched by their symbol with spaces trimmed. When a symbol
    comes up more than once, the first rule is kept, its severity is raised
    to the highest one given (a name deprecated in one release and removed
    in a later one is "high"), and an empty replacement or note is filled in
    from a later rule. Items that are not dicts with a string symbol are
    passed on as they are; build_rules_dict drops them.
    """
    merged: list = []
    by_symbol: dict[str, dict] = {}
    for items in rules_per_part:
        for item in items:
            symbol = item.get("symbol") if isinstance(item, dict) else None
            if not isinstance(symbol, str) or not symbol.strip():
                merged.append(item)
                continue
            key = symbol.strip()
            kept = by_symbol.get(key)
            if kept is None:
                kept = dict(item)
                by_symbol[key] = kept
                merged.append(kept)
                continue
            if _severity_rank(item.get("severity")) > _severity_rank(kept.get("severity")):
                kept["severity"] = item.get("severity")
            for field in ("replacement", "note"):
                if not (isinstance(kept.get(field), str) and kept[field].strip()):
                    if isinstance(item.get(field), str) and item[field].strip():
                        kept[field] = item[field]
    return merged


def _severity_rank(value: object) -> int:
    """Rank a severity for merging: high 3, medium 2, low 1, anything else 0."""
    return _SEVERITY_RANK.get(value.strip().lower(), 0) if isinstance(value, str) else 0
