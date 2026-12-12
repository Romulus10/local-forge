from typing import Any

from .db import get_conn, utc_now

_ENRICHED_SELECT = """
SELECT
    i.id,
    i.project_id,
    p.name AS project_name,
    i.card_id,
    c.title AS card_title,
    c.status AS card_status,
    i.category,
    i.title,
    i.body,
    i.is_read,
    i.archived,
    i.created_at
FROM inbox_items i
JOIN projects p ON p.id = i.project_id
LEFT JOIN cards c ON c.id = i.card_id
"""


def create_inbox_item(
    project_id: int,
    card_id: int | None,
    category: str,
    title: str,
    body: str,
) -> dict[str, Any]:
    now = utc_now()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO inbox_items (project_id, card_id, category, title, body, is_read, archived, created_at)
            VALUES (?, ?, ?, ?, ?, 0, 0, ?)
            """,
            (project_id, card_id, category, title, body, now),
        )
        row = conn.execute(f"{_ENRICHED_SELECT} WHERE i.id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)


def update_inbox_item(item_id: int, title: str, body: str) -> dict[str, Any] | None:
    """Update an existing unarchived Inbox item in place and mark it unread."""
    now = utc_now()
    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE inbox_items
            SET title = ?, body = ?, is_read = 0, created_at = ?
            WHERE id = ? AND archived = 0
            """,
            (title, body, now, item_id),
        )
        if cur.rowcount == 0:
            return None
        row = conn.execute(f"{_ENRICHED_SELECT} WHERE i.id = ?", (item_id,)).fetchone()
        return dict(row) if row else None


def list_inbox_items(
    project_id: int | None = None,
    include_archived: bool = False,
    limit: int = 200,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if not include_archived:
        clauses.append("i.archived = 0")
    if project_id is not None:
        clauses.append("i.project_id = ?")
        params.append(project_id)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    with get_conn() as conn:
        rows = conn.execute(
            f"{_ENRICHED_SELECT} {where_sql} ORDER BY i.id DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]


def get_inbox_item(item_id: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute(f"{_ENRICHED_SELECT} WHERE i.id = ?", (item_id,)).fetchone()
        return dict(row) if row else None
