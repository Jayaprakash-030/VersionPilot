"""Builds and starts VersionPilot's MCP server, which offers its read-only checks to coding agents.

MCP (Model Context Protocol) is the standard way AI coding tools such as Claude
Code and Cursor call outside tools. This file registers the five checks from
tools.py, plus one prompt, and serves them over stdio (talking through standard
input and output). check_upgrade and suggest_fix are registered in their
sampling.py versions, which can ask the client's own model to judge; no
VersionPilot AI key is needed. Start it with ``versionpilot-mcp`` or ``python -m app.mcp_server``;
it needs the optional extra ``pip install "versionpilot[mcp]"``. Entry points: build_server, main.
"""
from __future__ import annotations

from typing import Any

from . import tools

SERVER_NAME = "versionpilot"

INSTRUCTIONS = (
    "VersionPilot tells you what will break before you upgrade a Python dependency. "
    "All tools are read-only: they never edit files or install packages. "
    "VersionPilot gathers the evidence (release notes, breaking changes, every line "
    "that uses the package) and you judge which lines break, unless a tool says the "
    "client's model already did. Typical flow: scan_project to find upgrades waiting, "
    "check_upgrade for the package you plan to move, suggest_fix for each line that "
    "breaks, then make the edits and run the tests yourself."
)

# (tool function, title, description)
TOOL_SPECS: list[tuple[Any, str, str]] = [
    (
        tools.check_upgrade,
        "Check an upgrade",
        "Before upgrading a dependency, gather the evidence on which lines would break: "
        "breaking changes and deprecations from the release notes for the version range, "
        "the API names they mention, and every line that imports or uses the package with "
        "the code around it, plus scores and instructions for judging. breakages is filled "
        "in when the client's model judged them; otherwise you judge from the evidence. "
        "target_version defaults to the latest release.",
    ),
    (
        tools.scan_project,
        "Scan a project for upgrades waiting",
        "List the project's dependencies that are a major version behind (or minor too, "
        "with include_minor), ranked by how many project files import them.",
    ),
    (
        tools.get_breaking_changes,
        "Get breaking changes between versions",
        "Breaking changes and deprecations listed in a PyPI package's release notes "
        "between from_version and to_version (default: latest). Does not need a project.",
    ),
    (
        tools.suggest_fix,
        "Suggest a fix for one breakage",
        "Given one breaking line, return the current line, the code around it and a "
        "replacement line when a plain name swap is safe. Reads the file but never edits "
        "it; when after is null, write the change yourself from context (or use "
        "client_model_suggestion when present).",
    ),
    (
        tools.health_report,
        "Dependency health report",
        "Health of a local project's dependencies: each package's declared, latest and "
        "gap (major/minor/patch), known vulnerabilities from OSV, and summary scores.",
    ),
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
        description=(
            "Walk through upgrading one dependency: VersionPilot gathers the evidence "
            "and you judge which lines break."
        ),
    )
    def upgrade_plan(project_path: str, package: str, target_version: str = "") -> str:
        return tools.upgrade_plan_prompt(project_path, package, target_version)

    return server


def main() -> None:
    """Console entry point: build the server and run it over stdio.

    Used by the ``versionpilot-mcp`` command and by ``python -m app.mcp_server``.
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
