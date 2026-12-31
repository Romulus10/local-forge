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
async def test_pausing_ready_execution_leaves_triage_available() -> None:
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at)
            VALUES (1, 'Ready task', '', 'ready', 10, ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at)
            VALUES (1, 'Triage task', '', 'triage', 0, ?, ?)
            """,
            (now, now),
        )

    worker.set_execution_enabled(False)
    assert worker.is_execution_enabled() is False
    next_job = await worker._next_job()
    assert next_job is not None
    assert next_job["stage"] == "triage"

    worker.set_execution_enabled(True)
    next_job = await worker._next_job()
    assert next_job is not None
    assert next_job["stage"] == "ready"


@pytest.mark.asyncio
async def test_worker_executes_in_progress_card_without_flickering(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    proj = tmp_path / "projects" / "demo"
    (proj / "hello.py").write_text("VALUE = 1\n", encoding="utf-8")
    if (proj / ".git").exists():
        import subprocess
        subprocess.run(["git", "add", "-A"], cwd=proj, check=True)
        subprocess.run(["git", "commit", "-m", "add hello"], cwd=proj, check=True)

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

    turn_count = 0

    async def fake_chat(messages, **kwargs):
        nonlocal turn_count
        if turn_count == 0:
            turn_count += 1
            return {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "function": {
                                        "name": "replace_in_file",
                                        "arguments": '{"path": "hello.py", "old_text": "VALUE = 1", "new_text": "VALUE = 2"}',
                                    },
                                }
                            ],
                        }
                    }
                ]
            }
        turn_count += 1
        return {"choices": [{"message": {"content": '{"passed": true, "summary": "LGTM", "issues": []}'}}]}

    monkeypatch.setattr("app.agent.chat_completion", fake_chat)
    monkeypatch.setattr("app.memory.chat_completion", fake_chat)
    monkeypatch.setattr("app.agent.auto_commit_subtask", lambda cid, title: "deadbeef")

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
async def test_worker_exception_keeps_card_in_stage_with_backoff_and_clears_on_edit(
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

    clock = [1000.0]
    monkeypatch.setattr(worker, "_now_monotonic", lambda: clock[0])

    async def boom_after_in_progress(job: dict[str, Any]) -> None:
        # Simulate execute_kanban_card transitioning ready -> in_progress before crashing
        with get_conn() as conn:
            conn.execute("UPDATE cards SET status = 'in_progress' WHERE id = ?", (job["card"]["id"],))
        raise RuntimeError("LLM connection refused")

    monkeypatch.setattr(worker, "_run_job", boom_after_in_progress)

    events: list[dict[str, Any]] = []

    async def listener(ev: dict[str, Any]) -> None:
        events.append(ev)

    agent.register_listener(listener)
    caplog.set_level(logging.INFO, logger="app")
    try:
        worked = await worker._run_worker_iteration()
        # During the 30s backoff window, the card is skipped so it does not spin-loop
        worked_again = await worker._run_worker_iteration()
    finally:
        agent.unregister_listener(listener)

    assert worked is True
    assert worked_again is False
    assert (card_id, "ready") in worker._retry_state
    assert worker._retry_state[(card_id, "ready")]["retry_count"] == 1
    assert worker._current_job is None

    with get_conn() as conn:
        row = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
        inbox = conn.execute("SELECT category, title, body FROM inbox_items WHERE card_id = ?", (card_id,)).fetchall()
    # Returned to 'ready' (not bumped to 'on_deck' and not stuck in 'in_progress')
    assert row["status"] == "ready"
    assert len(inbox) == 1
    assert inbox[0]["category"] == "blocker"
    assert "Kept in Ready" in inbox[0]["body"]
    assert "attempt #1; retrying in 30s" in inbox[0]["body"]
    assert "LLM connection refused" in inbox[0]["body"]

    q = worker.get_work_queue()
    assert len(q["pending"]) == 1
    assert q["pending"][0]["card_id"] == card_id
    assert q["pending"][0]["retry_count"] == 1
    assert q["pending"][0]["retry_in_seconds"] == 30
    assert q["pending"][0]["retry_after"] is not None

    assert any(e["type"] == "error" and "LLM connection refused" in str(e["data"]) for e in events)
    assert any(e["type"] == "inbox_updated" for e in events)
    assert any("Worker job failed" in rec.message for rec in caplog.records)

    # Editing the card via API (even without changing status) clears backoff so it can run immediately
    client = TestClient(app)
    resp = client.patch(f"/api/cards/{card_id}", json={"description": "Clarified details"})
    assert resp.status_code == 200
    assert (card_id, "ready") not in worker._retry_state
    next_job = await worker._next_job()
    assert next_job is not None
    assert next_job["card"]["id"] == card_id


@pytest.mark.asyncio
async def test_dirty_worktree_failure_pauses_for_review_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = utc_now()
    with get_conn() as conn:
        card_id = conn.execute(
            """
            INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at)
            VALUES (1, 'Dirty branch task', '', 'ready', 1, ?, ?)
            """,
            (now, now),
        ).lastrowid

    async def dirty_branch_checkout(job: dict[str, Any]) -> None:
        with get_conn() as conn:
            conn.execute("UPDATE cards SET status = 'in_progress' WHERE id = ?", (job["card"]["id"],))
        raise worker.DirtyWorktreeError(
            "Repository has uncommitted changes on 'main'. Commit or discard them before starting this task."
        )

    monkeypatch.setattr(worker, "_run_job", dirty_branch_checkout)
    events: list[dict[str, Any]] = []

    async def listener(ev: dict[str, Any]) -> None:
        events.append(ev)

    agent.register_listener(listener)
    try:
        worked = await worker._run_worker_iteration()
        next_job = await worker._next_job()
    finally:
        agent.unregister_listener(listener)

    assert worked is True
    assert next_job is None
    assert not any(key[0] == card_id for key in worker._retry_state)
    with get_conn() as conn:
        row = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
        inbox = conn.execute("SELECT category, body FROM inbox_items WHERE card_id = ?", (card_id,)).fetchone()
    assert row["status"] == "on_deck"
    assert inbox["category"] == "blocker"
    assert "Existing files and Git state were left untouched" in inbox["body"]
    assert "move this card to Ready to resume" in inbox["body"]
    assert any(e["type"] == "card_updated" and e["data"].get("status") == "on_deck" for e in events)


@pytest.mark.asyncio
async def test_dirty_worktree_during_ship_returns_to_reviewing_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = utc_now()
    with get_conn() as conn:
        card_id = conn.execute(
            """
            INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at)
            VALUES (1, 'Dirty ship task', '', 'shipping', 1, ?, ?)
            """,
            (now, now),
        ).lastrowid

    async def dirty_ship_checkout(job: dict[str, Any]) -> None:
        raise worker.DirtyWorktreeError("Repository has uncommitted changes on 'master'.")

    monkeypatch.setattr(worker, "_run_job", dirty_ship_checkout)
    assert await worker._run_worker_iteration() is True
    assert await worker._next_job() is None

    with get_conn() as conn:
        row = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
        inbox = conn.execute("SELECT category, body FROM inbox_items WHERE card_id = ?", (card_id,)).fetchone()
    assert row["status"] == "reviewing"
    assert inbox["category"] == "blocker"
    assert "Moved to Reviewing" in inbox["body"]
    assert "approve Ship again" in inbox["body"]
    assert not any(key[0] == card_id for key in worker._retry_state)


@pytest.mark.asyncio
async def test_shipping_subtask_is_dispatched() -> None:
    now = utc_now()
    with get_conn() as conn:
        parent_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (1, 'Parent', '', 'reviewing', 0, ?, ?)",
            (now, now),
        ).lastrowid
        child_id = conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, priority, created_at, updated_at) VALUES (1, ?, 'Subtask', '', 'shipping', 0, ?, ?)",
            (parent_id, now, now),
        ).lastrowid

    job = await worker._next_job()
    assert job is not None
    assert job["card"]["id"] == child_id
    with get_conn() as conn:
        child_status = conn.execute("SELECT status FROM cards WHERE id = ?", (child_id,)).fetchone()["status"]
    assert child_status == "shipping"


@pytest.mark.asyncio
async def test_triage_and_breakdown_failures_stay_in_column_instead_of_on_deck(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    now = utc_now()
    with get_conn() as conn:
        triage_id = conn.execute(
            """
            INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at)
            VALUES (1, 'Stalled triage task', '', 'triage', 2, ?, ?)
            """,
            (now, now),
        ).lastrowid
        breakdown_id = conn.execute(
            """
            INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at)
            VALUES (1, 'Failing breakdown task', '', 'breakdown', 1, ?, ?)
            """,
            (now, now),
        ).lastrowid

    clock = [500.0]
    monkeypatch.setattr(worker, "_now_monotonic", lambda: clock[0])

    async def fail_or_noop(job: dict[str, Any]) -> None:
        if job["stage"] == "triage":
            return None  # silent no-op stall
        raise RuntimeError("Breakdown JSON parse error")

    monkeypatch.setattr(worker, "_run_job", fail_or_noop)

    events: list[dict[str, Any]] = []

    async def listener(ev: dict[str, Any]) -> None:
        events.append(ev)

    agent.register_listener(listener)
    caplog.set_level(logging.WARNING, logger="app")
    try:
        # 1st iteration runs higher-priority triage card (stalls)
        assert await worker._run_worker_iteration() is True
        # 2nd iteration skips cooling-down triage card and picks breakdown card (raises)
        assert await worker._run_worker_iteration() is True
        # 3rd iteration: both are cooling down -> idle (no spin-loop)
        assert await worker._run_worker_iteration() is False
    finally:
        agent.unregister_listener(listener)

    with get_conn() as conn:
        triage_status = conn.execute("SELECT status FROM cards WHERE id = ?", (triage_id,)).fetchone()["status"]
        breakdown_status = conn.execute("SELECT status FROM cards WHERE id = ?", (breakdown_id,)).fetchone()["status"]
        triage_inbox = conn.execute("SELECT category, body FROM inbox_items WHERE card_id = ?", (triage_id,)).fetchall()
        breakdown_inbox = conn.execute("SELECT category, body FROM inbox_items WHERE card_id = ?", (breakdown_id,)).fetchall()

    assert triage_status == "triage"
    assert breakdown_status == "breakdown"
    assert (triage_id, "triage") in worker._retry_state
    assert (breakdown_id, "breakdown") in worker._retry_state
    assert len(triage_inbox) == 1
    assert "Kept in Triage" in triage_inbox[0]["body"]
    assert "without advancing" in triage_inbox[0]["body"]
    assert len(breakdown_inbox) == 1
    assert "Kept in Breakdown" in breakdown_inbox[0]["body"]
    assert "Breakdown JSON parse error" in breakdown_inbox[0]["body"]
    assert any(e["type"] == "error" and "without advancing" in str(e["data"]) for e in events)
    assert any("spin-loop" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_failed_card_requeues_to_end_of_own_priority_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = utc_now()
    with get_conn() as conn:
        high_a = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (1, 'High A', '', 'triage', 3, ?, ?)",
            (now, now),
        ).lastrowid
        high_b = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (1, 'High B', '', 'triage', 3, ?, ?)",
            (now, now),
        ).lastrowid
        normal_c = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (1, 'Normal C', '', 'triage', 0, ?, ?)",
            (now, now),
        ).lastrowid

    clock = [100.0]
    monkeypatch.setattr(worker, "_now_monotonic", lambda: clock[0])

    ran: list[int] = []

    async def run_job(job: dict[str, Any]) -> None:
        cid = job["card"]["id"]
        ran.append(cid)
        if cid == high_a and ran.count(high_a) == 1:
            raise RuntimeError("transient LLM timeout")
        next_status = "breakdown" if job["stage"] == "triage" else "on_deck"
        with get_conn() as conn:
            conn.execute("UPDATE cards SET status = ? WHERE id = ?", (next_status, cid))

    monkeypatch.setattr(worker, "_run_job", run_job)

    # Iteration 1 (t=100): High A runs and fails -> cools down until t=130, moves to back of High tier
    assert await worker._run_worker_iteration() is True
    assert ran == [high_a]

    # Queue now shows ready cards (High B, Normal C) ahead of cooling-down High A
    q_during_cooldown = worker.get_work_queue()
    assert [p["card_id"] for p in q_during_cooldown["pending"]] == [high_b, normal_c, high_a]

    # Iteration 2 & 3 (t=105): High B runs triage -> breakdown -> on_deck while High A is cooling down
    clock[0] = 105.0
    assert await worker._run_worker_iteration() is True  # High B triage -> breakdown
    assert await worker._run_worker_iteration() is True  # High B breakdown -> on_deck
    assert ran == [high_a, high_b, high_b]

    # Add a fresh High D, then advance clock past High A's 30s backoff (t=135)
    with get_conn() as conn:
        high_d = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (1, 'High D', '', 'triage', 3, ?, ?)",
            (now, now),
        ).lastrowid

    clock[0] = 135.0
    # Once backoff expires: fresh High D runs BEFORE retried High A, and retried High A runs BEFORE Normal C!
    q_after_cooldown = worker.get_work_queue()
    assert [p["card_id"] for p in q_after_cooldown["pending"]] == [high_d, high_a, normal_c]

    next_1 = await worker._next_job()
    assert next_1 is not None and next_1["card"]["id"] == high_d
    assert await worker._run_worker_iteration() is True  # High D triage -> breakdown
    assert await worker._run_worker_iteration() is True  # High D breakdown -> on_deck

    # Now High A (High priority, retried) runs ahead of Normal C
    next_2 = await worker._next_job()
    assert next_2 is not None and next_2["card"]["id"] == high_a
    assert await worker._run_worker_iteration() is True  # High A succeeds and advances to breakdown
    # Advancing clears High A's retry state so it starts fresh in breakdown
    assert (high_a, "triage") not in worker._retry_state
    assert (high_a, "breakdown") not in worker._retry_state


@pytest.mark.asyncio
async def test_exponential_backoff_caps_at_120s_and_deduplicates_inbox_blocker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = utc_now()
    with get_conn() as conn:
        card_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (1, 'Flaky triage', '', 'triage', 0, ?, ?)",
            (now, now),
        ).lastrowid

    clock = [1000.0]
    monkeypatch.setattr(worker, "_now_monotonic", lambda: clock[0])

    attempt_num = 0

    async def always_fail(job: dict[str, Any]) -> None:
        nonlocal attempt_num
        attempt_num += 1
        raise RuntimeError(f"LLM error #{attempt_num}")

    monkeypatch.setattr(worker, "_run_job", always_fail)

    expected_backoffs = [30.0, 60.0, 120.0, 120.0]
    for idx, expected in enumerate(expected_backoffs, start=1):
        assert await worker._run_worker_iteration() is True
        state = worker._retry_state[(card_id, "triage")]
        assert state["retry_count"] == idx
        assert state["backoff_seconds"] == expected

        # Just before backoff expires -> still skipped
        clock[0] += expected - 1.0
        assert await worker._next_job() is None

        # Mark inbox item read to verify the next retry updates it in place and marks it unread again
        with get_conn() as conn:
            items = conn.execute("SELECT id, body, is_read FROM inbox_items WHERE card_id = ?", (card_id,)).fetchall()
            assert len(items) == 1
            assert f"attempt #{idx}; retrying in {int(expected)}s" in items[0]["body"]
            assert f"LLM error #{idx}" in items[0]["body"]
            assert items[0]["is_read"] == 0
            conn.execute("UPDATE inbox_items SET is_read = 1 WHERE id = ?", (items[0]["id"],))

        # Advance past backoff
        clock[0] += 2.0

    # If the user archives the blocker, the next failure creates a fresh Inbox item
    with get_conn() as conn:
        conn.execute("UPDATE inbox_items SET archived = 1 WHERE card_id = ?", (card_id,))

    assert await worker._run_worker_iteration() is True
    with get_conn() as conn:
        all_items = conn.execute("SELECT id, archived, body FROM inbox_items WHERE card_id = ? ORDER BY id ASC", (card_id,)).fetchall()
    assert len(all_items) == 2
    assert all_items[0]["archived"] == 1
    assert all_items[1]["archived"] == 0
    assert "attempt #5; retrying in 120s" in all_items[1]["body"]


@pytest.mark.asyncio
async def test_manually_moved_card_not_requeued_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = utc_now()
    with get_conn() as conn:
        card_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (1, 'Moved mid-run', '', 'triage', 1, ?, ?)",
            (now, now),
        ).lastrowid

    async def move_then_fail(job: dict[str, Any]) -> None:
        with get_conn() as conn:
            conn.execute("UPDATE cards SET status = 'backlog' WHERE id = ?", (job["card"]["id"],))
        raise RuntimeError("cancelled after move")

    monkeypatch.setattr(worker, "_run_job", move_then_fail)

    assert await worker._run_worker_iteration() is True
    with get_conn() as conn:
        status = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()["status"]
        inbox = conn.execute("SELECT id FROM inbox_items WHERE card_id = ?", (card_id,)).fetchall()
    assert status == "backlog"
    assert (card_id, "triage") not in worker._retry_state
    assert len(inbox) == 0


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


def test_card_mutations_emit_queue_updated_and_clear_retry_state() -> None:
    events: list[dict[str, Any]] = []

    async def listener(ev: dict[str, Any]) -> None:
        events.append(ev)

    agent.register_listener(listener)
    client = TestClient(app)
    try:
        c = client.post("/api/projects/1/cards", json={"title": "Queued card", "status": "ready"}).json()
        worker._retry_state[(c["id"], "ready")] = {
            "retry_count": 1,
            "retry_order": 1,
            "retry_after_mono": worker._now_monotonic() + 30.0,
            "retry_after": utc_now(),
            "backoff_seconds": 30.0,
            "last_error": "boom",
            "inbox_item_id": None,
        }
        client.patch(f"/api/cards/{c['id']}", json={"title": "Edited title"})
        assert (c["id"], "ready") not in worker._retry_state
        client.delete(f"/api/cards/{c['id']}")
    finally:
        agent.unregister_listener(listener)

    queue_events = [e for e in events if e["type"] == "queue_updated"]
    assert len(queue_events) >= 3


@pytest.mark.asyncio
async def test_worker_holds_queued_cards_until_llm_ready_without_failures_or_blockers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import llm

    now = utc_now()
    with get_conn() as conn:
        triage_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (1, 'Queued triage', '', 'triage', 2, ?, ?)",
            (now, now),
        ).lastrowid
        ready_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (1, 'Queued execution', '', 'ready', 1, ?, ?)",
            (now, now),
        ).lastrowid

    llm.reset_llm_state("starting")

    ran: list[int] = []

    async def fake_run_job(job: dict[str, Any]) -> None:
        cid = job["card"]["id"]
        ran.append(cid)
        next_status = "breakdown" if job["stage"] == "triage" else "reviewing"
        with get_conn() as conn:
            conn.execute("UPDATE cards SET status = ? WHERE id = ?", (next_status, cid))

    monkeypatch.setattr(worker, "_run_job", fake_run_job)

    events: list[dict[str, Any]] = []

    async def listener(ev: dict[str, Any]) -> None:
        events.append(ev)

    agent.register_listener(listener)
    try:
        # While LLM is starting or loading, worker holds cards with zero failures/retries/blockers
        assert await worker._run_worker_iteration() is False
        await llm._set_llm_state("loading")
        assert await worker._run_worker_iteration() is False

        assert ran == []
        assert worker._retry_state == {}
        assert worker._current_job is None

        with get_conn() as conn:
            t_row = conn.execute("SELECT status, run_attempts FROM cards WHERE id = ?", (triage_id,)).fetchone()
            r_row = conn.execute("SELECT status, run_attempts FROM cards WHERE id = ?", (ready_id,)).fetchone()
            inbox = conn.execute("SELECT id FROM inbox_items").fetchall()
        assert t_row["status"] == "triage" and t_row["run_attempts"] == 0
        assert r_row["status"] == "ready" and r_row["run_attempts"] == 0
        assert inbox == []
        assert not any(e["type"] == "error" for e in events)

        q = worker.get_work_queue()
        assert q["llm"]["state"] == "loading"
        assert q["llm"]["connected"] is False
        assert [p["card_id"] for p in q["pending"]] == [triage_id, ready_id]
        assert all(p["retry_count"] == 0 for p in q["pending"])

        # Once LLM becomes ready, the worker immediately runs queued cards
        await llm._set_llm_state("ready")
        assert await worker._run_worker_iteration() is True
        assert ran == [triage_id]
    finally:
        agent.unregister_listener(listener)


def test_health_and_ws_initial_sync_report_llm_state(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    from app import llm

    llm.reset_llm_state("loading")

    class LoadingClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url: str):
            return httpx.Response(503, json={"error": {"message": "Loading model"}})

    monkeypatch.setattr(llm.httpx, "AsyncClient", LoadingClient)

    client = TestClient(app)
    health_resp = client.get("/api/health")
    assert health_resp.status_code == 200
    body = health_resp.json()
    assert body["status"] == "ok"
    assert body["llm_connected"] is False
    assert body["llm_state"] == "loading"

    with client.websocket_connect("/ws") as ws:
        first = ws.receive_json()
        second = ws.receive_json()
        assert first["type"] == "agent_status"
        assert second["type"] == "llm_status"
        assert second["data"]["state"] == "loading"
        assert second["data"]["connected"] is False


@pytest.mark.asyncio
async def test_worker_vs_rest_race_does_not_overwrite_user_move(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import asyncio

    proj = tmp_path / "projects" / "demo"
    (proj / "race.py").write_text("X = 1\n", encoding="utf-8")

    now = utc_now()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at)
            VALUES (1, 'Race task', 'Target files: race.py', 'ready', 5, ?, ?)
            """,
            (now, now),
        )
        card_id = cur.lastrowid

    entered_job = asyncio.Event()
    resume_job = asyncio.Event()

    async def fake_chat(messages, **kwargs):
        entered_job.set()
        await resume_job.wait()
        return {"choices": [{"message": {"content": "Done"}}]}

    monkeypatch.setattr("app.agent.chat_completion", fake_chat)
    monkeypatch.setattr("app.memory.chat_completion", fake_chat)

    worker_task = asyncio.create_task(worker._run_worker_iteration())
    await entered_job.wait()

    client = TestClient(app)
    resp = client.patch(f"/api/cards/{card_id}", json={"status": "done"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "done"

    resume_job.set()
    worked = await worker_task
    assert worked is True

    with get_conn() as conn:
        row = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
    assert row["status"] == "done"


@pytest.mark.asyncio
async def test_retry_backoff_persists_across_ready_and_in_progress_transition() -> None:
    now = utc_now()
    with get_conn() as conn:
        none_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) "
            "VALUES (1, 'None priority task', '', 'ready', 0, ?, ?)",
            (now, now),
        ).lastrowid
        med_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) "
            "VALUES (1, 'Medium priority task', '', 'in_progress', 2, ?, ?)",
            (now, now),
        ).lastrowid

    # Simulate the None-priority task transitioning from ready to in_progress and failing
    # while its retry backoff was recorded under its original 'ready' status.
    with get_conn() as conn:
        conn.execute("UPDATE cards SET status = 'in_progress' WHERE id = ?", (none_id,))

    worker._retry_state[(none_id, "ready")] = {
        "retry_count": 1,
        "retry_order": 1,
        "retry_after_mono": worker._now_monotonic() + 30.0,
        "retry_after": utc_now(),
        "backoff_seconds": 30.0,
        "last_error": "boom",
        "inbox_item_id": None,
    }

    queue = worker.get_work_queue()
    pending_ids = [item["card_id"] for item in queue["pending"]]
    assert pending_ids.index(med_id) < pending_ids.index(none_id)
    none_entry = next(item for item in queue["pending"] if item["card_id"] == none_id)
    assert none_entry["retry_count"] == 1
    assert none_entry["retry_in_seconds"] > 0

    next_job = worker._next_job_sync()
    assert next_job is not None
    assert next_job["card"]["id"] == med_id


@pytest.mark.asyncio
async def test_per_provider_concurrency_and_project_mutating_serialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = utc_now()
    with get_conn() as conn:
        conn.execute("DELETE FROM llm_routes")
        conn.execute("DELETE FROM llm_providers")
        p1 = conn.execute(
            "INSERT INTO llm_providers (name, base_url, api_key, default_model, ctx_size, is_default, created_at, updated_at) VALUES ('ProviderA', 'http://localhost:8001/v1', '', 'm1', 4096, 1, ?, ?)",
            (now, now),
        ).lastrowid
        p2 = conn.execute(
            "INSERT INTO llm_providers (name, base_url, api_key, default_model, ctx_size, is_default, created_at, updated_at) VALUES ('ProviderB', 'http://localhost:8002/v1', '', 'm2', 4096, 0, ?, ?)",
            (now, now),
        ).lastrowid
        conn.execute(
            "INSERT INTO llm_routes (route_key, provider_id, model_name, ctx_size, updated_at) VALUES ('triage', ?, 'm1', 4096, ?) ON CONFLICT(route_key) DO UPDATE SET provider_id = excluded.provider_id",
            (p1, now),
        )
        conn.execute(
            "INSERT INTO llm_routes (route_key, provider_id, model_name, ctx_size, updated_at) VALUES ('in_progress', ?, 'm2', 4096, ?) ON CONFLICT(route_key) DO UPDATE SET provider_id = excluded.provider_id",
            (p2, now),
        )

        proj2 = conn.execute(
            "INSERT INTO projects (name, path, created_at) VALUES ('proj2', '/tmp/proj2', ?)",
            (now,),
        ).lastrowid

        # Same project (1): triage (ProviderA) + ready (ProviderB) -> CAN run concurrently
        triage_c1 = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (1, 'Triage 1', '', 'triage', 2, ?, ?)",
            (now, now),
        ).lastrowid
        ready_c1 = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (1, 'Ready 1', '', 'ready', 2, ?, ?)",
            (now, now),
        ).lastrowid
        # Second triage on ProviderA in proj2 -> must wait because ProviderA is busy
        triage_c2 = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (?, 'Triage 2', '', 'triage', 1, ?, ?)",
            (proj2, now, now),
        ).lastrowid

    jobs = worker._next_eligible_jobs_sync()
    picked_ids = {j["card"]["id"] for j in jobs}
    assert picked_ids == {triage_c1, ready_c1}
    assert triage_c2 not in picked_ids


@pytest.mark.asyncio
async def test_provider_max_concurrency_two_with_project_mutating_serialization() -> None:
    worker.reset_retry_state()
    now = utc_now()
    with get_conn() as conn:
        conn.execute("DELETE FROM llm_routes")
        conn.execute("DELETE FROM llm_providers")
        p1 = conn.execute(
            """
            INSERT INTO llm_providers
            (name, base_url, api_key, default_model, ctx_size, max_concurrency, is_default, created_at, updated_at)
            VALUES ('CloudFast', 'https://api.example.com/v1', 'sk-test', 'm1', 32768, 2, 1, ?, ?)
            """,
            (now, now),
        ).lastrowid
        proj2 = conn.execute(
            "INSERT INTO projects (name, path, created_at) VALUES ('proj2', '/tmp/proj2', ?)",
            (now,),
        ).lastrowid

        # Two mutating cards on project 1: only the higher-priority one may be dispatched
        mut_p1_a = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (1, 'Mut P1 A', '', 'ready', 3, ?, ?)",
            (now, now),
        ).lastrowid
        mut_p1_b = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (1, 'Mut P1 B', '', 'ready', 2, ?, ?)",
            (now, now),
        ).lastrowid
        # One mutating card on project 2: CAN run concurrently on the same provider (max_concurrency=2)
        mut_p2 = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (?, 'Mut P2', '', 'ready', 1, ?, ?)",
            (proj2, now, now),
        ).lastrowid
        # Extra triage card: must wait because provider already reached max_concurrency=2
        triage_p1 = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (1, 'Triage Overflow', '', 'triage', 0, ?, ?)",
            (now, now),
        ).lastrowid

    jobs = worker._next_eligible_jobs_sync()
    assert len(jobs) == 2
    assert {j["card"]["id"] for j in jobs} == {mut_p1_a, mut_p2}
    assert all(j["provider_key"] == p1 for j in jobs)
    assert mut_p1_b not in {j["card"]["id"] for j in jobs}
    assert triage_p1 not in {j["card"]["id"] for j in jobs}


@pytest.mark.asyncio
async def test_kanban_worker_loop_pre_registers_active_jobs_for_max_concurrency_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker.reset_retry_state()
    worker._active_jobs.clear()
    now = utc_now()
    with get_conn() as conn:
        conn.execute("DELETE FROM llm_routes")
        conn.execute("DELETE FROM llm_providers")
        conn.execute(
            """
            INSERT INTO llm_providers
            (name, base_url, api_key, default_model, ctx_size, max_concurrency, is_default, created_at, updated_at)
            VALUES ('LocalOne', 'http://localhost:11434/v1', '', 'm1', 8192, 1, 1, ?, ?)
            """,
            (now, now),
        )
        for i in range(3):
            conn.execute(
                "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (1, ?, '', 'triage', ?, ?, ?)",
                (f"Triage {i}", 3 - i, now, now),
            )

    import asyncio
    from app import llm

    monkeypatch.setattr(llm, "is_llm_ready", lambda: True)
    monkeypatch.setattr(worker, "recover_interrupted_work", lambda: [])

    dispatched_ids: list[int] = []
    release_job = asyncio.Event()

    async def slow_execute_job(job: dict) -> None:
        dispatched_ids.append(job["card"]["id"])
        await release_job.wait()
        worker._active_jobs.pop(job["card"]["id"], None)

    monkeypatch.setattr(worker, "_execute_job", slow_execute_job)

    sleep_calls = 0
    real_sleep = asyncio.sleep

    async def fake_sleep(_delay: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        await real_sleep(0)
        if sleep_calls >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(worker.asyncio, "sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await worker.kanban_worker_loop()

    assert len(dispatched_ids) == 1
    assert len(worker._active_jobs) == 1

    release_job.set()
    await real_sleep(0)
    worker._active_jobs.clear()


@pytest.mark.asyncio
async def test_unexpected_cancellation_surfaces_error_and_inbox_blocker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    worker.reset_retry_state()
    now = utc_now()
    with get_conn() as conn:
        card_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) "
            "VALUES (1, 'Unexpected cancel task', '', 'ready', 2, ?, ?)",
            (now, now),
        ).lastrowid

    emitted: list[dict] = []

    async def fake_emit(event: dict) -> None:
        emitted.append(event)

    async def fake_run_job(job: dict) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr("app.agent.emit", fake_emit)
    monkeypatch.setattr(worker, "_run_job", fake_run_job)

    jobs = worker._next_eligible_jobs_sync()
    job = next(j for j in jobs if j["card"]["id"] == card_id)
    await worker._execute_job(job)

    error_events = [e for e in emitted if e.get("type") == "error"]
    assert len(error_events) == 1
    assert "cancelled unexpectedly" in error_events[0]["data"].lower()

    with get_conn() as conn:
        inbox_rows = conn.execute(
            "SELECT * FROM inbox_items WHERE card_id = ?", (card_id,)
        ).fetchall()
    assert len(inbox_rows) == 1
    assert "cancelled unexpectedly" in inbox_rows[0]["body"].lower()


@pytest.mark.asyncio
async def test_user_cancellation_moves_in_progress_to_on_deck_without_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from app.scheduler import cancel_registry

    worker.reset_retry_state()
    cancel_registry.reset()
    now = utc_now()
    with get_conn() as conn:
        card_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) "
            "VALUES (1, 'User cancel task', '', 'in_progress', 2, ?, ?)",
            (now, now),
        ).lastrowid

    emitted: list[dict] = []

    async def fake_emit(event: dict) -> None:
        emitted.append(event)

    started = asyncio.Event()

    async def fake_run_job(job: dict) -> None:
        started.set()
        await asyncio.sleep(10)

    monkeypatch.setattr("app.agent.emit", fake_emit)
    monkeypatch.setattr(worker, "_run_job", fake_run_job)

    jobs = worker._next_eligible_jobs_sync()
    job = next(j for j in jobs if j["card"]["id"] == card_id)
    task = asyncio.create_task(worker._execute_job(job))
    await started.wait()

    assert cancel_registry.cancel(f"card:{card_id}") is True
    await task

    assert [e for e in emitted if e.get("type") == "error"] == []
    with get_conn() as conn:
        row = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
        inbox_rows = conn.execute("SELECT id FROM inbox_items WHERE card_id = ?", (card_id,)).fetchall()
    assert row["status"] == "on_deck"
    assert inbox_rows == []


@pytest.mark.asyncio
async def test_provider_unreachable_emits_error_banner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    worker.reset_retry_state()
    now = utc_now()
    with get_conn() as conn:
        card_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) "
            "VALUES (1, 'Unreachable task', '', 'ready', 2, ?, ?)",
            (now, now),
        ).lastrowid

    emitted: list[dict] = []

    async def fake_emit(event: dict) -> None:
        emitted.append(event)

    async def fake_run_job(job: dict) -> None:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr("app.agent.emit", fake_emit)
    monkeypatch.setattr(worker, "_run_job", fake_run_job)

    jobs = worker._next_eligible_jobs_sync()
    job = next(j for j in jobs if j["card"]["id"] == card_id)
    await worker._execute_job(job)

    error_events = [e for e in emitted if e.get("type") == "error"]
    assert len(error_events) == 1
    assert "unreachable" in error_events[0]["data"].lower()

