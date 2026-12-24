"""A small wrapper around the OpenAI API that every LLM-using step shares, plus token and cost tracking.

LLM means large language model. The planner, critic and report nodes, the
migration filter (inside the evidence node) and the release-note rules
extractor all call the model through LLMClient. It retries failed calls,
counts tokens and estimates cost; merge_llm_usage then adds those numbers to
the run's telemetry in the shared state. Settings come from environment
variables (OPENAI_API_KEY, OPENAI_MODEL), loaded from a .env file on import.
Main entry points: LLMClient and merge_llm_usage.
"""

from __future__ import annotations

import os
import time
from typing import Optional

from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

from langsmith import traceable


class LLMClient:
    """A thin OpenAI wrapper used by the planner, critic and report nodes, the migration filter and the rules extractor.

    One instance keeps running totals for all the calls made through it.

    Attributes:
        DEFAULT_MODEL: Model used when OPENAI_MODEL is not set.
        MAX_RETRIES: How many times a call is tried before giving up.
        RETRY_BASE_DELAY: Seconds to wait after the first failure; the wait
            doubles after each further failure.
        INPUT_USD_PER_1M: Assumed price in US dollars per million input tokens.
        OUTPUT_USD_PER_1M: Assumed price in US dollars per million output tokens.
        model: The model name this instance sends requests to.
        client: The underlying OpenAI SDK client.
        total_input_tokens: Input tokens used so far by this instance.
        total_output_tokens: Output tokens used so far by this instance.
        last_model_used: Model name of the last successful call, "" before one.
        cost: Estimated US dollar cost of all calls so far by this instance.
    """

    DEFAULT_MODEL = "gpt-5.4-nano"
    MAX_RETRIES = 3
    RETRY_BASE_DELAY = 1.0  # seconds
    INPUT_USD_PER_1M = 0.20
    OUTPUT_USD_PER_1M = 1.25

    def __init__(self, model: Optional[str] = None) -> None:
        """Create the OpenAI client and set this instance's usage counters to zero.

        Args:
            model: Model name to use; if None, uses the OPENAI_MODEL
                environment variable, then DEFAULT_MODEL.
        """
        self.model = model or os.environ.get("OPENAI_MODEL", self.DEFAULT_MODEL)
        self.client = OpenAI(api_key=os.environ.get("OPENAI_API_KEY"))
        self.total_input_tokens: int = 0
        self.total_output_tokens: int = 0
        self.last_model_used: str = ""
        self.cost: float = 0.0

    @traceable(name="openai_call", run_type="llm")
    def call(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 1024,
    ) -> str:
        """Send one prompt to the OpenAI Responses API and return the reply as plain text.

        Tries up to MAX_RETRIES times, waiting 1, then 2 seconds between
        tries. After each successful call it adds the token counts and
        updates the cost estimate. The @traceable decorator records each call
        in LangSmith (a tool for recording LLM runs) when tracing is set up.

        Args:
            system_prompt: Instructions that tell the model its role and the
                answer format.
            user_prompt: The data for this particular request.
            max_tokens: Most tokens the reply may use.

        Returns:
            The model's reply text.

        Raises:
            RuntimeError: If every try failed; the message includes the last error.
        """
        last_exc: Optional[Exception] = None

        for attempt in range(self.MAX_RETRIES):
            try:
                response = self.client.responses.create(
                    model=self.model,
                    instructions=system_prompt,
                    input=user_prompt,
                    max_output_tokens=max_tokens,
                )
                self._track_usage(response)
                self._cost_per_run(self.total_input_tokens, self.total_output_tokens)
                self.last_model_used = self.model
                return self._extract_text(response)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt < self.MAX_RETRIES - 1:
                    time.sleep(self.RETRY_BASE_DELAY * (2**attempt))

        raise RuntimeError(
            f"OpenAI call failed after {self.MAX_RETRIES} attempts: {last_exc}"
        )

    def _track_usage(self, response: object) -> None:
        """Add the input and output token counts from one API response to this instance's totals."""
        usage = getattr(response, "usage", None)
        if not usage:
            return
        self.total_input_tokens += int(getattr(usage, "input_tokens", 0) or 0)
        self.total_output_tokens += int(getattr(usage, "output_tokens", 0) or 0)

    @classmethod
    def estimate_cost_usd(cls, input_tokens: int, output_tokens: int) -> float:
        """Estimate the US dollar cost of the given token counts using the class's per-million prices."""
        return (input_tokens / 1_000_000 * cls.INPUT_USD_PER_1M) + (
            output_tokens / 1_000_000 * cls.OUTPUT_USD_PER_1M
        )

    def _cost_per_run(self, input_tokens: int, output_tokens: int) -> None:
        """Set self.cost to the estimated cost of the given token totals (despite the name, this covers all calls by this instance, not a whole run)."""
        self.cost = self.estimate_cost_usd(input_tokens, output_tokens)

    def _extract_text(self, response: object) -> str:
        """Get the reply text out of an API response.

        Uses the response's ready-made output_text when it has one; otherwise
        joins every text piece found in its output items.
        """
        output_text = getattr(response, "output_text", None)
        if isinstance(output_text, str):
            return output_text

        output_parts: list[str] = []
        for item in getattr(response, "output", []) or []:
            for content in getattr(item, "content", []) or []:
                text = getattr(content, "text", None)
                if isinstance(text, str):
                    output_parts.append(text)
        return "".join(output_parts)

    @classmethod
    def is_available(cls) -> bool:
        """Return True if the OPENAI_API_KEY environment variable is set (it does not check that the key works).

        Every LLM-using step calls this first and uses its non-LLM fallback
        when it returns False.
        """
        return bool(os.environ.get("OPENAI_API_KEY"))


def merge_llm_usage(telemetry: dict, llm: LLMClient) -> dict:
    """Add one client's token totals to the run's telemetry and recompute the run's estimated cost.

    Call this once per LLMClient instance, after all of its calls, because
    the client's totals already include every call it made; calling it twice
    would count them twice. The cost is worked out again from the run's
    combined token totals rather than added up. The "model" field is set to
    this client's model, so the last client merged wins.

    Args:
        telemetry: The run's current telemetry dict (not changed).
        llm: The client whose usage to add.

    Returns:
        A new telemetry dict with updated input_tokens, output_tokens, model
        and estimated_cost_usd.
    """
    updated = dict(telemetry)
    updated["input_tokens"] = (
        int(updated.get("input_tokens", 0) or 0) + llm.total_input_tokens
    )
    updated["output_tokens"] = (
        int(updated.get("output_tokens", 0) or 0) + llm.total_output_tokens
    )
    updated["model"] = llm.last_model_used or llm.model
    updated["estimated_cost_usd"] = LLMClient.estimate_cost_usd(
        updated["input_tokens"],
        updated["output_tokens"],
    )
    return updated
