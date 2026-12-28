from __future__ import annotations

import io
import json
import os
import urllib.error
from unittest.mock import MagicMock, patch

import pytest
from openai.types.responses import Response

from versionpilot.agents.llm_client import (
    ANTHROPIC_MESSAGES_URL,
    LLMClient,
    ask_llm,
    configured_provider,
)


def _make_client(model: str | None = None) -> tuple[LLMClient, MagicMock]:
    """Return an LLMClient with the underlying OpenAI client mocked."""
    with patch("versionpilot.agents.llm_client.OpenAI") as mock_openai:
        client = LLMClient(model=model)
    mock_client = mock_openai.return_value
    client.client = mock_client
    return client, mock_client


def _mock_response(
    text: str,
    input_tokens: int = 10,
    output_tokens: int = 20,
) -> MagicMock:
    response = MagicMock()
    response.output_text = text
    response.usage.input_tokens = input_tokens
    response.usage.output_tokens = output_tokens
    return response


def _openai_message(text: str, phase: str) -> dict:
    """One message item of a Responses API answer."""
    return {
        "id": f"msg_{phase}",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "phase": phase,
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def test_is_available_returns_true_when_openai_key_set():
    with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}):
        assert LLMClient.is_available() is True


def test_is_available_returns_false_when_openai_key_missing():
    with patch.dict(os.environ, _llm_env(), clear=True):
        assert LLMClient.is_available() is False


def test_default_model_is_gpt_6_luna():
    client, _ = _make_client()

    assert client.model == "gpt-6-luna"


def test_model_can_be_overridden_by_constructor():
    client, _ = _make_client(model="gpt-5.4-mini")

    assert client.model == "gpt-5.4-mini"


def test_model_can_be_overridden_by_environment():
    with patch.dict(os.environ, {"OPENAI_MODEL": "gpt-5.4-mini"}):
        client, _ = _make_client()

    assert client.model == "gpt-5.4-mini"


def test_call_returns_output_text():
    client, mock_openai = _make_client()
    mock_openai.responses.create.return_value = _mock_response("hello")

    result = client.call("sys", "user")

    assert result == "hello"
    assert client.last_model_used == LLMClient.DEFAULT_MODEL


def test_call_accumulates_tokens_across_calls():
    client, mock_openai = _make_client()
    mock_openai.responses.create.return_value = _mock_response(
        "ok",
        input_tokens=5,
        output_tokens=10,
    )

    client.call("sys", "first")
    client.call("sys", "second")

    assert client.total_input_tokens == 10
    assert client.total_output_tokens == 20


def test_call_passes_expected_responses_api_params():
    client, mock_openai = _make_client()
    mock_openai.responses.create.return_value = _mock_response("ok")

    client.call("my-system", "my-user", max_tokens=512)

    mock_openai.responses.create.assert_called_once_with(
        model=client.model,
        instructions="my-system",
        input="my-user",
        max_output_tokens=512,
        reasoning={"effort": "none"},
    )


def test_other_openai_models_get_no_reasoning_setting():
    client, mock_openai = _make_client(model="gpt-5.4-mini")
    mock_openai.responses.create.return_value = _mock_response("ok")

    client.call("sys", "user")

    assert "reasoning" not in mock_openai.responses.create.call_args.kwargs


def test_openai_working_notes_are_left_out_of_the_answer():
    client, mock_openai = _make_client()
    mock_openai.responses.create.return_value = Response.model_validate(
        {
            "id": "resp_1",
            "created_at": 0,
            "model": "gpt-6-luna",
            "object": "response",
            "parallel_tool_calls": False,
            "tool_choice": "auto",
            "tools": [],
            "output": [
                _openai_message("Checking the notes first.", phase="commentary"),
                _openai_message('{"passed": true}', phase="final_answer"),
            ],
        }
    )

    assert client.call("sys", "user") == '{"passed": true}'


def test_call_retries_on_transient_error_then_succeeds():
    client, mock_openai = _make_client()
    mock_openai.responses.create.side_effect = [
        RuntimeError("transient"),
        _mock_response("recovered"),
    ]

    with patch("versionpilot.agents.llm_client.time.sleep"):
        result = client.call("sys", "user")

    assert result == "recovered"
    assert mock_openai.responses.create.call_count == 2


def test_call_raises_after_max_retries():
    client, mock_openai = _make_client()
    mock_openai.responses.create.side_effect = RuntimeError("always fails")

    with patch("versionpilot.agents.llm_client.time.sleep"):
        with pytest.raises(RuntimeError, match="OpenAI call failed"):
            client.call("sys", "user")

    assert mock_openai.responses.create.call_count == LLMClient.MAX_RETRIES


def test_extract_text_falls_back_to_output_content_parts():
    client, _ = _make_client()
    content = MagicMock()
    content.text = "fallback text"
    item = MagicMock()
    item.content = [content]
    response = MagicMock()
    response.output_text = None
    response.output = [item]

    assert client._extract_text(response) == "fallback text"


# ---------------------------------------------------------------------------
# Provider selection and the Anthropic path
# ---------------------------------------------------------------------------

_LLM_ENV_VARS = (
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "VERSIONPILOT_LLM_PROVIDER",
    "VERSIONPILOT_LLM_API_KEY",
    "VERSIONPILOT_LLM_MODEL",
    "VERSIONPILOT_LLM_INPUT_USD_PER_1M",
    "VERSIONPILOT_LLM_OUTPUT_USD_PER_1M",
)


def _llm_env(**values: str) -> dict:
    env = {key: value for key, value in os.environ.items() if key not in _LLM_ENV_VARS}
    env.update(values)
    return env


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None


def test_provider_defaults_to_openai_when_nothing_is_set():
    with patch.dict(os.environ, _llm_env(), clear=True):
        assert configured_provider() == "openai"
        assert LLMClient.is_available() is False


def test_provider_picks_anthropic_when_only_its_key_is_set():
    with patch.dict(os.environ, _llm_env(ANTHROPIC_API_KEY="a-key"), clear=True):
        assert configured_provider() == "anthropic"
        assert LLMClient.is_available() is True
        client = LLMClient()
    assert client.provider == "anthropic"
    assert client.model == LLMClient.DEFAULT_MODELS["anthropic"]
    assert client.client is None


def test_explicit_provider_model_and_key_win():
    env = _llm_env(
        OPENAI_API_KEY="o-key",
        VERSIONPILOT_LLM_PROVIDER="Anthropic",
        VERSIONPILOT_LLM_API_KEY="v-key",
        VERSIONPILOT_LLM_MODEL="some-model",
    )
    with patch.dict(os.environ, env, clear=True):
        client = LLMClient()
    assert client.provider == "anthropic"
    assert client.api_key == "v-key"
    assert client.model == "some-model"


def test_unknown_provider_counts_as_unavailable():
    env = _llm_env(VERSIONPILOT_LLM_PROVIDER="mystery", VERSIONPILOT_LLM_API_KEY="k")
    with patch.dict(os.environ, env, clear=True):
        assert LLMClient.is_available() is False
        with pytest.raises(ValueError, match="mystery"):
            configured_provider()


def test_openai_model_env_is_ignored_for_anthropic():
    env = _llm_env(ANTHROPIC_API_KEY="a-key", OPENAI_MODEL="gpt-5.4-mini")
    with patch.dict(os.environ, env, clear=True):
        client = LLMClient()
    assert client.model == LLMClient.DEFAULT_MODELS["anthropic"]


def test_anthropic_call_sends_messages_request_and_reads_text():
    with patch.dict(os.environ, _llm_env(ANTHROPIC_API_KEY="a-key"), clear=True):
        client = LLMClient()
    payload = {
        "content": [
            {"type": "text", "text": "hello "},
            {"type": "text", "text": "there"},
        ],
        "usage": {"input_tokens": 7, "output_tokens": 3},
    }
    with patch(
        "versionpilot.agents.llm_client.urllib.request.urlopen",
        return_value=_FakeHTTPResponse(payload),
    ) as mock_urlopen:
        result = client.call("my-system", "my-user", max_tokens=64)

    assert result == "hello there"
    assert client.total_input_tokens == 7
    assert client.total_output_tokens == 3
    assert client.last_model_used == client.model

    request = mock_urlopen.call_args.args[0]
    assert request.full_url == ANTHROPIC_MESSAGES_URL
    assert request.get_header("X-api-key") == "a-key"
    body = json.loads(request.data.decode("utf-8"))
    assert body["system"] == "my-system"
    assert body["max_tokens"] == 64
    assert body["messages"] == [{"role": "user", "content": "my-user"}]


def test_anthropic_call_raises_with_provider_name_after_retries():
    with patch.dict(os.environ, _llm_env(ANTHROPIC_API_KEY="a-key"), clear=True):
        client = LLMClient()
    with patch(
        "versionpilot.agents.llm_client.urllib.request.urlopen",
        side_effect=OSError("network down"),
    ), patch("versionpilot.agents.llm_client.time.sleep"):
        with pytest.raises(RuntimeError, match="Anthropic call failed"):
            client.call("sys", "user")


# ---------------------------------------------------------------------------
# Gemini
# ---------------------------------------------------------------------------

_URLOPEN = "versionpilot.agents.llm_client.urllib.request.urlopen"
_SLEEP = "versionpilot.agents.llm_client.time.sleep"


def _gemini_client(**env: str) -> LLMClient:
    with patch.dict(os.environ, _llm_env(GEMINI_API_KEY="g-key", **env), clear=True):
        return LLMClient()


def _gemini_reply(text: str = "ok", **usage: int) -> _FakeHTTPResponse:
    return _FakeHTTPResponse(
        {
            "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP"}],
            "usageMetadata": usage,
        }
    )


def _gemini_refusal(code: int, message: str = "no", details: list | None = None) -> urllib.error.HTTPError:
    body = json.dumps({"error": {"code": code, "message": message, "details": details or []}}).encode()
    return urllib.error.HTTPError("https://example.test", code, "reason", {}, io.BytesIO(body))


def _rate_limit(quota_id: str, delay: str) -> urllib.error.HTTPError:
    return _gemini_refusal(
        429,
        "quota exceeded",
        [
            {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{"quotaId": quota_id}]},
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay},
        ],
    )


def test_provider_picks_gemini_only_when_no_other_key_is_set():
    client = _gemini_client()
    assert (client.provider, client.model) == ("gemini", "gemini-3.5-flash-lite")
    assert client.client is None
    with patch("versionpilot.agents.llm_client.OpenAI"):
        assert _gemini_client(OPENAI_API_KEY="o-key").provider == "openai"
    assert _gemini_client(ANTHROPIC_API_KEY="a-key").provider == "anthropic"


def test_named_gemini_wins_over_an_openai_key_and_model():
    client = _gemini_client(
        OPENAI_API_KEY="o-key", OPENAI_MODEL="gpt-5.4-mini", VERSIONPILOT_LLM_PROVIDER="gemini"
    )
    assert (client.provider, client.model, client.api_key) == ("gemini", "gemini-3.5-flash-lite", "g-key")
    assert _gemini_client(VERSIONPILOT_LLM_MODEL="gemini-3.8-flash").model == "gemini-3.8-flash"


def test_gemini_call_sends_generate_content_request_and_reads_text():
    client = _gemini_client()
    client.api_key = "g-key\n"
    payload = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": "let me think", "thought": True}, {"text": "hello "}, {"text": "there"}],
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 3, "thoughtsTokenCount": 5},
    }
    with patch(_URLOPEN, return_value=_FakeHTTPResponse(payload)) as mock_urlopen:
        assert client.call("my-system", "my-user", max_tokens=64) == "hello there"

    assert client.total_input_tokens == 7
    assert client.total_output_tokens == 8  # thinking is billed as output
    assert client.last_model_used == "gemini-3.5-flash-lite"

    request = mock_urlopen.call_args.args[0]
    assert request.full_url == (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
    )
    assert request.get_header("X-goog-api-key") == "g-key"
    assert json.loads(request.data.decode("utf-8")) == {
        "systemInstruction": {"parts": [{"text": "my-system"}]},
        "contents": [{"role": "user", "parts": [{"text": "my-user"}]}],
        "generationConfig": {"maxOutputTokens": 64},
        "store": False,
    }


def test_gemini_cost_uses_the_default_models_price():
    client = _gemini_client()
    reply = _gemini_reply(promptTokenCount=1_000_000, candidatesTokenCount=100_000)
    with patch(_URLOPEN, return_value=reply):
        client.call("sys", "user")
    assert client.total_cost_usd == pytest.approx(0.55)


@pytest.mark.parametrize(
    "payload",
    [
        {"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}, "usageMetadata": {"promptTokenCount": 4}},
        {"candidates": [{"finishReason": "RECITATION"}], "usageMetadata": {"promptTokenCount": 4}},
        {
            "candidates": [{"content": {"role": "model"}, "finishReason": "MAX_TOKENS"}],
            "usageMetadata": {"promptTokenCount": 4},
        },
    ],
)
def test_gemini_answer_without_text_is_empty_and_still_counted(payload):
    client = _gemini_client()
    with patch(_URLOPEN, return_value=_FakeHTTPResponse(payload)) as mock_urlopen:
        assert client.call("sys", "user") == ""
    assert mock_urlopen.call_count == 1
    assert client.total_input_tokens == 4


def test_gemini_rate_limit_waits_as_long_as_google_asks():
    client = _gemini_client()
    answers = [_rate_limit("GenerateRequestsPerMinutePerProjectPerModel", "37.5s"), _gemini_refusal(503), _gemini_reply()]
    with patch(_URLOPEN, side_effect=answers), patch(_SLEEP) as sleep:
        assert client.call("sys", "user") == "ok"
    assert [c.args[0] for c in sleep.call_args_list] == [37.5, 2.0]


@pytest.mark.parametrize(
    "refusal, expected",
    [
        (_gemini_refusal(400, "API key not valid"), "HTTP 400: API key not valid"),
        (_gemini_refusal(402, "credits are depleted"), "HTTP 402: credits are depleted"),
        (_gemini_refusal(404, "model not found"), "HTTP 404: model not found"),
        # Google can name a short wait for a daily limit too, but it only comes back at midnight.
        (_rate_limit("GenerateRequestsPerDayPerProjectPerModel", "34s"), "HTTP 429: quota exceeded"),
        (_rate_limit("GenerateRequestsPerMinutePerProjectPerModel", "3600s"), "HTTP 429: quota exceeded"),
    ],
)
def test_gemini_errors_that_wont_pass_are_not_retried(refusal, expected):
    client = _gemini_client()
    with patch(_URLOPEN, side_effect=refusal) as mock_urlopen, patch(_SLEEP) as sleep:
        with pytest.raises(RuntimeError, match=f"Gemini call failed: {expected}"):
            client.call("sys", "user")
    assert mock_urlopen.call_count == 1
    sleep.assert_not_called()


def test_gemini_error_that_is_not_json_is_retried_like_any_server_error():
    client = _gemini_client()
    outages = [
        urllib.error.HTTPError("https://example.test", 502, "Bad Gateway", {}, io.BytesIO(b"<html>"))
        for _ in range(3)
    ]
    with patch(_URLOPEN, side_effect=outages), patch(_SLEEP):
        with pytest.raises(RuntimeError, match="after 3 attempts: HTTP 502: Bad Gateway"):
            client.call("sys", "user")


def test_last_call_cost_is_per_call_and_total_cost_is_running():
    client, mock_openai = _make_client()
    mock_openai.responses.create.return_value = _mock_response(
        "ok", input_tokens=1_000_000, output_tokens=0
    )

    client.call("sys", "first")
    client.call("sys", "second")

    assert client.last_call_cost_usd == pytest.approx(0.10)
    assert client.total_cost_usd == pytest.approx(0.20)


def test_unknown_model_price_is_zero_unless_env_sets_it():
    assert LLMClient.estimate_cost_usd(1_000_000, 1_000_000, "unpriced-model") == 0.0
    env = _llm_env(
        VERSIONPILOT_LLM_INPUT_USD_PER_1M="1.0",
        VERSIONPILOT_LLM_OUTPUT_USD_PER_1M="5.0",
    )
    with patch.dict(os.environ, env, clear=True):
        assert LLMClient.estimate_cost_usd(
            1_000_000, 1_000_000, "unpriced-model"
        ) == pytest.approx(6.0)


def test_ask_llm_returns_none_without_a_key():
    with patch.dict(os.environ, _llm_env(), clear=True):
        assert ask_llm("sys", "user") is None


def test_ask_llm_returns_none_when_the_call_fails():
    with patch.dict(os.environ, _llm_env(OPENAI_API_KEY="k"), clear=True), patch.object(
        LLMClient, "call", side_effect=RuntimeError("boom")
    ), patch("versionpilot.agents.llm_client.OpenAI"):
        assert ask_llm("sys", "user") is None


def test_ask_llm_returns_the_reply():
    with patch.dict(os.environ, _llm_env(OPENAI_API_KEY="k"), clear=True), patch.object(
        LLMClient, "call", return_value="answer"
    ), patch("versionpilot.agents.llm_client.OpenAI"):
        assert ask_llm("sys", "user") == "answer"
