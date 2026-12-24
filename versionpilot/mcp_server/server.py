"""Builds and starts VersionPilot's MCP server, which offers its read-only checks to coding agents.

MCP (Model Context Protocol) is the standard way AI coding tools such as Claude
Code and Cursor call outside tools. This file registers the five checks from
tools.py, plus one prompt, and serves them over stdio (talking through standard
input and output). check_upgrade and suggest_fix are registered in their
sampling.py versions, which can ask the client's own model to judge; no
VersionPilot AI key is needed. The server instructions, tool titles and
descriptions and the prompt text come from versionpilot/prompts.py. Start it with ``versionpilot-mcp`` or ``python -m versionpilot.mcp_server``;
it needs the optional extra ``pip install "versionpilot[mcp]"``. Entry points: build_server, main.
"""
from __future__ import annotations

from typing import Any

from versionpilot import prompts

from . import tools

SERVER_NAME = "versionpilot"

INSTRUCTIONS = prompts.MCP_SERVER_INSTRUCTIONS

# The tools the server offers, in order. Their titles and descriptions come
# from prompts.MCP_TOOL_DESCRIPTIONS.
TOOL_FUNCTIONS: list[Any] = [
    tools.check_upgrade,
    tools.scan_project,
    tools.get_breaking_changes,
    tools.suggest_fix,
    tools.health_report,
]

# (tool function, title, description)
TOOL_SPECS: list[tuple[Any, str, str]] = [
    (function, *prompts.MCP_TOOL_DESCRIPTIONS[function.__name__]) for function in TOOL_FUNCTIONS
]


def build_server() -> Any:
    """Create the MCP server with VersionPilot's read-only tools and prompt.

    Registers every function in TOOL_SPECS under its own function name, with
    the title and description given there (those descriptions, not the
    functions' docstrings, are what AI clients see). A tool with a sampling
    version (sampling.WRAPPERS) is registered as that version, which gets the
    request context and can ask the client's model to judge. Each tool gets the same
    annotations, hints that tell the client the tool never changes anything,
    is safe to repeat, and reaches outside services over the network. Also
    registers the "upgrade_plan" prompt, a ready-made set of steps a client can
    offer to its user. The MCP SDK is imported here rather than at the top of
    the file, so the rest of the package works without it. Called by main.

    Returns:
        The configured MCPServer object, not yet running.

    Raises:
        ImportError: If the optional "mcp" package is not installed.
    """
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations

    from . import sampling

    server = MCPServer(SERVER_NAME, instructions=INSTRUCTIONS)
    read_only = ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
    for function, title, description in TOOL_SPECS:
        handler = sampling.WRAPPERS.get(function, function)
        server.tool(
            name=function.__name__,
            title=title,
            description=description,
            annotations=read_only,
        )(handler)

    @server.prompt(
        name="upgrade_plan",
        description=prompts.UPGRADE_PLAN_DESCRIPTION,
    )
    def upgrade_plan(project_path: str, package: str, target_version: str = "") -> str:
        return tools.upgrade_plan_prompt(project_path, package, target_version)

    return server


def main() -> None:
    """Console entry point: build the server and run it over stdio.

    Used by the ``versionpilot-mcp`` command and by ``python -m versionpilot.mcp_server``.
    The AI client starts this process and talks to it through its standard
    input and output.

    Raises:
        SystemExit: With an install hint when the optional "mcp" extra is missing.
    """
    try:
        server = build_server()
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise SystemExit(
            "The VersionPilot MCP server needs the 'mcp' extra: "
            'pip install "versionpilot[mcp]"'
        ) from exc
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
