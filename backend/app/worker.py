"""Single-file Kanban worker loop, work queue, and crash recovery."""
import asyncio
import logging
from typing import Any

from .db import get_conn, get_unmet_blockers, utc_now
from .inbox import create_inbox_item
from .planner import decompose_breakdown_card, run_triage_discovery

logger = logging.getLogger(__name__)

_STAGE_ORDER = [("triage", "Discovery & Planning"), ("breakdown", "Breakdown"), ("ready", "Execution"), ("in_progress", "In Progress")]
_STAGE_LABELS = dict(_STAGE_ORDER)
_QUEUED_STATUSES = tuple(_STAGE_LABELS.keys())
_current_job: dict[str, Any] | None = None
_failed_cards: set[tuple[int, str]] = set()  # skipped until cleared or restarted so one bad ticket cannot block the queue


def clear_failed_card(card_id: int) -> None:
    """Clear any skip entries for a card so manual retries can run immediately."""
    for entry in [e for e in _failed_cards if e[0] == card_id]:
        _failed_cards.discard(entry)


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


def _get_card_status_sync(card_id: int) -> str | None:
    with get_conn() as conn:
        row = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
    return row["status"] if row else None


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


async def _fail_job_card(job_info: dict[str, Any], reason: str) -> None:
    from .agent import emit
    card_id = job_info["card_id"]
    stage = job_info["stage"]
    _failed_cards.add((card_id, stage))
    with get_conn() as conn:
        conn.execute(
            "UPDATE cards SET status = 'on_deck', updated_at = ? WHERE id = ? AND status IN ('triage', 'breakdown', 'ready', 'in_progress')",
            (utc_now(), card_id),
        )
    create_inbox_item(
        job_info["project_id"],
        card_id,
        "blocker",
        f"{job_info['stage_label']} failed: {job_info['title']}",
        f"Moved back to On Deck. {reason}",
    )
    await emit({"type": "card_updated", "data": {"id": card_id, "status": "on_deck"}})
    await emit({"type": "inbox_updated", "data": {"card_id": card_id}})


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


async def _run_worker_iteration() -> bool:
    """Pick and run at most one queued job. Returns True if a job was picked up."""
    from .agent import acquire_agent_busy, emit, release_agent_busy
    global _current_job

    job = await _next_job()
    if not job:
        return False

    card = job["card"]
    job_info: dict[str, Any] = {
        "card_id": card["id"],
        "project_id": card["project_id"],
        "title": card["title"],
        "stage": job["stage"],
        "stage_label": job["stage_label"],
        "started_at": utc_now(),
    }
    _current_job = job_info
    logger.info(
        "Starting worker job: card #%s (%s) stage=%s",
        job_info["card_id"],
        job_info["title"],
        job_info["stage"],
    )
    await acquire_agent_busy(card["project_id"], card["id"])
    await emit({"type": "queue_updated", "data": {}})
    try:
        await _run_job(job)
        after_status = await asyncio.to_thread(_get_card_status_sync, card["id"])
        if after_status == job_info["stage"]:
            reason = (
                f"Worker completed stage '{job_info['stage']}' without advancing card #{card['id']} "
                f"(status remained '{after_status}')."
            )
            logger.warning("%s Moving card to on_deck to prevent spin-loop.", reason)
            await _fail_job_card(job_info, reason)
            await emit({"type": "error", "data": reason})
        else:
            logger.info(
                "Completed worker job: card #%s (%s) %s -> %s",
                job_info["card_id"],
                job_info["title"],
                job_info["stage"],
                after_status,
            )
    except Exception as exc:
        logger.exception(
            "Worker job failed: card #%s (%s) stage=%s",
            job_info["card_id"],
            job_info["title"],
            job_info["stage"],
        )
        await _fail_job_card(job_info, f"Error: {exc}")
        await emit({"type": "error", "data": f"Card #{card['id']} ({job_info['stage_label']}) failed: {exc}"})
    finally:
        _current_job = None
        await release_agent_busy(card["project_id"], card["id"])
        await emit({"type": "queue_updated", "data": {}})

    return True


async def kanban_worker_loop() -> None:
    """Process exactly ONE ticket at a time, in queue order (triage -> breakdown -> ready)."""
    from .agent import emit
    _kanban_running = True
    # Yield so FastAPI/Uvicorn finishes lifespan startup and binds its HTTP socket immediately.
    await asyncio.sleep(0.5)
    try:
        recovered = await asyncio.to_thread(recover_interrupted_work)
        if recovered:
            logger.info("Recovered %d interrupted in_progress card(s) on startup", len(recovered))
    except Exception as exc:
        logger.exception("Startup recovery failed")
        await emit({"type": "error", "data": f"recovery failed: {exc}"})
    while _kanban_running:
        worked = False
        try:
            worked = await _run_worker_iteration()
        except Exception as exc:
            logger.exception("Worker loop error outside job execution")
            await emit({"type": "error", "data": f"Worker loop error: {exc}"})
            await emit({"type": "queue_updated", "data": {}})

        await asyncio.sleep(1.0 if worked else 3.0)
