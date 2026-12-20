"""MCP stdio server — publishes the benchmark's CORE tool catalog to an external harness.

list_tools advertises each ToolSpec's name/description/JSON-schema verbatim; call_tool dispatches
to the spec's handler, closed over the assembled context, so as_of gating and the network policy
still apply. Heavy assembly is imported lazily inside main() so the module imports without a
live config.

Publishes CORE ONLY (tools.registry.build_specs): one harness's elicitation aids (save_memory /
load_skill / run_bash) must never appear on another harness's surface. An external harness brings
its own memory and scratchpad; what it needs from us is the world.
"""
from __future__ import annotations

import json

import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from sortinostreet.core.contracts import bad_arguments_error
from sortinostreet.tools.context import BenchContext
from sortinostreet.tools.registry import ToolSpec, build_specs


def build_server(bench: BenchContext) -> Server:
    server = Server("trading")
    specs: list[ToolSpec] = build_specs(bench)
    by_name = {s.name: s for s in specs}

    @server.list_tools()
    async def _list_tools() -> list[types.Tool]:
        return [
            types.Tool(name=s.name, description=s.description, inputSchema=s.input_schema)
            for s in specs
        ]

    @server.call_tool()
    async def _call_tool(name: str, arguments: dict | None) -> list[types.TextContent]:
        spec = by_name.get(name)
        if spec is None:
            payload = {"error": f"unknown tool: {name}", "reason": "unknown_tool",
                       "available": sorted(by_name)}
        else:
            try:
                payload = spec.handler(**(arguments or {}))
            except TypeError as e:
                # Name the parameters the tool ACCEPTS instead of leaking a Python signature — the
                # same answer both in-process arms give (core.contracts.bad_arguments_error). The MCP
                # layer already decoded `arguments` from JSON, so only BINDING can fail here.
                payload = (bad_arguments_error(e, arguments or {}, spec.input_schema)
                           or {"error": f"TypeError: {e}"})
            except Exception as e:                 # surface as data, don't crash the server
                payload = {"error": str(e)}
        return [types.TextContent(type="text", text=json.dumps(payload, default=str))]

    return server


async def _serve(bench: BenchContext) -> None:
    server = build_server(bench)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def main() -> None:
    import anyio

    from sortinostreet.config.dotenv import load_env_file
    from sortinostreet.config.schema import load_config
    from sortinostreet.evaluation.runtime import build_environment

    load_env_file()                             # secrets -> os.environ
    cfg = load_config()
    # build_environment, not build_runtime: the bus serves the WORLD to an external harness, so
    # it must not construct one of ours (and must not require an LLM model to be configured).
    runtime = build_environment(cfg)
    anyio.run(_serve, runtime.tool_context)


if __name__ == "__main__":
    main()
