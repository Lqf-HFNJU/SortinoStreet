"""mcp_bus — exposes the tool cores over MCP for external harnesses.

Named `mcp_bus`, NOT `mcp`: a package called `mcp` shadows the official MCP SDK we depend on.
External MCP clients connect through a stdio server. The in-process harness calls
the tool cores directly.
"""
