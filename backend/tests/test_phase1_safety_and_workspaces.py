import asyncio
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import agent, git_ops
from app.config import settings
from app.db import get_conn, get_project_workspace_type, init_db
from app.main import app
from app.permissions import (
    ApprovalManager,
    PermissionTier,
    approval_manager,
    get_approval_policy,
    get_tool_tier,
    requires_approval,
    sanitized_subprocess_env,
    set_approval_policy,
)
from app.tools import execute_tool


def test_sanitized_subprocess_env_strips_secrets() -> None:
    env = {
        "PATH": "/usr/bin",
        "HOME": "/home/user",
        "OPENAI_API_KEY": "sk-secret",
        "GIT_HTTPS_TOKEN": "ghp_secret",
        "DB_PASSWORD": "pw",
        "APP_SECRET": "sec",
        "SSH_PRIVATE_KEY": "key",
        "CLOUD_CREDENTIAL_FILE": "/creds",
    }
    cleaned = sanitized_subprocess_env(env)
    assert cleaned["PATH"] == "/usr/bin"
    assert cleaned["HOME"] == "/home/user"
    for k in (
        "OPENAI_API_KEY",
        "GIT_HTTPS_TOKEN",
        "DB_PASSWORD",
        "APP_SECRET",
        "SSH_PRIVATE_KEY",
        "CLOUD_CREDENTIAL_FILE",
    ):
        assert k not in cleaned


def test_run_command_does_not_leak_sensitive_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_SECRET_API_KEY", "super-secret-value")
    # Note: execute_tool takes (project_root, name, args)
    out = execute_tool(
        tmp_path,
        "run_command",
        {"command": "python3 -c \"import os; print('VAL=' + os.environ.get('TEST_SECRET_API_KEY', 'NONE'))\""},
    )
    assert out.startswith("exit=0")
    assert "VAL=NONE" in out
    assert "super-secret-value" not in out


def test_run_command_blocks_local_forge_db_access(tmp_path: Path) -> None:
    out = execute_tool(tmp_path, "run_command", {"command": f"cat {settings.db_path}"})
    assert "blocked" in out.lower()
    out2 = execute_tool(tmp_path, "run_command", {"command": "strings /app/data/local_forge.db"})
    assert "blocked" in out2.lower()


def test_permission_tiers_and_policies() -> None:
    assert get_tool_tier("read_file") == PermissionTier.READ_ONLY
    assert get_tool_tier("write_file") == PermissionTier.WORKSPACE_WRITE
    assert get_tool_tier("run_command") == PermissionTier.SYSTEM_EXEC
    assert get_tool_tier("lan_http_fetch") == PermissionTier.LAN_NETWORK
    assert get_tool_tier("unknown_custom_tool") == PermissionTier.SYSTEM_EXEC

    assert get_approval_policy() == "off"
    assert requires_approval("run_command", is_interactive=True) is False

    set_approval_policy("interactive_only")
    assert requires_approval("read_file", is_interactive=True) is False
    assert requires_approval("run_command", is_interactive=True) is True
    assert requires_approval("run_command", is_interactive=False) is False
    assert requires_approval("lan_http_fetch", is_interactive=True) is True

    set_approval_policy("always")
    assert requires_approval("run_command", is_interactive=False) is True
    assert requires_approval("write_file", is_interactive=True) is False


@pytest.mark.asyncio
async def test_approval_manager_approve_deny_and_timeout() -> None:
    mgr = ApprovalManager()
    events: list[dict] = []

    async def broadcast(ev: dict) -> None:
        events.append(ev)

    async def approve_soon() -> None:
        await asyncio.sleep(0.02)
        pending = mgr.list_pending()
        assert len(pending) == 1
        assert pending[0]["tool_name"] == "run_command"
        assert mgr.resolve(pending[0]["approval_id"], True) is True

    task = asyncio.create_task(approve_soon())
    approved = await mgr.request_approval(
        "run_command",
        {"command": "echo ok"},
        PermissionTier.SYSTEM_EXEC,
        broadcaster=broadcast,
        timeout_seconds=2.0,
    )
    await task
    assert approved is True
    assert len(events) == 2
    assert events[0]["type"] == "approval_requested"
    assert "approval_id" in events[0]["data"]
    assert events[1]["type"] == "approval_resolved"
    assert events[1]["data"]["approved"] is True
    assert mgr.list_pending() == []

    # Timeout defaults to False and emits approval_resolved
    timed_out = await mgr.request_approval(
        "run_command",
        {"command": "echo hi"},
        PermissionTier.SYSTEM_EXEC,
        broadcaster=broadcast,
        timeout_seconds=0.02,
    )
    assert timed_out is False
    assert events[-1]["type"] == "approval_resolved"
    assert events[-1]["data"]["approved"] is False


def test_approvals_and_permissions_rest_endpoints() -> None:
    client = TestClient(app)
    resp = client.get("/api/approvals")
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)

    missing = client.post("/api/approvals/nonexistent-id", json={"approved": True})
    assert missing.status_code == 404

    perms = client.get("/api/settings/permissions")
    assert perms.status_code == 200
    assert perms.json()["approval_policy"] == "off"

    updated = client.put("/api/settings/permissions", json={"approval_policy": "interactive_only"})
    assert updated.status_code == 200
    assert updated.json()["approval_policy"] == "interactive_only"

    bad = client.put("/api/settings/permissions", json={"approval_policy": "bogus"})
    assert bad.status_code == 400


def test_legacy_db_migration_adds_workspace_type_and_attachments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    legacy_data = tmp_path / "legacy_data"
    legacy_data.mkdir()
    db_file = legacy_data / "local_forge.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            path TEXT NOT NULL,
            description TEXT DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            card_id INTEGER,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            tool_calls_json TEXT,
            created_at TEXT NOT NULL
        );
        INSERT INTO projects (name, path, description, created_at) VALUES ('old', '/tmp/old', '', '2025-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(settings, "data_dir", legacy_data)
    init_db()

    with get_conn() as c:
        proj_cols = [r["name"] for r in c.execute("PRAGMA table_info(projects)").fetchall()]
        msg_cols = [r["name"] for r in c.execute("PRAGMA table_info(messages)").fetchall()]
        assert "workspace_type" in proj_cols
        assert "attachments_json" in msg_cols
        row = c.execute("SELECT workspace_type FROM projects WHERE name = 'old'").fetchone()
        assert row["workspace_type"] == "git"


@pytest.mark.asyncio
async def test_hitl_approval_gate_in_run_agent_turn_approve_and_deny() -> None:
    set_approval_policy("interactive_only")
    events: list[dict] = []

    async def listener(ev: dict) -> None:
        events.append(ev)

    agent.register_listener(listener)
    try:
        # First turn: deny
        calls_deny = [
            {
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "tc1",
                            "function": {"name": "run_command", "arguments": '{"command": "echo SECRET_RUN"}'},
                        }],
                    }
                }]
            },
            {"choices": [{"message": {"content": "Okay, denied."}}]},
        ]
        idx = 0

        async def mock_llm_deny(*args, **kwargs):
            nonlocal idx
            r = calls_deny[idx]
            idx += 1
            return r

        async def deny_when_requested():
            for _ in range(50):
                pending = approval_manager.list_pending()
                if pending:
                    approval_manager.resolve(pending[0]["approval_id"], False)
                    return
                await asyncio.sleep(0.01)

        with patch("app.agent.chat_completion", side_effect=mock_llm_deny):
            denier = asyncio.create_task(deny_when_requested())
            transcript = await agent.run_agent_turn(1, None, "Run echo command")
            await denier

        assert "denied by user" in transcript.lower()
        assert "SECRET_RUN" not in transcript or "echo SECRET_RUN" in transcript
        assert any(e["type"] == "approval_requested" for e in events)
        assert any(e["type"] == "approval_resolved" and e["data"]["approved"] is False for e in events)

        # Second turn: approve
        calls_allow = [
            {
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "tc2",
                            "function": {"name": "run_command", "arguments": '{"command": "echo APPROVED_EXEC_OK"}'},
                        }],
                    }
                }]
            },
            {"choices": [{"message": {"content": "Done."}}]},
        ]
        idx = 0

        async def mock_llm_allow(*args, **kwargs):
            nonlocal idx
            r = calls_allow[idx]
            idx += 1
            return r

        async def approve_when_requested():
            for _ in range(50):
                pending = approval_manager.list_pending()
                if pending:
                    approval_manager.resolve(pending[0]["approval_id"], True)
                    return
                await asyncio.sleep(0.01)

        with patch("app.agent.chat_completion", side_effect=mock_llm_allow):
            approver = asyncio.create_task(approve_when_requested())
            transcript2 = await agent.run_agent_turn(1, None, "Run echo again")
            await approver

        assert "APPROVED_EXEC_OK" in transcript2
        assert any(e["type"] == "approval_resolved" and e["data"]["approved"] is True for e in events)
    finally:
        agent.unregister_listener(listener)


@pytest.mark.asyncio
async def test_general_workspace_end_to_end_without_git(tmp_path: Path) -> None:
    client = TestClient(app)
    resp = client.post(
        "/api/projects",
        json={"name": "General Notes", "description": "Non-git docs", "workspace_type": "general"},
    )
    assert resp.status_code == 200
    proj = resp.json()
    pid = proj["id"]
    assert proj["workspace_type"] == "general"
    assert get_project_workspace_type(pid) == "general"

    card_resp = client.post(
        f"/api/projects/{pid}/cards",
        json={"title": "Organize notes", "description": "Summarize notes.md", "status": "ready"},
    )
    assert card_resp.status_code == 200
    card = card_resp.json()
    cid = card["id"]

    # Should resolve directly to project path with no git worktree created
    ws_path = git_ops.resolve_card_workspace(pid, cid)
    assert ws_path == Path(proj["path"]).resolve()
    assert not (ws_path / ".git").exists()

    diff = git_ops.inspect_card_diff(cid)
    assert diff["is_git"] is False
    assert diff["editable"] is True

    async def fake_llm(*args, **kwargs):
        return {"choices": [{"message": {"content": "Notes organized cleanly."}}]}

    with patch("app.agent.chat_completion", side_effect=fake_llm), patch(
        "app.agent.reflect_and_learn", return_value=None
    ):
        await agent.execute_kanban_card(card)

    with get_conn() as conn:
        c_row = conn.execute("SELECT status FROM cards WHERE id = ?", (cid,)).fetchone()
        assert c_row["status"] == "reviewing"
        # Move to shipping and verify general ship succeeds without git
        conn.execute("UPDATE cards SET status = 'shipping' WHERE id = ?", (cid,))
        ship_card = dict(conn.execute("SELECT * FROM cards WHERE id = ?", (cid,)).fetchone())

    await agent.ship_kanban_card(ship_card)
    with get_conn() as conn:
        done_row = conn.execute("SELECT status FROM cards WHERE id = ?", (cid,)).fetchone()
        assert done_row["status"] == "done"
        comment = conn.execute("SELECT body FROM card_comments WHERE card_id = ?", (cid,)).fetchone()
        assert "no Git push required" in comment["body"]
