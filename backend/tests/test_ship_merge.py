from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app import agent
from app.db import get_conn, utc_now


def _create_shipping_card(title: str = "Ship feature") -> dict:
    now = utc_now()
    with get_conn() as conn:
        proj_id = conn.execute(
            "INSERT INTO projects (name, path, created_at) VALUES (?, ?, ?)",
            ("ship-proj", "/tmp/ship-proj", now),
        ).lastrowid
        card_id = conn.execute(
            """
            INSERT INTO cards (project_id, title, description, status, priority, branch_name, base_branch, created_at, updated_at)
            VALUES (?, ?, '', 'shipping', 0, 'feat/ship', 'main', ?, ?)
            """,
            (proj_id, title, now, now),
        ).lastrowid
        row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
    return dict(row)


@pytest.mark.asyncio
async def test_ship_kanban_card_merges_upstream_and_pushes() -> None:
    card = _create_shipping_card("Clean ship")
    repo_path = Path("/tmp/ship-proj")

    with (
        patch.object(agent, "ensure_parent_branch", return_value=repo_path),
        patch.object(agent, "get_root_card", return_value={"branch_name": "feat/ship", "base_branch": "main"}),
        patch.object(agent, "fetch_and_detect_upstream", return_value="origin/main") as mock_fetch,
        patch.object(agent, "merge_upstream_branch", return_value=[]) as mock_merge,
        patch.object(agent, "_resolve_merge_conflicts_with_agent", new_callable=AsyncMock) as mock_resolve,
        patch.object(agent, "_run_fresh_llm_review", new_callable=AsyncMock, return_value={"passed": True, "summary": "LGTM", "issues": []}),
        patch.object(agent, "push_branch_to_origin") as mock_push,
    ):
        await agent.ship_kanban_card(card)

    mock_fetch.assert_called_once_with(repo_path, "main")
    mock_merge.assert_called_once_with(repo_path, "origin/main")
    mock_resolve.assert_not_awaited()
    mock_push.assert_called_once_with(repo_path, "feat/ship")

    with get_conn() as conn:
        status = conn.execute("SELECT status FROM cards WHERE id = ?", (card["id"],)).fetchone()["status"]
    assert status == "done"


@pytest.mark.asyncio
async def test_ship_kanban_card_resolves_conflicts_and_pushes() -> None:
    card = _create_shipping_card("Conflicted ship")
    repo_path = Path("/tmp/ship-proj")

    with (
        patch.object(agent, "ensure_parent_branch", return_value=repo_path),
        patch.object(agent, "get_root_card", return_value={"branch_name": "feat/ship", "base_branch": "main"}),
        patch.object(agent, "fetch_and_detect_upstream", return_value="origin/main"),
        patch.object(agent, "merge_upstream_branch", return_value=["README.md"]),
        patch.object(agent, "_resolve_merge_conflicts_with_agent", new_callable=AsyncMock) as mock_resolve,
        patch.object(agent, "get_conflicted_files", return_value=[]),
        patch.object(agent, "abort_merge") as mock_abort,
        patch.object(agent, "_run_fresh_llm_review", new_callable=AsyncMock, return_value={"passed": True, "summary": "LGTM", "issues": []}),
        patch.object(agent, "push_branch_to_origin") as mock_push,
    ):
        await agent.ship_kanban_card(card)

    mock_resolve.assert_awaited_once_with(repo_path, card["id"], "feat/ship", "origin/main", ["README.md"])
    mock_abort.assert_not_called()
    mock_push.assert_called_once_with(repo_path, "feat/ship")

    with get_conn() as conn:
        status = conn.execute("SELECT status FROM cards WHERE id = ?", (card["id"],)).fetchone()["status"]
    assert status == "done"


@pytest.mark.asyncio
async def test_ship_kanban_card_aborts_merge_when_conflicts_remain() -> None:
    card = _create_shipping_card("Unresolved ship")
    repo_path = Path("/tmp/ship-proj")

    with (
        patch.object(agent, "ensure_parent_branch", return_value=repo_path),
        patch.object(agent, "get_root_card", return_value={"branch_name": "feat/ship", "base_branch": "main"}),
        patch.object(agent, "fetch_and_detect_upstream", return_value="origin/main"),
        patch.object(agent, "merge_upstream_branch", return_value=["README.md"]),
        patch.object(agent, "_resolve_merge_conflicts_with_agent", new_callable=AsyncMock),
        patch.object(agent, "get_conflicted_files", return_value=["README.md"]),
        patch.object(agent, "abort_merge") as mock_abort,
        patch.object(agent, "push_branch_to_origin") as mock_push,
    ):
        with pytest.raises(RuntimeError, match="Unresolved merge conflicts remain"):
            await agent.ship_kanban_card(card)

    mock_abort.assert_called_once_with(repo_path)
    mock_push.assert_not_called()

    with get_conn() as conn:
        status = conn.execute("SELECT status FROM cards WHERE id = ?", (card["id"],)).fetchone()["status"]
    assert status == "reviewing"


@pytest.mark.asyncio
async def test_ship_kanban_card_aborts_on_reviewer_error_when_checks_pass() -> None:
    card = _create_shipping_card("Reviewer error ship")
    repo_path = Path("/tmp/ship-proj")
    review_err = {
        "passed": False,
        "summary": "Fresh-context review failed/unavailable (empty content); flagged for re-check.",
        "issues": ["Fresh-context LLM review error: empty content"],
        "review_error": True,
    }

    with (
        patch.object(agent, "ensure_parent_branch", return_value=repo_path),
        patch.object(agent, "get_root_card", return_value={"branch_name": "feat/ship", "base_branch": "main"}),
        patch.object(agent, "fetch_and_detect_upstream", return_value="origin/main"),
        patch.object(agent, "merge_upstream_branch", return_value=[]),
        patch.object(agent, "_run_automated_checks", return_value=[]),
        patch.object(agent, "_run_fresh_llm_review", new_callable=AsyncMock, return_value=review_err),
        patch.object(agent, "run_agent_turn", new_callable=AsyncMock) as mock_turn,
        patch.object(agent, "push_branch_to_origin") as mock_push,
    ):
        with pytest.raises(RuntimeError, match="blocked by reviewer error"):
            await agent.ship_kanban_card(card)

    mock_turn.assert_not_awaited()
    mock_push.assert_not_called()
    with get_conn() as conn:
        status = conn.execute("SELECT status FROM cards WHERE id = ?", (card["id"],)).fetchone()["status"]
    assert status == "reviewing"


@pytest.mark.asyncio
async def test_ship_kanban_card_omits_reviewer_error_when_fixing_failed_checks() -> None:
    card = _create_shipping_card("Check fail plus reviewer error")
    repo_path = Path("/tmp/ship-proj")
    review_err = {
        "passed": False,
        "summary": "Fresh-context review failed/unavailable (empty content); flagged for re-check.",
        "issues": ["Fresh-context LLM review error: empty content"],
        "review_error": True,
    }
    check_seq = [
        [{"name": "pytest", "command": "pytest -q", "passed": False, "output": "AssertionError: ship boom"}],
        [{"name": "pytest", "command": "pytest -q", "passed": True, "output": "1 passed"}],
    ]

    with (
        patch.object(agent, "ensure_parent_branch", return_value=repo_path),
        patch.object(agent, "get_root_card", return_value={"branch_name": "feat/ship", "base_branch": "main"}),
        patch.object(agent, "fetch_and_detect_upstream", return_value="origin/main"),
        patch.object(agent, "merge_upstream_branch", return_value=[]),
        patch.object(agent, "_run_automated_checks", side_effect=check_seq),
        patch.object(agent, "_run_fresh_llm_review", new_callable=AsyncMock, return_value=review_err),
        patch.object(agent, "run_agent_turn", new_callable=AsyncMock) as mock_turn,
        patch.object(agent, "push_branch_to_origin") as mock_push,
    ):
        with pytest.raises(RuntimeError, match="blocked by reviewer error"):
            await agent.ship_kanban_card(card)

    assert mock_turn.await_count == 1
    fix_prompt = mock_turn.await_args.args[2]
    assert "AssertionError: ship boom" in fix_prompt
    assert "Fresh-context LLM review error" not in fix_prompt
    assert "Review Issues:" not in fix_prompt
    mock_push.assert_not_called()

