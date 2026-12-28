"""Lets ``python -m versionpilot.mcp_server`` start the MCP server, same as the ``versionpilot-mcp`` command.

It only calls server.main, which serves the read-only tools over stdio.
"""
from versionpilot.mcp_server.server import main

if __name__ == "__main__":
    main()
