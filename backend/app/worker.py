"""Single-file Kanban worker loop, work queue, and crash recovery."""
import asyncio
from typing import Any

from .db import get_conn, get_unmet_blockers, utc_now
from .inbox import create_inbox_item
from .planner import decompose_breakdown_card, run_triage_discovery

_STAGE_ORDER = [("triage", "Discovery & Planning"), ("breakdown", "Breakdown"), ("ready", "Execution"), ("in_progress", "In Progress")]
_STAGE_LABELS = dict(_STAGE_ORDER)
_QUEUED_STATUSES = tuple(_STAGE_LABELS.keys())
_current_job: dict[str, Any] | None = None
_failed_cards: set[tuple[int, str]] = set()  # skipped until restart so one bad ticket cannot block the queue


async def update_current_job_label(card_id: int, stage_label: str) -> None:
    """Update the active job's display label (e.g. current triage pass) and notify the UI."""
    if _current_job and _current_job.get("card_id") == card_id:
        _current_job["stage_label"] = stage_label
        from .agent import emit
        await emit({"type": "queue_updated", "data": {}})


def get_work_queue() -> dict[str, Any]:
    """Single-file ticket queue: one active job, everything else waits in priority + FIFO order."""
    from .llm import get_queue_stats
    pending: list[dict[str, Any]] = []
    placeholders = ",".join("?" for _ in _QUEUED_STATUSES)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT id, project_id, title, status, priority FROM cards WHERE status IN ({placeholders}) ORDER BY priority DESC, id ASC",
            _QUEUED_STATUSES,
        ).fetchall()
        for r in rows:
            status = r["status"]
            if _current_job and _current_job["card_id"] == r["id"]:
                continue
            if (r["id"], status) in _failed_cards:
                continue
            if get_unmet_blockers(conn, r["id"]):
                continue
            pending.append({
                "card_id": r["id"],
                "project_id": r["project_id"],
                "title": r["title"],
                "stage": status,
                "stage_label": _STAGE_LABELS[status],
                "priority": r["priority"],
            })
    for n, item in enumerate(pending, 1):
        item["position"] = n
    return {"current": _current_job, "pending": pending, "llm": get_queue_stats()}


def _next_job_sync() -> dict[str, Any] | None:
    placeholders = ",".join("?" for _ in _QUEUED_STATUSES)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM cards WHERE status IN ({placeholders}) ORDER BY priority DESC, id ASC",
            _QUEUED_STATUSES,
        ).fetchall()
        for row in rows:
            status = row["status"]
            if (row["id"], status) in _failed_cards:
                continue
            if get_unmet_blockers(conn, row["id"]):
                continue
            return {"card": row, "stage": status, "stage_label": _STAGE_LABELS[status]}
    return None


async def _next_job() -> dict[str, Any] | None:
    return await asyncio.to_thread(_next_job_sync)


async def _run_job(job: dict[str, Any]) -> None:
    from .agent import emit, execute_kanban_card
    card = job["card"]
    stage = job["stage"]
    if stage == "triage":
        enriched = await run_triage_discovery(card["id"])
        if enriched:
            await emit({"type": "card_updated", "data": enriched})
            await emit({"type": "inbox_updated", "data": {"card_id": card["id"]}})
    elif stage == "breakdown":
        created = await decompose_breakdown_card(card["id"])
        await emit({"type": "card_updated", "data": {"id": card["id"], "status": "on_deck"}})
        if created:
            await emit({"type": "inbox_updated", "data": {"card_id": card["id"]}})
    else:
        await execute_kanban_card(card)


MAX_RUN_ATTEMPTS = 3


def recover_interrupted_work() -> list[dict[str, Any]]:
    """
    Run once at startup. Cards left 'in_progress' by a crash/quit are re-queued to 'ready' so the
    worker resumes them (edits already made in the worktree are kept; the prompt tells the agent
    to inspect before redoing). After MAX_RUN_ATTEMPTS they go to 'on_deck' with an Inbox blocker.
    Triage/Breakdown are stateless (card stays in its column), so they simply re-run.
    """
    recovered: list[dict[str, Any]] = []
    now = utc_now()
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM cards WHERE status = 'in_progress'").fetchall()
        for r in rows:
            if r["run_attempts"] >= MAX_RUN_ATTEMPTS:
                new_status = "on_deck"
            else:
                new_status = "ready"
            conn.execute("UPDATE cards SET status = ?, updated_at = ? WHERE id = ?", (new_status, now, r["id"]))
            recovered.append({"card": dict(r), "status": new_status})
    for item in recovered:
        c = item["card"]
        if item["status"] == "ready":
            body = (f"Ticket #{c['id']} ({c['title']}) was interrupted by an app restart. It has been re-queued "
                    f"(attempt {c['run_attempts'] + 1}/{MAX_RUN_ATTEMPTS}) and will resume from the worktree's current state.")
            create_inbox_item(c["project_id"], c["id"], "report", f"Resumed after restart: {c['title']}", body)
        else:
            body = (f"Ticket #{c['id']} ({c['title']}) was interrupted {c['run_attempts']} times and was moved back to "
                    "On Deck for human review. Check its worktree and promote it to Ready to retry.")
            create_inbox_item(c["project_id"], c["id"], "blocker", f"Needs attention: {c['title']}", body)
    return recovered


async def kanban_worker_loop() -> None:
    """Process exactly ONE ticket at a time, in queue order (triage -> breakdown -> ready)."""
    from .agent import emit
    global _current_job
    _kanban_running = True
    # Yield so FastAPI/Uvicorn finishes lifespan startup and binds its HTTP socket immediately.
    await asyncio.sleep(0.5)
    try:
        await asyncio.to_thread(recover_interrupted_work)
    except Exception as exc:
        await emit({"type": "error", "data": f"recovery failed: {exc}"})
    while _kanban_running:
        worked = False
        try:
            job = await _next_job()
            if job:
                worked = True
                card = job["card"]
                _current_job = {
                    "card_id": card["id"], "project_id": card["project_id"], "title": card["title"],
                    "stage": job["stage"], "stage_label": job["stage_label"], "started_at": utc_now(),
                }
                await emit({"type": "agent_status", "data": {"busy": True, "project_id": card["project_id"], "card_id": card["id"]}})
                await emit({"type": "queue_updated", "data": {}})
                try:
                    await _run_job(job)
                finally:
                    _current_job = None
                    await emit({"type": "agent_status", "data": {"busy": False, "project_id": card["project_id"], "card_id": card["id"]}})
                    await emit({"type": "queue_updated", "data": {}})
        except Exception as exc:
            if _current_job:
                _failed_cards.add((_current_job["card_id"], _current_job["stage"]))
                with get_conn() as conn:
                    conn.execute(
                        "UPDATE cards SET status = 'on_deck', updated_at = ? WHERE id = ? AND status IN ('triage', 'breakdown', 'ready', 'in_progress')",
                        (utc_now(), _current_job["card_id"]),
                    )
                create_inbox_item(
                    _current_job["project_id"],
                    _current_job["card_id"],
                    "blocker",
                    f"{_current_job['stage_label']} failed: {_current_job['title']}",
                    f"Moved back to On Deck. Error: {exc}",
                )
                await emit({"type": "card_updated", "data": {"id": _current_job["card_id"], "status": "on_deck"}})
            _current_job = None
            await emit({"type": "error", "data": str(exc)})
            await emit({"type": "queue_updated", "data": {}})

        await asyncio.sleep(1.0 if worked else 3.0)
