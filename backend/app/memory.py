import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import settings
from .db import get_conn, utc_now
from .llm import Priority, chat_completion

MAX_CONTEXT_CHARS = 3200


def _fts_query(text: str) -> str:
    tokens = re.findall(r"[a-zA-Z0-9_]{3,}", text)
    if not tokens:
        return ""
    return " OR ".join(dict.fromkeys(t.lower() for t in tokens[:12]))


_PATH_RE = re.compile(r"[\w./-]+\.[A-Za-z0-9]{1,5}")


def extract_existing_paths(text: str, root: Path, limit: int = 4) -> list[str]:
    """Deterministically find file paths mentioned in text that really exist under root."""
    found: list[str] = []
    for tok in _PATH_RE.findall(text or ""):
        tok = tok.lstrip("./")
        if tok in found or ".." in tok:
            continue
        try:
            if (root / tok).is_file():
                found.append(tok)
        except OSError:
            continue
        if len(found) >= limit:
            break
    return found


def anchor_signature(root: Path, paths: list[str]) -> str:
    h = hashlib.sha1()
    for rel in paths:
        try:
            h.update(rel.encode() + (root / rel).read_bytes())
        except OSError:
            h.update(rel.encode() + b"<missing>")
    return h.hexdigest()


def add_memory(
    project_id: int,
    content: str,
    tags: str = "",
    card_id: int | None = None,
    file_paths: list[str] | None = None,
    root: Path | None = None,
) -> bool:
    """Insert a (deduplicated) memory anchored to files; returns True if saved."""
    content = content.strip()
    if not content:
        return False
    paths = file_paths or []
    sig = anchor_signature(root, paths) if (root and paths) else ""
    with get_conn() as conn:
        if conn.execute(
            "SELECT id FROM memories WHERE (project_id = ? OR project_id IS NULL) AND content = ?",
            (project_id, content),
        ).fetchone():
            return False
        conn.execute(
            "INSERT INTO memories (project_id, content, tags, source_card_id, file_paths, anchor_sig, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (project_id, content, tags, card_id, ",".join(paths), sig, utc_now()),
        )
    return True


def _project_root(project_id: int) -> Path | None:
    with get_conn() as conn:
        row = conn.execute("SELECT path FROM projects WHERE id = ?", (project_id,)).fetchone()
    return Path(row["path"]) if row else None


def _recency_score(created_at: str, now: datetime) -> float:
    if not created_at:
        return 0.0
    try:
        dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
        return 1.0 / (1.0 + age_days / 7.0)
    except ValueError:
        return 0.0


def retrieve_context(
    project_id: int,
    query: str,
    limit_memories: int = 4,
    limit_skills: int = 2,
    max_chars: int = MAX_CONTEXT_CHARS,
) -> dict[str, list[dict[str, Any]]]:
    fts_q = _fts_query(query)
    if not fts_q:
        return {"memories": [], "skills": []}

    raw_memories: list[dict[str, Any]] = []
    raw_skills: list[dict[str, Any]] = []
    candidate_limit = max(limit_memories * 3, 12)
    now = datetime.now(timezone.utc)

    with get_conn() as conn:
        m_rows = conn.execute(
            """
            SELECT m.id, m.content, m.tags, m.created_at, m.file_paths, m.anchor_sig, f.rank AS fts_rank
            FROM memories_fts f
            JOIN memories m ON m.id = f.rowid
            WHERE memories_fts MATCH ? AND (m.project_id = ? OR m.project_id IS NULL)
            ORDER BY rank
            LIMIT ?
            """,
            (fts_q, project_id, candidate_limit),
        ).fetchall()
        raw_memories = [dict(r) for r in m_rows]
        root = _project_root(project_id)
        for m in raw_memories:
            m["stale"] = False
            if root and m.get("file_paths") and m.get("anchor_sig"):
                paths = [x for x in m["file_paths"].split(",") if x]
                m["stale"] = anchor_signature(root, paths) != m["anchor_sig"]
            if m["stale"]:
                m["content"] = "[unverified: referenced files changed since this was learned] " + m["content"]
            fts_rel = -float(m.pop("fts_rank", 0.0) or 0.0)
            m["score"] = fts_rel + _recency_score(m.get("created_at", ""), now)
        raw_memories.sort(key=lambda m: (m["stale"], -m["score"]))  # fresh knowledge first, then relevance+recency
        raw_memories = raw_memories[:limit_memories]

        s_rows = conn.execute(
            """
            SELECT s.id, s.name, s.description, s.triggers, s.instructions, s.use_count, s.fail_count
            FROM skills_fts f
            JOIN skills s ON s.id = f.rowid
            WHERE skills_fts MATCH ? AND s.enabled = 1
            ORDER BY rank
            LIMIT ?
            """,
            (fts_q, limit_skills),
        ).fetchall()
        raw_skills = [dict(r) for r in s_rows]

        for s in raw_skills:
            conn.execute("UPDATE skills SET use_count = use_count + 1 WHERE id = ?", (s["id"],))

    # Enforce strict token/character budget so 9B attention stays sharp
    budget = max_chars
    memories: list[dict[str, Any]] = []
    skills: list[dict[str, Any]] = []

    for m in raw_memories:
        cost = len(m["content"]) + 8
        if cost <= budget:
            memories.append(m)
            budget -= cost

    for s in raw_skills:
        cost = len(s["name"]) + len(s["description"]) + len(s["instructions"]) + 16
        if cost <= budget:
            skills.append(s)
            budget -= cost

    return {"memories": memories, "skills": skills}


def record_skill_outcome(skill_ids: list[int], passed: bool) -> list[str]:
    if passed or not skill_ids:
        return []
    disabled_names: list[str] = []
    now = utc_now()
    with get_conn() as conn:
        for sid in skill_ids:
            conn.execute(
                "UPDATE skills SET fail_count = fail_count + 1, updated_at = ? WHERE id = ?",
                (now, sid),
            )
            row = conn.execute(
                "SELECT name, use_count, fail_count, enabled FROM skills WHERE id = ?",
                (sid,),
            ).fetchone()
            if row and row["enabled"] and row["fail_count"] >= 3 and row["fail_count"] * 2 > row["use_count"]:
                conn.execute("UPDATE skills SET enabled = 0, updated_at = ? WHERE id = ?", (now, sid))
                disabled_names.append(row["name"])
    return disabled_names


def _write_skill_markdown(name: str, description: str, triggers: str, instructions: str) -> None:
    safe_name = re.sub(r"[^a-zA-Z0-9_-]", "-", name.lower()).strip("-") or "unnamed-skill"
    skill_dir = settings.skills_dir / safe_name
    skill_dir.mkdir(parents=True, exist_ok=True)
    md = (
        f"---\nname: {safe_name}\ndescription: {description}\ntriggers: {triggers}\n---\n\n"
        f"{instructions}\n"
    )
    (skill_dir / "SKILL.md").write_text(md, encoding="utf-8")


async def reflect_and_learn(project_id: int, card_id: int | None, task_title: str, transcript: str) -> dict[str, Any] | None:
    if not transcript or not transcript.strip():
        return None

    prompt = (
        "You are a self-improving coding agent's reflection module.\n"
        f"Task: {task_title}\n"
        "Transcript (truncated):\n"
        f"{transcript[-3500:]}\n\n"
        "Extract:\n"
        "1. One concise episodic memory (project gotcha, command, or pattern learned).\n"
        "2. Optionally, if a reusable multi-step workflow/skill was discovered, define it.\n\n"
        "Respond ONLY with valid JSON:\n"
        '{"memory": "string or null", "tags": "comma,separated", '
        '"skill": {"name": "kebab-case", "description": "short", "triggers": "keywords", "instructions": "markdown steps"} or null}'
    )

    try:
        resp = await chat_completion(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=1024,
            priority=Priority.LOW,
            route_key="memory",
        )
        raw = resp["choices"][0]["message"]["content"] or ""
        raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S)
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            return None
        data = json.loads(match.group(0))
    except Exception:
        return None

    now = utc_now()
    saved: dict[str, Any] = {}
    with get_conn() as conn:
        mem = data.get("memory")
        if mem and isinstance(mem, str) and mem.strip():
            clean_mem = mem.strip()
            dup = conn.execute(
                "SELECT id FROM memories WHERE (project_id = ? OR project_id IS NULL) AND content = ?",
                (project_id, clean_mem),
            ).fetchone()
            if not dup:
                root = _project_root(project_id)
                paths = extract_existing_paths(clean_mem + "\n" + transcript[-3500:], root) if root else []
                conn.execute(
                    "INSERT INTO memories (project_id, content, tags, source_card_id, file_paths, anchor_sig, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (project_id, clean_mem, str(data.get("tags", "")), card_id, ",".join(paths),
                     anchor_signature(root, paths) if (root and paths) else "", now),
                )
                saved["memory"] = clean_mem

        skill = data.get("skill")
        if isinstance(skill, dict) and skill.get("name") and skill.get("instructions"):
            name = re.sub(r"[^a-zA-Z0-9_-]", "-", str(skill["name"]).lower()).strip("-")
            desc = str(skill.get("description", name))
            triggers = str(skill.get("triggers", ""))
            instr = str(skill["instructions"])[:1200]
            conn.execute(
                """
                INSERT INTO skills (name, description, triggers, instructions, enabled, use_count, fail_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, 1, 1, 0, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    description = excluded.description,
                    triggers = excluded.triggers,
                    instructions = excluded.instructions,
                    updated_at = excluded.updated_at
                """,
                (name, desc, triggers, instr, now, now),
            )
            _write_skill_markdown(name, desc, triggers, instr)
            saved["skill"] = name

    if saved.get("memory"):
        from .knowledge import merge_reflection_into_brief
        merge_reflection_into_brief(project_id, saved["memory"])

    return saved or None
