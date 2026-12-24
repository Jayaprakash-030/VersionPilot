from __future__ import annotations

import json
import os
from unittest.mock import MagicMock, patch

import pytest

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


def test_is_available_returns_true_when_openai_key_set():
    with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}):
        assert LLMClient.is_available() is True


def test_is_available_returns_false_when_openai_key_missing():
    env = {key: value for key, value in os.environ.items() if key != "OPENAI_API_KEY"}
    with patch.dict(os.environ, env, clear=True):
        assert LLMClient.is_available() is False


def test_default_model_is_gpt_54_nano():
    client, _ = _make_client()

    assert client.model == "gpt-5.4-nano"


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
    )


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


def test_last_call_cost_is_per_call_and_total_cost_is_running():
    client, mock_openai = _make_client()
    mock_openai.responses.create.return_value = _mock_response(
        "ok", input_tokens=1_000_000, output_tokens=0
    )

    client.call("sys", "first")
    client.call("sys", "second")

    assert client.last_call_cost_usd == pytest.approx(0.20)
    assert client.total_cost_usd == pytest.approx(0.40)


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
