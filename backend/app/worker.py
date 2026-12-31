"""Single-file Kanban worker loop, work queue, and crash recovery."""
import asyncio
from datetime import datetime, timedelta, timezone
import logging
import math
import time
from typing import Any

from .db import get_conn, get_unmet_blockers, has_replanning_parent, utc_now
from .inbox import create_inbox_item, update_inbox_item
from .git_ops import DirtyWorktreeError
from .planner import decompose_breakdown_card, run_triage_discovery

logger = logging.getLogger(__name__)

_STAGE_ORDER = [
    ("triage", "Discovery & Planning"),
    ("breakdown", "Breakdown"),
    ("ready", "Execution"),
    ("in_progress", "In Progress"),
    ("shipping", "Shipping"),
    ("ready_to_merge", "Ready to Merge"),
    ("finalizing", "Finalizing"),
]
_STAGE_LABELS = dict(_STAGE_ORDER)
_QUEUED_STATUSES = tuple(_STAGE_LABELS.keys())
_FAILURE_STAGE_TARGET = {
    "triage": "triage",
    "breakdown": "breakdown",
    "ready": "ready",
    "in_progress": "ready",
    "shipping": "reviewing",
    "ready_to_merge": "reviewing",
    "finalizing": "reviewing",
}
_STAGE_DISPLAY_NAMES = {
    "triage": "Triage",
    "breakdown": "Breakdown",
    "ready": "Ready",
    "in_progress": "In Progress",
    "shipping": "Shipping",
    "ready_to_merge": "Ready to Merge",
    "finalizing": "Finalizing",
}

_STAGE_ROUTE_KEYS = {
    "triage": "triage",
    "breakdown": "breakdown",
    "ready": "in_progress",
    "in_progress": "in_progress",
    "shipping": "reviewing",
    "ready_to_merge": "reviewing",
    "finalizing": "reviewing",
}
_MUTATING_STAGES = frozenset({"ready", "in_progress", "shipping", "ready_to_merge", "finalizing"})

RETRY_BACKOFF_BASE_SECONDS = 30.0
RETRY_BACKOFF_MAX_SECONDS = 120.0

_active_jobs: dict[int, dict[str, Any]] = {}
_current_job: dict[str, Any] | None = None
# In-memory retry tracking keyed by (card_id, status):
# {retry_count, retry_order, retry_after_mono, retry_after, backoff_seconds, last_error, inbox_item_id}
_retry_state: dict[tuple[int, str], dict[str, Any]] = {}
_retry_seq: int = 0
_provider_cooldowns: dict[int | str, float] = {}
PROVIDER_COOLDOWN_SECONDS = 60.0
_EXECUTION_ENABLED_KEY = "ready_execution_enabled"


def is_card_active(card_id: int) -> bool:
    """Return True if the given card is currently being processed by a worker."""
    return card_id in _active_jobs or (_current_job is not None and _current_job.get("card_id") == card_id)


def _sync_current_job() -> None:
    global _current_job
    _current_job = next(iter(_active_jobs.values()), None)


def _resolve_stage_provider(stage: str) -> tuple[int | str, str]:
    """Return (provider_key, provider_name) for a worker stage."""
    from .llm import resolve_llm_target
    target = resolve_llm_target(_STAGE_ROUTE_KEYS.get(stage, "default"))
    provider_key: int | str = target.provider_id if target.provider_id is not None else "default"
    provider_name = target.provider_name or "Default"
    return provider_key, provider_name


def is_execution_enabled() -> bool:
    """Whether Ready and resumed execution jobs may be picked up (defaults on)."""
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (_EXECUTION_ENABLED_KEY,)).fetchone()
    return row is None or row["value"] != "0"


def set_execution_enabled(enabled: bool) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_EXECUTION_ENABLED_KEY, "1" if enabled else "0"),
        )


def _now_monotonic() -> float:
    return time.monotonic()


def _backoff_seconds(retry_count: int) -> float:
    return min(RETRY_BACKOFF_MAX_SECONDS, RETRY_BACKOFF_BASE_SECONDS * (2 ** max(0, retry_count - 1)))


def reset_retry_state() -> None:
    """Clear all in-memory retry/backoff state (primarily for tests)."""
    global _retry_seq
    _retry_state.clear()
    _provider_cooldowns.clear()
    _retry_seq = 0


def reset_provider_cooldowns() -> None:
    """Clear all in-memory provider cooldowns."""
    _provider_cooldowns.clear()


def clear_failed_card(card_id: int) -> None:
    """Clear any retry/backoff entries for a card so edits or manual retries run immediately."""
    for entry in [e for e in _retry_state if e[0] == card_id]:
        _retry_state.pop(entry, None)


async def update_current_job_label(card_id: int, stage_label: str) -> None:
    """Update the active job's display label (e.g. current triage pass) and notify the UI."""
    job = _active_jobs.get(card_id) or (_current_job if _current_job and _current_job.get("card_id") == card_id else None)
    if job is not None:
        job["stage_label"] = stage_label
        from .agent import emit
        await emit({"type": "queue_updated", "data": {}})


def _get_retry_state(card_id: int, status: str) -> dict[str, Any] | None:
    if status in ("ready", "in_progress"):
        return (
            _retry_state.get((card_id, status))
            or _retry_state.get((card_id, "ready"))
            or _retry_state.get((card_id, "in_progress"))
        )
    return _retry_state.get((card_id, status))


def get_work_queue() -> dict[str, Any]:
    """Single-file ticket queue: one active job, pending sorted by readiness, priority, retry order, and FIFO."""
    from .llm import get_queue_stats
    now_mono = _now_monotonic()
    candidates: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    placeholders = ",".join("?" for _ in _QUEUED_STATUSES)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT id, project_id, parent_card_id, title, status, priority, queue_order FROM cards WHERE status IN ({placeholders}) ORDER BY priority DESC, id ASC",
            _QUEUED_STATUSES,
        ).fetchall()
        for r in rows:
            status = r["status"]
            if is_card_active(r["id"]):
                continue
            if has_replanning_parent(conn, r["parent_card_id"]):
                continue
            if get_unmet_blockers(conn, r["id"]):
                continue
            retry = _get_retry_state(r["id"], status)
            retry_count = retry["retry_count"] if retry else 0
            retry_order = retry["retry_order"] if retry else 0
            remaining = max(0.0, retry["retry_after_mono"] - now_mono) if retry else 0.0
            is_cooling_down = remaining > 0.0
            if is_cooling_down:
                sort_key: tuple[Any, ...] = (1, retry["retry_after_mono"], -r["priority"], r["queue_order"], retry_order, r["id"])
            else:
                sort_key = (0, -r["priority"], r["queue_order"], retry_order, r["id"])
            candidates.append((
                sort_key,
                {
                    "card_id": r["id"],
                    "project_id": r["project_id"],
                    "title": r["title"],
                    "stage": status,
                    "stage_label": _STAGE_LABELS[status],
                    "priority": r["priority"],
                    "queue_order": r["queue_order"],
                    "retry_count": retry_count,
                    "retry_after": retry["retry_after"] if (retry and is_cooling_down) else None,
                    "retry_in_seconds": math.ceil(remaining) if is_cooling_down else 0,
                    "last_error": retry["last_error"] if retry else None,
                },
            ))
    candidates.sort(key=lambda item: item[0])
    pending = [item for _, item in candidates]
    for n, item in enumerate(pending, 1):
        item["position"] = n
    active = list(_active_jobs.values())
    if not active and _current_job is not None:
        active = [_current_job]
    return {
        "current": active[0] if active else None,
        "active": active,
        "pending": pending,
        "llm": get_queue_stats(),
        "execution_enabled": is_execution_enabled(),
    }


def _next_eligible_jobs_sync() -> list[dict[str, Any]]:
    now_mono = _now_monotonic()
    execution_enabled = is_execution_enabled()
    placeholders = ",".join("?" for _ in _QUEUED_STATUSES)
    eligible: list[tuple[tuple[int, int, int, int], Any, str]] = []
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM cards WHERE status IN ({placeholders}) ORDER BY priority DESC, queue_order ASC, id ASC",
            _QUEUED_STATUSES,
        ).fetchall()
        for row in rows:
            status = row["status"]
            if is_card_active(row["id"]):
                continue
            if status in ("ready", "in_progress") and not execution_enabled:
                continue
            if has_replanning_parent(conn, row["parent_card_id"]):
                continue
            if get_unmet_blockers(conn, row["id"]):
                continue
            retry = _get_retry_state(row["id"], status)
            if retry and retry["retry_after_mono"] > now_mono:
                continue
            retry_order = retry["retry_order"] if retry else 0
            eligible.append(((-row["priority"], row["queue_order"], retry_order, row["id"]), row, status))
    if not eligible:
        return []
    eligible.sort(key=lambda item: item[0])

    from .llm import get_provider_concurrency_map, list_available_providers
    available_providers = list_available_providers()
    provider_limits = get_provider_concurrency_map()
    active_provider_counts: dict[int | str, int] = {}
    for j in _active_jobs.values():
        if "provider_key" in j:
            pk = j["provider_key"]
            active_provider_counts[pk] = active_provider_counts.get(pk, 0) + 1
    busy_mutating_projects = {
        j["project_id"] for j in _active_jobs.values() if j.get("stage") in _MUTATING_STAGES
    }

    def has_capacity(pkey: int | str) -> bool:
        return (
            active_provider_counts.get(pkey, 0) < provider_limits.get(pkey, 1)
            and _provider_cooldowns.get(pkey, 0.0) <= now_mono
        )

    selected: list[dict[str, Any]] = []
    for _, row, status in eligible:
        if status in _MUTATING_STAGES and row["project_id"] in busy_mutating_projects:
            continue
        preferred_key, preferred_name = _resolve_stage_provider(status)
        if has_capacity(preferred_key):
            provider_key, provider_name = preferred_key, preferred_name
        else:
            fallback = next(
                ((k, n) for k, n in available_providers if has_capacity(k)),
                None,
            )
            if fallback is None:
                continue
            provider_key, provider_name = fallback
        active_provider_counts[provider_key] = active_provider_counts.get(provider_key, 0) + 1
        if status in _MUTATING_STAGES:
            busy_mutating_projects.add(row["project_id"])
        selected.append({
            "card": dict(row),
            "stage": status,
            "stage_label": _STAGE_LABELS[status],
            "provider_key": provider_key,
            "provider_name": provider_name,
        })
    return selected


def _next_job_sync() -> dict[str, Any] | None:
    jobs = _next_eligible_jobs_sync()
    return jobs[0] if jobs else None


async def _next_eligible_jobs() -> list[dict[str, Any]]:
    return await asyncio.to_thread(_next_eligible_jobs_sync)


async def _next_job() -> dict[str, Any] | None:
    return await asyncio.to_thread(_next_job_sync)


def _get_card_status_sync(card_id: int) -> str | None:
    with get_conn() as conn:
        row = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
    return row["status"] if row else None


async def _run_job(job: dict[str, Any]) -> None:
    from .agent import emit, execute_kanban_card, finalize_kanban_card, ship_kanban_card
    card = job["card"]
    stage = job["stage"]
    if stage == "triage":
        enriched = await run_triage_discovery(card["id"])
        if enriched:
            await emit({"type": "card_updated", "data": enriched})
            await emit({"type": "inbox_updated", "data": {"card_id": card["id"]}})
    elif stage == "breakdown":
        created = await decompose_breakdown_card(card["id"])
        new_status = await asyncio.to_thread(_get_card_status_sync, card["id"]) or "on_deck"
        await emit({"type": "card_updated", "data": {"id": card["id"], "status": new_status}})
        if created or new_status != "breakdown":
            await emit({"type": "inbox_updated", "data": {"card_id": card["id"]}})
    elif stage == "shipping":
        await ship_kanban_card(card)
    elif stage in ("ready_to_merge", "finalizing"):
        await finalize_kanban_card(card)
    else:
        await execute_kanban_card(card)


async def _fail_job_card(job_info: dict[str, Any], reason: str, *, pause_for_review: bool = False) -> None:
    from .agent import emit
    global _retry_seq

    card_id = job_info["card_id"]
    stage = job_info["stage"]
    target_status = (
        ("reviewing" if stage in ("shipping", "ready_to_merge", "finalizing") else "on_deck")
        if pause_for_review
        else _FAILURE_STAGE_TARGET.get(stage, stage)
    )
    now = utc_now()

    with get_conn() as conn:
        row = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
        current_status = row["status"] if row else None
        if current_status is None or current_status not in _QUEUED_STATUSES:
            clear_failed_card(card_id)
            return
        if current_status != target_status:
            conn.execute(
                "UPDATE cards SET status = ?, updated_at = ? WHERE id = ?",
                (target_status, now, card_id),
            )

    prev = next((value for key, value in _retry_state.items() if key[0] == card_id), None)
    if pause_for_review:
        clear_failed_card(card_id)
        stage_display = "Shipping" if stage == "shipping" else "Execution"
        status_display = "Reviewing" if target_status == "reviewing" else "On Deck"
        resume_action = (
            "Resolve the repository state, then approve Ship again."
            if stage == "shipping"
            else "Resolve the repository state, then move this card to Ready to resume."
        )
        inbox_title = f"{stage_display} paused for Git recovery: {job_info['title']}"
        inbox_body = (
            f"Moved to {status_display} because the project has uncommitted changes that prevent safe task-branch "
            f"checkout or commit. Existing files and Git state were left untouched. Error: {reason}\n\n"
            "Inspect the repository's current branch, staged and unstaged diff, and untracked files. Preserve "
            f"the task's edits, separate any unrelated changes, then {resume_action}"
        )
        inbox_item = update_inbox_item(prev["inbox_item_id"], inbox_title, inbox_body) if prev and prev.get("inbox_item_id") else None
        if inbox_item is None:
            inbox_item = create_inbox_item(
                job_info["project_id"],
                card_id,
                "blocker",
                inbox_title,
                inbox_body,
            )
        await emit({"type": "card_updated", "data": {"id": card_id, "status": target_status}})
        await emit({"type": "inbox_updated", "data": inbox_item})
        return

    _retry_seq += 1
    retry_count = (prev["retry_count"] if prev else 0) + 1
    backoff = _backoff_seconds(retry_count)
    retry_after_mono = _now_monotonic() + backoff
    retry_after_iso = (datetime.now(timezone.utc) + timedelta(seconds=backoff)).isoformat()

    stage_display = _STAGE_DISPLAY_NAMES.get(target_status, target_status)
    inbox_title = f"{job_info['stage_label']} failed: {job_info['title']}"
    inbox_body = (
        f"Kept in {stage_display} and re-queued at the end of its priority tier "
        f"(attempt #{retry_count}; retrying in {int(round(backoff))}s). {reason}"
    )

    inbox_item: dict[str, Any] | None = None
    if prev and prev.get("inbox_item_id"):
        inbox_item = update_inbox_item(prev["inbox_item_id"], inbox_title, inbox_body)
    if inbox_item is None:
        inbox_item = create_inbox_item(
            job_info["project_id"],
            card_id,
            "blocker",
            inbox_title,
            inbox_body,
        )

    _retry_state[(card_id, target_status)] = {
        "retry_count": retry_count,
        "retry_order": _retry_seq,
        "retry_after_mono": retry_after_mono,
        "retry_after": retry_after_iso,
        "backoff_seconds": backoff,
        "last_error": reason,
        "inbox_item_id": inbox_item["id"],
    }

    await emit({"type": "card_updated", "data": {"id": card_id, "status": target_status}})
    await emit({"type": "inbox_updated", "data": inbox_item})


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


async def _execute_job(job: dict[str, Any]) -> None:
    import httpx
    from .agent import acquire_agent_busy, emit, release_agent_busy
    from .llm import _override_provider_id

    card = job["card"]
    card_id = card["id"]
    provider_key = job.get("provider_key")
    provider_name = job.get("provider_name")
    if provider_key is None:
        provider_key, provider_name = _resolve_stage_provider(job["stage"])

    override_token = (
        _override_provider_id.set(provider_key) if isinstance(provider_key, int) else None
    )
    job_info: dict[str, Any] = {
        "card_id": card_id,
        "project_id": card["project_id"],
        "title": card["title"],
        "stage": job["stage"],
        "stage_label": job["stage_label"],
        "provider_id": provider_key if isinstance(provider_key, int) else None,
        "provider_key": provider_key,
        "provider_name": provider_name,
        "started_at": utc_now(),
    }
    _active_jobs[card_id] = job_info
    _sync_current_job()
    logger.info(
        "Starting worker job: card #%s (%s) stage=%s provider=%s",
        job_info["card_id"],
        job_info["title"],
        job_info["stage"],
        provider_name,
    )
    from .scheduler import cancel_registry

    current_task = asyncio.current_task()
    task_key = f"card:{card_id}"
    if current_task is not None:
        cancel_registry.register(task_key, current_task)
    await acquire_agent_busy(card["project_id"], card_id)
    await emit({"type": "queue_updated", "data": {}})
    try:
        await _run_job(job)
        after_status = await asyncio.to_thread(_get_card_status_sync, card_id)
        stalled = (
            after_status == job_info["stage"]
            or (job_info["stage"] == "ready" and after_status == "in_progress")
        )
        if stalled:
            reason = (
                f"Worker completed stage '{job_info['stage']}' without advancing card #{card_id} "
                f"(status remained '{after_status}')."
            )
            logger.warning("%s Keeping card in queue with backoff to prevent spin-loop.", reason)
            await _fail_job_card(job_info, reason)
            await emit({"type": "error", "data": reason})
        else:
            clear_failed_card(card_id)
            logger.info(
                "Completed worker job: card #%s (%s) %s -> %s",
                job_info["card_id"],
                job_info["title"],
                job_info["stage"],
                after_status,
            )
    except asyncio.CancelledError:
        if cancel_registry.was_cancelled(task_key):
            logger.info("Worker job cancelled by user: card #%s (%s)", card_id, job_info["title"])
            now = utc_now()
            with get_conn() as conn:
                cur = conn.execute(
                    "UPDATE cards SET status = 'on_deck', updated_at = ? WHERE id = ? AND status = 'in_progress'",
                    (now, card_id),
                )
                moved = cur.rowcount > 0
            if moved:
                await emit({"type": "card_updated", "data": {"id": card_id, "status": "on_deck"}})
        else:
            reason = f"Card #{card_id} ({job_info['stage_label']}) was cancelled unexpectedly."
            logger.warning("Unexpected cancellation of worker job: card #%s (%s)", card_id, job_info["title"])
            await _fail_job_card(job_info, reason)
            await emit({"type": "error", "data": reason})
    except Exception as exc:
        logger.exception(
            "Worker job failed: card #%s (%s) stage=%s",
            job_info["card_id"],
            job_info["title"],
            job_info["stage"],
        )
        is_unreachable = isinstance(exc, (httpx.ConnectError, httpx.TimeoutException, ConnectionError, TimeoutError))
        if is_unreachable:
            _provider_cooldowns[provider_key] = _now_monotonic() + PROVIDER_COOLDOWN_SECONDS
            clear_failed_card(card_id)
            logger.warning(
                "Provider %s unreachable (%s); cooling down for %.0fs and re-queuing card #%s",
                provider_name,
                exc,
                PROVIDER_COOLDOWN_SECONDS,
                card_id,
            )
            await emit({
                "type": "error",
                "data": f"Provider {provider_name} unreachable for Card #{card_id} ({job_info['stage_label']}): {exc}",
            })
        else:
            await _fail_job_card(
                job_info,
                f"Error: {exc}",
                pause_for_review=isinstance(exc, DirtyWorktreeError),
            )
            await emit({"type": "error", "data": f"Card #{card_id} ({job_info['stage_label']}) failed: {exc}"})
    finally:
        cancel_registry.unregister(task_key, current_task)
        if override_token is not None:
            _override_provider_id.reset(override_token)
        _active_jobs.pop(card_id, None)
        _sync_current_job()
        await release_agent_busy(card["project_id"], card_id)
        await emit({"type": "queue_updated", "data": {}})


async def _run_worker_iteration() -> bool:
    """Pick up all currently eligible jobs (up to 1 per provider) and run them to completion."""
    from .llm import is_llm_ready

    if not is_llm_ready():
        return False
    jobs = await _next_eligible_jobs()
    if not jobs:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT project_id FROM project_knowledge WHERE status IN ('static_only', 'stale') ORDER BY updated_at ASC LIMIT 1"
            ).fetchone()
        if row:
            from .knowledge import synthesize_project_knowledge
            await synthesize_project_knowledge(row["project_id"])
            return True
        return False
    if len(jobs) == 1:
        await _execute_job(jobs[0])
    else:
        await asyncio.gather(*(_execute_job(job) for job in jobs))
    return True


async def kanban_worker_loop() -> None:
    """Process queued tickets concurrently, limited to one active job per LLM provider."""
    from .agent import emit
    from .llm import get_llm_status, is_llm_ready, wait_for_llm_ready
    _kanban_running = True
    running_tasks: set[asyncio.Task[None]] = set()
    # Yield so FastAPI/Uvicorn finishes lifespan startup and binds its HTTP socket immediately.
    await asyncio.sleep(0.5)
    try:
        recovered = await asyncio.to_thread(recover_interrupted_work)
        if recovered:
            logger.info("Recovered %d interrupted in_progress card(s) on startup", len(recovered))
    except Exception as exc:
        logger.exception("Startup recovery failed")
        await emit({"type": "error", "data": f"recovery failed: {exc}"})
    waiting_logged = False
    while _kanban_running:
        if not is_llm_ready():
            if not waiting_logged:
                logger.info(
                    "LLM is %s; holding Kanban worker until LLM is ready.",
                    get_llm_status()["state"],
                )
                waiting_logged = True
            await wait_for_llm_ready()
            logger.info("LLM is ready; resuming Kanban worker.")
            waiting_logged = False
            continue

        running_tasks = {t for t in running_tasks if not t.done()}
        dispatched = False
        try:
            jobs = await _next_eligible_jobs()
            for job in jobs:
                card_id = job["card"]["id"]
                if card_id in _active_jobs:
                    continue
                _active_jobs[card_id] = {
                    "card_id": card_id,
                    "project_id": job["card"]["project_id"],
                    "title": job["card"]["title"],
                    "stage": job["stage"],
                    "stage_label": job["stage_label"],
                    "provider_id": job["provider_key"] if isinstance(job["provider_key"], int) else None,
                    "provider_key": job["provider_key"],
                    "provider_name": job["provider_name"],
                    "started_at": utc_now(),
                }
                task = asyncio.create_task(_execute_job(job))
                running_tasks.add(task)
                dispatched = True
        except Exception as exc:
            logger.exception("Worker loop error outside job execution")
            await emit({"type": "error", "data": f"Worker loop error: {exc}"})
            await emit({"type": "queue_updated", "data": {}})

        await asyncio.sleep(1.0 if (dispatched or running_tasks) else 3.0)
