"""Use an LLM to pull deprecated and removed APIs out of a package's release notes.

LLM means large language model, here OpenAI's or Anthropic's, reached
through app/agents/llm_client.py. RulesExtractor turns free-text notes into "rules"
(old symbol, replacement, severity, note) that DeprecatedAPIScanner then looks
for in the code. Used by the evidence agent node and the MCP check_upgrade tool.
"""
from __future__ import annotations

import json
from typing import Optional

from app import prompts
from app.agents.llm_client import LLMClient

# The wording lives in app/prompts.py with every other prompt.
_SYSTEM_PROMPT = prompts.RULES_EXTRACTOR_SYSTEM


class RulesExtractor:
    """Extracts deprecation rules from package release notes via LLM.

    After each call, last_extraction_status says how it went ("not_run",
    "skipped", "unavailable", "ok" or "error") and last_extraction_error holds
    the error message, so callers can report why no rules came back.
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
        if llm_client is not None:
            self.llm: Optional[LLMClient] = llm_client
        else:
            self.llm = LLMClient() if LLMClient.is_available() else None

    def extract_rules(self, package_name: str, notes_text: str) -> list[dict]:
        """Return a list of rule dicts, or [] if no LLM is available or nothing is found.

        Sends _SYSTEM_PROMPT plus the package name and notes to the LLM (reply
        capped at 512 tokens) and expects a bare JSON array back. Never
        raises: empty notes set status "skipped", no LLM sets "unavailable",
        and a reply that is not a JSON array, or any other failure, sets
        "error" with the reason in last_extraction_error.

        Returns:
            The LLM's items as given, each expected to hold symbol,
            replacement, severity and note. They are not checked here.
        """
        self.last_extraction_error = ""
        if not notes_text.strip():
            self.last_extraction_status = "skipped"
            return []
        if not self.llm:
            self.last_extraction_status = "unavailable"
            return []
        user_prompt = (
            f"Package: {package_name}\n"
            f"{prompts.untrusted_block('release notes', notes_text)}"
        )
        try:
            raw = self.llm.call(_SYSTEM_PROMPT, user_prompt, max_tokens=512)
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                self.last_extraction_status = "ok"
                return parsed
            self.last_extraction_status = "error"
            self.last_extraction_error = "LLM response was not a JSON array"
            return []
        except Exception as exc:  # noqa: BLE001
            self.last_extraction_status = "error"
            self.last_extraction_error = str(exc)
            return []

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
