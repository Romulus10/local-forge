import json
import pytest

from app.config import settings
from app.db import get_conn
from app.memory import record_skill_outcome, reflect_and_learn, retrieve_context


@pytest.mark.asyncio
async def test_reflect_skips_empty_and_runs_without_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    res = await reflect_and_learn(1, None, "Empty", "   ")
    assert res is None

    async def fake_chat(*args, **kwargs):
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "memory": "Clarified deployment target in chat.",
                                "tags": "deploy",
                                "skill": None,
                            }
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr("app.memory.chat_completion", fake_chat)
    saved = await reflect_and_learn(1, None, "Simple chat", "User: hi\nAssistant: hello")
    assert saved == {"memory": "Clarified deployment target in chat."}


@pytest.mark.asyncio
async def test_reflect_dedupes_and_fts_only_retrieval_with_auto_disable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_chat(*args, **kwargs):
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "memory": "Use pytest -q for fast test runs.",
                                "tags": "testing,pytest",
                                "skill": {
                                    "name": "run-pytest",
                                    "description": "Run pytest suite",
                                    "triggers": "pytest,test",
                                    "instructions": "1. Run `pytest -q`.",
                                },
                            }
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr("app.memory.chat_completion", fake_chat)
    saved = await reflect_and_learn(1, None, "Fix tests", "User: fix\nTool run_command: exit=0")
    assert saved == {"memory": "Use pytest -q for fast test runs.", "skill": "run-pytest"}
    assert (settings.skills_dir / "run-pytest" / "SKILL.md").exists()

    # Duplicate memory is suppressed on second reflection
    saved_dup = await reflect_and_learn(1, None, "Fix tests again", "User: fix\nTool run_command: exit=0")
    assert "memory" not in (saved_dup or {})

    # Unrelated query does NOT dump unrelated memories/skills into context
    unrelated = retrieve_context(1, "dockerfile nginx css")
    assert unrelated["memories"] == []
    assert unrelated["skills"] == []

    # Matching query retrieves FTS matches and increments use_count
    ctx = retrieve_context(1, "pytest")
    assert len(ctx["memories"]) == 1
    assert len(ctx["skills"]) == 1
    skill_id = ctx["skills"][0]["id"]

    # Repeated verification failures auto-disable bad skills
    assert record_skill_outcome([skill_id], passed=False) == []
    assert record_skill_outcome([skill_id], passed=False) == []
    disabled = record_skill_outcome([skill_id], passed=False)
    assert disabled == ["run-pytest"]
    assert retrieve_context(1, "pytest")["skills"] == []


def test_schema_columns_present() -> None:
    with get_conn() as conn:
        card_cols = [r["name"] for r in conn.execute("PRAGMA table_info(cards)").fetchall()]
        comment_cols = [r["name"] for r in conn.execute("PRAGMA table_info(card_comments)").fetchall()]
        skill_cols = [r["name"] for r in conn.execute("PRAGMA table_info(skills)").fetchall()]
    assert "parent_card_id" in card_cols
    assert {"card_id", "author", "body", "created_at"}.issubset(comment_cols)
    assert "fail_count" in skill_cols


def test_get_conn_enables_foreign_keys_and_busy_timeout() -> None:
    with get_conn() as conn:
        fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        bt = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    assert fk == 1
    assert bt == 5000


def test_delete_card_cascades_to_dependencies_and_messages() -> None:
    from app.db import add_card_dependency, utc_now

    now = utc_now()
    with get_conn() as conn:
        c1 = conn.execute(
            "INSERT INTO cards (project_id, title, status, created_at, updated_at) VALUES (1, 'Card 1', 'backlog', ?, ?)",
            (now, now),
        ).lastrowid
        c2 = conn.execute(
            "INSERT INTO cards (project_id, title, status, created_at, updated_at) VALUES (1, 'Card 2', 'backlog', ?, ?)",
            (now, now),
        ).lastrowid
        add_card_dependency(conn, c1, c2)
        conn.execute(
            "INSERT INTO messages (project_id, card_id, role, content, created_at) VALUES (1, ?, 'user', 'hello', ?)",
            (c1, now),
        )

    with get_conn() as conn:
        conn.execute("DELETE FROM cards WHERE id = ?", (c1,))

    with get_conn() as conn:
        deps = conn.execute("SELECT * FROM card_dependencies WHERE card_id = ? OR blocker_card_id = ?", (c1, c1)).fetchall()
        msgs = conn.execute("SELECT * FROM messages WHERE card_id = ?", (c1,)).fetchall()
    assert deps == []
    assert msgs == []


def test_concurrent_writes_with_get_conn() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from app.db import utc_now

    num_threads = 8
    writes_per_thread = 20

    def worker_fn(tid: int) -> None:
        for i in range(writes_per_thread):
            with get_conn() as conn:
                conn.execute(
                    "INSERT INTO memories (project_id, content, tags, created_at) VALUES (1, ?, 'stress', ?)",
                    (f"thread-{tid}-item-{i}", utc_now()),
                )

    with ThreadPoolExecutor(max_workers=num_threads) as pool:
        futures = [pool.submit(worker_fn, tid) for tid in range(num_threads)]
        for fut in futures:
            fut.result()

    with get_conn() as conn:
        count = conn.execute("SELECT COUNT(*) FROM memories WHERE tags = 'stress'").fetchone()[0]
    assert count == num_threads * writes_per_thread


def test_retrieve_context_prefers_recent_memories() -> None:
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    old_ts = (now - timedelta(days=30)).isoformat()
    new_ts = now.isoformat()

    with get_conn() as conn:
        conn.execute(
            "INSERT INTO memories (project_id, content, tags, created_at) VALUES (1, ?, 'perf', ?)",
            ("Older redis caching note", old_ts),
        )
        conn.execute(
            "INSERT INTO memories (project_id, content, tags, created_at) VALUES (1, ?, 'perf', ?)",
            ("Newer redis caching note", new_ts),
        )

    ctx = retrieve_context(1, "redis caching", limit_memories=2)
    contents = [m["content"] for m in ctx["memories"]]
    assert contents == ["Newer redis caching note", "Older redis caching note"]
    assert ctx["memories"][0]["score"] > ctx["memories"][1]["score"]

