"""Read-only MCP server that offers VersionPilot's checks to AI coding agents.

MCP means Model Context Protocol, the standard way AI coding tools such as
Claude Code and Cursor call outside tools. tools.py holds the check logic and
does not import the MCP SDK, so it works without the optional ``mcp`` extra;
server.py registers those checks with an MCP server; project.py reads files.
"""
