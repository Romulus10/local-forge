import json
import re
from pathlib import Path
from typing import Any

from .db import get_conn, utc_now
from .inbox import create_inbox_item
from .llm import Priority, chat_completion


def _list_project_paths(root: Path, limit: int = 80) -> list[str]:
    ignore = {".git", "node_modules", "__pycache__", "dist", ".venv", "venv"}
    paths: list[str] = []
    for p in sorted(root.rglob("*")):
        if any(part.startswith(".") or part in ignore for part in p.relative_to(root).parts):
            continue
        if p.is_file():
            paths.append(str(p.relative_to(root)))
            if len(paths) >= limit:
                break
    return paths


async def decompose_triage_card(card_id: int) -> list[dict[str, Any]]:
    """Decompose a ticket ONLY if it is currently in 'triage', then move parent and subtasks to 'on_deck'."""
    with get_conn() as conn:
        card = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not card or card["status"] != "triage":
            return []
        project_id = card["project_id"]
        title = card["title"]
        description = card["description"] or ""
        proj = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not proj:
            return []

    files = _list_project_paths(Path(proj["path"]))

    prompt = (
        "You are an Aider-style task planner for a low-RAM, CPU-bound 9B coding agent.\n"
        "Break the following task into the SMALLEST POSSIBLE atomic subtasks.\n"
        "Rules:\n"
        "- Each subtask must touch at most 1-2 files and have 1 clear, verifiable goal.\n"
        "- Order subtasks sequentially (dependencies first).\n"
        "- Keep instructions concise.\n\n"
        f"Project files:\n{chr(10).join(files) or '(empty)'}\n\n"
        f"Task: {title}\n"
        f"Details: {description}\n\n"
        "Respond ONLY with a JSON array:\n"
        '[{"title": "short action", "target_files": ["path/file"], "instructions": "exact change", "verify_cmd": "optional command"}]'
    )

    resp = await chat_completion(
        [{"role": "user", "content": prompt}],
        temperature=0.1,
        max_tokens=1200,
        priority=Priority.NORMAL,
    )
    raw = resp["choices"][0]["message"]["content"] or "[]"
    match = re.search(r"\[.*\]", raw, re.DOTALL)
    try:
        items = json.loads(match.group(0)) if match else []
    except Exception:
        items = []

    if not isinstance(items, list) or not items:
        items = [{"title": title, "target_files": [], "instructions": description or title, "verify_cmd": ""}]

    now = utc_now()
    created: list[dict[str, Any]] = []
    total = len(items)
    with get_conn() as conn:
        # Re-check that the card is still in 'triage' (human hasn't moved it away while LLM ran)
        current = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not current or current["status"] != "triage":
            return []

        for idx, item in enumerate(items):
            sub_title = str(item.get("title", f"Step {idx + 1}"))[:80]
            targets = ", ".join(item.get("target_files") or [])
            instr = str(item.get("instructions", ""))
            verify = str(item.get("verify_cmd", ""))
            sub_desc = (
                f"Target files: {targets or 'auto'}\n"
                f"Instructions: {instr}\n"
                + (f"Verify: {verify}" if verify else "")
            ).strip()
            # Higher priority for earlier steps so FIFO/priority executes in order once promoted to 'ready'
            prio = 100 + (total - idx)
            cur = conn.execute(
                """
                INSERT INTO cards (project_id, parent_card_id, title, description, status, priority, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'on_deck', ?, ?, ?)
                """,
                (project_id, card_id, sub_title, sub_desc, prio, now, now),
            )
            created.append(dict(conn.execute("SELECT * FROM cards WHERE id = ?", (cur.lastrowid,)).fetchone()))

        conn.execute("UPDATE cards SET status = 'on_deck', updated_at = ? WHERE id = ?", (now, card_id))

    bullets = "\n".join(f"{idx + 1}. {c['title']}" for idx, c in enumerate(created))
    create_inbox_item(
        project_id=project_id,
        card_id=card_id,
        category="triage",
        title=f"Triage Split: {title} ({len(created)} subtasks)",
        body=(
            f"Decomposed ticket #{card_id} into {len(created)} atomic subtasks staged in On Deck:\n\n"
            f"{bullets}\n\n"
            "Review and promote subtasks to Ready when you want execution to begin."
        ),
    )

    return created
