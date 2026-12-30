"""Lightweight JSON-RPC 2.0 stdio MCP (Model Context Protocol) client manager."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from .permissions import sanitized_subprocess_env

logger = logging.getLogger(__name__)


@dataclass
class MCPServerConfig:
    name: str
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)


class MCPClientSession:
    """Manages a single stdio MCP server process."""

    def __init__(self, config: MCPServerConfig) -> None:
        self.config = config
        self._proc: asyncio.subprocess.Process | None = None
        self._req_id = 0
        self._lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        if self.is_running:
            return
        env = sanitized_subprocess_env()
        env.update(self.config.env)
        self._proc = await asyncio.create_subprocess_exec(
            self.config.command,
            *self.config.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        await self._request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "local-forge", "version": "0.1.0"},
        })
        await self._notify("notifications/initialized")

    async def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        if self._proc is None or self._proc.stdin is None:
            return
        payload_obj: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload_obj["params"] = params
        payload = json.dumps(payload_obj) + "\n"
        self._proc.stdin.write(payload.encode("utf-8"))
        await self._proc.stdin.drain()

    async def _request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise RuntimeError(f"MCP server '{self.config.name}' is not running")
        async with self._lock:
            self._req_id += 1
            req_id = self._req_id
            payload = json.dumps({
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": params or {},
            }) + "\n"
            self._proc.stdin.write(payload.encode("utf-8"))
            await self._proc.stdin.drain()

            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"MCP server '{self.config.name}' timed out waiting for response to {method}")
                line = await asyncio.wait_for(self._proc.stdout.readline(), timeout=remaining)
                if not line:
                    raise RuntimeError(f"MCP server '{self.config.name}' closed stdout")
                raw = line.decode("utf-8", errors="replace").strip()
                if not raw:
                    continue
                try:
                    resp = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                # Skip server-initiated notifications or responses for other request IDs
                if not isinstance(resp, dict) or "id" not in resp or resp.get("id") != req_id:
                    continue
                if "error" in resp:
                    raise RuntimeError(f"MCP error: {resp['error']}")
                return resp.get("result", {})

    async def list_tools(self) -> list[dict[str, Any]]:
        result = await self._request("tools/list", {})
        tools = result.get("tools", [])
        openai_tools: list[dict[str, Any]] = []
        for t in tools:
            openai_tools.append({
                "type": "function",
                "function": {
                    "name": f"mcp_{self.config.name}_{t['name']}",
                    "description": t.get("description", ""),
                    "parameters": t.get("inputSchema", {"type": "object", "properties": {}}),
                },
            })
        return openai_tools

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        result = await self._request("tools/call", {"name": tool_name, "arguments": arguments})
        content = result.get("content", [])
        parts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
        return "\n".join(parts) if parts else json.dumps(result)

    async def close(self) -> None:
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            try:
                if proc.returncode is None:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    pass


class MCPClientManager:
    """Registry of configured MCP servers with prefix-safe tool routing."""

    def __init__(self) -> None:
        self._sessions: dict[str, MCPClientSession] = {}
        self._tool_routes: dict[str, tuple[str, str]] = {}

    def register_server(self, config: MCPServerConfig) -> None:
        self._sessions[config.name] = MCPClientSession(config)
        # Clear stale routes for this server
        self._tool_routes = {k: v for k, v in self._tool_routes.items() if v[0] != config.name}

    def unregister_server(self, name: str) -> None:
        self._sessions.pop(name, None)
        self._tool_routes = {k: v for k, v in self._tool_routes.items() if v[0] != name}

    def list_servers(self) -> list[str]:
        return list(self._sessions.keys())

    def has_tool(self, prefixed_name: str) -> bool:
        return prefixed_name in self._tool_routes

    def sync_from_db(self) -> None:
        """Load enabled mcp_servers rows from SQLite into the manager."""
        from .db import get_conn

        try:
            with get_conn() as conn:
                rows = conn.execute(
                    "SELECT name, command, args_json, env_json FROM mcp_servers WHERE enabled = 1 ORDER BY id ASC"
                ).fetchall()
        except Exception:
            return
        enabled_names: set[str] = set()
        for r in rows:
            name = str(r["name"])
            enabled_names.add(name)
            try:
                args = json.loads(r["args_json"] or "[]")
                env = json.loads(r["env_json"] or "{}")
            except json.JSONDecodeError:
                args, env = [], {}
            if name not in self._sessions:
                self.register_server(MCPServerConfig(name=name, command=str(r["command"]), args=list(args), env=dict(env)))
        for existing in list(self._sessions.keys()):
            if existing not in enabled_names:
                self.unregister_server(existing)

    async def list_all_tools(self) -> list[dict[str, Any]]:
        """Lazily start enabled servers and return combined OpenAI-format tool definitions."""
        if not self._sessions:
            return []
        all_tools: list[dict[str, Any]] = []
        for server_name, session in list(self._sessions.items()):
            try:
                if not session.is_running:
                    await session.start()
                raw_result = await session._request("tools/list", {})
                tools = raw_result.get("tools", [])
                self._tool_routes = {k: v for k, v in self._tool_routes.items() if v[0] != server_name}
                for t in tools:
                    raw_name = str(t["name"])
                    prefixed = f"mcp_{server_name}_{raw_name}"
                    self._tool_routes[prefixed] = (server_name, raw_name)
                    all_tools.append({
                        "type": "function",
                        "function": {
                            "name": prefixed,
                            "description": t.get("description", ""),
                            "parameters": t.get("inputSchema", {"type": "object", "properties": {}}),
                        },
                    })
            except Exception as exc:
                logger.warning("Failed to list tools from MCP server '%s': %s", server_name, exc)
        return all_tools

    async def call_tool(self, prefixed_name: str, arguments: dict[str, Any]) -> str:
        route = self._tool_routes.get(prefixed_name)
        if not route:
            return f"Tool error ({prefixed_name}): MCP tool route not found."
        server_name, raw_tool_name = route
        session = self._sessions.get(server_name)
        if session is None:
            return f"Tool error ({prefixed_name}): MCP server '{server_name}' is not registered."
        try:
            if not session.is_running:
                await session.start()
            return await session.call_tool(raw_tool_name, arguments)
        except Exception as exc:
            return f"Tool error ({prefixed_name}): {exc}"

    async def close_all(self) -> None:
        for session in list(self._sessions.values()):
            await session.close()

    def reset(self) -> None:
        """Synchronously clear sessions and routes (primarily for test isolation)."""
        for session in list(self._sessions.values()):
            proc = session._proc
            session._proc = None
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._sessions.clear()
        self._tool_routes.clear()


mcp_manager = MCPClientManager()
