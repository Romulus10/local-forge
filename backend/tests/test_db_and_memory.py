import json
import pytest

from app.config import settings
from app.db import get_conn
from app.memory import record_skill_outcome, reflect_and_learn, retrieve_context


@pytest.mark.asyncio
async def test_reflect_skips_when_no_tools_used() -> None:
    res = await reflect_and_learn(1, None, "Simple chat", "User: hi\nAssistant: hello")
    assert res is None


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
        skill_cols = [r["name"] for r in conn.execute("PRAGMA table_info(skills)").fetchall()]
    assert "parent_card_id" in card_cols
    assert "fail_count" in skill_cols
