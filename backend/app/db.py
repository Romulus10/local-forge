import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

from .config import settings


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_db() -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.skills_dir.mkdir(parents=True, exist_ok=True)
    settings.projects_dir.mkdir(parents=True, exist_ok=True)
    settings.worktrees_dir.mkdir(parents=True, exist_ok=True)

    with get_conn() as conn:
        conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;

            CREATE TABLE IF NOT EXISTS projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                path TEXT NOT NULL,
                description TEXT DEFAULT '',
                workspace_type TEXT NOT NULL DEFAULT 'git',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS deleted_project_paths (
                path TEXT PRIMARY KEY
            );

            CREATE TABLE IF NOT EXISTS cards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                parent_card_id INTEGER REFERENCES cards(id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                description TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'backlog',
                priority INTEGER NOT NULL DEFAULT 0,
                worktree_path TEXT,
                branch_name TEXT,
                base_branch TEXT,
                commit_sha TEXT,
                diff_snapshot TEXT,
                pre_review_report_json TEXT,
                archived INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                card_id INTEGER REFERENCES cards(id) ON DELETE CASCADE,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                tool_calls_json TEXT,
                attachments_json TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER REFERENCES projects(id) ON DELETE CASCADE,
                content TEXT NOT NULL,
                tags TEXT DEFAULT '',
                source_card_id INTEGER REFERENCES cards(id) ON DELETE SET NULL,
                created_at TEXT NOT NULL
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                content, tags, content='memories', content_rowid='id'
            );

            CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
                INSERT INTO memories_fts(rowid, content, tags) VALUES (new.id, new.content, new.tags);
            END;
            CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
                INSERT INTO memories_fts(memories_fts, rowid, content, tags) VALUES ('delete', old.id, old.content, old.tags);
            END;
            CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
                INSERT INTO memories_fts(memories_fts, rowid, content, tags) VALUES ('delete', old.id, old.content, old.tags);
                INSERT INTO memories_fts(rowid, content, tags) VALUES (new.id, new.content, new.tags);
            END;

            CREATE TABLE IF NOT EXISTS skills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                description TEXT NOT NULL,
                triggers TEXT DEFAULT '',
                instructions TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                use_count INTEGER NOT NULL DEFAULT 0,
                fail_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS skills_fts USING fts5(
                name, description, triggers, instructions, content='skills', content_rowid='id'
            );

            CREATE TRIGGER IF NOT EXISTS skills_ai AFTER INSERT ON skills BEGIN
                INSERT INTO skills_fts(rowid, name, description, triggers, instructions)
                VALUES (new.id, new.name, new.description, new.triggers, new.instructions);
            END;
            CREATE TRIGGER IF NOT EXISTS skills_ad AFTER DELETE ON skills BEGIN
                INSERT INTO skills_fts(skills_fts, rowid, name, description, triggers, instructions)
                VALUES ('delete', old.id, old.name, old.description, old.triggers, old.instructions);
            END;
            CREATE TRIGGER IF NOT EXISTS skills_au AFTER UPDATE ON skills BEGIN
                INSERT INTO skills_fts(skills_fts, rowid, name, description, triggers, instructions)
                VALUES ('delete', old.id, old.name, old.description, old.triggers, old.instructions);
                INSERT INTO skills_fts(rowid, name, description, triggers, instructions)
                VALUES (new.id, new.name, new.description, new.triggers, new.instructions);
            END;

            CREATE TABLE IF NOT EXISTS inbox_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                card_id INTEGER REFERENCES cards(id) ON DELETE SET NULL,
                category TEXT NOT NULL DEFAULT 'report',
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                is_read INTEGER NOT NULL DEFAULT 0,
                archived INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings_kv (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS card_dependencies (
                card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                blocker_card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (card_id, blocker_card_id),
                CHECK (card_id != blocker_card_id)
            );

            CREATE TABLE IF NOT EXISTS card_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                author TEXT NOT NULL,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(cards)").fetchall()]
        if "parent_card_id" not in cols:
            conn.execute("ALTER TABLE cards ADD COLUMN parent_card_id INTEGER REFERENCES cards(id) ON DELETE CASCADE")
        for col_name in ("worktree_path", "branch_name", "base_branch", "commit_sha", "diff_snapshot"):
            if col_name not in cols:
                conn.execute(f"ALTER TABLE cards ADD COLUMN {col_name} TEXT")
        mem_cols = [r["name"] for r in conn.execute("PRAGMA table_info(memories)").fetchall()]
        if "file_paths" not in mem_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN file_paths TEXT NOT NULL DEFAULT ''")
        if "anchor_sig" not in mem_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN anchor_sig TEXT NOT NULL DEFAULT ''")
        if "run_attempts" not in cols:
            conn.execute("ALTER TABLE cards ADD COLUMN run_attempts INTEGER NOT NULL DEFAULT 0")
        if "archived" not in cols:
            conn.execute("ALTER TABLE cards ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        if "queue_order" not in cols:
            conn.execute("ALTER TABLE cards ADD COLUMN queue_order INTEGER NOT NULL DEFAULT 0")
        if "retriage_feedback" not in cols:
            conn.execute("ALTER TABLE cards ADD COLUMN retriage_feedback TEXT NOT NULL DEFAULT ''")
        if "pre_review_report_json" not in cols:
            conn.execute("ALTER TABLE cards ADD COLUMN pre_review_report_json TEXT")
        skill_cols = [r["name"] for r in conn.execute("PRAGMA table_info(skills)").fetchall()]
        if "fail_count" not in skill_cols:
            conn.execute("ALTER TABLE skills ADD COLUMN fail_count INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE cards SET status = 'reviewing' WHERE status = 'review'")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS llm_providers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                base_url TEXT NOT NULL,
                api_key TEXT NOT NULL DEFAULT '',
                default_model TEXT NOT NULL DEFAULT '',
                ctx_size INTEGER NOT NULL DEFAULT 16384,
                max_concurrency INTEGER NOT NULL DEFAULT 1,
                is_default INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS llm_routes (
                route_key TEXT PRIMARY KEY,
                provider_id INTEGER NOT NULL REFERENCES llm_providers(id) ON DELETE CASCADE,
                model_name TEXT NOT NULL,
                ctx_size INTEGER,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS project_knowledge (
                project_id INTEGER PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
                brief_markdown TEXT NOT NULL DEFAULT '',
                static_summary_json TEXT NOT NULL DEFAULT '{}',
                repo_sig TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                last_scanned_at TEXT,
                updated_at TEXT NOT NULL
            );
            """
        )
        proj_cols = [r["name"] for r in conn.execute("PRAGMA table_info(projects)").fetchall()]
        if "workspace_type" not in proj_cols:
            conn.execute("ALTER TABLE projects ADD COLUMN workspace_type TEXT NOT NULL DEFAULT 'git'")
        msg_cols = [r["name"] for r in conn.execute("PRAGMA table_info(messages)").fetchall()]
        if "attachments_json" not in msg_cols:
            conn.execute("ALTER TABLE messages ADD COLUMN attachments_json TEXT")
        prov_cols = [r["name"] for r in conn.execute("PRAGMA table_info(llm_providers)").fetchall()]
        if "max_concurrency" not in prov_cols:
            conn.execute("ALTER TABLE llm_providers ADD COLUMN max_concurrency INTEGER NOT NULL DEFAULT 1")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS mcp_servers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                command TEXT NOT NULL,
                args_json TEXT NOT NULL DEFAULT '[]',
                env_json TEXT NOT NULL DEFAULT '{}',
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS scheduled_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                prompt TEXT NOT NULL DEFAULT '',
                job_type TEXT NOT NULL DEFAULT 'agent_prompt',
                interval_seconds INTEGER NOT NULL DEFAULT 3600,
                enabled INTEGER NOT NULL DEFAULT 1,
                last_run_at TEXT,
                last_result TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rag_documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                source_path TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                chunk_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                UNIQUE(project_id, source_path)
            );
            """
        )
        existing_providers = conn.execute("SELECT COUNT(*) AS cnt FROM llm_providers").fetchone()["cnt"]
        if existing_providers == 0:
            now = utc_now()
            conn.execute(
                """
                INSERT INTO llm_providers (name, base_url, api_key, default_model, ctx_size, is_default, created_at, updated_at)
                VALUES (?, ?, '', ?, ?, 1, ?, ?)
                """,
                ("Local llama.cpp", settings.llm_base_url, settings.llm_model, settings.llm_ctx_size, now, now),
            )
        sync_projects_from_disk(conn)
    try:
        os.chmod(settings.db_path, 0o600)
    except OSError:
        pass


def sync_projects_from_disk(conn: sqlite3.Connection) -> None:
    if not settings.projects_dir.exists():
        return
    # A mounted Git repository is a container for explicitly selected projects;
    # its top-level directories are not projects by themselves.
    if (settings.projects_dir / ".git").exists():
        return
    now = utc_now()
    deleted_paths = {row["path"] for row in conn.execute("SELECT path FROM deleted_project_paths").fetchall()}
    for entry in sorted(settings.projects_dir.iterdir()):
        if entry.is_dir() and not entry.name.startswith(".") and str(entry) not in deleted_paths:
            conn.execute(
                """
                INSERT OR IGNORE INTO projects (name, path, description, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (entry.name, str(entry), f"Workspace at {entry.name}", now),
            )


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(settings.db_path, timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _would_create_cycle(conn: sqlite3.Connection, card_id: int, blocker_card_id: int) -> bool:
    """Return True if making card_id depend on blocker_card_id would introduce a cycle."""
    if card_id == blocker_card_id:
        return True
    visited: set[int] = set()
    stack = [blocker_card_id]
    while stack:
        curr = stack.pop()
        if curr == card_id:
            return True
        if curr in visited:
            continue
        visited.add(curr)
        rows = conn.execute(
            "SELECT blocker_card_id FROM card_dependencies WHERE card_id = ?",
            (curr,),
        ).fetchall()
        for r in rows:
            stack.append(r["blocker_card_id"])
    return False


def add_card_dependency(conn: sqlite3.Connection, card_id: int, blocker_card_id: int) -> None:
    if card_id == blocker_card_id:
        raise ValueError("A card cannot depend on itself.")
    existing = conn.execute(
        "SELECT id FROM cards WHERE id IN (?, ?)",
        (card_id, blocker_card_id),
    ).fetchall()
    if len(existing) < 2:
        raise ValueError("Both card and blocker card must exist.")
    if _would_create_cycle(conn, card_id, blocker_card_id):
        raise ValueError(f"Adding dependency #{card_id} -> #{blocker_card_id} would create a cycle.")
    conn.execute(
        "INSERT OR IGNORE INTO card_dependencies (card_id, blocker_card_id, created_at) VALUES (?, ?, ?)",
        (card_id, blocker_card_id, utc_now()),
    )


def remove_card_dependency(conn: sqlite3.Connection, card_id: int, blocker_card_id: int) -> None:
    conn.execute(
        "DELETE FROM card_dependencies WHERE card_id = ? AND blocker_card_id = ?",
        (card_id, blocker_card_id),
    )


def get_card_blockers(conn: sqlite3.Connection, card_id: int) -> list[dict]:
    rows = conn.execute(
        """
        SELECT c.id, c.title, c.status
        FROM card_dependencies d
        JOIN cards c ON c.id = d.blocker_card_id
        WHERE d.card_id = ?
        ORDER BY c.id ASC
        """,
        (card_id,),
    ).fetchall()
    return [dict(r) for r in rows]


COMPLETED_CARD_STATUSES = frozenset({"done", "safe_to_merge", "merged"})
SIBLING_READY_STATUSES = COMPLETED_CARD_STATUSES | frozenset({"reviewing"})


def get_unmet_blockers(conn: sqlite3.Connection, card_id: int) -> list[dict]:
    return [b for b in get_card_blockers(conn, card_id) if b["status"] not in COMPLETED_CARD_STATUSES]


def get_card_blocking(conn: sqlite3.Connection, card_id: int) -> list[dict]:
    rows = conn.execute(
        """
        SELECT c.id, c.title, c.status
        FROM card_dependencies d
        JOIN cards c ON c.id = d.card_id
        WHERE d.blocker_card_id = ?
        ORDER BY c.id ASC
        """,
        (card_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def enrich_card_dependencies(conn: sqlite3.Connection, card_dict: dict) -> dict:
    cid = card_dict["id"]
    blocked_by = get_card_blockers(conn, cid)
    blocking = get_card_blocking(conn, cid)
    card_dict["blocked_by"] = blocked_by
    card_dict["blocking"] = blocking
    card_dict["is_blocked"] = any(b["status"] not in COMPLETED_CARD_STATUSES for b in blocked_by)
    return card_dict


_PRESERVED_SUBTASK_STATUSES = frozenset({"in_progress", "reviewing", "done", "safe_to_merge", "merged"})
_REPLANNING_STATUSES = frozenset({"triage", "breakdown"})


def is_review_subtask(card: sqlite3.Row | dict) -> bool:
    """Return True for human code-review child cards created by submit_card_review."""
    title = (card["title"] or "").lstrip()
    return title.startswith("[Review]")


def is_preserved_subtask(card: sqlite3.Row | dict) -> bool:
    """Return True if a child subtask must be preserved during parent re-breakdown."""
    if card["status"] in _PRESERVED_SUBTASK_STATUSES:
        return True
    if card["commit_sha"]:
        return True
    if (card["run_attempts"] or 0) > 0:
        return True
    if is_review_subtask(card):
        return True
    return False


def is_replaceable_subtask(card: sqlite3.Row | dict) -> bool:
    """Return True if an unstarted, auto-generated child subtask can be safely replaced on re-breakdown."""
    return not is_preserved_subtask(card)


def has_replanning_parent(conn: sqlite3.Connection, parent_card_id: int | None) -> bool:
    """Return True if the card's parent is actively in triage or breakdown."""
    if parent_card_id is None:
        return False
    row = conn.execute("SELECT status FROM cards WHERE id = ?", (parent_card_id,)).fetchone()
    return bool(row and row["status"] in _REPLANNING_STATUSES)


def get_project_workspace_type(project_id: int) -> str:
    """Return 'general' or 'git' for the given project (defaulting to 'git')."""
    with get_conn() as conn:
        row = conn.execute("SELECT workspace_type FROM projects WHERE id = ?", (project_id,)).fetchone()
    if row and row["workspace_type"] == "general":
        return "general"
    return "git"

