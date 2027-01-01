import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app import agent
from app.db import get_conn, utc_now


def _mock_checkout(path):
    checkout = Mock(path=path)
    checkout.clean_head.return_value = "abc123"
    checkout.persist_repair.return_value = "def456"
    return patch.object(agent, "ShippingWorktree", return_value=checkout)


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


PRE_MERGE_WITH_DIFF = {
    "head": "abc123",
    "had_diff_before_merge": True,
    "was_ancestor_of_upstream": False,
    "had_commits_ahead_of_base": True,
}
SAMPLE_DIFF = "diff --git a/app.py b/app.py\n+print('hi')\n"


@pytest.mark.asyncio
async def test_ship_kanban_card_merges_upstream_and_pushes() -> None:
    card = _create_shipping_card("Clean ship")
    repo_path = Path("/tmp/ship-proj")

    with (
        _mock_checkout(repo_path),
        patch.object(agent, "get_root_card", return_value={"branch_name": "feat/ship", "base_branch": "main"}),
        patch.object(agent, "fetch_and_detect_upstream", return_value="origin/main") as mock_fetch,
        patch.object(agent, "snapshot_branch_merge_state", return_value=PRE_MERGE_WITH_DIFF),
        patch.object(agent, "merge_upstream_branch", return_value=[]) as mock_merge,
        patch.object(agent, "get_git_diff", return_value=SAMPLE_DIFF),
        patch.object(agent, "_resolve_merge_conflicts_with_agent", new_callable=AsyncMock) as mock_resolve,
        patch.object(agent, "_run_fresh_llm_review", new_callable=AsyncMock, return_value={"passed": True, "summary": "LGTM", "issues": []}),
        patch.object(agent, "push_branch_to_origin") as mock_push,
    ):
        await agent.ship_kanban_card(card)

    mock_fetch.assert_called_once_with(repo_path, "main")
    mock_merge.assert_called_once_with(repo_path, "origin/main")
    mock_resolve.assert_not_awaited()
    mock_push.assert_called_once_with(repo_path, "feat/ship", revision="abc123")

    with get_conn() as conn:
        status = conn.execute("SELECT status FROM cards WHERE id = ?", (card["id"],)).fetchone()["status"]
    assert status == "done"


@pytest.mark.asyncio
async def test_ship_kanban_card_resolves_conflicts_and_pushes() -> None:
    card = _create_shipping_card("Conflicted ship")
    repo_path = Path("/tmp/ship-proj")

    with (
        _mock_checkout(repo_path),
        patch.object(agent, "get_root_card", return_value={"branch_name": "feat/ship", "base_branch": "main"}),
        patch.object(agent, "fetch_and_detect_upstream", return_value="origin/main"),
        patch.object(agent, "snapshot_branch_merge_state", return_value=PRE_MERGE_WITH_DIFF),
        patch.object(agent, "merge_upstream_branch", return_value=["README.md"]),
        patch.object(agent, "get_git_diff", return_value=SAMPLE_DIFF),
        patch.object(agent, "_resolve_merge_conflicts_with_agent", new_callable=AsyncMock) as mock_resolve,
        patch.object(agent, "get_conflicted_files", return_value=[]),
        patch.object(agent, "abort_merge") as mock_abort,
        patch.object(agent, "_run_fresh_llm_review", new_callable=AsyncMock, return_value={"passed": True, "summary": "LGTM", "issues": []}),
        patch.object(agent, "push_branch_to_origin") as mock_push,
    ):
        await agent.ship_kanban_card(card)

    mock_resolve.assert_awaited_once_with(repo_path, card["id"], "feat/ship", "origin/main", ["README.md"])
    mock_abort.assert_not_called()
    mock_push.assert_called_once_with(repo_path, "feat/ship", revision="abc123")

    with get_conn() as conn:
        status = conn.execute("SELECT status FROM cards WHERE id = ?", (card["id"],)).fetchone()["status"]
    assert status == "done"


@pytest.mark.asyncio
async def test_ship_kanban_card_aborts_merge_when_conflicts_remain() -> None:
    card = _create_shipping_card("Unresolved ship")
    repo_path = Path("/tmp/ship-proj")

    with (
        _mock_checkout(repo_path),
        patch.object(agent, "get_root_card", return_value={"branch_name": "feat/ship", "base_branch": "main"}),
        patch.object(agent, "fetch_and_detect_upstream", return_value="origin/main"),
        patch.object(agent, "snapshot_branch_merge_state", return_value=PRE_MERGE_WITH_DIFF),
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
        _mock_checkout(repo_path),
        patch.object(agent, "get_root_card", return_value={"branch_name": "feat/ship", "base_branch": "main"}),
        patch.object(agent, "fetch_and_detect_upstream", return_value="origin/main"),
        patch.object(agent, "snapshot_branch_merge_state", return_value=PRE_MERGE_WITH_DIFF),
        patch.object(agent, "merge_upstream_branch", return_value=[]),
        patch.object(agent, "get_git_diff", return_value=SAMPLE_DIFF),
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
        _mock_checkout(repo_path),
        patch.object(agent, "get_root_card", return_value={"branch_name": "feat/ship", "base_branch": "main"}),
        patch.object(agent, "fetch_and_detect_upstream", return_value="origin/main"),
        patch.object(agent, "snapshot_branch_merge_state", return_value=PRE_MERGE_WITH_DIFF),
        patch.object(agent, "merge_upstream_branch", return_value=[]),
        patch.object(agent, "get_git_diff", return_value=SAMPLE_DIFF),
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


@pytest.mark.asyncio
async def test_ship_kanban_card_fails_fast_when_already_merged() -> None:
    card = _create_shipping_card("Already merged ship")
    repo_path = Path("/tmp/ship-proj")

    with (
        _mock_checkout(repo_path),
        patch.object(agent, "get_root_card", return_value={"id": card["id"], "branch_name": "feat/ship", "base_branch": "main"}),
        patch.object(agent, "fetch_and_detect_upstream", return_value="origin/main"),
        patch.object(
            agent,
            "snapshot_branch_merge_state",
            return_value={
                "head": "abc123",
                "had_diff_before_merge": True,
                "was_ancestor_of_upstream": False,
                "had_commits_ahead_of_base": True,
            },
        ),
        patch.object(agent, "merge_upstream_branch", return_value=[]),
        patch.object(agent, "get_git_diff", return_value=""),
        patch.object(agent, "_run_fresh_llm_review", new_callable=AsyncMock) as mock_review,
        patch.object(agent, "run_agent_turn", new_callable=AsyncMock) as mock_turn,
        patch.object(agent, "push_branch_to_origin") as mock_push,
    ):
        with pytest.raises(RuntimeError, match="already merged into upstream"):
            await agent.ship_kanban_card(card)

    mock_review.assert_not_awaited()
    mock_turn.assert_not_awaited()
    mock_push.assert_not_called()
    with get_conn() as conn:
        status = conn.execute("SELECT status FROM cards WHERE id = ?", (card["id"],)).fetchone()["status"]
    assert status == "reviewing"


@pytest.mark.asyncio
async def test_ship_kanban_card_fails_fast_when_branch_has_no_changes() -> None:
    card = _create_shipping_card("Empty ship")
    repo_path = Path("/tmp/ship-proj")

    with (
        _mock_checkout(repo_path),
        patch.object(agent, "get_root_card", return_value={"id": card["id"], "branch_name": "feat/ship", "base_branch": "main"}),
        patch.object(agent, "fetch_and_detect_upstream", return_value="origin/main"),
        patch.object(
            agent,
            "snapshot_branch_merge_state",
            return_value={
                "head": "abc123",
                "had_diff_before_merge": False,
                "was_ancestor_of_upstream": True,
                "had_commits_ahead_of_base": False,
            },
        ),
        patch.object(agent, "merge_upstream_branch", return_value=[]),
        patch.object(agent, "get_git_diff", return_value=""),
        patch.object(agent, "_run_fresh_llm_review", new_callable=AsyncMock) as mock_review,
        patch.object(agent, "run_agent_turn", new_callable=AsyncMock) as mock_turn,
        patch.object(agent, "push_branch_to_origin") as mock_push,
    ):
        with pytest.raises(RuntimeError, match="no committed changes"):
            await agent.ship_kanban_card(card)

    mock_review.assert_not_awaited()
    mock_turn.assert_not_awaited()
    mock_push.assert_not_called()
    with get_conn() as conn:
        status = conn.execute("SELECT status FROM cards WHERE id = ?", (card["id"],)).fetchone()["status"]
    assert status == "reviewing"


@pytest.mark.asyncio
async def test_ship_kanban_card_qa_revert_does_not_claim_already_merged() -> None:
    card = _create_shipping_card("QA revert ship")
    repo_path = Path("/tmp/ship-proj")

    with (
        _mock_checkout(repo_path),
        patch.object(agent, "get_root_card", return_value={"id": card["id"], "branch_name": "feat/ship", "base_branch": "main"}),
        patch.object(agent, "fetch_and_detect_upstream", return_value="origin/main"),
        patch.object(agent, "snapshot_branch_merge_state", return_value=PRE_MERGE_WITH_DIFF),
        patch.object(agent, "merge_upstream_branch", return_value=[]),
        patch.object(agent, "get_git_diff", side_effect=[SAMPLE_DIFF, ""]),
        patch.object(
            agent,
            "_run_automated_checks",
            return_value=[{"name": "pytest", "command": "pytest -q", "passed": False, "output": "AssertionError"}],
        ),
        patch.object(agent, "_run_fresh_llm_review", new_callable=AsyncMock, return_value={"passed": True, "summary": "LGTM", "issues": []}),
        patch.object(agent, "run_agent_turn", new_callable=AsyncMock) as mock_turn,
        patch.object(agent, "push_branch_to_origin") as mock_push,
    ):
        with pytest.raises(RuntimeError, match="after QA fixes") as exc_info:
            await agent.ship_kanban_card(card)

    assert "already merged" not in str(exc_info.value)
    assert mock_turn.await_count == 1
    mock_push.assert_not_called()



def _git(path, *args):
    return subprocess.check_output(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=path, text=True,
    ).strip()


@pytest.fixture
def shipping_repo(tmp_path):
    card = _create_shipping_card()
    project, task, remote = (tmp_path / name for name in ("project", "task", "origin.git"))
    _git(tmp_path, "init", "-b", "main", str(project))
    _git(tmp_path, "init", "--bare", str(remote))
    (project / "feature").write_text("base\n")
    _git(project, "add", "feature")
    _git(project, "commit", "-m", "base")
    _git(project, "remote", "add", "origin", str(remote))
    _git(project, "push", "origin", "main")
    _git(project, "worktree", "add", "-b", "feat/ship", str(task))
    (task / "feature").write_text("broken\n")
    _git(task, "commit", "-am", "feature")
    with get_conn() as conn:
        conn.execute("UPDATE projects SET path=? WHERE id=?", (str(project), card["project_id"]))
        conn.execute("UPDATE cards SET worktree_path=? WHERE id=?", (str(task), card["id"]))
    return card, task, remote


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_commits", [False, True])
async def test_shipping_reviews_and_pushes_repair(shipping_repo, agent_commits):
    card, task, remote = shipping_repo
    checked, reviewed = [], []

    def checks(path):
        checked.append(_git(path, "rev-parse", "HEAD"))
        return []

    async def review(title, desc, diff, results, *, shipping):
        assert shipping
        reviewed.append((_git(task, "rev-parse", "HEAD"), diff))
        fixed = "+fixed" in diff
        return {"passed": fixed, "summary": "Reviewed", "issues": [] if fixed else ["Fix feature"]}

    async def repair(*args):
        (task / "feature").write_text("fixed\n")
        if agent_commits:
            _git(task, "commit", "-am", "agent fix")

    with (
        patch.object(agent, "_run_automated_checks", checks),
        patch.object(agent, "_run_fresh_llm_review", review),
        patch.object(agent, "run_agent_turn", repair),
    ):
        await agent.ship_kanban_card(card)

    assert len(reviewed) == 2
    assert "+broken" in reviewed[0][1] and "+fixed" in reviewed[1][1]
    assert checked == [sha for sha, _ in reviewed]
    assert _git(remote, "rev-parse", "refs/heads/feat/ship") == checked[-1]
    assert _git(task, "rev-parse", "HEAD^") == checked[0]
    assert not _git(task, "status", "--porcelain")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "dirty", "index", "branch", "generated", "review edit", "review commit", "no progress",
    "empty commit", "untracked", "failed checks", "no issues", "contradiction", "unavailable", "malformed",
])
async def test_unsafe_shipping_returns_to_reviewing(shipping_repo, case):
    card, task, remote = shipping_repo
    feature = task / "feature"
    if case in ("dirty", "index"):
        feature.write_text("user edit")
        if case == "index":
            _git(task, "add", "feature")
    if case == "branch":
        _git(task, "switch", "-c", "unexpected")

    def checks(path):
        if case == "generated":
            (path / "artifact").touch()
        return [{"name": "check", "command": "check", "passed": case != "failed checks", "output": "error"}]

    async def review(*args, **kwargs):
        if case == "review edit":
            feature.write_text("unreviewed")
        if case == "review commit":
            _git(task, "commit", "--allow-empty", "-m", "changed HEAD")
        failed = case in ("no progress", "empty commit", "untracked", "no issues")
        return {
            "passed": "true" if case == "malformed" else not failed,
            "summary": "Already fixed",
            "issues": ["Fix feature"] if case in ("no progress", "empty commit", "untracked", "contradiction") else [],
            "review_error": case == "unavailable",
        }

    def repair(*args):
        if case == "empty commit":
            _git(task, "commit", "--allow-empty", "-m", "empty")
        if case == "untracked":
            (task / "extra").touch()
        if case == "failed checks":
            feature.write_text(feature.read_text() + "change\n")

    with (
        patch.object(agent, "_run_automated_checks", checks),
        patch.object(agent, "_run_fresh_llm_review", review),
        patch.object(agent, "run_agent_turn", side_effect=repair) as turn,
        patch.object(agent, "push_branch_to_origin") as push,
    ):
        with pytest.raises(RuntimeError) as error:
            await agent.ship_kanban_card(card)
    push.assert_not_called()
    if case == "failed checks":
        assert "after 3 attempts" in str(error.value)
        assert turn.await_count == 2
    elif case in ("no progress", "empty commit", "untracked"):
        assert turn.await_count == 1
        if case != "untracked":
            assert "no content changes" in str(error.value)
    else:
        turn.assert_not_awaited()
    if case in ("dirty", "index"):
        assert feature.read_text() == "user edit"
        assert (_git(task, "diff", "--cached", "--name-only") == "feature") == (case == "index")
    with get_conn() as conn:
        assert conn.execute("SELECT status FROM cards WHERE id=?", (card["id"],)).fetchone()[0] == "reviewing"
