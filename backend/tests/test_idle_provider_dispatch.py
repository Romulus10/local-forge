from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app import llm, worker
from app.db import get_conn


def _seed_providers(conn) -> tuple[int, int]:
    conn.execute("DELETE FROM llm_routes")
    conn.execute("DELETE FROM llm_providers")
    cur1 = conn.execute(
        """
        INSERT INTO llm_providers (name, base_url, api_key, default_model, ctx_size, is_default, created_at, updated_at)
        VALUES ('Primary', 'http://primary:11434/v1', '', 'model-a', 8192, 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
        """
    )
    cur2 = conn.execute(
        """
        INSERT INTO llm_providers (name, base_url, api_key, default_model, ctx_size, is_default, created_at, updated_at)
        VALUES ('Secondary', 'http://secondary:11434/v1', '', 'model-b', 8192, 0, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
        """
    )
    return cur1.lastrowid, cur2.lastrowid


def _seed_project_and_card(conn, project_id: int, card_title: str, status: str = "triage") -> int:
    conn.execute(
        """
        INSERT OR IGNORE INTO projects (id, name, path, created_at)
        VALUES (?, ?, ?, '2026-01-01T00:00:00Z')
        """,
        (project_id, f"proj-{project_id}", f"/tmp/proj-{project_id}"),
    )
    cur = conn.execute(
        """
        INSERT INTO cards (project_id, title, description, status, priority, queue_order, created_at, updated_at)
        VALUES (?, ?, 'desc', ?, 1, 0, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
        """,
        (project_id, card_title, status),
    )
    return cur.lastrowid


def test_next_eligible_jobs_spills_over_to_idle_provider():
    worker.reset_retry_state()
    with get_conn() as conn:
        p1, p2 = _seed_providers(conn)
        c1 = _seed_project_and_card(conn, 1, "Card 1", status="triage")
        c2 = _seed_project_and_card(conn, 2, "Card 2", status="triage")

    jobs = worker._next_eligible_jobs_sync()
    assert len(jobs) == 2
    assert jobs[0]["card"]["id"] == c1
    assert jobs[0]["provider_key"] == p1
    assert jobs[0]["provider_name"] == "Primary"

    assert jobs[1]["card"]["id"] == c2
    assert jobs[1]["provider_key"] == p2
    assert jobs[1]["provider_name"] == "Secondary"


@pytest.mark.asyncio
async def test_execute_job_binds_override_provider_and_cools_down_on_connect_error():
    worker.reset_retry_state()
    with get_conn() as conn:
        p1, p2 = _seed_providers(conn)
        c1 = _seed_project_and_card(conn, 1, "Card 1", status="triage")

    jobs = worker._next_eligible_jobs_sync()
    assert len(jobs) == 1
    job = jobs[0]
    assert job["provider_key"] == p1

    seen_provider_ids: list[int | None] = []

    async def fake_run_job(_job):
        target = llm.resolve_llm_target("triage")
        seen_provider_ids.append(target.provider_id)
        raise httpx.ConnectError("connection refused")

    with (
        patch.object(worker, "_run_job", side_effect=fake_run_job),
        patch("app.agent.acquire_agent_busy", new=AsyncMock()),
        patch("app.agent.release_agent_busy", new=AsyncMock()),
        patch("app.agent.emit", new=AsyncMock()),
    ):
        await worker._execute_job(job)

    assert seen_provider_ids == [p1]
    assert llm._override_provider_id.get() is None
    assert p1 in worker._provider_cooldowns

    # Next dispatch should immediately skip cooled-down Primary and pick Secondary
    next_jobs = worker._next_eligible_jobs_sync()
    assert len(next_jobs) == 1
    assert next_jobs[0]["card"]["id"] == c1
    assert next_jobs[0]["provider_key"] == p2
    assert next_jobs[0]["provider_name"] == "Secondary"
