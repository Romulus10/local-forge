import asyncio
import re
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from .agent import (
    clear_failed_card,
    configure_logging,
    emit,
    get_agent_status,
    get_work_queue,
    kanban_worker_loop,
    register_listener,
    run_agent_turn,
    unregister_listener,
)
from .worker import is_execution_enabled, set_execution_enabled
from .config import settings
from .db import (
    SIBLING_READY_STATUSES,
    add_card_dependency,
    enrich_card_dependencies,
    get_conn,
    get_unmet_blockers,
    has_replanning_parent,
    init_db,
    is_replaceable_subtask,
    remove_card_dependency,
    sync_projects_from_disk,
    utc_now,
)
from .git_ops import (
    get_public_git_settings,
    inspect_card_diff,
    resolve_card_workspace,
    save_git_settings,
)
from .inbox import create_inbox_item, get_inbox_item, list_inbox_items
from .llm import (
    LLMNotReadyError,
    Priority,
    chat_completion,
    get_llm_status,
    llm_health_monitor_loop,
    probe_llm_status,
)
from .tools import _resolve_safe

VALID_CARD_STATUSES = {
    "backlog",
    "triage",
    "breakdown",
    "on_deck",
    "ready",
    "in_progress",
    "reviewing",
    "shipping",
    "done",
    "ready_to_merge",
    "finalizing",
    "safe_to_merge",
    "merged",
}


@asynccontextmanager
async def lifespan(_: FastAPI):
    from .mcp_client import mcp_manager
    from .scheduler import scheduler_loop

    configure_logging()
    await asyncio.to_thread(init_db)
    await asyncio.to_thread(mcp_manager.sync_from_db)
    health_task = asyncio.create_task(llm_health_monitor_loop())
    worker_task = asyncio.create_task(kanban_worker_loop())
    scheduler_task = asyncio.create_task(scheduler_loop())
    try:
        yield
    finally:
        health_task.cancel()
        worker_task.cancel()
        scheduler_task.cancel()
        for task in (health_task, worker_task, scheduler_task):
            try:
                await task
            except asyncio.CancelledError:
                pass
        await mcp_manager.close_all()


app = FastAPI(title="Local Forge API", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class ProjectCreate(BaseModel):
    name: str
    description: str = ""
    path: str | None = None
    workspace_type: str = "git"


class ProjectUpdate(BaseModel):
    description: str | None = None
    workspace_type: str | None = None


class CardCreate(BaseModel):
    title: str
    description: str = ""
    status: str = "backlog"
    priority: int = 0


class CardUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    status: str | None = None
    priority: int | None = None


class RetriageRequest(BaseModel):
    feedback: str


class ChatAttachment(BaseModel):
    name: str
    mime_type: str = ""
    text_content: str | None = None
    data_url: str | None = None


class ChatRequest(BaseModel):
    message: str
    card_id: int | None = None
    attachments: list[ChatAttachment] = []


class SkillUpdate(BaseModel):
    enabled: bool | None = None
    instructions: str | None = None


class FileWriteRequest(BaseModel):
    path: str
    content: str
    card_id: int | None = None


class ReviewCommentInput(BaseModel):
    file_path: str
    line_number: int | None = None
    comment: str


class ReviewSubmitRequest(BaseModel):
    comments: list[ReviewCommentInput] = []
    approve: bool = False


class ShipCardRequest(BaseModel):
    commit_message: str = ""
    merge_to_base: bool = True
    squash: bool = False
    push_to_origin: bool = False
    cleanup_worktree: bool = True


class GitSettingsRequest(BaseModel):
    author_name: str | None = None
    author_email: str | None = None
    https_token: str | None = None


@app.get("/api/health")
async def health() -> dict[str, Any]:
    state = await probe_llm_status()
    return {
        "status": "ok",
        "llm_connected": state == "ready",
        "llm_state": state,
        "model": settings.llm_model,
    }


@app.get("/api/projects")
def list_projects() -> list[dict[str, Any]]:
    with get_conn() as conn:
        sync_projects_from_disk(conn)
        rows = conn.execute("SELECT * FROM projects ORDER BY id ASC").fetchall()
        root = settings.projects_dir.resolve()
        result = []
        for row in rows:
            project_path = Path(row["path"]).resolve()
            try:
                relative_path = str(project_path.relative_to(root))
            except ValueError:
                relative_path = str(project_path)
            result.append({**dict(row), "relative_path": relative_path})
        return result


@app.get("/api/project-directories")
def list_project_directories(path: str = "") -> dict[str, Any]:
    """List immediate directories inside the mounted projects root for the picker."""
    root = settings.projects_dir.resolve()
    requested = Path(path) if path else Path(".")
    if requested.is_absolute():
        raise HTTPException(status_code=400, detail="Directory path must be relative to the mounted repository")
    current = (root / requested).resolve()
    if not current.is_relative_to(root):
        raise HTTPException(status_code=400, detail="Directory path must stay inside the mounted repository")
    if not current.is_dir():
        raise HTTPException(status_code=400, detail="Directory does not exist")

    current_relative = current.relative_to(root)
    directories = []
    for entry in sorted(current.iterdir(), key=lambda item: item.name.lower()):
        if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
            continue
        directories.append({"name": entry.name, "path": str(entry.relative_to(root))})

    parent = current_relative.parent
    parent_path = None if current_relative == Path(".") else ("" if parent == Path(".") else str(parent))
    return {"current_path": "" if current_relative == Path(".") else str(current_relative), "parent_path": parent_path, "directories": directories}


@app.post("/api/projects")
def create_project(body: ProjectCreate) -> dict[str, Any]:
    mount_root = settings.projects_dir.resolve()
    if body.path:
        candidate = Path(body.path)
        if candidate.is_absolute():
            raise HTTPException(status_code=400, detail="Project path must be relative to the mounted repository")
        proj_dir = (mount_root / candidate).resolve()
        if not proj_dir.is_relative_to(mount_root):
            raise HTTPException(status_code=400, detail="Project path must stay inside the mounted repository")
        if not proj_dir.is_dir():
            raise HTTPException(status_code=400, detail="Project directory does not exist")
        project_name = body.name.strip() or proj_dir.name
    else:
        project_name = body.name.strip()
        if not project_name:
            raise HTTPException(status_code=400, detail="Project name is required")
        proj_dir = mount_root / project_name
        proj_dir.mkdir(parents=True, exist_ok=True)
    workspace_type = (body.workspace_type or "git").strip().lower()
    if workspace_type not in {"git", "general"}:
        raise HTTPException(status_code=400, detail="workspace_type must be 'git' or 'general'")
    now = utc_now()
    with get_conn() as conn:
        conn.execute("DELETE FROM deleted_project_paths WHERE path = ?", (str(proj_dir),))
        cur = conn.execute(
            "INSERT INTO projects (name, path, description, workspace_type, created_at) VALUES (?, ?, ?, ?, ?)",
            (project_name, str(proj_dir), body.description, workspace_type, now),
        )
        row = conn.execute("SELECT * FROM projects WHERE id = ?", (cur.lastrowid,)).fetchone()
        return {**dict(row), "relative_path": str(proj_dir.relative_to(mount_root))}


@app.patch("/api/projects/{project_id}")
def update_project(project_id: int, body: ProjectUpdate) -> dict[str, Any]:
    mount_root = settings.projects_dir.resolve()
    fields: list[str] = []
    params: list[Any] = []
    if body.description is not None:
        fields.append("description = ?")
        params.append(body.description)
    if body.workspace_type is not None:
        wt = body.workspace_type.strip().lower()
        if wt not in {"git", "general"}:
            raise HTTPException(status_code=400, detail="workspace_type must be 'git' or 'general'")
        fields.append("workspace_type = ?")
        params.append(wt)
    with get_conn() as conn:
        if fields:
            params.append(project_id)
            cur = conn.execute(f"UPDATE projects SET {', '.join(fields)} WHERE id = ?", params)
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Project not found")
        row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Project not found")
        project_path = Path(row["path"]).resolve()
        try:
            relative_path = str(project_path.relative_to(mount_root))
        except ValueError:
            relative_path = str(project_path)
        return {**dict(row), "relative_path": relative_path}


@app.put("/api/projects/{project_id}/path")
def update_project_path(project_id: int, body: ProjectCreate) -> dict[str, Any]:
    mount_root = settings.projects_dir.resolve()
    candidate = Path(body.path or "")
    if not body.path or candidate.is_absolute():
        raise HTTPException(status_code=400, detail="Project path must be relative to the mounted repository")
    project_dir = (mount_root / candidate).resolve()
    if not project_dir.is_relative_to(mount_root):
        raise HTTPException(status_code=400, detail="Project path must stay inside the mounted repository")
    if not project_dir.is_dir():
        raise HTTPException(status_code=400, detail="Project directory does not exist")
    with get_conn() as conn:
        cur = conn.execute("UPDATE projects SET path = ? WHERE id = ?", (str(project_dir), project_id))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Project not found")
        row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return {**dict(row), "relative_path": str(project_dir.relative_to(mount_root))}


@app.delete("/api/projects/{project_id}")
async def delete_project(project_id: int) -> dict[str, bool]:
    with get_conn() as conn:
        project = conn.execute("SELECT id, path FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        conn.execute("INSERT OR IGNORE INTO deleted_project_paths (path) VALUES (?)", (project["path"],))
        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
    await emit({"type": "project_deleted", "data": {"id": project_id}})
    await emit({"type": "queue_updated", "data": {}})
    return {"ok": True}


@app.get("/api/cards")
def list_all_cards(project_id: int | None = None, include_archived: bool = False) -> list[dict[str, Any]]:
    with get_conn() as conn:
        archive_clause = "" if include_archived else "AND c.archived = 0"
        if project_id is not None:
            rows = conn.execute(
                f"""
                SELECT c.*, p.name AS project_name
                FROM cards c
                JOIN projects p ON p.id = c.project_id
                WHERE c.project_id = ? {archive_clause}
                ORDER BY c.priority DESC, c.id ASC
                """,
                (project_id,),
            ).fetchall()
        else:
            where_clause = "" if include_archived else "WHERE c.archived = 0"
            rows = conn.execute(
                f"""
                SELECT c.*, p.name AS project_name
                FROM cards c
                JOIN projects p ON p.id = c.project_id
                {where_clause}
                ORDER BY c.priority DESC, c.id ASC
                """
            ).fetchall()
        return [enrich_card_dependencies(conn, dict(r)) for r in rows]


@app.get("/api/projects/{project_id}/cards")
def list_cards(project_id: int, include_archived: bool = False) -> list[dict[str, Any]]:
    with get_conn() as conn:
        archive_clause = "" if include_archived else "AND archived = 0"
        rows = conn.execute(
            f"SELECT * FROM cards WHERE project_id = ? {archive_clause} ORDER BY priority DESC, id ASC",
            (project_id,),
        ).fetchall()
        return [enrich_card_dependencies(conn, dict(r)) for r in rows]


@app.post("/api/projects/{project_id}/cards")
async def create_card(project_id: int, body: CardCreate) -> dict[str, Any]:
    if body.status not in VALID_CARD_STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status: {body.status}")
    now = utc_now()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (project_id, body.title, body.description, body.status, body.priority, now, now),
        )
        card_id = cur.lastrowid
        proj = conn.execute("SELECT path FROM projects WHERE id = ?", (project_id,)).fetchone()
    if proj and (Path(proj["path"]) / ".git").exists():
        from .git_ops import ensure_parent_worktree

        await asyncio.to_thread(ensure_parent_worktree, card_id)
    with get_conn() as conn:
        card = dict(conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone())
    await emit({"type": "card_updated", "data": card})
    await emit({"type": "queue_updated", "data": {}})
    return card


@app.patch("/api/cards/{card_id}")
async def update_card(card_id: int, body: CardUpdate) -> dict[str, Any]:
    if body.status is not None and body.status not in VALID_CARD_STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status: {body.status}")
    now = utc_now()
    paused_children: list[dict[str, Any]] = []
    merged_children: list[dict[str, Any]] = []
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Card not found")
        title = body.title if body.title is not None else existing["title"]
        desc = body.description if body.description is not None else existing["description"]
        status = body.status if body.status is not None else existing["status"]
        if existing["parent_card_id"] is not None and status in ("ready_to_merge", "finalizing") and existing["status"] != status:
            target_label = "Ready to Merge" if status == "ready_to_merge" else "Finalizing"
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Subtask #{card_id} cannot enter {target_label} directly. "
                    f"Run Prepare Merge on parent card #{existing['parent_card_id']} instead."
                ),
            )
        if status == "in_progress" and existing["status"] != "in_progress":
            unmet = get_unmet_blockers(conn, card_id)
            if unmet:
                names = ", ".join(f"#{b['id']} ({b['title']})" for b in unmet)
                raise HTTPException(
                    status_code=409,
                    detail=f"Card #{card_id} cannot move to In Progress while blocked by: {names}",
                )
        if status in ("triage", "breakdown") and existing["status"] != status:
            target_label = "Triage" if status == "triage" else "Breakdown"
            if existing["parent_card_id"] is not None and status == "breakdown":
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Subtask #{card_id} cannot move to Breakdown. "
                        "Move it to Triage to re-plan in-place, or re-triage its parent card."
                    ),
                )
            if existing["status"] == "in_progress":
                raise HTTPException(
                    status_code=409,
                    detail=f"Card #{card_id} cannot move to {target_label} while it is In Progress.",
                )
            if existing["status"] == "done" and status not in ("ready_to_merge", "finalizing", "safe_to_merge", "merged"):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Card #{card_id} is Done and cannot move directly to {target_label}. "
                        "Move it to Backlog or On Deck first to reopen, or create a follow-up ticket."
                    ),
                )
            if existing["parent_card_id"] is None:
                active_children = conn.execute(
                    "SELECT id, title FROM cards WHERE parent_card_id = ? AND status = 'in_progress' ORDER BY id ASC",
                    (card_id,),
                ).fetchall()
                if active_children:
                    names = ", ".join(f"#{r['id']} ({r['title']})" for r in active_children)
                    raise HTTPException(
                        status_code=409,
                        detail=f"Card #{card_id} cannot move to {target_label} while subtask(s) are In Progress: {names}",
                    )
        priority = body.priority if body.priority is not None else existing["priority"]
        if status == "done":
            conn.execute(
                "UPDATE cards SET title = ?, description = ?, status = ?, priority = ?, retriage_feedback = '', updated_at = ? WHERE id = ?",
                (title, desc, status, priority, now, card_id),
            )
        else:
            conn.execute(
                "UPDATE cards SET title = ?, description = ?, status = ?, priority = ?, updated_at = ? WHERE id = ?",
                (title, desc, status, priority, now, card_id),
            )
        if existing["parent_card_id"] is None and status == "merged" and existing["status"] != "merged":
            child_rows = conn.execute(
                "SELECT id FROM cards WHERE parent_card_id = ? AND status IN ('done', 'safe_to_merge')",
                (card_id,),
            ).fetchall()
            if child_rows:
                child_ids = [r["id"] for r in child_rows]
                placeholders = ",".join("?" for _ in child_ids)
                conn.execute(
                    f"UPDATE cards SET status = 'merged', updated_at = ? WHERE id IN ({placeholders})",
                    (now, *child_ids),
                )
                merged_children = [{"id": cid, "status": "merged"} for cid in child_ids]
        if existing["parent_card_id"] is None and status in ("triage", "breakdown") and existing["status"] != status:
            ready_children = conn.execute(
                "SELECT * FROM cards WHERE parent_card_id = ? AND status = 'ready' ORDER BY id ASC",
                (card_id,),
            ).fetchall()
            for child in ready_children:
                if is_replaceable_subtask(child):
                    conn.execute(
                        "UPDATE cards SET status = 'on_deck', updated_at = ? WHERE id = ?",
                        (now, child["id"]),
                    )
                    paused_children.append({"id": child["id"], "status": "on_deck"})
        parent_id = existing["parent_card_id"]
        if parent_id is not None and status in SIBLING_READY_STATUSES:
            siblings = conn.execute("SELECT status FROM cards WHERE parent_card_id = ?", (parent_id,)).fetchall()
            if siblings and all(s["status"] in SIBLING_READY_STATUSES for s in siblings):
                conn.execute(
                    "UPDATE cards SET status = 'reviewing', updated_at = ? WHERE id = ? AND status = 'on_deck'",
                    (now, parent_id),
                )
        card = enrich_card_dependencies(
            conn,
            dict(conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()),
        )
    clear_failed_card(card_id)
    for child in paused_children:
        clear_failed_card(child["id"])
        await emit({"type": "card_updated", "data": child})
    for child in merged_children:
        clear_failed_card(child["id"])
        await emit({"type": "card_updated", "data": child})
    await emit({"type": "card_updated", "data": card})
    await emit({"type": "queue_updated", "data": {}})
    return card


@app.post("/api/cards/{card_id}/retriage")
async def retriage_card(card_id: int, body: RetriageRequest) -> dict[str, Any]:
    feedback = body.feedback.strip()
    if not feedback:
        raise HTTPException(status_code=400, detail="Feedback is required to send a card back for re-triage.")
    now = utc_now()
    paused_children: list[dict[str, Any]] = []
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Card not found")
        if existing["status"] in ("in_progress", "shipping", "finalizing"):
            raise HTTPException(
                status_code=409,
                detail=f"Card #{card_id} cannot be sent back for re-triage while it is {existing['status']}.",
            )
        if existing["parent_card_id"] is None:
            active_children = conn.execute(
                "SELECT id, title FROM cards WHERE parent_card_id = ? AND status = 'in_progress' ORDER BY id ASC",
                (card_id,),
            ).fetchall()
            if active_children:
                names = ", ".join(f"#{r['id']} ({r['title']})" for r in active_children)
                raise HTTPException(
                    status_code=409,
                    detail=f"Card #{card_id} cannot be sent back for re-triage while subtask(s) are In Progress: {names}",
                )
        conn.execute(
            "UPDATE cards SET status = 'triage', retriage_feedback = ?, updated_at = ? WHERE id = ?",
            (feedback, now, card_id),
        )
        if existing["parent_card_id"] is None:
            ready_children = conn.execute(
                "SELECT * FROM cards WHERE parent_card_id = ? AND status = 'ready' ORDER BY id ASC",
                (card_id,),
            ).fetchall()
            for child in ready_children:
                if is_replaceable_subtask(child):
                    conn.execute(
                        "UPDATE cards SET status = 'on_deck', updated_at = ? WHERE id = ?",
                        (now, child["id"]),
                    )
                    paused_children.append({"id": child["id"], "status": "on_deck"})
        card = enrich_card_dependencies(
            conn,
            dict(conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()),
        )
    clear_failed_card(card_id)
    for child in paused_children:
        clear_failed_card(child["id"])
        await emit({"type": "card_updated", "data": child})
    await emit({"type": "card_updated", "data": card})
    await emit({"type": "queue_updated", "data": {}})
    return card


@app.post("/api/cards/{card_id}/promote-subtasks")
async def promote_subtasks(card_id: int) -> dict[str, Any]:
    now = utc_now()
    with get_conn() as conn:
        parent = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not parent:
            raise HTTPException(status_code=404, detail="Card not found")
        to_promote = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM cards WHERE parent_card_id = ? AND status = 'on_deck'",
                (card_id,),
            ).fetchall()
        ]
        cur = conn.execute(
            "UPDATE cards SET status = 'ready', updated_at = ? WHERE parent_card_id = ? AND status = 'on_deck'",
            (now, card_id),
        )
        promoted = cur.rowcount
    for sub_id in to_promote:
        clear_failed_card(sub_id)
    await emit({"type": "card_updated", "data": {"id": card_id, "promoted": promoted}})
    await emit({"type": "queue_updated", "data": {}})
    return {"ok": True, "promoted": promoted}


class CardDependencyRequest(BaseModel):
    blocker_card_id: int


@app.post("/api/cards/{card_id}/dependencies")
async def add_dependency(card_id: int, body: CardDependencyRequest) -> dict[str, Any]:
    with get_conn() as conn:
        try:
            add_card_dependency(conn, card_id, body.blocker_card_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        card = enrich_card_dependencies(conn, dict(row))
    await emit({"type": "card_updated", "data": card})
    await emit({"type": "queue_updated", "data": {}})
    return card


@app.delete("/api/cards/{card_id}/dependencies/{blocker_id}")
async def delete_dependency(card_id: int, blocker_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Card not found")
        remove_card_dependency(conn, card_id, blocker_id)
        card = enrich_card_dependencies(conn, dict(row))
    await emit({"type": "card_updated", "data": card})
    await emit({"type": "queue_updated", "data": {}})
    return card


@app.delete("/api/cards/{card_id}")
async def delete_card(card_id: int) -> dict[str, bool]:
    with get_conn() as conn:
        row = conn.execute("SELECT project_id, worktree_path FROM cards WHERE id = ?", (card_id,)).fetchone()
        if row and row["worktree_path"]:
            proj = conn.execute("SELECT path FROM projects WHERE id = ?", (row["project_id"],)).fetchone()
            wt = Path(row["worktree_path"])
            if proj and wt.exists():
                from .git_ops import _git_env

                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(wt)],
                    cwd=Path(proj["path"]),
                    env=_git_env(),
                    capture_output=True,
                )
        conn.execute("DELETE FROM cards WHERE id = ?", (card_id,))
    clear_failed_card(card_id)
    await emit({"type": "card_updated", "data": {"id": card_id, "deleted": True}})
    await emit({"type": "queue_updated", "data": {}})
    return {"ok": True}


@app.post("/api/cards/{card_id}/archive")
async def archive_card(card_id: int) -> dict[str, Any]:
    now = utc_now()
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Card not found")
        if existing["status"] == "in_progress":
            raise HTTPException(status_code=409, detail=f"Card #{card_id} cannot be archived while in_progress")
        active_child = conn.execute(
            "SELECT id FROM cards WHERE parent_card_id = ? AND status = 'in_progress' LIMIT 1",
            (card_id,),
        ).fetchone()
        if active_child:
            raise HTTPException(
                status_code=409,
                detail=f"Card #{card_id} cannot be archived while subtask #{active_child['id']} is in_progress",
            )
        target_rows = conn.execute(
            "SELECT id FROM cards WHERE (id = ? OR parent_card_id = ?) AND archived = 0",
            (card_id, card_id),
        ).fetchall()
        archived_ids = [r["id"] for r in target_rows]
        conn.execute(
            "UPDATE cards SET archived = 1, updated_at = ? WHERE id = ? OR parent_card_id = ?",
            (now, card_id, card_id),
        )
        updated_rows = conn.execute(
            "SELECT * FROM cards WHERE id = ? OR parent_card_id = ?",
            (card_id, card_id),
        ).fetchall()
        updated_cards = [enrich_card_dependencies(conn, dict(r)) for r in updated_rows]
    for card in updated_cards:
        await emit({"type": "card_updated", "data": card})
    await emit({"type": "queue_updated", "data": {}})
    return {"ok": True, "archived_ids": archived_ids}


@app.post("/api/cards/{card_id}/unarchive")
async def unarchive_card(card_id: int) -> dict[str, Any]:
    now = utc_now()
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Card not found")
        target_rows = conn.execute(
            "SELECT id FROM cards WHERE (id = ? OR parent_card_id = ?) AND archived = 1",
            (card_id, card_id),
        ).fetchall()
        unarchived_ids = [r["id"] for r in target_rows]
        conn.execute(
            "UPDATE cards SET archived = 0, updated_at = ? WHERE id = ? OR parent_card_id = ?",
            (now, card_id, card_id),
        )
        updated_rows = conn.execute(
            "SELECT * FROM cards WHERE id = ? OR parent_card_id = ?",
            (card_id, card_id),
        ).fetchall()
        updated_cards = [enrich_card_dependencies(conn, dict(r)) for r in updated_rows]
    for card in updated_cards:
        await emit({"type": "card_updated", "data": card})
    await emit({"type": "queue_updated", "data": {}})
    return {"ok": True, "unarchived_ids": unarchived_ids}


async def _archive_cards_by_status(
    target_status: str, project_id: int | None = None
) -> dict[str, Any]:
    now = utc_now()
    with get_conn() as conn:
        if project_id is not None:
            rows = conn.execute(
                "SELECT id FROM cards WHERE project_id = ? AND status = ? AND archived = 0",
                (project_id, target_status),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id FROM cards WHERE status = ? AND archived = 0",
                (target_status,),
            ).fetchall()
        archived_ids: list[int] = []
        archived_id_set: set[int] = set()
        updated_cards_by_id: dict[int, dict[str, Any]] = {}
        for row in rows:
            cid = row["id"]
            active_child = conn.execute(
                "SELECT id FROM cards WHERE parent_card_id = ? AND status IN ('in_progress', 'shipping', 'finalizing') LIMIT 1",
                (cid,),
            ).fetchone()
            if active_child:
                continue
            sub_rows = conn.execute(
                "SELECT id FROM cards WHERE (id = ? OR parent_card_id = ?) AND archived = 0",
                (cid, cid),
            ).fetchall()
            if not sub_rows:
                continue
            for r in sub_rows:
                rid = r["id"]
                if rid not in archived_id_set:
                    archived_id_set.add(rid)
                    archived_ids.append(rid)
            conn.execute(
                "UPDATE cards SET archived = 1, updated_at = ? WHERE id = ? OR parent_card_id = ?",
                (now, cid, cid),
            )
            for urow in conn.execute(
                "SELECT * FROM cards WHERE id = ? OR parent_card_id = ?",
                (cid, cid),
            ).fetchall():
                enriched = enrich_card_dependencies(conn, dict(urow))
                updated_cards_by_id[enriched["id"]] = enriched
    for card in updated_cards_by_id.values():
        await emit({"type": "card_updated", "data": card})
    await emit({"type": "queue_updated", "data": {}})
    return {"ok": True, "archived_ids": archived_ids}


@app.post("/api/cards/archive-done")
async def archive_done_cards(project_id: int | None = None) -> dict[str, Any]:
    return await _archive_cards_by_status("done", project_id)


@app.post("/api/cards/archive-merged")
async def archive_merged_cards(project_id: int | None = None) -> dict[str, Any]:
    return await _archive_cards_by_status("merged", project_id)


@app.post("/api/projects/{project_id}/plan")
async def plan_and_decompose(project_id: int, body: CardCreate) -> dict[str, Any]:
    """Place a ticket into 'triage' so the background worker decomposes it into 'on_deck'."""
    now = utc_now()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at)
            VALUES (?, ?, ?, 'triage', ?, ?, ?)
            """,
            (project_id, body.title, body.description, body.priority, now, now),
        )
        parent = dict(conn.execute("SELECT * FROM cards WHERE id = ?", (cur.lastrowid,)).fetchone())
    await emit({"type": "card_updated", "data": parent})
    await emit({"type": "queue_updated", "data": {}})
    return parent


@app.get("/api/projects/{project_id}/messages")
def list_messages(project_id: int, card_id: int | None = None) -> list[dict[str, Any]]:
    with get_conn() as conn:
        if card_id is None:
            rows = conn.execute(
                "SELECT * FROM messages WHERE project_id = ? AND card_id IS NULL ORDER BY id ASC",
                (project_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM messages WHERE project_id = ? AND card_id = ? ORDER BY id ASC",
                (project_id, card_id),
            ).fetchall()
        return [dict(r) for r in rows]


@app.post("/api/projects/{project_id}/chat")
async def chat(project_id: int, body: ChatRequest) -> dict[str, str]:
    from .scheduler import cancel_registry

    task_key = f"card:{body.card_id}" if body.card_id is not None else f"chat:{project_id}"
    atts = [a.model_dump() for a in body.attachments] if body.attachments else None
    task = asyncio.create_task(run_agent_turn(project_id, body.card_id, body.message, attachments=atts))
    cancel_registry.register(task_key, task)
    task.add_done_callback(lambda t, k=task_key: cancel_registry.unregister(k, t))
    return {"status": "started", "task_key": task_key}


@app.get("/api/projects/{project_id}/memories")
def list_memories(project_id: int) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM memories WHERE project_id = ? OR project_id IS NULL ORDER BY id DESC LIMIT 100",
            (project_id,),
        ).fetchall()
        return [dict(r) for r in rows]


@app.delete("/api/memories/{memory_id}")
def delete_memory(memory_id: int) -> dict[str, bool]:
    with get_conn() as conn:
        conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
    return {"ok": True}


@app.get("/api/skills")
def list_skills() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM skills ORDER BY use_count DESC, id DESC").fetchall()
        return [dict(r) for r in rows]


@app.patch("/api/skills/{skill_id}")
def update_skill(skill_id: int, body: SkillUpdate) -> dict[str, Any]:
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM skills WHERE id = ?", (skill_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Skill not found")
        enabled = int(body.enabled) if body.enabled is not None else existing["enabled"]
        instr = body.instructions if body.instructions is not None else existing["instructions"]
        conn.execute(
            "UPDATE skills SET enabled = ?, instructions = ?, updated_at = ? WHERE id = ?",
            (enabled, instr, utc_now(), skill_id),
        )
        return dict(conn.execute("SELECT * FROM skills WHERE id = ?", (skill_id,)).fetchone())


@app.delete("/api/skills/{skill_id}")
def delete_skill(skill_id: int) -> dict[str, bool]:
    with get_conn() as conn:
        conn.execute("DELETE FROM skills WHERE id = ?", (skill_id,))
    return {"ok": True}


@app.get("/api/cards/{card_id}/diff")
def get_card_diff(card_id: int) -> dict[str, Any]:
    try:
        return inspect_card_diff(card_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.put("/api/projects/{project_id}/file")
def save_project_file(project_id: int, body: FileWriteRequest) -> dict[str, Any]:
    try:
        workspace = resolve_card_workspace(project_id, body.card_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    target = _resolve_safe(workspace, body.path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body.content, encoding="utf-8")
    return {"ok": True, "path": body.path}


@app.get("/api/git/settings")
def read_git_settings() -> dict[str, Any]:
    return get_public_git_settings()


@app.put("/api/git/settings")
def update_git_settings_endpoint(body: GitSettingsRequest) -> dict[str, Any]:
    return save_git_settings(
        author_name=body.author_name,
        author_email=body.author_email,
        https_token=body.https_token,
    )


@app.post("/api/cards/{card_id}/review")
async def submit_card_review(card_id: int, body: ReviewSubmitRequest) -> dict[str, Any]:
    now = utc_now()
    created_children: list[dict[str, Any]] = []
    review_notes: list[tuple[str, str, str]] = []
    with get_conn() as conn:
        parent = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not parent:
            raise HTTPException(status_code=404, detail="Card not found")

        for item in body.comments:
            loc = f"{item.file_path}:{item.line_number}" if item.line_number else item.file_path
            short = item.comment.strip().splitlines()[0][:50]
            title = f"[Review] {loc} — {short}"
            desc = (
                f"Review comment on parent task #{card_id} ({parent['title']}):\n"
                f"File: {loc}\n\n"
                f"{item.comment.strip()}"
            )
            cur = conn.execute(
                """
                INSERT INTO cards (project_id, parent_card_id, title, description, status, priority, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'on_deck', ?, ?, ?)
                """,
                (parent["project_id"], card_id, title, desc, parent["priority"], now, now),
            )
            child = dict(conn.execute("SELECT * FROM cards WHERE id = ?", (cur.lastrowid,)).fetchone())
            created_children.append(child)
            review_notes.append((item.file_path, loc, item.comment.strip()))

        if body.approve and not body.comments:
            # Approval enters the shipping stage, where the worker merges the
            # reviewed worktree and marks the card done after a successful ship.
            parent_id = parent["parent_card_id"]
            if parent_id is not None:
                conn.execute("UPDATE cards SET status = 'reviewing', updated_at = ? WHERE id = ?", (now, card_id))
                siblings = conn.execute("SELECT status FROM cards WHERE parent_card_id = ?", (parent_id,)).fetchall()
                if siblings and all(s["status"] in SIBLING_READY_STATUSES for s in siblings):
                    conn.execute(
                        "UPDATE cards SET status = 'reviewing', updated_at = ? WHERE id = ? AND status = 'on_deck'",
                        (now, parent_id),
                    )
            else:
                conn.execute("UPDATE cards SET status = 'shipping', updated_at = ? WHERE id = ?", (now, card_id))

    await emit({"type": "card_updated", "data": {"id": card_id}})
    await emit({"type": "queue_updated", "data": {}})
    # Learn from reviewer feedback (deterministic, anchored to the file)
    try:
        from .memory import add_memory
        with get_conn() as conn:
            prow = conn.execute("SELECT project_id, title FROM cards WHERE id = ?", (card_id,)).fetchone()
            proot = conn.execute("SELECT path FROM projects WHERE id = ?", (prow["project_id"],)).fetchone() if prow else None
        if prow and proot:
            for fp, loc, text in review_notes:
                add_memory(prow["project_id"], f"Reviewer feedback on {loc}: {text[:400]}", "review,convention,feedback",
                           card_id, [fp] if fp else [], Path(proot["path"]))
    except Exception:
        pass

    return {"ok": True, "created_children": created_children}


class MindMapAnnotateRequest(BaseModel):
    path: str
    symbols: list[str] = []


@app.get("/api/projects/{project_id}/mindmap")
def get_project_mindmap(project_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        proj = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not proj:
            raise HTTPException(status_code=404, detail="Project not found")

    from .repomap import IGNORE_DIRS

    root = Path(proj["path"]).resolve()
    ignore_dirs = IGNORE_DIRS | {".next"}
    sym_re = re.compile(r"^(?:export\s+)?(?:async\s+)?(?:def|class|function|interface|type)\s+([A-Za-z_][A-Za-z0-9_]*)", re.MULTILINE)

    def scan(p: Path, depth: int = 0) -> dict[str, Any]:
        rel = "." if p == root else str(p.relative_to(root))
        if p.is_dir():
            children = []
            if depth < 4:
                for child in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                    if child.name.startswith(".") or child.name in ignore_dirs:
                        continue
                    children.append(scan(child, depth + 1))
            return {"id": rel, "name": p.name, "kind": "dir", "children": children, "symbols": []}

        symbols: list[str] = []
        if p.suffix in {".py", ".ts", ".tsx", ".js", ".jsx"}:
            try:
                text = p.read_text(encoding="utf-8", errors="replace")[:20000]
                symbols = sym_re.findall(text)[:12]
            except Exception:
                pass
        return {"id": rel, "name": p.name, "kind": "file", "children": [], "symbols": symbols}

    return {"root": scan(root)}


@app.post("/api/projects/{project_id}/mindmap/annotate")
async def annotate_mindmap_node(project_id: int, body: MindMapAnnotateRequest) -> dict[str, str]:
    with get_conn() as conn:
        proj = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not proj:
            raise HTTPException(status_code=404, detail="Project not found")

    target = _resolve_safe(Path(proj["path"]), body.path)
    snippet = ""
    if target.is_file():
        snippet = target.read_text(encoding="utf-8", errors="replace")[:2000]

    prompt = (
        f"Summarize the architectural role of '{body.path}' in 2 concise sentences.\n"
        f"Symbols: {', '.join(body.symbols) or 'none'}\n"
        f"Snippet:\n{snippet}"
    )
    try:
        resp = await chat_completion(
            [{"role": "user", "content": prompt}],
            temperature=0.2,
            max_tokens=180,
            priority=Priority.HIGH,
            wait_timeout=settings.llm_sync_wait_timeout,
            route_key="chat",
        )
    except LLMNotReadyError as exc:
        state = get_llm_status()["state"]
        state_desc = "loading the model" if state == "loading" else "starting up"
        raise HTTPException(
            status_code=503,
            detail=f"LLM is still {state_desc}; please try again shortly.",
        ) from exc
    summary = resp["choices"][0]["message"]["content"] or "No summary generated."
    return {"summary": summary.strip()}


class InboxCreateRequest(BaseModel):
    project_id: int
    card_id: int | None = None
    category: str = "report"
    title: str
    body: str


class InboxUpdateRequest(BaseModel):
    is_read: bool | None = None
    archived: bool | None = None


class QueueReorderRequest(BaseModel):
    card_ids: list[int]


@app.get("/api/projects/{project_id}/repomap")
def get_project_repomap(project_id: int) -> dict[str, Any]:
    from .repomap import get_repo_map
    with get_conn() as conn:
        row = conn.execute("SELECT path FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Project not found")
    return {"repomap": get_repo_map(project_id, Path(row["path"]))}


class KnowledgeUpdateRequest(BaseModel):
    brief_markdown: str


@app.get("/api/projects/{project_id}/knowledge")
def get_project_knowledge_endpoint(project_id: int) -> dict[str, Any]:
    from .knowledge import get_project_knowledge
    data = get_project_knowledge(project_id)
    if not data:
        raise HTTPException(status_code=404, detail="Project not found")
    return data


@app.put("/api/projects/{project_id}/knowledge")
def update_project_knowledge_endpoint(project_id: int, req: KnowledgeUpdateRequest) -> dict[str, Any]:
    from .knowledge import update_project_brief
    with get_conn() as conn:
        if not conn.execute("SELECT id FROM projects WHERE id = ?", (project_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Project not found")
    return update_project_brief(project_id, req.brief_markdown)


@app.post("/api/projects/{project_id}/knowledge/scan")
async def scan_project_knowledge_endpoint(project_id: int) -> dict[str, Any]:
    from .knowledge import run_static_scan, synthesize_project_knowledge
    with get_conn() as conn:
        if not conn.execute("SELECT id FROM projects WHERE id = ?", (project_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Project not found")
    state = await asyncio.to_thread(run_static_scan, project_id)
    asyncio.create_task(synthesize_project_knowledge(project_id))
    return state


@app.get("/api/queue")
def get_queue() -> dict[str, Any]:
    return get_work_queue()


class ExecutionToggleRequest(BaseModel):
    enabled: bool


@app.put("/api/queue/execution")
async def update_execution_enabled(body: ExecutionToggleRequest) -> dict[str, bool]:
    set_execution_enabled(body.enabled)
    await emit({"type": "queue_updated", "data": {}})
    return {"enabled": is_execution_enabled()}


@app.put("/api/queue/order")
async def reorder_queue(body: QueueReorderRequest) -> dict[str, bool]:
    queued_statuses = ("triage", "breakdown", "ready", "in_progress", "shipping", "ready_to_merge", "finalizing")
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT id, parent_card_id FROM cards WHERE status IN ({','.join('?' for _ in queued_statuses)})",
            queued_statuses,
        ).fetchall()
        from .worker import is_card_active
        pending_rows = [
            row for row in rows
            if not is_card_active(row["id"])
            and not has_replanning_parent(conn, row["parent_card_id"])
            and not get_unmet_blockers(conn, row["id"])
        ]
        queued_ids = {row["id"] for row in pending_rows}
        if len(body.card_ids) != len(set(body.card_ids)) or set(body.card_ids) != queued_ids:
            raise HTTPException(status_code=400, detail="card_ids must contain every pending card exactly once")
        for rank, card_id in enumerate(body.card_ids):
            conn.execute("UPDATE cards SET queue_order = ? WHERE id = ?", (rank, card_id))
    await emit({"type": "queue_updated", "data": {}})
    return {"ok": True}


@app.get("/api/inbox")
def get_inbox(project_id: int | None = None, include_archived: bool = False) -> list[dict[str, Any]]:
    return list_inbox_items(project_id=project_id, include_archived=include_archived)


@app.post("/api/inbox")
async def post_inbox_item(body: InboxCreateRequest) -> dict[str, Any]:
    item = create_inbox_item(body.project_id, body.card_id, body.category, body.title, body.body)
    await emit({"type": "inbox_updated", "data": item})
    return item


@app.patch("/api/inbox/{item_id}")
async def update_inbox_item(item_id: int, body: InboxUpdateRequest) -> dict[str, Any]:
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM inbox_items WHERE id = ?", (item_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Inbox item not found")
        is_read = int(body.is_read) if body.is_read is not None else existing["is_read"]
        archived = int(body.archived) if body.archived is not None else existing["archived"]
        conn.execute(
            "UPDATE inbox_items SET is_read = ?, archived = ? WHERE id = ?",
            (is_read, archived, item_id),
        )
    updated = get_inbox_item(item_id)
    assert updated is not None
    await emit({"type": "inbox_updated", "data": updated})
    return updated


@app.post("/api/inbox/mark-all-read")
async def mark_all_inbox_read(project_id: int | None = None) -> dict[str, Any]:
    with get_conn() as conn:
        if project_id is None:
            cur = conn.execute("UPDATE inbox_items SET is_read = 1 WHERE is_read = 0 AND archived = 0")
        else:
            cur = conn.execute(
                "UPDATE inbox_items SET is_read = 1 WHERE project_id = ? AND is_read = 0 AND archived = 0",
                (project_id,),
            )
        updated_count = cur.rowcount
    await emit({"type": "inbox_updated", "data": {"marked_read": updated_count}})
    return {"ok": True, "marked_read": updated_count}


@app.post("/api/inbox/archive-read")
async def archive_read_inbox(project_id: int | None = None) -> dict[str, Any]:
    with get_conn() as conn:
        if project_id is None:
            cur = conn.execute("UPDATE inbox_items SET archived = 1 WHERE is_read = 1 AND archived = 0")
        else:
            cur = conn.execute(
                "UPDATE inbox_items SET archived = 1 WHERE project_id = ? AND is_read = 1 AND archived = 0",
                (project_id,),
            )
        archived_count = cur.rowcount
    await emit({"type": "inbox_updated", "data": {"archived_read": archived_count}})
    return {"ok": True, "archived_read": archived_count}


@app.delete("/api/inbox/{item_id}")
async def delete_inbox_item(item_id: int) -> dict[str, bool]:
    with get_conn() as conn:
        conn.execute("DELETE FROM inbox_items WHERE id = ?", (item_id,))
    await emit({"type": "inbox_updated", "data": {"deleted": item_id}})
    return {"ok": True}


def _mask_api_key(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if val.startswith("$"):
        return val
    if len(val) <= 4:
        return "••••"
    return "••••" + val[-4:]


def _serialize_provider(row: Any) -> dict[str, Any]:
    raw_key = row["api_key"] or ""
    keys = row.keys() if hasattr(row, "keys") else ()
    return {
        "id": row["id"],
        "name": row["name"],
        "base_url": row["base_url"],
        "api_key_masked": _mask_api_key(raw_key),
        "has_api_key": bool(raw_key.strip()),
        "default_model": row["default_model"],
        "ctx_size": row["ctx_size"],
        "max_concurrency": int(row["max_concurrency"] or 1) if "max_concurrency" in keys else 1,
        "is_default": bool(row["is_default"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class LLMProviderCreate(BaseModel):
    name: str
    base_url: str
    api_key: str = ""
    default_model: str = ""
    ctx_size: int = 16384
    max_concurrency: int | None = None
    is_default: bool = False


class LLMProviderUpdate(BaseModel):
    name: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    default_model: str | None = None
    ctx_size: int | None = None
    max_concurrency: int | None = None
    is_default: bool | None = None


class LLMRouteUpsert(BaseModel):
    provider_id: int
    model_name: str
    ctx_size: int | None = None


KNOWN_ROUTE_KEYS = [
    "default",
    "chat",
    "triage",
    "breakdown",
    "in_progress",
    "reviewing",
    "memory",
]


@app.get("/api/llm/providers")
def list_llm_providers() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM llm_providers ORDER BY is_default DESC, id ASC").fetchall()
    return [_serialize_provider(r) for r in rows]


@app.post("/api/llm/providers")
def create_llm_provider(body: LLMProviderCreate) -> dict[str, Any]:
    from .llm import default_max_concurrency_for_url

    name = body.name.strip()
    base_url = body.base_url.strip().rstrip("/")
    if not name or not base_url:
        raise HTTPException(status_code=400, detail="Provider name and base_url are required.")
    max_concurrency = (
        max(1, body.max_concurrency)
        if body.max_concurrency is not None
        else default_max_concurrency_for_url(base_url)
    )
    now = utc_now()
    with get_conn() as conn:
        if body.is_default:
            conn.execute("UPDATE llm_providers SET is_default = 0")
        try:
            cur = conn.execute(
                """
                INSERT INTO llm_providers (name, base_url, api_key, default_model, ctx_size, max_concurrency, is_default, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    base_url,
                    body.api_key.strip(),
                    body.default_model.strip(),
                    max(1024, body.ctx_size),
                    max_concurrency,
                    1 if body.is_default else 0,
                    now,
                    now,
                ),
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not create provider: {exc}") from exc
        row = conn.execute("SELECT * FROM llm_providers WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _serialize_provider(row)


@app.patch("/api/llm/providers/{provider_id}")
def update_llm_provider(provider_id: int, body: LLMProviderUpdate) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM llm_providers WHERE id = ?", (provider_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Provider not found")
        name = body.name.strip() if body.name is not None else row["name"]
        base_url = body.base_url.strip().rstrip("/") if body.base_url is not None else row["base_url"]
        api_key = body.api_key.strip() if body.api_key is not None else row["api_key"]
        default_model = body.default_model.strip() if body.default_model is not None else row["default_model"]
        ctx_size = max(1024, body.ctx_size) if body.ctx_size is not None else row["ctx_size"]
        max_concurrency = (
            max(1, body.max_concurrency)
            if body.max_concurrency is not None
            else int(row["max_concurrency"] or 1)
        )
        is_default = (1 if body.is_default else 0) if body.is_default is not None else row["is_default"]
        if body.is_default:
            conn.execute("UPDATE llm_providers SET is_default = 0 WHERE id != ?", (provider_id,))
        conn.execute(
            """
            UPDATE llm_providers
            SET name = ?, base_url = ?, api_key = ?, default_model = ?, ctx_size = ?, max_concurrency = ?, is_default = ?, updated_at = ?
            WHERE id = ?
            """,
            (name, base_url, api_key, default_model, ctx_size, max_concurrency, is_default, utc_now(), provider_id),
        )
        updated = conn.execute("SELECT * FROM llm_providers WHERE id = ?", (provider_id,)).fetchone()
    return _serialize_provider(updated)


@app.delete("/api/llm/providers/{provider_id}")
def delete_llm_provider(provider_id: int) -> dict[str, bool]:
    with get_conn() as conn:
        total = conn.execute("SELECT COUNT(*) AS cnt FROM llm_providers").fetchone()["cnt"]
        if total <= 1:
            raise HTTPException(status_code=400, detail="Cannot delete the only configured LLM provider.")
        row = conn.execute("SELECT * FROM llm_providers WHERE id = ?", (provider_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Provider not found")
        was_default = bool(row["is_default"])
        conn.execute("DELETE FROM llm_providers WHERE id = ?", (provider_id,))
        if was_default:
            conn.execute(
                "UPDATE llm_providers SET is_default = 1 WHERE id = (SELECT id FROM llm_providers ORDER BY id ASC LIMIT 1)"
            )
    return {"ok": True}


async def _fetch_provider_models(base_url: str, raw_api_key: str) -> tuple[list[str], str | None]:
    import httpx
    from .llm import _resolve_api_key

    url = f"{base_url.rstrip('/')}/models"
    key = _resolve_api_key(raw_api_key)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        models = [m["id"] for m in (data.get("data") or []) if isinstance(m, dict) and m.get("id")]
        return models, None
    except Exception as exc:
        return [], str(exc)


@app.post("/api/llm/providers/{provider_id}/test")
async def test_llm_provider(provider_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM llm_providers WHERE id = ?", (provider_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Provider not found")
    models, err = await _fetch_provider_models(row["base_url"], row["api_key"])
    if err:
        return {"ok": False, "models": [], "error": err}
    return {"ok": True, "models": models, "error": None}


@app.get("/api/llm/providers/{provider_id}/models")
async def list_provider_models(provider_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM llm_providers WHERE id = ?", (provider_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Provider not found")
    models, err = await _fetch_provider_models(row["base_url"], row["api_key"])
    return {"models": models, "error": err}


@app.get("/api/llm/routes")
def list_llm_routes() -> dict[str, Any]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT r.route_key, r.provider_id, r.model_name, r.ctx_size, r.updated_at,
                   p.name AS provider_name
            FROM llm_routes r
            JOIN llm_providers p ON p.id = r.provider_id
            ORDER BY r.route_key ASC
            """
        ).fetchall()
    return {
        "routes": [dict(r) for r in rows],
        "known_route_keys": KNOWN_ROUTE_KEYS,
    }


@app.put("/api/llm/routes/{route_key}")
def upsert_llm_route(route_key: str, body: LLMRouteUpsert) -> dict[str, Any]:
    key = route_key.strip()
    if not key or not body.model_name.strip():
        raise HTTPException(status_code=400, detail="route_key and model_name are required.")
    with get_conn() as conn:
        prov = conn.execute("SELECT id, name FROM llm_providers WHERE id = ?", (body.provider_id,)).fetchone()
        if not prov:
            raise HTTPException(status_code=404, detail="Provider not found")
        now = utc_now()
        conn.execute(
            """
            INSERT INTO llm_routes (route_key, provider_id, model_name, ctx_size, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(route_key) DO UPDATE SET
                provider_id = excluded.provider_id,
                model_name = excluded.model_name,
                ctx_size = excluded.ctx_size,
                updated_at = excluded.updated_at
            """,
            (key, body.provider_id, body.model_name.strip(), body.ctx_size, now),
        )
        row = conn.execute(
            """
            SELECT r.route_key, r.provider_id, r.model_name, r.ctx_size, r.updated_at,
                   p.name AS provider_name
            FROM llm_routes r
            JOIN llm_providers p ON p.id = r.provider_id
            WHERE r.route_key = ?
            """,
            (key,),
        ).fetchone()
    return dict(row)


@app.delete("/api/llm/routes/{route_key}")
def delete_llm_route(route_key: str) -> dict[str, bool]:
    with get_conn() as conn:
        conn.execute("DELETE FROM llm_routes WHERE route_key = ?", (route_key,))
    return {"ok": True}


@app.get("/api/approvals")
async def list_pending_approvals() -> list[dict[str, Any]]:
    from .permissions import approval_manager

    return approval_manager.list_pending()


@app.post("/api/approvals/{approval_id}")
async def resolve_approval(approval_id: str, body: dict[str, Any]) -> dict[str, bool]:
    from .permissions import approval_manager

    approved = bool(body.get("approved", False))
    if not approval_manager.resolve(approval_id, approved):
        raise HTTPException(status_code=404, detail="Approval request not found or already resolved")
    return {"ok": True, "approved": approved}


@app.post("/api/tasks/{task_key}/cancel")
async def cancel_active_task(task_key: str) -> dict[str, bool]:
    from .scheduler import cancel_registry

    if not cancel_registry.cancel(task_key):
        raise HTTPException(status_code=404, detail="Active task not found")
    return {"ok": True, "cancelled": True}


class PermissionSettingsUpdate(BaseModel):
    approval_policy: str


@app.get("/api/settings/permissions")
def get_permission_settings() -> dict[str, Any]:
    from .permissions import VALID_APPROVAL_POLICIES, get_approval_policy

    return {
        "approval_policy": get_approval_policy(),
        "valid_policies": list(VALID_APPROVAL_POLICIES),
    }


@app.put("/api/settings/permissions")
def update_permission_settings(body: PermissionSettingsUpdate) -> dict[str, Any]:
    from .permissions import VALID_APPROVAL_POLICIES, set_approval_policy

    try:
        saved = set_approval_policy(body.approval_policy)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"approval_policy": saved, "valid_policies": list(VALID_APPROVAL_POLICIES)}


@app.get("/api/tools")
async def list_available_tools(workspace_type: str = "git") -> list[dict[str, Any]]:
    from .mcp_client import mcp_manager
    from .permissions import get_tool_tier
    from .tool_registry import tool_registry

    wt = workspace_type if workspace_type in {"git", "general"} else "git"
    tiers = tool_registry.tier_map()
    defs = tool_registry.list_definitions(wt)
    result = [
        {
            "name": d["function"]["name"],
            "description": d["function"].get("description", ""),
            "tier": get_tool_tier(d["function"]["name"], tiers).value,
            "source": "builtin",
        }
        for d in defs
    ]
    for server_name in mcp_manager.list_servers():
        result.append({
            "name": f"mcp:{server_name}",
            "description": f"MCP server '{server_name}'",
            "tier": "system_exec",
            "source": "mcp",
        })
    return result


class MCPServerCreate(BaseModel):
    name: str
    command: str
    args: list[str] = []
    env: dict[str, str] = {}
    enabled: bool = True


@app.get("/api/mcp/servers")
def list_mcp_servers() -> list[dict[str, Any]]:
    import json as _json

    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM mcp_servers ORDER BY id ASC").fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["args"] = _json.loads(d.pop("args_json", "[]") or "[]")
        d["env"] = _json.loads(d.pop("env_json", "{}") or "{}")
        d["enabled"] = bool(d["enabled"])
        out.append(d)
    return out


@app.post("/api/mcp/servers")
def create_mcp_server(body: MCPServerCreate) -> dict[str, Any]:
    import json as _json
    from .mcp_client import mcp_manager

    name = body.name.strip()
    command = body.command.strip()
    if not name or not command:
        raise HTTPException(status_code=400, detail="name and command are required")
    if not re.match(r"^[A-Za-z0-9_-]+$", name):
        raise HTTPException(status_code=400, detail="MCP server name must match [A-Za-z0-9_-]+")
    now = utc_now()
    with get_conn() as conn:
        try:
            cur = conn.execute(
                """
                INSERT INTO mcp_servers (name, command, args_json, env_json, enabled, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (name, command, _json.dumps(body.args), _json.dumps(body.env), 1 if body.enabled else 0, now, now),
            )
        except Exception as exc:
            raise HTTPException(status_code=409, detail=f"Could not save MCP server: {exc}")
        row = dict(conn.execute("SELECT * FROM mcp_servers WHERE id = ?", (cur.lastrowid,)).fetchone())
    mcp_manager.sync_from_db()
    row["args"] = _json.loads(row.pop("args_json", "[]") or "[]")
    row["env"] = _json.loads(row.pop("env_json", "{}") or "{}")
    row["enabled"] = bool(row["enabled"])
    return row


@app.post("/api/mcp/servers/{server_id}/toggle")
async def toggle_mcp_server(server_id: int) -> dict[str, Any]:
    import json as _json
    from .mcp_client import mcp_manager

    now = utc_now()
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM mcp_servers WHERE id = ?", (server_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="MCP server not found")
        next_enabled = 0 if row["enabled"] else 1
        conn.execute(
            "UPDATE mcp_servers SET enabled = ?, updated_at = ? WHERE id = ?",
            (next_enabled, now, server_id),
        )
        updated = dict(conn.execute("SELECT * FROM mcp_servers WHERE id = ?", (server_id,)).fetchone())
    if not next_enabled:
        session = mcp_manager._sessions.get(updated["name"])
        if session is not None:
            await session.close()
    mcp_manager.sync_from_db()
    updated["args"] = _json.loads(updated.pop("args_json", "[]") or "[]")
    updated["env"] = _json.loads(updated.pop("env_json", "{}") or "{}")
    updated["enabled"] = bool(updated["enabled"])
    return updated


@app.delete("/api/mcp/servers/{server_id}")
async def delete_mcp_server(server_id: int) -> dict[str, bool]:
    from .mcp_client import mcp_manager

    with get_conn() as conn:
        row = conn.execute("SELECT name FROM mcp_servers WHERE id = ?", (server_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="MCP server not found")
        name = str(row["name"])
        conn.execute("DELETE FROM mcp_servers WHERE id = ?", (server_id,))
    session = mcp_manager._sessions.get(name)
    if session is not None:
        await session.close()
    mcp_manager.unregister_server(name)
    return {"ok": True}


class RagSearchRequest(BaseModel):
    query: str
    limit: int = 5


@app.post("/api/projects/{project_id}/rag/index")
async def index_project_rag(project_id: int) -> dict[str, int]:
    from .rag import index_project_workspace

    try:
        return await index_project_workspace(project_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/projects/{project_id}/rag/search")
async def search_project_rag(project_id: int, body: RagSearchRequest) -> list[dict[str, Any]]:
    from .rag import hybrid_search

    return await hybrid_search(project_id, body.query, limit=max(1, min(20, body.limit)))


@app.get("/api/projects/{project_id}/rag/documents")
def list_project_rag_documents(project_id: int) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, project_id, source_path, chunk_count, updated_at FROM rag_documents WHERE project_id = ? ORDER BY source_path ASC",
            (project_id,),
        ).fetchall()
    return [dict(r) for r in rows]


class ScheduleCreate(BaseModel):
    project_id: int
    name: str
    prompt: str = ""
    job_type: str = "agent_prompt"
    interval_seconds: int = 3600
    enabled: bool = True


class ScheduleUpdate(BaseModel):
    name: str | None = None
    prompt: str | None = None
    job_type: str | None = None
    interval_seconds: int | None = None
    enabled: bool | None = None


@app.get("/api/schedules")
def list_schedules() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT s.*, p.name AS project_name
            FROM scheduled_jobs s
            JOIN projects p ON p.id = s.project_id
            ORDER BY s.id ASC
            """
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["enabled"] = bool(d["enabled"])
        out.append(d)
    return out


@app.post("/api/schedules")
def create_schedule(body: ScheduleCreate) -> dict[str, Any]:
    name = body.name.strip()
    job_type = body.job_type.strip().lower()
    if not name:
        raise HTTPException(status_code=400, detail="Schedule name is required")
    if job_type not in {"agent_prompt", "rag_reindex"}:
        raise HTTPException(status_code=400, detail="job_type must be 'agent_prompt' or 'rag_reindex'")
    interval = max(10, int(body.interval_seconds))
    now = utc_now()
    with get_conn() as conn:
        if not conn.execute("SELECT id FROM projects WHERE id = ?", (body.project_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Project not found")
        cur = conn.execute(
            """
            INSERT INTO scheduled_jobs (project_id, name, prompt, job_type, interval_seconds, enabled, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (body.project_id, name, body.prompt, job_type, interval, 1 if body.enabled else 0, now, now),
        )
        row = dict(
            conn.execute(
                "SELECT s.*, p.name AS project_name FROM scheduled_jobs s JOIN projects p ON p.id = s.project_id WHERE s.id = ?",
                (cur.lastrowid,),
            ).fetchone()
        )
    row["enabled"] = bool(row["enabled"])
    return row


@app.patch("/api/schedules/{job_id}")
def update_schedule(job_id: int, body: ScheduleUpdate) -> dict[str, Any]:
    fields: list[str] = []
    params: list[Any] = []
    if body.name is not None:
        fields.append("name = ?")
        params.append(body.name.strip())
    if body.prompt is not None:
        fields.append("prompt = ?")
        params.append(body.prompt)
    if body.job_type is not None:
        jt = body.job_type.strip().lower()
        if jt not in {"agent_prompt", "rag_reindex"}:
            raise HTTPException(status_code=400, detail="job_type must be 'agent_prompt' or 'rag_reindex'")
        fields.append("job_type = ?")
        params.append(jt)
    if body.interval_seconds is not None:
        fields.append("interval_seconds = ?")
        params.append(max(10, int(body.interval_seconds)))
    if body.enabled is not None:
        fields.append("enabled = ?")
        params.append(1 if body.enabled else 0)
    with get_conn() as conn:
        if fields:
            fields.append("updated_at = ?")
            params.append(utc_now())
            params.append(job_id)
            cur = conn.execute(f"UPDATE scheduled_jobs SET {', '.join(fields)} WHERE id = ?", params)
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Scheduled job not found")
        row = conn.execute(
            "SELECT s.*, p.name AS project_name FROM scheduled_jobs s JOIN projects p ON p.id = s.project_id WHERE s.id = ?",
            (job_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Scheduled job not found")
        d = dict(row)
    d["enabled"] = bool(d["enabled"])
    return d


@app.delete("/api/schedules/{job_id}")
def delete_schedule(job_id: int) -> dict[str, bool]:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM scheduled_jobs WHERE id = ?", (job_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Scheduled job not found")
    return {"ok": True}


@app.post("/api/schedules/{job_id}/run")
async def run_schedule_now(job_id: int) -> dict[str, Any]:
    from .scheduler import run_scheduled_job_by_id

    try:
        updated = await run_scheduled_job_by_id(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    updated["enabled"] = bool(updated["enabled"])
    return updated


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    from .permissions import approval_manager

    await ws.accept()

    async def send_event(event: dict[str, Any]) -> None:
        await ws.send_json(event)

    register_listener(send_event)
    try:
        await ws.send_json({"type": "agent_status", "data": get_agent_status()})
        await ws.send_json({"type": "llm_status", "data": get_llm_status()})
        await ws.send_json({"type": "approvals_sync", "data": approval_manager.list_pending()})
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        unregister_listener(send_event)
