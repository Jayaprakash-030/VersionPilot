"""Read-only MCP server that exposes VersionPilot checks to coding agents.

The tool logic lives in :mod:`app.mcp_server.tools` and does not import the
MCP SDK, so it can be tested and reused without the optional ``mcp`` extra.
:mod:`app.mcp_server.server` wires those functions into an MCP server.
"""
