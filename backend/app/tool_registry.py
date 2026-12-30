"""Pluggable Python tool registry with permission tiers and workspace-type filtering."""
from __future__ import annotations

import asyncio
import csv
import inspect
import io
import ipaddress
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from .permissions import PermissionTier
from .tools import TOOL_DEFINITIONS, _resolve_safe, execute_tool


@dataclass
class RegisteredTool:
    name: str
    schema: dict[str, Any]
    handler: Callable[..., Any]
    tier: PermissionTier = PermissionTier.READ_ONLY
    workspace_types: tuple[str, ...] = ("git", "general")


class ToolRegistry:
    """Central registry for built-in, plugin, and MCP tools."""

    def __init__(self) -> None:
        self._tools: dict[str, RegisteredTool] = {}

    def register(
        self,
        name: str,
        schema: dict[str, Any],
        handler: Callable[..., Any],
        tier: PermissionTier = PermissionTier.READ_ONLY,
        workspace_types: tuple[str, ...] = ("git", "general"),
    ) -> None:
        self._tools[name] = RegisteredTool(
            name=name,
            schema=schema,
            handler=handler,
            tier=tier,
            workspace_types=workspace_types,
        )

    def get(self, name: str) -> RegisteredTool | None:
        return self._tools.get(name)

    def tier_map(self) -> dict[str, PermissionTier]:
        return {name: tool.tier for name, tool in self._tools.items()}

    def list_definitions(self, workspace_type: str = "git") -> list[dict[str, Any]]:
        defs = list(TOOL_DEFINITIONS)
        seen = {d["function"]["name"] for d in defs}
        for tool in self._tools.values():
            if workspace_type in tool.workspace_types and tool.name not in seen:
                defs.append(tool.schema)
                seen.add(tool.name)
        return defs

    async def execute(
        self,
        project_root: Path,
        name: str,
        args: dict[str, Any],
        project_id: int | None = None,
        card_id: int | None = None,
    ) -> str:
        tool = self._tools.get(name)
        if tool is None:
            return await asyncio.to_thread(execute_tool, project_root, name, args, project_id, card_id)
        try:
            sig = inspect.signature(tool.handler)
            param_count = len(sig.parameters)
            if param_count >= 4 or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                call_args = (args, project_root, project_id, card_id)
            else:
                call_args = (args, project_root)

            if inspect.iscoroutinefunction(tool.handler):
                result = await tool.handler(*call_args)
            else:
                result = await asyncio.to_thread(tool.handler, *call_args)
                if inspect.isawaitable(result):
                    result = await result
            return str(result)
        except Exception as exc:
            return f"Tool error ({name}): {exc}"


def _parse_document_handler(args: dict[str, Any], project_root: Path) -> str:
    rel_path = args.get("path", "")
    target = _resolve_safe(project_root, rel_path)
    if not target.exists() or not target.is_file():
        return f"File not found: {rel_path}"

    suffix = target.suffix.lower()
    name_lower = target.name.lower()
    max_chars = int(args.get("max_chars", 12000))
    text_suffixes = {
        ".txt", ".md", ".log", ".py", ".ts", ".tsx", ".js",
        ".yaml", ".yml", ".toml", ".html", ".xml", ".ini", ".cfg",
    }
    if suffix in text_suffixes or name_lower == ".env.example":
        return target.read_text(encoding="utf-8", errors="replace")[:max_chars]
    if suffix == ".json":
        data = json.loads(target.read_text(encoding="utf-8"))
        return json.dumps(data, indent=2)[:max_chars]
    if suffix == ".csv":
        text = target.read_text(encoding="utf-8", errors="replace")
        reader = csv.reader(io.StringIO(text))
        rows = [" | ".join(r) for _, r in zip(range(100), reader)]
        return "\n".join(rows)[:max_chars]
    return f"Unsupported document format '{suffix}' for {rel_path}."


def is_lan_or_local_url(url: str) -> bool:
    """Return True only for localhost or private RFC1918/link-local addresses (air-gap safe)."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        return False


async def _lan_http_fetch_handler(args: dict[str, Any], project_root: Path) -> str:
    url = str(args.get("url") or "").strip()
    if not is_lan_or_local_url(url):
        return "Blocked: URL is not a local or private LAN address."
    method = str(args.get("method") or "GET").upper()
    if method not in {"GET", "POST"}:
        return f"Unsupported HTTP method: {method}"
    timeout = min(30.0, float(args.get("timeout", 10.0)))
    body = args.get("body")
    headers = args.get("headers") if isinstance(args.get("headers"), dict) else {}
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        if method == "POST":
            if isinstance(body, (dict, list)):
                resp = await client.post(url, json=body, headers=headers)
            else:
                resp = await client.post(url, content=str(body or ""), headers=headers)
        else:
            resp = await client.get(url, headers=headers)
    return f"HTTP {resp.status_code}\n{resp.text[:4000]}"


async def _search_knowledge_base_handler(
    args: dict[str, Any],
    project_root: Path,
    project_id: int | None = None,
    card_id: int | None = None,
) -> str:
    if project_id is None:
        return "Error: search_knowledge_base requires an active project."
    query = str(args.get("query") or "").strip()
    if not query:
        return "Error: query is required."
    limit = max(1, min(20, int(args.get("limit", 5))))
    from .rag import hybrid_search

    hits = await hybrid_search(project_id=project_id, query=query, limit=limit)
    if not hits:
        return "No matching documents or memories found."
    lines: list[str] = []
    for h in hits:
        src = h.get("source_path") or h.get("source_type") or "unknown"
        score = h.get("score", 0.0)
        lines.append(f"[{h.get('source_type', 'doc')}] {src} (score={score:.3f}):\n{h.get('text', '')[:500]}")
    return "\n\n".join(lines)[:4000]


def _spawn_subagent_placeholder(args: dict[str, Any], project_root: Path) -> str:
    return "Error: spawn_subagent must be executed through run_agent_turn."


def create_default_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        name="parse_document",
        schema={
            "type": "function",
            "function": {
                "name": "parse_document",
                "description": "Extract readable text from a local document (Markdown, TXT, JSON, CSV, HTML, XML, INI, CFG) in the workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Relative path to the document"},
                        "max_chars": {"type": "integer", "description": "Maximum characters to return"},
                    },
                    "required": ["path"],
                },
            },
        },
        handler=_parse_document_handler,
        tier=PermissionTier.READ_ONLY,
        workspace_types=("git", "general"),
    )
    registry.register(
        name="lan_http_fetch",
        schema={
            "type": "function",
            "function": {
                "name": "lan_http_fetch",
                "description": "Fetch data from a local/LAN HTTP endpoint (e.g., localhost SearXNG or home-lab API). Public internet URLs are blocked.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "description": "Local or private RFC1918/localhost HTTP(S) URL"},
                        "method": {"type": "string", "enum": ["GET", "POST"], "description": "HTTP method (default GET)"},
                        "body": {"description": "Optional request body for POST (JSON object or string)"},
                        "headers": {"type": "object", "description": "Optional HTTP headers"},
                    },
                    "required": ["url"],
                },
            },
        },
        handler=_lan_http_fetch_handler,
        tier=PermissionTier.LAN_NETWORK,
        workspace_types=("git", "general"),
    )
    registry.register(
        name="search_knowledge_base",
        schema={
            "type": "function",
            "function": {
                "name": "search_knowledge_base",
                "description": "Hybrid search across indexed workspace documents (vector RAG) and project memories (FTS5).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search query"},
                        "limit": {"type": "integer", "description": "Maximum hits to return (default 5)"},
                    },
                    "required": ["query"],
                },
            },
        },
        handler=_search_knowledge_base_handler,
        tier=PermissionTier.READ_ONLY,
        workspace_types=("git", "general"),
    )
    registry.register(
        name="spawn_subagent",
        schema={
            "type": "function",
            "function": {
                "name": "spawn_subagent",
                "description": "Delegate a focused read-only research or analysis subtask to an isolated subagent and return its concise summary.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "task": {"type": "string", "description": "Clear read-only research task for the subagent"},
                    },
                    "required": ["task"],
                },
            },
        },
        handler=_spawn_subagent_placeholder,
        tier=PermissionTier.READ_ONLY,
        workspace_types=("git", "general"),
    )
    return registry


tool_registry = create_default_registry()
