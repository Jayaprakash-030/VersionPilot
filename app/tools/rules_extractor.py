"""Use an LLM to pull deprecated and removed APIs out of a package's release notes.

LLM means large language model, here OpenAI's or Anthropic's, reached
through app/agents/llm_client.py. RulesExtractor turns free-text notes into "rules"
(old symbol, replacement, severity, note) that DeprecatedAPIScanner then looks
for in the code. Used by the evidence agent node and the MCP check_upgrade tool.
"""
from __future__ import annotations

import json
from typing import Optional

from app.agents.llm_client import LLMClient

_SYSTEM_PROMPT = """\
You are a Python package deprecation analyst. Given release notes or a changelog for a
Python package, extract any deprecated or removed symbols, functions, classes, or import
paths. Return a JSON array only — no explanation.

Each item must have:
  "symbol":      the deprecated import path or attribute (e.g. "flask.ext")
  "replacement": what to use instead (empty string if none given)
  "severity":    "high", "medium", or "low"
  "note":        short human-readable reason

Severity rules:
- Use "high" only when the notes say the symbol is removed, no longer
  available, deleted, or this release introduces a breaking API removal.
- Use "medium" when the symbol is deprecated, emits warnings, or is planned
  for removal in a future release but is still available now.
- Use "low" for soft discouragement without a warning, removal plan, or
  compatibility risk.

If no deprecations are found, return [].
"""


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
        user_prompt = f"Package: {package_name}\nRelease notes:\n{notes_text}"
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

        Calls extract_rules, keeps only items that have a "symbol", and fills
        missing fields (replacement "", severity "medium", note ""). If a
        symbol appears twice, the last one wins.

        Returns:
            {package_name: {"deprecated_symbols": {symbol: {replacement,
            severity, note}}}}, the shape DeprecatedAPIScanner expects, or {}
            when nothing was found.
        """
        rules = self.extract_rules(package_name, notes_text)
        if not rules:
            return {}
        deprecated_symbols = {
            r["symbol"]: {
                "replacement": r.get("replacement", ""),
                "severity": r.get("severity", "medium"),
                "note": r.get("note", ""),
            }
            for r in rules
            if "symbol" in r
        }
        if not deprecated_symbols:
            return {}
        return {package_name: {"deprecated_symbols": deprecated_symbols}}
