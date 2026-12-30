import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app import agent
from app.main import app
from app.mcp_client import MCPClientManager, MCPClientSession, MCPServerConfig, mcp_manager
from app.permissions import PermissionTier
from app.tool_registry import ToolRegistry, is_lan_or_local_url, tool_registry


@pytest.mark.asyncio
async def test_tool_registry_parse_document(tmp_path: Path) -> None:
    (tmp_path / "notes.md").write_text("# Hello\nLocal-first notes.", encoding="utf-8")
    (tmp_path / "data.csv").write_text("name,role\nAlice,Engineer\nBob,Designer\n", encoding="utf-8")
    (tmp_path / "cfg.json").write_text('{"offline": true}', encoding="utf-8")
    (tmp_path / "page.html").write_text("<h1>Offline</h1>", encoding="utf-8")

    md_out = await tool_registry.execute(tmp_path, "parse_document", {"path": "notes.md"})
    assert "Local-first notes." in md_out

    csv_out = await tool_registry.execute(tmp_path, "parse_document", {"path": "data.csv"})
    assert "Alice | Engineer" in csv_out

    json_out = await tool_registry.execute(tmp_path, "parse_document", {"path": "cfg.json"})
    assert '"offline": true' in json_out

    html_out = await tool_registry.execute(tmp_path, "parse_document", {"path": "page.html"})
    assert "<h1>Offline</h1>" in html_out


@pytest.mark.asyncio
async def test_tool_registry_builtin_fallback_arg_order(tmp_path: Path) -> None:
    (tmp_path / "hello.txt").write_text("world", encoding="utf-8")
    listed = await tool_registry.execute(tmp_path, "list_files", {"path": "."})
    assert "hello.txt" in listed

    cmd_out = await tool_registry.execute(tmp_path, "run_command", {"command": "echo REGISTRY_OK"})
    assert cmd_out.startswith("exit=0")
    assert "REGISTRY_OK" in cmd_out


def test_tool_registry_workspace_filtering() -> None:
    reg = ToolRegistry()
    reg.register(
        "git_only_tool",
        {"type": "function", "function": {"name": "git_only_tool", "parameters": {"type": "object", "properties": {}}}},
        lambda args, root: "ok",
        tier=PermissionTier.READ_ONLY,
        workspace_types=("git",),
    )
    git_names = {d["function"]["name"] for d in reg.list_definitions("git")}
    gen_names = {d["function"]["name"] for d in reg.list_definitions("general")}
    assert "git_only_tool" in git_names
    assert "git_only_tool" not in gen_names


def test_is_lan_or_local_url() -> None:
    assert is_lan_or_local_url("http://localhost:8080/v1") is True
    assert is_lan_or_local_url("http://127.0.0.1:8888/search") is True
    assert is_lan_or_local_url("http://192.168.1.50:3000/api") is True
    assert is_lan_or_local_url("https://api.openai.com/v1") is False
    assert is_lan_or_local_url("https://8.8.8.8/dns") is False
    assert is_lan_or_local_url("ftp://localhost/file") is False


@pytest.mark.asyncio
async def test_lan_http_fetch_blocks_public_and_allows_lan(tmp_path: Path) -> None:
    blocked = await tool_registry.execute(
        tmp_path, "lan_http_fetch", {"url": "https://example.com/secret"}
    )
    assert "Blocked" in blocked

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.text = '{"results": ["local hit"]}'

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = None
    mock_client.get.return_value = mock_resp

    with patch("app.tool_registry.httpx.AsyncClient", return_value=mock_client):
        ok = await tool_registry.execute(
            tmp_path, "lan_http_fetch", {"url": "http://192.168.1.10:8888/search?q=test"}
        )
    assert "HTTP 200" in ok
    assert "local hit" in ok


@pytest.mark.asyncio
async def test_mcp_client_handles_notifications_and_initialized_handshake(tmp_path: Path) -> None:
    marker_file = tmp_path / "initialized.flag"
    server_script = tmp_path / "mock_mcp.py"
    server_script.write_text(
        f"""
import json, sys
for line in sys.stdin:
    req = json.loads(line)
    method = req.get("method")
    rid = req.get("id")
    if method == "notifications/initialized":
        open({str(marker_file)!r}, "w").write("yes")
        continue
    # Emit an unsolicited server notification before replying
    sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "notifications/message", "params": {{"log": "noise"}}}}) + "\\n")
    sys.stdout.flush()
    if method == "initialize":
        res = {{"protocolVersion": "2024-11-05", "capabilities": {{}}}}
    elif method == "tools/list":
        res = {{"tools": [{{"name": "echo_msg", "description": "Echo tool", "inputSchema": {{"type": "object", "properties": {{"msg": {{"type": "string"}}}}}}}}]}}
    elif method == "tools/call":
        msg = req["params"]["arguments"].get("msg", "")
        res = {{"content": [{{"type": "text", "text": f"pong:{{msg}}"}}]}}
    else:
        res = {{}}
    sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": res}}) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )
    session = MCPClientSession(MCPServerConfig(name="my_srv", command=sys.executable, args=[str(server_script)]))
    await session.start()
    try:
        tools = await session.list_tools()
        assert len(tools) == 1
        assert tools[0]["function"]["name"] == "mcp_my_srv_echo_msg"
        out = await session.call_tool("echo_msg", {"msg": "hello"})
        assert out == "pong:hello"
        assert marker_file.read_text() == "yes"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_mcp_crud_and_agent_turn_routing(tmp_path: Path) -> None:
    server_script = tmp_path / "srv.py"
    server_script.write_text(
        """
import json, sys
for line in sys.stdin:
    req = json.loads(line)
    method = req.get("method")
    rid = req.get("id")
    if method == "notifications/initialized":
        continue
    if method == "initialize":
        res = {"protocolVersion": "2024-11-05", "capabilities": {}}
    elif method == "tools/list":
        res = {"tools": [{"name": "get_note", "description": "Note", "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}}}]}
    elif method == "tools/call":
        res = {"content": [{"type": "text", "text": "MCP_NOTE_" + req["params"]["arguments"].get("id", "")}]}
    else:
        res = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )
    client = TestClient(app)
    created = client.post(
        "/api/mcp/servers",
        json={"name": "local_notes", "command": sys.executable, "args": [str(server_script)]},
    )
    assert created.status_code == 200
    srv_id = created.json()["id"]
    assert "local_notes" in mcp_manager.list_servers()

    tools_resp = client.get("/api/tools?workspace_type=general")
    assert tools_resp.status_code == 200
    assert any(t["name"] == "mcp:local_notes" for t in tools_resp.json())

    # Route through run_agent_turn
    calls = [
        {
            "choices": [{
                "message": {
                    "content": "",
                    "tool_calls": [{
                        "id": "m1",
                        "function": {"name": "mcp_local_notes_get_note", "arguments": '{"id": "42"}'},
                    }],
                }
            }]
        },
        {"choices": [{"message": {"content": "Got MCP note."}}]},
    ]
    idx = 0

    async def fake_llm(*args, **kwargs):
        nonlocal idx
        tool_names = [t["function"]["name"] for t in kwargs.get("tools") or []]
        assert "mcp_local_notes_get_note" in tool_names
        r = calls[idx]
        idx += 1
        return r

    try:
        with patch("app.agent.chat_completion", side_effect=fake_llm):
            transcript = await agent.run_agent_turn(1, None, "Fetch note 42")
        assert "MCP_NOTE_42" in transcript
    finally:
        await mcp_manager.close_all()

    toggled = client.post(f"/api/mcp/servers/{srv_id}/toggle")
    assert toggled.status_code == 200
    assert toggled.json()["enabled"] is False
    assert "local_notes" not in mcp_manager.list_servers()

    deleted = client.delete(f"/api/mcp/servers/{srv_id}")
    assert deleted.status_code == 200
    assert client.get("/api/mcp/servers").json() == []
