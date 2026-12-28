"""One small LLM client that every LLM-using step shares, for any supported provider, plus token and cost tracking.

LLM means large language model. The critic and report nodes, the migration
filter (inside the evidence node) and the release-note rules extractor all
call the model through LLMClient. The provider is chosen by environment
variables, loaded from a .env file on import:

- VERSIONPILOT_LLM_PROVIDER: "openai", "anthropic" or "gemini". When it is not
  set, the provider whose standard key is set wins (OPENAI_API_KEY first, then
  ANTHROPIC_API_KEY, then GEMINI_API_KEY), and OpenAI is assumed when none is.
- VERSIONPILOT_LLM_API_KEY: the key to use. When it is not set, the
  provider's standard variable is used (OPENAI_API_KEY, ANTHROPIC_API_KEY or
  GEMINI_API_KEY).
- VERSIONPILOT_LLM_MODEL: the model name. When it is not set, OPENAI_MODEL is
  still honoured for OpenAI, and otherwise the provider's default is used.

With no key set, is_available returns False and every step uses its plain,
non-LLM fallback, so a run still finishes. OpenAI goes through the openai
package; Anthropic and Gemini go through their HTTP APIs with the standard
library, so no extra package is needed. The client retries failed calls, counts
tokens and estimates cost; merge_llm_usage then adds those numbers to the run's
telemetry. Main entry points: LLMClient, ask_llm and merge_llm_usage.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

from langsmith import traceable

from versionpilot.core.http import USER_AGENT


# In the order their standard keys are looked for when no provider is named.
SUPPORTED_PROVIDERS = ("openai", "anthropic", "gemini")

_PROVIDER_NAMES = {"openai": "OpenAI", "anthropic": "Anthropic", "gemini": "Gemini"}
_PROVIDER_KEY_VARS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
}

ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
GEMINI_GENERATE_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class ProviderRefusedError(Exception):
    """A provider answered a request with an error, in its own words.

    Attributes:
        final: True when asking again can't help, such as a wrong key, no
            credit left or a used-up daily limit.
        wait_seconds: How long the provider asked to wait before the next
            try, or 0 when it didn't say.
    """

    def __init__(self, message: str, final: bool = False, wait_seconds: float = 0.0) -> None:
        """Keep the message, whether the error is final and the wait the provider asked for."""
        super().__init__(message)
        self.final = final
        self.wait_seconds = wait_seconds


def configured_provider() -> str:
    """Return the provider name the environment asks for, in lower case.

    Uses VERSIONPILOT_LLM_PROVIDER when it is set. Otherwise picks the first
    provider in SUPPORTED_PROVIDERS whose standard key is set, and "openai"
    when none is.

    Raises:
        ValueError: If VERSIONPILOT_LLM_PROVIDER names a provider that is not
            in SUPPORTED_PROVIDERS.
    """
    provider = os.environ.get("VERSIONPILOT_LLM_PROVIDER", "").strip().lower()
    if provider:
        if provider not in SUPPORTED_PROVIDERS:
            raise ValueError(
                f"Unknown VERSIONPILOT_LLM_PROVIDER {provider!r}; "
                f"use one of: {', '.join(SUPPORTED_PROVIDERS)}"
            )
        return provider
    for name in SUPPORTED_PROVIDERS:
        if os.environ.get(_PROVIDER_KEY_VARS[name]):
            return name
    return "openai"


def configured_api_key(provider: str) -> str:
    """Return the API key for the provider: VERSIONPILOT_LLM_API_KEY first, then the provider's own variable, else ""."""
    return os.environ.get("VERSIONPILOT_LLM_API_KEY") or os.environ.get(
        _PROVIDER_KEY_VARS[provider], ""
    )


def configured_model(provider: str) -> str:
    """Return the model name for the provider: VERSIONPILOT_LLM_MODEL, then OPENAI_MODEL (OpenAI only), then the provider's default."""
    model = os.environ.get("VERSIONPILOT_LLM_MODEL")
    if not model and provider == "openai":
        model = os.environ.get("OPENAI_MODEL")
    return model or LLMClient.DEFAULT_MODELS[provider]


class LLMClient:
    """A thin, provider-agnostic wrapper used by the critic and report nodes, the migration filter and the rules extractor.

    One instance talks to one provider and keeps running totals for all the
    calls made through it.

    Attributes:
        DEFAULT_MODEL: OpenAI's default model, kept for older callers.
        DEFAULT_MODELS: Default model for each provider.
        MAX_RETRIES: How many times a call is tried before giving up.
        RETRY_BASE_DELAY: Seconds to wait after the first failure; the wait
            doubles after each further failure.
        MAX_RETRY_WAIT: Longest wait, in seconds, a provider may ask for
            before the next try. A longer one ends the call.
        REQUEST_TIMEOUT: Seconds to wait for one Anthropic or Gemini HTTP reply.
        OPENAI_REASONING_EFFORT: Reasoning setting sent for these OpenAI
            models. Reasoning tokens count towards max_tokens, so a model that
            reasons by default could use up a small limit before it answers.
            Other models get no setting, because some refuse "none".
        PRICES_USD_PER_1M: Assumed (input, output) price in US dollars per
            million tokens for models whose price is known.
        INPUT_USD_PER_1M: Input price of DEFAULT_MODEL, kept for older callers.
        OUTPUT_USD_PER_1M: Output price of DEFAULT_MODEL, kept for older callers.
        provider: "openai", "anthropic" or "gemini".
        model: The model name this instance sends requests to.
        api_key: The key used for requests.
        client: The OpenAI SDK client for the OpenAI provider, else None.
        total_input_tokens: Input tokens used so far by this instance.
        total_output_tokens: Output tokens used so far by this instance.
        last_model_used: Model name of the last successful call, "" before one.
        last_call_cost_usd: Estimated US dollar cost of the latest call.
        total_cost_usd: Estimated US dollar cost of all calls by this instance.
    """

    DEFAULT_MODEL = "gpt-6-luna"
    DEFAULT_MODELS = {
        "openai": "gpt-6-luna",
        "anthropic": "claude-haiku-5-5",
        "gemini": "gemini-3.5-flash-lite",
    }
    MAX_RETRIES = 3
    RETRY_BASE_DELAY = 1.0  # seconds
    MAX_RETRY_WAIT = 90.0  # seconds
    REQUEST_TIMEOUT = 60.0  # seconds
    OPENAI_REASONING_EFFORT = {"gpt-6-luna": "none"}
    PRICES_USD_PER_1M = {
        "gpt-6-luna": (0.10, 0.50),
        "gpt-5.4-nano": (0.20, 1.25),
        "gemini-3.5-flash-lite": (0.30, 2.50),
    }
    INPUT_USD_PER_1M, OUTPUT_USD_PER_1M = PRICES_USD_PER_1M[DEFAULT_MODEL]

    def __init__(self, model: Optional[str] = None, provider: Optional[str] = None) -> None:
        """Pick the provider, model and key, and set this instance's usage counters to zero.

        Args:
            model: Model name to use; if None, uses VERSIONPILOT_LLM_MODEL,
                then OPENAI_MODEL (OpenAI only), then the provider's default.
            provider: "openai", "anthropic" or "gemini"; if None,
                configured_provider decides from the environment.

        Raises:
            ValueError: If the provider is not supported.
        """
        self.provider = (provider or configured_provider()).lower()
        if self.provider not in SUPPORTED_PROVIDERS:
            raise ValueError(f"Unsupported LLM provider: {self.provider!r}")

        self.model = model or configured_model(self.provider)
        self.api_key = configured_api_key(self.provider)
        self.client = OpenAI(api_key=self.api_key) if self.provider == "openai" else None

        self.total_input_tokens: int = 0
        self.total_output_tokens: int = 0
        self.last_model_used: str = ""
        self.last_call_cost_usd: float = 0.0
        self.total_cost_usd: float = 0.0

    @traceable(name="llm_call", run_type="llm")
    def call(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 1024,
    ) -> str:
        """Send one prompt to the configured provider and return the reply as plain text.

        Tries up to MAX_RETRIES times, waiting 1, then 2 seconds between
        tries, or longer when the provider asks for it. An error that asking
        again can't fix ends the call at once. After each successful call it adds the token counts and
        updates the cost estimates. The @traceable decorator records each
        call in LangSmith (a tool for recording LLM runs) when tracing is set
        up.

        Args:
            system_prompt: Instructions that tell the model its role and the
                answer format.
            user_prompt: The data for this particular request.
            max_tokens: Most tokens the reply may use.

        Returns:
            The model's reply text.

        Raises:
            RuntimeError: If every try failed, or the provider gave a final
                error; the message names the provider and includes the last
                error.
        """
        last_exc: Optional[Exception] = None

        for attempt in range(self.MAX_RETRIES):
            try:
                if self.provider == "anthropic":
                    text, input_tokens, output_tokens = self._call_anthropic(
                        system_prompt, user_prompt, max_tokens
                    )
                elif self.provider == "gemini":
                    text, input_tokens, output_tokens = self._call_gemini(
                        system_prompt, user_prompt, max_tokens
                    )
                else:
                    text, input_tokens, output_tokens = self._call_openai(
                        system_prompt, user_prompt, max_tokens
                    )
                self._record_usage(input_tokens, output_tokens)
                self.last_model_used = self.model
                return text
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                asked_wait = 0.0
                if isinstance(exc, ProviderRefusedError):
                    asked_wait = exc.wait_seconds
                    if exc.final or asked_wait > self.MAX_RETRY_WAIT:
                        raise RuntimeError(
                            f"{_PROVIDER_NAMES[self.provider]} call failed: {exc}"
                        ) from exc
                if attempt < self.MAX_RETRIES - 1:
                    time.sleep(max(self.RETRY_BASE_DELAY * (2**attempt), asked_wait))

        raise RuntimeError(
            f"{_PROVIDER_NAMES[self.provider]} call failed after "
            f"{self.MAX_RETRIES} attempts: {last_exc}"
        )

    def _call_openai(
        self, system_prompt: str, user_prompt: str, max_tokens: int
    ) -> tuple[str, int, int]:
        """Make one request to the OpenAI Responses API and return (text, input tokens, output tokens)."""
        effort = self.OPENAI_REASONING_EFFORT.get(self.model)
        options = {"reasoning": {"effort": effort}} if effort else {}
        response = self.client.responses.create(
            model=self.model,
            instructions=system_prompt,
            input=user_prompt,
            max_output_tokens=max_tokens,
            **options,
        )
        usage = getattr(response, "usage", None)
        input_tokens = int(getattr(usage, "input_tokens", 0) or 0) if usage else 0
        output_tokens = int(getattr(usage, "output_tokens", 0) or 0) if usage else 0
        return self._extract_text(response), input_tokens, output_tokens

    def _call_anthropic(
        self, system_prompt: str, user_prompt: str, max_tokens: int
    ) -> tuple[str, int, int]:
        """Make one request to Anthropic's Messages API over plain HTTP and return (text, input tokens, output tokens).

        Uses only the standard library, so the anthropic package is not
        needed. The reply's text blocks are joined into one string.
        """
        body = json.dumps(
            {
                "model": self.model,
                "max_tokens": max_tokens,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            ANTHROPIC_MESSAGES_URL,
            data=body,
            method="POST",
            headers={
                "x-api-key": self.api_key,
                "anthropic-version": ANTHROPIC_VERSION,
                "content-type": "application/json",
                "user-agent": USER_AGENT,
            },
        )
        with urllib.request.urlopen(request, timeout=self.REQUEST_TIMEOUT) as response:
            payload = json.loads(response.read().decode("utf-8"))

        text = "".join(
            block.get("text", "")
            for block in payload.get("content") or []
            if isinstance(block, dict) and block.get("type") == "text"
        )
        usage = payload.get("usage") or {}
        return (
            text,
            int(usage.get("input_tokens", 0) or 0),
            int(usage.get("output_tokens", 0) or 0),
        )

    def _call_gemini(
        self, system_prompt: str, user_prompt: str, max_tokens: int
    ) -> tuple[str, int, int]:
        """Make one request to Gemini's generateContent API over plain HTTP and return (text, input tokens, output tokens).

        Uses only the standard library, so the google-genai package is not
        needed. Thinking tokens are billed as output, so they are counted as
        output here; Gemini also counts them towards max_tokens. A prompt or
        an answer that Gemini blocks gives an empty text, which callers treat
        like any other unreadable answer. "store" is off because new paid
        projects otherwise keep a copy of every request, and requests can
        hold the user's code.

        Raises:
            ProviderRefusedError: If Gemini answers with an HTTP error.
        """
        body = json.dumps(
            {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": {"maxOutputTokens": max_tokens},
                "store": False,
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            GEMINI_GENERATE_URL.format(model=urllib.parse.quote(self.model, safe="")),
            data=body,
            method="POST",
            headers={
                # A stray space or newline would be refused with an error that shows the key.
                "x-goog-api-key": self.api_key.strip(),
                "content-type": "application/json",
                "user-agent": USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.REQUEST_TIMEOUT) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise _gemini_error(exc) from exc

        candidates = payload.get("candidates") or [{}]
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
        usage = payload.get("usageMetadata") or {}
        return (
            text,
            int(usage.get("promptTokenCount", 0) or 0),
            int(usage.get("candidatesTokenCount", 0) or 0)
            + int(usage.get("thoughtsTokenCount", 0) or 0),
        )

    def _record_usage(self, input_tokens: int, output_tokens: int) -> None:
        """Add one call's token counts to this instance's totals and update both cost estimates."""
        self.total_input_tokens += input_tokens
        self.total_output_tokens += output_tokens
        self.last_call_cost_usd = self.estimate_cost_usd(
            input_tokens, output_tokens, self.model
        )
        self.total_cost_usd = self.estimate_cost_usd(
            self.total_input_tokens, self.total_output_tokens, self.model
        )

    @classmethod
    def estimate_cost_usd(
        cls, input_tokens: int, output_tokens: int, model: Optional[str] = None
    ) -> float:
        """Estimate the US dollar cost of the given token counts.

        Prices come from VERSIONPILOT_LLM_INPUT_USD_PER_1M and
        VERSIONPILOT_LLM_OUTPUT_USD_PER_1M when both are set, otherwise from
        PRICES_USD_PER_1M for the model (DEFAULT_MODEL when model is None).
        A model with no known price costs 0.0, so set the two variables to
        get estimates for other models.
        """
        env_in = os.environ.get("VERSIONPILOT_LLM_INPUT_USD_PER_1M")
        env_out = os.environ.get("VERSIONPILOT_LLM_OUTPUT_USD_PER_1M")
        if env_in and env_out:
            input_price, output_price = float(env_in), float(env_out)
        else:
            input_price, output_price = cls.PRICES_USD_PER_1M.get(
                model or cls.DEFAULT_MODEL, (0.0, 0.0)
            )
        return (input_tokens / 1_000_000 * input_price) + (
            output_tokens / 1_000_000 * output_price
        )

    def _extract_text(self, response: object) -> str:
        """Get the reply text out of an OpenAI response.

        Uses the response's ready-made output_text when it has one; otherwise
        joins every text piece found in its output items. gpt-6-luna sometimes
        puts working notes in a separate "commentary" message before the
        answer. output_text joins the two, which breaks a JSON answer, so
        those notes are left out.
        """
        items = list(getattr(response, "output", None) or [])
        answer_items = [i for i in items if getattr(i, "phase", None) != "commentary"]
        output_text = getattr(response, "output_text", None)
        if isinstance(output_text, str) and len(answer_items) == len(items):
            return output_text

        output_parts: list[str] = []
        for item in answer_items:
            for content in getattr(item, "content", []) or []:
                text = getattr(content, "text", None)
                if isinstance(text, str):
                    output_parts.append(text)
        return "".join(output_parts)

    @classmethod
    def is_available(cls) -> bool:
        """Return True if a supported provider is configured and has a key (it does not check that the key works).

        Every LLM-using step calls this first and uses its non-LLM fallback
        when it returns False. An unknown VERSIONPILOT_LLM_PROVIDER also
        counts as not available.
        """
        try:
            provider = configured_provider()
        except ValueError:
            return False
        return bool(configured_api_key(provider))


def _gemini_error(error: urllib.error.HTTPError) -> ProviderRefusedError:
    """Turn an HTTP error from Gemini into a ProviderRefusedError with Google's own message.

    Only a rate limit (429), a timeout (408) and server errors (5xx) are
    worth another try. A rate limit names the limit that was hit and often how
    long to wait. A daily limit is final, because it comes back at midnight
    Pacific time whatever wait the answer gives.
    """
    try:
        body = json.loads(error.read().decode("utf-8"))["error"]
        message = str(body.get("message") or error.reason)
        details = [d for d in body.get("details") or [] if isinstance(d, dict)]
    except Exception:  # noqa: BLE001 - a proxy or an outage can answer with anything
        message, details = str(error.reason), []

    daily = False
    wait_seconds = 0.0
    for detail in details:
        for violation in detail.get("violations") or []:
            daily = daily or "PerDay" in str(violation.get("quotaId", ""))
        try:
            wait_seconds = float(str(detail.get("retryDelay", "0s")).removesuffix("s"))
        except ValueError:
            pass
    temporary = error.code in (408, 429) or error.code >= 500
    return ProviderRefusedError(
        f"HTTP {error.code}: {message}", final=daily or not temporary, wait_seconds=wait_seconds
    )


def ask_llm(system_prompt: str, user_prompt: str, max_tokens: int = 1024) -> Optional[str]:
    """Ask the configured LLM one question and return its reply, or None when there is no LLM or the call fails.

    A small helper for callers that just want text and handle "no answer"
    with their own fallback, such as the MCP server's tools. It never raises.
    Token usage is not returned; use LLMClient directly when telemetry
    matters.
    """
    if not LLMClient.is_available():
        return None
    try:
        return LLMClient().call(system_prompt, user_prompt, max_tokens=max_tokens)
    except Exception:  # noqa: BLE001
        return None


def merge_llm_usage(telemetry: dict, llm: LLMClient) -> dict:
    """Add one client's token totals to the run's telemetry and recompute the run's estimated cost.

    Call this once per LLMClient instance, after all of its calls, because
    the client's totals already include every call it made; calling it twice
    would count them twice. The cost is worked out again from the run's
    combined token totals at this client's model price rather than added up.
    The "model" and "provider" fields are set to this client's, so the last
    client merged wins.

    Args:
        telemetry: The run's current telemetry dict (not changed).
        llm: The client whose usage to add.

    Returns:
        A new telemetry dict with updated input_tokens, output_tokens, model,
        provider and estimated_cost_usd.
    """
    updated = dict(telemetry)
    updated["input_tokens"] = (
        int(updated.get("input_tokens", 0) or 0) + llm.total_input_tokens
    )
    updated["output_tokens"] = (
        int(updated.get("output_tokens", 0) or 0) + llm.total_output_tokens
    )
    updated["model"] = llm.last_model_used or llm.model
    updated["provider"] = llm.provider
    updated["estimated_cost_usd"] = LLMClient.estimate_cost_usd(
        updated["input_tokens"],
        updated["output_tokens"],
        updated["model"],
    )
    return updated
