import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import agent, llm, scheduler
from app.config import settings
from app.db import get_conn
from app.main import app
from app.scheduler import JobScheduler, ScheduledJob, TaskCancelRegistry, run_scheduled_job_by_id, tick_db_scheduled_jobs


@pytest.mark.asyncio
async def test_task_cancel_registry() -> None:
    reg = TaskCancelRegistry()

    async def sleeper() -> None:
        await asyncio.sleep(10)

    task = asyncio.create_task(sleeper())
    reg.register("chat:1", task)
    assert reg.list_active() == ["chat:1"]
    assert reg.cancel("chat:1") is True

    with pytest.raises(asyncio.CancelledError):
        await task

    reg.unregister("chat:1")
    assert reg.list_active() == []
    assert reg.cancel("chat:1") is False


@pytest.mark.asyncio
async def test_job_scheduler_interval_disabled_and_exception_resilience() -> None:
    sched = JobScheduler()
    runs: list[str] = []

    async def failing_job() -> str:
        runs.append("fail")
        raise RuntimeError("boom")

    async def digest() -> str:
        runs.append("digest")
        return "Digest OK"

    async def disabled_job() -> str:
        runs.append("disabled")
        return "Should not run"

    sched.add_job(ScheduledJob(job_id="j0", name="Failing", interval_seconds=10.0, handler=failing_job))
    sched.add_job(ScheduledJob(job_id="j1", name="Daily Digest", interval_seconds=60.0, handler=digest))
    sched.add_job(ScheduledJob(job_id="j2", name="Disabled", interval_seconds=10.0, handler=disabled_job, enabled=False))

    t0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    ran1 = await sched.tick(now=t0)
    assert ran1 == ["j0", "j1"]
    assert runs == ["fail", "digest"]
    jobs_map = {j.job_id: j for j in sched.list_jobs()}
    assert "boom" in jobs_map["j0"].last_error
    assert jobs_map["j1"].last_result == "Digest OK"

    # Not due yet at +30s
    ran2 = await sched.tick(now=t0 + timedelta(seconds=30))
    assert ran2 == ["j0"]

    # Due at +60s
    ran3 = await sched.tick(now=t0 + timedelta(seconds=60))
    assert ran3 == ["j0", "j1"]


def test_cancel_endpoint_404_when_missing() -> None:
    client = TestClient(app)
    resp = client.post("/api/tasks/chat:999/cancel")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_mid_turn_chat_cancellation_releases_busy_state() -> None:
    started = asyncio.Event()
    events: list[dict] = []

    async def listener(ev: dict) -> None:
        events.append(ev)

    async def slow_llm(*args, **kwargs):
        started.set()
        await asyncio.sleep(30)
        return {"choices": [{"message": {"content": "never"}}]}

    agent.register_listener(listener)
    try:
        with patch("app.agent.chat_completion", side_effect=slow_llm):
            task = asyncio.create_task(agent.run_agent_turn(1, None, "Take forever"))
            scheduler.cancel_registry.register("chat:1", task)
            await asyncio.wait_for(started.wait(), timeout=2.0)
            assert agent.get_agent_status()["busy"] is True
            assert scheduler.cancel_registry.cancel("chat:1") is True
            with pytest.raises(asyncio.CancelledError):
                await task
            scheduler.cancel_registry.unregister("chat:1", task)
        assert agent.get_agent_status()["busy"] is False
        assert any(
            e["type"] == "message" and "cancelled by user" in e["data"]["content"].lower()
            for e in events
        )
    finally:
        agent.unregister_listener(listener)


@pytest.mark.asyncio
async def test_schedules_crud_and_persistent_execution() -> None:
    (settings.projects_dir / "demo" / "notes.md").write_text("# Notes\nScheduled index content.", encoding="utf-8")
    client = TestClient(app)

    rag_sched = client.post(
        "/api/schedules",
        json={"project_id": 1, "name": "Reindex Demo", "job_type": "rag_reindex", "interval_seconds": 60},
    )
    assert rag_sched.status_code == 200
    rag_id = rag_sched.json()["id"]

    prompt_sched = client.post(
        "/api/schedules",
        json={
            "project_id": 1,
            "name": "Morning Digest",
            "job_type": "agent_prompt",
            "prompt": "Summarize status",
            "interval_seconds": 120,
        },
    )
    assert prompt_sched.status_code == 200
    prompt_id = prompt_sched.json()["id"]

    run_rag = await run_scheduled_job_by_id(rag_id)
    assert "Indexed 1 file" in run_rag["last_result"]

    async def fake_llm(*args, **kwargs):
        return {"choices": [{"message": {"content": "Everything is green."}}]}

    with patch("app.agent.chat_completion", side_effect=fake_llm):
        ran_ids = await tick_db_scheduled_jobs()
    assert prompt_id in ran_ids
    assert rag_id not in ran_ids  # already ran just now

    with get_conn() as conn:
        inbox = conn.execute("SELECT title, body FROM inbox_items ORDER BY id ASC").fetchall()
    titles = [r["title"] for r in inbox]
    assert "Scheduled: Reindex Demo" in titles
    assert "Scheduled: Morning Digest" in titles

    patched = client.patch(f"/api/schedules/{rag_id}", json={"enabled": False})
    assert patched.status_code == 200
    assert patched.json()["enabled"] is False

    deleted = client.delete(f"/api/schedules/{rag_id}")
    assert deleted.status_code == 200


@pytest.mark.asyncio
async def test_spawn_subagent_tool_isolated_and_read_only() -> None:
    (settings.projects_dir / "demo" / "info.txt").write_text("SECRET_FACT=42", encoding="utf-8")
    main_calls = [
        {
            "choices": [{
                "message": {
                    "content": "",
                    "tool_calls": [{
                        "id": "sp1",
                        "function": {"name": "spawn_subagent", "arguments": '{"task": "Read info.txt"}'},
                    }],
                }
            }]
        },
        {"choices": [{"message": {"content": "Subagent found 42."}}]},
    ]
    sub_calls = [
        {
            "choices": [{
                "message": {
                    "content": "",
                    "tool_calls": [{
                        "id": "sub1",
                        "function": {"name": "read_file", "arguments": '{"path": "info.txt"}'},
                    }],
                }
            }]
        },
        {"choices": [{"message": {"content": "info.txt says SECRET_FACT=42"}}]},
    ]

    async def route_llm(messages, *args, **kwargs):
        sys_txt = str(messages[0].get("content", ""))
        if "read-only research subagent" in sys_txt:
            tool_names = [t["function"]["name"] for t in kwargs.get("tools") or []]
            assert "spawn_subagent" not in tool_names
            assert "run_command" not in tool_names
            return sub_calls.pop(0)
        return main_calls.pop(0)

    with patch("app.agent.chat_completion", side_effect=route_llm):
        transcript = await agent.run_agent_turn(1, None, "Check info.txt using a subagent")

    assert "SECRET_FACT=42" in transcript


@pytest.mark.asyncio
async def test_chat_attachments_and_multimodal_compaction() -> None:
    captured_messages = []

    async def fake_llm(messages, *args, **kwargs):
        captured_messages.append(messages)
        return {"choices": [{"message": {"content": "Analyzed attachment."}}]}

    attachments = [
        {"name": "notes.txt", "mime_type": "text/plain", "text_content": "ATTACHED_DATA=999"},
        {"name": "shot.png", "mime_type": "image/png", "data_url": "data:image/png;base64,AAAA"},
    ]
    with patch("app.agent.chat_completion", side_effect=fake_llm):
        await agent.run_agent_turn(1, None, "Inspect attachments", attachments=attachments)

    user_content = captured_messages[0][-1]["content"]
    assert isinstance(user_content, list)
    assert user_content[0]["type"] == "text"
    assert "ATTACHED_DATA=999" in user_content[0]["text"]
    assert user_content[1]["type"] == "image_url"

    # Verify compact_messages_for_ctx preserves list content cleanly
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": [{"type": "text", "text": "X" * 5000}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}]},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "latest"},
    ]
    compacted = llm.compact_messages_for_ctx(msgs, max_tokens=512, has_tools=False, ctx_size=2048)
    assert isinstance(compacted[1]["content"], list)
    assert compacted[1]["content"][1]["type"] == "image_url"
