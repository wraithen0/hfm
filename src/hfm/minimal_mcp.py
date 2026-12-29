"""Minimal MCP server implementation — no fastmcp dependency.

Implements the MCP JSON-RPC 2.0 protocol over stdio transport.
Covers: initialize, tools/list, tools/call.
Spec: https://spec.modelcontextprotocol.io/
"""

from __future__ import annotations

import json
import sys
import traceback
from typing import Any, Callable

from . import __version__


class Tool:
    def __init__(self, name: str, description: str, fn: Callable, params_schema: dict):
        self.name = name
        self.description = description
        self.fn = fn
        self.params_schema = params_schema


class MCPServer:
    def __init__(self, name: str):
        self.name = name
        self.version = __version__
        self._tools: dict[str, Tool] = {}

    def tool(self, name: str, description: str, params_schema: dict | None = None):
        """Decorator to register a tool."""
        if params_schema is None:
            params_schema = {"type": "object", "properties": {}}

        def decorator(fn: Callable):
            self._tools[name] = Tool(name, description, fn, params_schema)
            return fn

        return decorator

    def _handle_initialize(self, params: dict) -> dict:
        return {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": self.name, "version": self.version},
        }

    def _handle_tools_list(self) -> dict:
        return {
            "tools": [
                {
                    "name": t.name,
                    "description": t.description,
                    "inputSchema": t.params_schema,
                }
                for t in self._tools.values()
            ]
        }

    def _handle_tools_call(self, params: dict) -> dict:
        name = params.get("name", "")
        arguments = params.get("arguments", {})
        tool = self._tools.get(name)
        if not tool:
            return {
                "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
                "isError": True,
            }
        try:
            result = tool.fn(**arguments)
            if isinstance(result, str):
                text = result
            else:
                text = json.dumps(result, indent=2, default=str)
            return {"content": [{"type": "text", "text": text}]}
        except PermissionError as e:
            return {"content": [{"type": "text", "text": str(e)}], "isError": True}
        except Exception as e:
            return {
                "content": [{"type": "text", f"text": f"Error: {e}\n{traceback.format_exc()}"}],
                "isError": True,
            }

    def _handle_request(self, req: dict) -> dict | None:
        method = req.get("method", "")
        req_id = req.get("id")
        params = req.get("params", {})

        if method == "initialize":
            result = self._handle_initialize(params)
        elif method == "tools/list":
            result = self._handle_tools_list()
        elif method == "tools/call":
            result = self._handle_tools_call(params)
        elif method in ("notifications/initialized",):
            return None
        else:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }

        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _send(self, obj: dict) -> None:
        line = json.dumps(obj, default=str)
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

    def run(self) -> None:
        """Run the server loop reading from stdin, writing to stdout."""
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                continue
            response = self._handle_request(req)
            if response is not None:
                self._send(response)
