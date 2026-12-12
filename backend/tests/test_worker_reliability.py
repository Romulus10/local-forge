import logging
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest

from app import agent, worker
from app.config import settings
from app.db import get_conn, utc_now
from app.main import app


@pytest.mark.asyncio
async def test_worker_executes_in_progress_card_without_flickering(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    proj = tmp_path / "projects" / "demo"
    (proj / "hello.py").write_text("VALUE = 1\n", encoding="utf-8")

    now = utc_now()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at)
            VALUES (1, 'Manual in-progress task', 'Target files: hello.py', 'in_progress', 5, ?, ?)
            """,
            (now, now),
        )
        card_id = cur.lastrowid

    monkeypatch.setattr(settings, "execution_review_passes", 1)

    async def fake_chat(messages, **kwargs):
        return {"choices": [{"message": {"content": "LGTM"}}]}

    monkeypatch.setattr("app.agent.chat_completion", fake_chat)
    monkeypatch.setattr("app.memory.chat_completion", fake_chat)

    events: list[dict[str, Any]] = []

    async def listener(ev: dict[str, Any]) -> None:
        events.append(ev)

    agent.register_listener(listener)
    try:
        worked = await worker._run_worker_iteration()
    finally:
        agent.unregister_listener(listener)

    assert worked is True
    with get_conn() as conn:
        row = conn.execute("SELECT status, run_attempts FROM cards WHERE id = ?", (card_id,)).fetchone()
    assert row["status"] == "reviewing"
    assert row["run_attempts"] == 1

    # Single clean busy=True -> busy=False cycle even across main turn + self-review pass
    status_events = [e["data"]["busy"] for e in events if e["type"] == "agent_status"]
    assert status_events == [True, False]
    assert worker._current_job is None


@pytest.mark.asyncio
async def test_worker_exception_moves_card_to_on_deck_logs_and_clears_on_manual_retry(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    now = utc_now()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at)
            VALUES (1, 'Failing task', '', 'ready', 1, ?, ?)
            """,
            (now, now),
        )
        card_id = cur.lastrowid

    async def boom(job: dict[str, Any]) -> None:
        raise RuntimeError("LLM connection refused")

    monkeypatch.setattr(worker, "_run_job", boom)

    events: list[dict[str, Any]] = []

    async def listener(ev: dict[str, Any]) -> None:
        events.append(ev)

    agent.register_listener(listener)
    caplog.set_level(logging.INFO, logger="app")
    try:
        worked = await worker._run_worker_iteration()
        worked_again = await worker._run_worker_iteration()
    finally:
        agent.unregister_listener(listener)

    assert worked is True
    assert worked_again is False
    assert (card_id, "ready") in worker._failed_cards
    assert worker._current_job is None

    with get_conn() as conn:
        row = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
        inbox = conn.execute("SELECT category, title, body FROM inbox_items WHERE card_id = ?", (card_id,)).fetchall()
    assert row["status"] == "on_deck"
    assert len(inbox) == 1
    assert inbox[0]["category"] == "blocker"
    assert "LLM connection refused" in inbox[0]["body"]

    assert any(e["type"] == "error" and "LLM connection refused" in str(e["data"]) for e in events)
    assert any(e["type"] == "inbox_updated" for e in events)
    assert any("Worker job failed" in rec.message for rec in caplog.records)

    # Manually moving the card back to 'ready' via API clears _failed_cards so it can run again
    client = TestClient(app)
    resp = client.patch(f"/api/cards/{card_id}", json={"status": "ready"})
    assert resp.status_code == 200
    assert (card_id, "ready") not in worker._failed_cards
    next_job = await worker._next_job()
    assert next_job is not None
    assert next_job["card"]["id"] == card_id


@pytest.mark.asyncio
async def test_worker_silent_noop_stall_guard_prevents_spin_loop(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    now = utc_now()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at)
            VALUES (1, 'Stalled triage task', '', 'triage', 1, ?, ?)
            """,
            (now, now),
        )
        card_id = cur.lastrowid

    async def silent_noop(job: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(worker, "_run_job", silent_noop)

    events: list[dict[str, Any]] = []

    async def listener(ev: dict[str, Any]) -> None:
        events.append(ev)

    agent.register_listener(listener)
    caplog.set_level(logging.WARNING, logger="app")
    try:
        worked = await worker._run_worker_iteration()
        worked_again = await worker._run_worker_iteration()
    finally:
        agent.unregister_listener(listener)

    assert worked is True
    assert worked_again is False
    assert (card_id, "triage") in worker._failed_cards

    with get_conn() as conn:
        row = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
        inbox = conn.execute("SELECT category, body FROM inbox_items WHERE card_id = ?", (card_id,)).fetchall()
    assert row["status"] == "on_deck"
    assert len(inbox) == 1
    assert inbox[0]["category"] == "blocker"
    assert "without advancing" in inbox[0]["body"]
    assert any(e["type"] == "error" and "without advancing" in str(e["data"]) for e in events)
    assert any("spin-loop" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_agent_status_ref_counting_and_ws_initial_sync() -> None:
    events: list[dict[str, Any]] = []

    async def listener(ev: dict[str, Any]) -> None:
        events.append(ev)

    agent.register_listener(listener)
    try:
        await agent.acquire_agent_busy(1, 42)
        await agent.acquire_agent_busy(1, None)

        assert agent.get_agent_status() == {"busy": True, "project_id": 1, "card_id": None}
        assert [e["data"]["busy"] for e in events if e["type"] == "agent_status"] == [True]

        # Newly connected WebSocket receives the current busy=True snapshot immediately
        client = TestClient(app)
        with client.websocket_connect("/ws") as ws:
            initial = ws.receive_json()
            assert initial == {"type": "agent_status", "data": {"busy": True, "project_id": 1, "card_id": None}}

        # First release must NOT flip busy to False while one operation is still active
        await agent.release_agent_busy(1, None)
        assert agent.get_agent_status()["busy"] is True
        assert [e["data"]["busy"] for e in events if e["type"] == "agent_status"] == [True]

        # Final release flips busy to False
        await agent.release_agent_busy(1, 42)
        assert agent.get_agent_status() == {"busy": False, "project_id": None, "card_id": None}
        assert [e["data"]["busy"] for e in events if e["type"] == "agent_status"] == [True, False]
    finally:
        agent.unregister_listener(listener)


def test_card_mutations_emit_queue_updated_and_clear_failed_cards() -> None:
    events: list[dict[str, Any]] = []

    async def listener(ev: dict[str, Any]) -> None:
        events.append(ev)

    agent.register_listener(listener)
    client = TestClient(app)
    try:
        c = client.post("/api/projects/1/cards", json={"title": "Queued card", "status": "ready"}).json()
        worker._failed_cards.add((c["id"], "ready"))
        client.patch(f"/api/cards/{c['id']}", json={"status": "in_progress"})
        assert (c["id"], "ready") not in worker._failed_cards
        client.delete(f"/api/cards/{c['id']}")
    finally:
        agent.unregister_listener(listener)

    queue_events = [e for e in events if e["type"] == "queue_updated"]
    assert len(queue_events) >= 3
