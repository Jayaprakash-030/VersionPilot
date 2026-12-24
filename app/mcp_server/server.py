"""MCP server (stdio) exposing VersionPilot's read-only checks.

Start it with ``versionpilot-mcp`` or ``python -m app.mcp_server``.
Needs the optional extra: ``pip install "versionpilot[mcp]"``.
"""
from __future__ import annotations

from typing import Any

from . import tools

SERVER_NAME = "versionpilot"

INSTRUCTIONS = (
    "VersionPilot tells you what will break before you upgrade a Python dependency. "
    "All tools are read-only: they never edit files or install packages. "
    "Typical flow: scan_project to find upgrades waiting, check_upgrade for the "
    "package you plan to move, suggest_fix for each breakage, then make the edits "
    "and run the tests yourself."
)

# (tool function, title, description)
TOOL_SPECS: list[tuple[Any, str, str]] = [
    (
        tools.check_upgrade,
        "Check an upgrade",
        "Before upgrading a dependency, list the lines in this project that would break: "
        "file, line, old API, replacement, source link and confidence. Also returns "
        "breaking-change hints from the release notes and where the package is imported. "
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
        "Given one breakage from check_upgrade, return the current line and a suggested "
        "replacement line. Reads the file but never edits it; after is null when no "
        "safe one-line rewrite exists.",
    ),
    (
        tools.health_report,
        "Dependency health report",
        "Health of a local project's dependencies: each package's declared, latest and "
        "gap (major/minor/patch), known vulnerabilities from OSV, and summary scores.",
    ),
]


def build_server() -> Any:
    """Create the MCP server with VersionPilot's read-only tools and prompt."""
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations

    server = MCPServer(SERVER_NAME, instructions=INSTRUCTIONS)
    read_only = ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
    for function, title, description in TOOL_SPECS:
        server.tool(
            name=function.__name__,
            title=title,
            description=description,
            annotations=read_only,
        )(function)

    @server.prompt(
        name="upgrade_plan",
        description="Walk through upgrading one dependency with VersionPilot's tools.",
    )
    def upgrade_plan(project_path: str, package: str, target_version: str = "") -> str:
        return tools.upgrade_plan_prompt(project_path, package, target_version)

    return server


def main() -> None:
    """Console entry point: run the server over stdio."""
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
