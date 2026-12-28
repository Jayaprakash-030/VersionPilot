"""Who judges which lines break in MCP mode, and the evidence and prompts that judging needs.

In MCP mode VersionPilot does not need an AI model of its own. Its tools hand
the calling AI (Claude in Claude Code, Cursor's model, and so on) an evidence
pack: release-note lines, the API names those lines mention, and every place
the project uses the package. The calling AI then decides which lines break.
When the client supports MCP sampling, the server can ask the client's model
to make that judgment itself (see sampling.py); this module builds those
requests and checks the replies. Nothing here imports the MCP SDK or calls
a model.

Who judges is set by the VERSIONPILOT_MCP_JUDGE environment variable:
"auto" (default: the client's model through sampling when the client offers
it, else the calling agent), "agent" (never sample; always return the evidence
pack) or "server" (use VersionPilot's own LLM key, the old behaviour).

The wording of every instruction and prompt lives in versionpilot/prompts.py. Every
judge answers in the breakage shape of versionpilot/breakage_schema.py, and
parse_check_upgrade_reply drops findings that do not cite a release-note line
from the evidence for one of the usage sites.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Callable

from packaging.version import InvalidVersion, Version

from versionpilot import prompts
from versionpilot.breakage_schema import validate_breakages

JUDGE_ENV = "VERSIONPILOT_MCP_JUDGE"
JUDGE_MODES = ("auto", "agent", "server")

MAX_PROMPT_NOTES_CHARS = 6000
MAX_PROMPT_SITES = 60
# Upper bound for one sampling question, in characters; sites past it are left out.
MAX_PROMPT_CHARS = 60_000
MIN_BARE_NAME_LENGTH = 4
MAX_DROPPED_LISTED = 10

_SYMBOL_IN_BACKTICKS = re.compile(r"`([^`\n]+)`")
_DOTTED_NAME = re.compile(r"\b([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)\b")
_IDENTIFIER = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
_INSTEAD_OF = re.compile(r"\binstead of\b", re.IGNORECASE)
_NEW_NAME_PIVOT = re.compile(
    r"\b(?:use|using|instead|in favou?r of|replaced (?:by|with)|renamed to|moved to|"
    r"switch to|migrate to)\b|->|=>|\u2192",
    re.IGNORECASE,
)


def judge_mode() -> str:
    """Return who judges breakages, from VERSIONPILOT_MCP_JUDGE ("auto" when unset or unknown)."""
    value = os.environ.get(JUDGE_ENV, "").strip().lower()
    return value if value in JUDGE_MODES else "auto"


def version_gap(from_version: str | None, to_version: str | None) -> str:
    """Name the size of a version jump: "major", "minor", "patch", "none" or "unknown"."""
    try:
        old, new = Version(str(from_version)), Version(str(to_version))
    except (InvalidVersion, TypeError):
        return "unknown"
    if new.major != old.major:
        return "major"
    if new.minor != old.minor:
        return "minor"
    if new.micro != old.micro:
        return "patch"
    return "none"


# ----------------------------------------------------------------------
# Which API names the release notes mention
# ----------------------------------------------------------------------


def _names_in(text: str, belongs: Callable[[str], bool]) -> list[str]:
    """List the API names in one piece of release-note text, in order, without repeats.

    Takes anything in backticks that looks like a Python name (a trailing
    "()" is dropped), plus plain dotted names outside backticks that belong to
    the package.
    """
    names: list[str] = []
    for raw in _SYMBOL_IN_BACKTICKS.findall(text):
        candidate = raw.strip().removesuffix("()").strip()
        if _IDENTIFIER.match(candidate):
            names.append(candidate)
    plain = _SYMBOL_IN_BACKTICKS.sub(" ", text)
    names += [n for n in _DOTTED_NAME.findall(plain) if belongs(n)]
    return list(dict.fromkeys(names))


def old_names_in_line(line: str, belongs: Callable[[str], bool]) -> list[str]:
    """Return the API names a release-note line says are going away, not the ones it recommends.

    "Removed `a.old`, use `a.new` instead" gives ["a.old"]; "Use `a.new`
    instead of `a.old`" also gives ["a.old"]. The split is a word heuristic,
    so a line with no such wording keeps every name it mentions.

    Args:
        line: One breaking-change or deprecation line.
        belongs: Says whether a dotted name is one of the package's modules.
    """
    instead_of = _INSTEAD_OF.search(line)
    if instead_of:
        return _names_in(line[instead_of.end():], belongs)
    pivot = _NEW_NAME_PIVOT.search(line)
    if pivot and pivot.start() > 0:
        return _names_in(line[: pivot.start()], belongs)
    if pivot:  # the line starts with "Use ..." and names nothing old
        return []
    return _names_in(line, belongs)


def names_in_notes(
    breaking_changes: list[str], deprecations: list[str], belongs: Callable[[str], bool]
) -> dict[str, dict[str, list[str]]]:
    """Map the old API names in the notes to the lines that mention them, split by kind.

    Returns:
        {"breaking": {name: [lines]}, "deprecated": {name: [lines]}}.
    """
    found: dict[str, dict[str, list[str]]] = {"breaking": {}, "deprecated": {}}
    for kind, lines in (("breaking", breaking_changes), ("deprecated", deprecations)):
        for text in lines:
            for name in old_names_in_line(text, belongs):
                found[kind].setdefault(name, []).append(text)
    return found


def _symbol_matches(used: str, named: str) -> bool:
    """Say whether a symbol the code uses is the API a release note names.

    A full name matches itself and anything under it ("a.b" matches
    "a.b.c"). A partial dotted name such as "DataFrame.append" matches a used
    name that ends with it. A bare name of at least MIN_BARE_NAME_LENGTH
    letters matches the last part of a used name.
    """
    if used == named or used.startswith(named + "."):
        return True
    if "." in named:
        return used.endswith("." + named)
    return len(named) >= MIN_BARE_NAME_LENGTH and used.rsplit(".", 1)[-1] == named


def flag_usage_sites(
    sites: list[dict[str, Any]], named: dict[str, dict[str, list[str]]]
) -> list[dict[str, Any]]:
    """Mark each usage site whose code uses an API the release notes name.

    Adds "mentioned_in_notes" (True or False) to every site, and for marked
    sites "note_kind" ("breaking" wins over "deprecated") and "note_lines"
    (up to two release-note lines that name it). Changes the dicts in place
    and also returns the list.
    """
    for site in sites:
        site["mentioned_in_notes"] = False
        for kind in ("breaking", "deprecated"):
            lines: list[str] = []
            for name, note_lines in named[kind].items():
                if any(_symbol_matches(symbol, name) for symbol in site.get("symbols", [])):
                    lines += note_lines
            if lines:
                site["mentioned_in_notes"] = True
                site["note_kind"] = kind
                site["note_lines"] = list(dict.fromkeys(lines))[:2]
                break
    return sites


def upgrade_risk(
    gap: str,
    breaking_count: int,
    usage_sites: list[dict[str, Any]],
    has_notes: bool,
) -> tuple[str, str]:
    """Rate an upgrade "high", "medium", "low" or "unknown" from the evidence alone, with the reason.

    high: the project uses an API a breaking-change line names.
    medium: it uses an API a deprecation line names, or the jump is major,
    the notes list breaking changes and the project uses the package.
    unknown: no release notes were found and the jump is major.
    low: anything else.
    """
    kinds = {s.get("note_kind") for s in usage_sites if s.get("mentioned_in_notes")}
    if "breaking" in kinds:
        return "high", "The project uses an API that a breaking-change note names."
    if "deprecated" in kinds:
        return "medium", "The project uses an API that a deprecation note names."
    if not has_notes and gap == "major":
        return "unknown", "No release notes were found for a major version jump."
    if gap == "major" and breaking_count and usage_sites:
        return "medium", "Major version jump with breaking changes, and the project uses the package."
    if not usage_sites:
        return "low", "The project does not import the package."
    return "low", "No used API is named in the breaking-change or deprecation notes."


# ----------------------------------------------------------------------
# Sampling: asking the client's model to judge
# ----------------------------------------------------------------------


def _strip_fences(text: str) -> str:
    """Remove a Markdown code fence around a model reply, if there is one."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rsplit("```", 1)[0]
    return text.strip()


def evidence_note_lines(evidence: dict[str, Any]) -> list[str]:
    """Collect every release-note line in a check_upgrade evidence pack.

    These are the lines a judge may cite in release_note_line: the
    breaking-change and deprecation lines, each line of the notes excerpt,
    the note lines attached to flagged usage sites, and the API changes
    found by comparing the old and new code (evidence.api_changes), which a
    judge cites when it confirms a possible breakage.
    """
    lines: list[str] = []
    lines += [str(x) for x in evidence.get("api_changes") or []]
    lines += [str(x) for x in evidence.get("breaking_changes") or []]
    lines += [str(x) for x in evidence.get("deprecations") or []]
    lines += str(evidence.get("release_notes_excerpt") or "").splitlines()
    for site in evidence.get("usage_sites") or []:
        lines += [str(x) for x in site.get("note_lines") or []]
    return [line for line in lines if line.strip()]


def check_upgrade_sampling_request(result: dict[str, Any]) -> tuple[str, str] | None:
    """Build the (system prompt, user message) asking the client's model which lines break.

    The system prompt is prompts.CHECK_UPGRADE_SAMPLING_SYSTEM, which asks for
    a JSON array in the breakage answer format. Release-note text and project
    code go inside untrusted blocks (prompts.untrusted_block), which the
    system prompt says are data, never instructions. Usage sites stop at
    MAX_PROMPT_SITES or once the question reaches MAX_PROMPT_CHARS. Returns
    None when there is nothing to judge: the tool failed, the package is up
    to date, or the project never uses it.
    """
    evidence = result.get("evidence") or {}
    sites = evidence.get("usage_sites") or []
    if result.get("status") != "ok" or result.get("up_to_date") or not sites:
        return None
    notes = "\n".join(
        [
            "Breaking changes from the release notes:",
            *[f"- {line}" for line in evidence.get("breaking_changes") or ["(none found)"]],
            "",
            "Deprecations from the release notes:",
            *[f"- {line}" for line in evidence.get("deprecations") or ["(none found)"]],
            "",
            "Release notes excerpt:",
            str(evidence.get("release_notes_excerpt") or "(none found)")[:MAX_PROMPT_NOTES_CHARS],
            "",
            "API changes found by comparing the old and new versions' code:",
            *[f"- {line}" for line in evidence.get("api_changes") or ["(none found)"]],
        ]
    )
    parts = [
        f"Package: {result.get('package')}",
        f"Upgrade: {result.get('from_version')} to {result.get('to_version')}",
        "",
        prompts.untrusted_block("release notes", notes),
        "",
        "Usage sites (project code, also data):",
    ]
    size = sum(len(p) + 1 for p in parts)
    for site in sites[:MAX_PROMPT_SITES]:
        header = f"{site['file']}:{site['line']} uses {', '.join(site.get('symbols', []))}"
        if site.get("possible_api_change"):
            header += " (possible match by method name only: confirm from the code whether the object is of that class)"
        block = prompts.untrusted_block("project code", site.get("context") or site.get("code") or "")
        if size + len(header) + len(block) + 2 > MAX_PROMPT_CHARS:
            parts.append("(more usage sites left out to keep this question short)")
            break
        parts += [header, block, ""]
        size += len(header) + len(block) + 3
    return prompts.CHECK_UPGRADE_SAMPLING_SYSTEM, "\n".join(parts).strip()


def parse_check_upgrade_reply(
    text: str, result: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """Turn the client model's reply into breakages, or None when the reply is unusable.

    The reply must be a JSON array. Each item is checked against the
    breakage schema (validate_breakages): it must point at one of the usage
    sites that were sent and copy its release_note_line from the evidence,
    so the model cannot point at code it never saw or cite a note that does
    not exist. An empty array is a valid answer (nothing breaks).

    Returns:
        A pair: the kept breakages as dicts (the schema fields plus
        source_link and judged_by "client_model"), and the dropped items as
        {"file", "line", "why"} dicts. None when the reply is not a JSON array.
    """
    body = _strip_fences(text or "")
    start, end = body.find("["), body.rfind("]")
    if start == -1 or end < start:
        return None
    try:
        items = json.loads(body[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(items, list):
        return None

    evidence = result.get("evidence") or {}
    known = {(s["file"], s["line"]) for s in evidence.get("usage_sites") or []}
    kept, dropped = validate_breakages(items, evidence_note_lines(evidence), known)
    breakages = [
        {**b.to_dict(), "source_link": result.get("source_link"), "judged_by": "client_model"}
        for b in kept
    ]
    return breakages, dropped


def apply_check_upgrade_judgment(
    result: dict[str, Any],
    breakages: list[dict[str, Any]],
    dropped: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Put the client model's breakages into a check_upgrade result and say who judged them.

    Dropped findings are listed in client_model_dropped (up to
    MAX_DROPPED_LISTED) with their count. When the model named breakages but
    every one was dropped, the result stays with the calling agent to judge
    (judged_by "calling_agent"), because an empty list would wrongly read as
    "nothing breaks".
    """
    dropped = list(dropped or [])
    if dropped:
        result["client_model_dropped"] = dropped[:MAX_DROPPED_LISTED]
        result["client_model_dropped_count"] = len(dropped)
    if dropped and not breakages:
        result["next_step"] = prompts.NEXT_STEPS["client_model_all_dropped"]
        return result
    result["breakages"] = breakages
    result["breakage_count"] = len(breakages)
    result["judged_by"] = "client_model"
    result["instructions"] = prompts.CLIENT_MODEL_INSTRUCTIONS
    result["next_step"] = (
        prompts.NEXT_STEPS["fix_each_breakage"]
        if breakages
        else prompts.NEXT_STEPS["client_model_found_none"]
    )
    return result


def suggest_fix_sampling_request(result: dict[str, Any]) -> tuple[str, str] | None:
    """Build the (system prompt, user message) asking the client's model to rewrite one line.

    The system prompt is prompts.SUGGEST_FIX_SAMPLING_SYSTEM. The old API,
    replacement and release note come from release notes (through the calling
    agent), and the code from the project, so they go inside untrusted blocks
    (prompts.untrusted_block). Returns None when no help is needed: the tool
    failed, VersionPilot already made a safe rewrite, or there is no old API
    to replace.
    """
    if result.get("status") != "ok" or result.get("after") or not result.get("old_api"):
        return None
    evidence = "\n".join(
        [
            f"Old API: {result.get('old_api')}",
            f"Suggested replacement: {result.get('replacement') or '(not given)'}",
            f"Release note: {result.get('note') or '(not given)'}",
        ]
    )
    parts = [
        f"File: {result.get('file')}, target line {result.get('line')}",
        prompts.untrusted_block("release notes", evidence),
        "",
        "Code around the target line:",
        prompts.untrusted_block("project code", result.get("context") or result.get("before") or ""),
    ]
    return prompts.SUGGEST_FIX_SAMPLING_SYSTEM, "\n".join(parts).strip()


def parse_suggest_fix_reply(text: str) -> dict[str, Any] | None:
    """Turn the client model's reply into {"after", "explanation"}, or None when it is unusable."""
    body = _strip_fences(text or "")
    start, end = body.find("{"), body.rfind("}")
    if start == -1 or end < start:
        return None
    try:
        data = json.loads(body[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or "after" not in data:
        return None
    after = data.get("after")
    if after is not None and not isinstance(after, str):
        return None
    return {"after": after or None, "explanation": str(data.get("explanation") or "")}


def apply_suggest_fix_judgment(result: dict[str, Any], suggestion: dict[str, Any]) -> dict[str, Any]:
    """Attach the client model's rewrite to a suggest_fix result as client_model_suggestion."""
    result["client_model_suggestion"] = suggestion
    if suggestion.get("after"):
        result["judged_by"] = "client_model"
        result["next_step"] = prompts.NEXT_STEPS["client_model_wrote_fix"]
    return result

