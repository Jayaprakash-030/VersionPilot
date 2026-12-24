"""Ask the connected client's own model to do VersionPilot's judging, through MCP sampling.

MCP sampling lets a server send a question to the client (Claude Code,
Cursor and so on), which answers it with whatever model the developer is
already using. So VersionPilot needs no AI key of its own. Not every client
supports sampling, and newer MCP spec versions are phasing it out, so this is
only an extra: when the client did not declare sampling, the request fails, or
the reply cannot be used, the tools return their evidence pack unchanged and
the calling AI judges from that. Nothing is reported as an error.

This module imports the MCP SDK, so only server.py loads it. Entry points:
check_upgrade and suggest_fix, async versions of the tools in tools.py that
the server registers in their place.
"""
from __future__ import annotations

import functools
import os
import warnings
from typing import Any

import anyio
from mcp.server.mcpserver import Context
from mcp.types import ClientCapabilities, SamplingCapability, SamplingMessage, TextContent

from . import judging, tools

TIMEOUT_ENV = "VERSIONPILOT_MCP_SAMPLING_TIMEOUT"
DEFAULT_TIMEOUT_SECONDS = 90.0
CHECK_UPGRADE_MAX_TOKENS = 2000
SUGGEST_FIX_MAX_TOKENS = 600


def _timeout_seconds() -> float:
    """Seconds to wait for the client's model, from VERSIONPILOT_MCP_SAMPLING_TIMEOUT (default 90)."""
    try:
        value = float(os.environ.get(TIMEOUT_ENV, DEFAULT_TIMEOUT_SECONDS))
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_TIMEOUT_SECONDS


def client_supports_sampling(ctx: Context | None) -> bool:
    """Say whether the connected client can answer a sampling request right now.

    True only when the client declared the "sampling" capability when it
    connected and this request has a channel the server can send a question
    back on. Any problem reading that counts as no.
    """
    if ctx is None:
        return False
    try:
        session = ctx.session
        if not session.check_client_capability(ClientCapabilities(sampling=SamplingCapability())):
            return False
        return bool(getattr(session, "can_send_request", True))
    except Exception:  # noqa: BLE001
        return False


async def ask_client_model(
    ctx: Context | None, system_prompt: str, user_text: str, max_tokens: int
) -> str | None:
    """Send one question to the client's model and return its text answer, or None.

    Returns None, without raising, when the judge mode is not "auto", the
    client does not support sampling, the request fails or times out, or the
    answer is not text.
    """
    if judging.judge_mode() != "auto" or not client_supports_sampling(ctx):
        return None
    message = SamplingMessage(role="user", content=TextContent(type="text", text=user_text))
    try:
        with anyio.fail_after(_timeout_seconds()):
            with warnings.catch_warnings():
                # The SDK marks sampling deprecated for newer spec versions; it still works here.
                warnings.simplefilter("ignore")
                reply = await ctx.session.create_message(
                    messages=[message],
                    max_tokens=max_tokens,
                    system_prompt=system_prompt,
                    temperature=0,
                )
    except Exception:  # noqa: BLE001
        return None
    content = getattr(reply, "content", None)
    if isinstance(content, list):
        content = next((c for c in content if getattr(c, "type", None) == "text"), None)
    text = getattr(content, "text", None)
    return text if isinstance(text, str) and text.strip() else None


async def check_upgrade(
    project_path: str,
    package: str,
    target_version: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Run tools.check_upgrade, then let the client's model judge the lines when it can.

    The evidence pack is always built first, in a worker thread because it
    reads files and the network. If the client supports sampling and the
    project uses the package, the evidence goes to the client's model and its
    verdict, checked against the breakage schema, fills "breakages" with
    judged_by "client_model"; findings that cite no release-note line from the
    evidence are listed in client_model_dropped instead. Otherwise the result
    is returned as it is.
    """
    result = await anyio.to_thread.run_sync(
        functools.partial(tools.check_upgrade, project_path, package, target_version)
    )
    if result.get("judged_by") != "calling_agent":
        return result
    request = judging.check_upgrade_sampling_request(result)
    if request is None:
        return result
    text = await ask_client_model(ctx, *request, max_tokens=CHECK_UPGRADE_MAX_TOKENS)
    parsed = judging.parse_check_upgrade_reply(text, result) if text else None
    if parsed is not None:
        judging.apply_check_upgrade_judgment(result, *parsed)
    return tools.fit_reply(result)


async def suggest_fix(
    project_path: str,
    file: str,
    line: int,
    old_api: str,
    replacement: str = "",
    source_link: str = "",
    note: str = "",
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Run tools.suggest_fix, then ask the client's model for a rewrite when VersionPilot had none.

    Only asks when "after" is null (no safe name swap) and the client
    supports sampling. A usable answer is added as client_model_suggestion;
    otherwise the result is returned as it is.
    """
    result = await anyio.to_thread.run_sync(
        functools.partial(
            tools.suggest_fix, project_path, file, line, old_api, replacement, source_link, note
        )
    )
    request = judging.suggest_fix_sampling_request(result)
    if request is None:
        return result
    text = await ask_client_model(ctx, *request, max_tokens=SUGGEST_FIX_MAX_TOKENS)
    suggestion = judging.parse_suggest_fix_reply(text) if text else None
    if suggestion is not None:
        judging.apply_suggest_fix_judgment(result, suggestion)
    return result


# The tools in tools.py that have a sampling version, by function.
WRAPPERS = {
    tools.check_upgrade: check_upgrade,
    tools.suggest_fix: suggest_fix,
}
