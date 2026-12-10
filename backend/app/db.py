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
                created_at TEXT NOT NULL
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
            """
        )
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(cards)").fetchall()]
        if "parent_card_id" not in cols:
            conn.execute("ALTER TABLE cards ADD COLUMN parent_card_id INTEGER REFERENCES cards(id) ON DELETE CASCADE")
        for col_name in ("worktree_path", "branch_name", "base_branch", "commit_sha"):
            if col_name not in cols:
                conn.execute(f"ALTER TABLE cards ADD COLUMN {col_name} TEXT")
        mem_cols = [r["name"] for r in conn.execute("PRAGMA table_info(memories)").fetchall()]
        if "file_paths" not in mem_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN file_paths TEXT NOT NULL DEFAULT ''")
        if "anchor_sig" not in mem_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN anchor_sig TEXT NOT NULL DEFAULT ''")
        if "run_attempts" not in cols:
            conn.execute("ALTER TABLE cards ADD COLUMN run_attempts INTEGER NOT NULL DEFAULT 0")
        skill_cols = [r["name"] for r in conn.execute("PRAGMA table_info(skills)").fetchall()]
        if "fail_count" not in skill_cols:
            conn.execute("ALTER TABLE skills ADD COLUMN fail_count INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE cards SET status = 'reviewing' WHERE status = 'review'")
        sync_projects_from_disk(conn)


def sync_projects_from_disk(conn: sqlite3.Connection) -> None:
    if not settings.projects_dir.exists():
        return
    now = utc_now()
    for entry in sorted(settings.projects_dir.iterdir()):
        if entry.is_dir() and not entry.name.startswith("."):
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
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()
