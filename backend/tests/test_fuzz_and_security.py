import random
import string
from pathlib import Path
from typing import Any

import pytest

from app import memory, planner
from app.db import get_conn


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_output,expect_fallback",
    [
        # Clean JSON wrapped in markdown fences and <think>
        (
            '<think>thinking...</think>\n```json\n{"subtasks": [{"title": "Step A", "description": "Do A", "files": ["a.py"]}]}\n```',
            False,
        ),
        # Leading/trailing prose around JSON
        (
            'Here is the plan:\n{"subtasks": [{"title": "Step B", "description": "Do B", "files": []}]}\nHope this helps!',
            False,
        ),
        # Truncated JSON mid-object -> falls back gracefully to single subtask
        (
            '```json\n{"subtasks": [{"title": "Step C", "description": "Do C"',
            True,
        ),
        # Empty / garbage output -> falls back gracefully
        (
            "Sorry, I cannot help with that.",
            True,
        ),
        (
            "",
            True,
        ),
    ],
)
async def test_decompose_breakdown_card_json_extraction_variants(
    monkeypatch: pytest.MonkeyPatch,
    raw_output: str,
    expect_fallback: bool,
) -> None:
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) "
            "VALUES (1, 'Breakdown Fuzz', 'Plan text', 'breakdown', 0, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        card_id = int(cur.lastrowid)

    async def fake_chat_completion(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"choices": [{"message": {"content": raw_output}}]}

    monkeypatch.setattr(planner, "chat_completion", fake_chat_completion)

    subtasks = await planner.decompose_breakdown_card(card_id)
    assert len(subtasks) >= 1
    if expect_fallback:
        assert subtasks[0]["title"] == "Breakdown Fuzz"
    else:
        assert subtasks[0]["title"].startswith("Step ")


@pytest.mark.asyncio
async def test_decompose_breakdown_card_fuzz_truncations(monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(42)
    base_json = '[{"title": "Task 1", "target_files": ["x.py"], "instructions": "D1"}, {"title": "Task 2", "target_files": [], "instructions": "D2"}]'

    for i in range(15):
        with get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) "
                "VALUES (1, ?, 'Plan', 'breakdown', 0, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                (f"Fuzz Parent {i}",),
            )
            card_id = int(cur.lastrowid)

        cut = rng.randint(0, len(base_json))
        prefix = rng.choice(["", "<think>x</think>", "```json\n", "Sure:\n"])
        payload = prefix + base_json[:cut]

        async def fake_chat_completion(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"choices": [{"message": {"content": payload}}]}

        monkeypatch.setattr(planner, "chat_completion", fake_chat_completion)
        res = await planner.decompose_breakdown_card(card_id)
        assert isinstance(res, list)
        assert len(res) >= 1


@pytest.mark.parametrize(
    "query",
    [
        'AND OR NEAR * "unclosed quote',
        'foo AND (bar OR "baz*") NEAR/3 qux:1',
        "--- +++ === !!! ??? *** ((( )))",
        '"" "" ""',
        "SELECT * FROM memories; DROP TABLE cards;--",
        "a b c",  # all < 3 chars -> empty FTS query
    ],
)
def test_fts_query_and_retrieve_context_with_operators_and_punctuation(query: str) -> None:
    memory.add_memory(1, "Use pytest -v to run backend tests in app/main.py", tags="testing")
    fts = memory._fts_query(query)
    # _fts_query must only emit safe alphanumeric/underscore tokens joined by OR
    if fts:
        for part in fts.split(" OR "):
            assert part.replace("_", "").isalnum()
    # retrieve_context must never raise sqlite3.OperationalError
    ctx = memory.retrieve_context(1, query)
    assert isinstance(ctx, dict)
    assert "memories" in ctx and "skills" in ctx


def test_fts_query_and_retrieve_context_fuzz_punctuation() -> None:
    rng = random.Random(1337)
    memory.add_memory(1, "Database migrations live in app/db.py", tags="db")
    alphabet = string.ascii_letters + string.digits + string.punctuation + " \t\n"

    for _ in range(50):
        length = rng.randint(0, 80)
        q = "".join(rng.choice(alphabet) for _ in range(length))
        ctx = memory.retrieve_context(1, q)
        assert isinstance(ctx["memories"], list)
        assert isinstance(ctx["skills"], list)
