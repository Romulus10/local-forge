"""Background interval job scheduler (in-memory + SQLite persistent) and mid-turn task cancellation registry."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)


class TaskCancelRegistry:
    """Tracks active asyncio.Tasks by key (e.g. 'chat:1', 'card:42') for mid-turn cancellation."""

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._cancelled_keys: set[str] = set()

    def register(self, key: str, task: asyncio.Task[Any]) -> None:
        self._cancelled_keys.discard(key)
        self._tasks[key] = task

    def unregister(self, key: str, task: asyncio.Task[Any] | None = None) -> None:
        if task is not None and self._tasks.get(key) is not task:
            return
        self._tasks.pop(key, None)
        self._cancelled_keys.discard(key)

    def cancel(self, key: str) -> bool:
        task = self._tasks.get(key)
        if task is None or task.done():
            return False
        self._cancelled_keys.add(key)
        task.cancel()
        return True

    def was_cancelled(self, key: str) -> bool:
        return key in self._cancelled_keys

    def list_active(self) -> list[str]:
        return [k for k, t in self._tasks.items() if not t.done()]

    def reset(self) -> None:
        """Clear tracked tasks (primarily for test isolation)."""
        self._tasks.clear()
        self._cancelled_keys.clear()


cancel_registry = TaskCancelRegistry()


@dataclass
class ScheduledJob:
    job_id: str
    name: str
    interval_seconds: float
    handler: Callable[[], Awaitable[str]]
    enabled: bool = True
    last_run_at: datetime | None = None
    last_result: str = ""
    last_error: str = ""


class JobScheduler:
    """Lightweight interval scheduler for autonomous background tasks."""

    def __init__(self) -> None:
        self._jobs: dict[str, ScheduledJob] = {}

    def add_job(self, job: ScheduledJob) -> None:
        self._jobs[job.job_id] = job

    def remove_job(self, job_id: str) -> bool:
        return self._jobs.pop(job_id, None) is not None

    def list_jobs(self) -> list[ScheduledJob]:
        return list(self._jobs.values())

    async def tick(self, now: datetime | None = None) -> list[str]:
        current = now or datetime.now(timezone.utc)
        ran: list[str] = []
        for job in list(self._jobs.values()):
            if not job.enabled:
                continue
            if job.last_run_at is not None:
                elapsed = (current - job.last_run_at).total_seconds()
                if elapsed < job.interval_seconds:
                    continue
            try:
                job.last_result = await job.handler()
                job.last_error = ""
            except Exception as exc:
                job.last_error = str(exc)
                logger.exception("Scheduled job '%s' (%s) failed", job.name, job.job_id)
            job.last_run_at = current
            ran.append(job.job_id)
        return ran


job_scheduler = JobScheduler()


async def run_scheduled_job_by_id(job_id: int) -> dict[str, Any]:
    """Execute a persistent SQLite scheduled_jobs row and record result/error + Inbox item."""
    from .agent import emit, run_agent_turn
    from .db import get_conn, utc_now
    from .inbox import create_inbox_item
    from .rag import index_project_workspace

    with get_conn() as conn:
        row = conn.execute("SELECT * FROM scheduled_jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            raise ValueError(f"Scheduled job {job_id} not found")
        job = dict(row)

    now = utc_now()
    last_result = ""
    last_error = ""
    project_id = int(job["project_id"])
    name = str(job["name"])
    job_type = str(job.get("job_type") or "agent_prompt")
    prompt = str(job.get("prompt") or "")

    try:
        if job_type == "rag_reindex":
            stats = await index_project_workspace(project_id)
            last_result = (
                f"Indexed {stats['indexed_files']} file(s), "
                f"skipped {stats['skipped_files']} unchanged, "
                f"total {stats['total_chunks']} chunk(s)."
            )
        else:
            current_task = asyncio.current_task()
            task_key = f"schedule:{job_id}"
            if current_task is not None:
                cancel_registry.register(task_key, current_task)
            try:
                transcript = await run_agent_turn(project_id, None, prompt)
                last_result = transcript[-1500:]
            finally:
                cancel_registry.unregister(task_key, current_task)
    except Exception as exc:
        last_error = str(exc)
        logger.exception("Persistent scheduled job #%s (%s) failed", job_id, name)

    with get_conn() as conn:
        conn.execute(
            """
            UPDATE scheduled_jobs
            SET last_run_at = ?, last_result = ?, last_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, last_result, last_error, now, job_id),
        )
        updated = dict(conn.execute("SELECT * FROM scheduled_jobs WHERE id = ?", (job_id,)).fetchone())

    body = f"Error: {last_error}" if last_error else (last_result or "Completed.")
    inbox_item = create_inbox_item(
        project_id=project_id,
        card_id=None,
        category="blocker" if last_error else "report",
        title=f"Scheduled: {name}",
        body=body[:4000],
    )
    await emit({"type": "inbox_updated", "data": inbox_item})
    return updated


async def tick_db_scheduled_jobs(now: datetime | None = None) -> list[int]:
    """Check persistent scheduled_jobs in SQLite and run any that are due."""
    from .db import get_conn
    from .llm import is_llm_ready

    current = now or datetime.now(timezone.utc)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, job_type, interval_seconds, last_run_at FROM scheduled_jobs WHERE enabled = 1 ORDER BY id ASC"
        ).fetchall()

    ran: list[int] = []
    for r in rows:
        if r["job_type"] == "agent_prompt" and not is_llm_ready():
            continue
        last_run_raw = r["last_run_at"]
        if last_run_raw:
            try:
                last_dt = datetime.fromisoformat(str(last_run_raw).replace("Z", "+00:00"))
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                if (current - last_dt).total_seconds() < float(r["interval_seconds"]):
                    continue
            except ValueError:
                pass
        await run_scheduled_job_by_id(int(r["id"]))
        ran.append(int(r["id"]))
    return ran


async def scheduler_loop(poll_interval: float = 15.0) -> None:
    """Non-blocking background scheduler loop for FastAPI lifespan."""
    # Yield so startup stays fast (< 0.5s)
    await asyncio.sleep(0.5)
    try:
        while True:
            try:
                await job_scheduler.tick()
                await tick_db_scheduled_jobs()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Scheduler loop iteration failed")
            await asyncio.sleep(poll_interval)
    except asyncio.CancelledError:
        return
