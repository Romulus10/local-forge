import json
import sqlite3
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app import agent
from app.db import enrich_card_dependencies, get_conn, get_unmet_blockers, utc_now
from app.git_ops import DirtyWorktreeError, auto_commit_subtask, ensure_parent_worktree, get_git_diff
from app.main import app


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo_with_origin(tmp_path: Path, name: str = "finalize-repo") -> tuple[Path, Path]:
    bare = tmp_path / f"{name}-origin.git"
    repo = tmp_path / "projects" / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(tmp_path, "init", "--bare", str(bare))
    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Initial commit")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    return repo, bare


def _insert_project_and_parent(
    repo: Path,
    *,
    name: str = "finalize-proj",
    workspace_type: str = "git",
    status: str = "ready_to_merge",
    title: str = "Epic feature",
    description: str = "Deliver complete feature.",
    branch_name: str | None = None,
    base_branch: str | None = "main",
) -> tuple[int, dict[str, Any]]:
    now = utc_now()
    with get_conn() as conn:
        proj_id = conn.execute(
            "INSERT INTO projects (name, path, workspace_type, created_at) VALUES (?, ?, ?, ?)",
            (name, str(repo), workspace_type, now),
        ).lastrowid
        card_id = conn.execute(
            """
            INSERT INTO cards (project_id, title, description, status, priority, branch_name, base_branch, created_at, updated_at)
            VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?)
            """,
            (proj_id, title, description, status, branch_name, base_branch, now, now),
        ).lastrowid
        row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
    return proj_id, dict(row)


def _insert_subtask(
    proj_id: int,
    parent_id: int,
    title: str,
    *,
    status: str = "done",
    commit_sha: str | None = None,
) -> dict[str, Any]:
    now = utc_now()
    with get_conn() as conn:
        cid = conn.execute(
            """
            INSERT INTO cards (project_id, parent_card_id, title, description, status, priority, commit_sha, created_at, updated_at)
            VALUES (?, ?, ?, '', ?, 0, ?, ?, ?)
            """,
            (proj_id, parent_id, title, status, commit_sha, now, now),
        ).lastrowid
        row = conn.execute("SELECT * FROM cards WHERE id = ?", (cid,)).fetchone()
    return dict(row)


def _card_row(card_id: int) -> sqlite3.Row:
    with get_conn() as conn:
        return conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()


def _card_comments(card_id: int) -> list[str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT body FROM card_comments WHERE card_id = ? ORDER BY id ASC", (card_id,)).fetchall()
    return [r["body"] for r in rows]


def test_get_git_diff_raises_on_git_error(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    with pytest.raises(RuntimeError, match="git diff"):
        get_git_diff(repo, "nonexistent-ref-xyz...HEAD")


@pytest.mark.asyncio
async def test_finalize_parent_uses_worktree_includes_subtask_context_and_cascades(tmp_path: Path) -> None:
    repo, bare = _init_repo_with_origin(tmp_path)
    proj_id, parent = _insert_project_and_parent(
        repo,
        branch_name="feat/parent-epic",
        description="Build billing module.",
    )
    wt = ensure_parent_worktree(parent["id"])
    assert wt != repo

    sub_done = _insert_subtask(proj_id, parent["id"], "Add billing models", status="done")
    sub_rev = _insert_subtask(proj_id, parent["id"], "Add billing calculator", status="reviewing")
    sub_deck = _insert_subtask(proj_id, parent["id"], "Follow-up docs", status="on_deck")

    # Create two subtasks committing onto the parent's shared worktree branch
    big_lines = "\n".join(f"line_{i} = {i}" for i in range(300)) + "\n"
    (wt / "part1.py").write_text(big_lines, encoding="utf-8")
    sha1 = auto_commit_subtask(sub_done["id"], "Add billing models")
    assert sha1

    (wt / "part2.py").write_text("def calc_total(x):\n    return x * 2\n", encoding="utf-8")
    sha2 = auto_commit_subtask(sub_rev["id"], "Add billing calculator")
    assert sha2

    assert _card_row(parent["id"])["commit_sha"] is None
    assert _card_row(sub_done["id"])["commit_sha"] == sha1
    assert _card_row(sub_rev["id"])["commit_sha"] == sha2

    # Main checkout stays on main with no feature files
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert not (repo / "part1.py").exists()

    captured_review: dict[str, Any] = {}

    async def fake_review(title: str, desc: str, diff_text: str, check_results: list[dict[str, Any]]) -> dict[str, Any]:
        captured_review["title"] = title
        captured_review["desc"] = desc
        captured_review["diff"] = diff_text
        captured_review["checks"] = check_results
        return {"passed": True, "summary": "LGTM", "issues": []}

    events: list[dict[str, Any]] = []

    async def listener(ev: dict[str, Any]) -> None:
        events.append(ev)

    agent.register_listener(listener)
    try:
        with (
            patch.object(agent, "_run_automated_checks", return_value=[]),
            patch.object(agent, "_run_fresh_llm_review", side_effect=fake_review),
        ):
            # Pass raw sqlite3.Row directly to verify Row handling
            await agent.finalize_kanban_card(_card_row(parent["id"]))
    finally:
        agent.unregister_listener(listener)

    assert _card_row(parent["id"])["status"] == "safe_to_merge"
    assert _card_row(sub_done["id"])["status"] == "safe_to_merge"
    assert _card_row(sub_rev["id"])["status"] == "safe_to_merge"
    assert _card_row(sub_deck["id"])["status"] == "on_deck"

    # Main checkout untouched; task branch pushed to origin (not main)
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git(bare, "rev-parse", "refs/heads/feat/parent-epic") == _git(wt, "rev-parse", "HEAD")
    assert _git(bare, "rev-parse", "refs/heads/main") != _git(bare, "rev-parse", "refs/heads/feat/parent-epic")

    # Reviewer received combined subtask diff, subtask context, and --stat overview
    assert "part1.py" in captured_review["diff"]
    assert "part2.py" in captured_review["diff"]
    assert "Diff overview (git diff --stat origin/main...HEAD):" in captured_review["diff"]
    assert "Subtasks:" in captured_review["desc"]
    assert f"#{sub_done['id']} [done] Add billing models" in captured_review["desc"]
    assert f"#{sub_rev['id']} [reviewing] Add billing calculator" in captured_review["desc"]
    assert any(c["name"] == "Stub & Incomplete Code Scan" and c["passed"] for c in captured_review["checks"])

    updated_ids = {
        (e["data"]["id"], e["data"].get("status"))
        for e in events
        if e["type"] == "card_updated" and e["data"].get("status") == "safe_to_merge"
    }
    assert updated_ids == {
        (parent["id"], "safe_to_merge"),
        (sub_done["id"], "safe_to_merge"),
        (sub_rev["id"], "safe_to_merge"),
    }


@pytest.mark.asyncio
async def test_finalize_restores_missing_local_branch_from_origin(tmp_path: Path) -> None:
    repo, bare = _init_repo_with_origin(tmp_path)
    _, parent = _insert_project_and_parent(repo, branch_name="feat/restore-me")
    wt = ensure_parent_worktree(parent["id"])
    (wt / "restored.py").write_text("VALUE = 42\n", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Add restored file")
    _git(wt, "push", "-u", "origin", "feat/restore-me")

    # Remove worktree and delete local branch so only origin/feat/restore-me remains
    _git(repo, "worktree", "remove", "--force", str(wt))
    _git(repo, "branch", "-D", "feat/restore-me")
    with get_conn() as conn:
        conn.execute("UPDATE cards SET worktree_path = NULL WHERE id = ?", (parent["id"],))

    with (
        patch.object(agent, "_run_automated_checks", return_value=[]),
        patch.object(
            agent,
            "_run_fresh_llm_review",
            new_callable=AsyncMock,
            return_value={"passed": True, "summary": "LGTM", "issues": []},
        ),
    ):
        await agent.finalize_kanban_card(parent)

    assert _card_row(parent["id"])["status"] == "safe_to_merge"
    assert _git(repo, "show-ref", "--verify", "refs/heads/feat/restore-me")
    assert _git(bare, "show-ref", "--verify", "refs/heads/feat/restore-me")


@pytest.mark.asyncio
async def test_finalize_fails_fast_when_branch_missing_everywhere(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    _, parent = _insert_project_and_parent(repo, branch_name="feat/vanished")

    with pytest.raises(RuntimeError, match="does not exist locally or on origin"):
        await agent.finalize_kanban_card(parent)

    assert _card_row(parent["id"])["status"] == "done"
    # Must NOT have silently recreated an empty branch from main
    proc = subprocess.run(
        ["git", "show-ref", "--verify", "refs/heads/feat/vanished"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0


@pytest.mark.asyncio
async def test_finalize_rejects_dirty_worktree_to_reviewing(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    _, parent = _insert_project_and_parent(repo, branch_name="feat/dirty")
    wt = ensure_parent_worktree(parent["id"])
    (wt / "uncommitted.py").write_text("x = 1\n", encoding="utf-8")

    with pytest.raises(DirtyWorktreeError, match="uncommitted changes"):
        await agent.finalize_kanban_card(parent)

    assert _card_row(parent["id"])["status"] == "reviewing"


@pytest.mark.asyncio
async def test_finalize_empty_diff_regular_merge_with_subtask_sha_returns_done(tmp_path: Path) -> None:
    repo, bare = _init_repo_with_origin(tmp_path)
    proj_id, parent = _insert_project_and_parent(repo, branch_name="feat/merged-regular")
    wt = ensure_parent_worktree(parent["id"])
    sub = _insert_subtask(proj_id, parent["id"], "Implement feature", status="done")
    (wt / "feature.py").write_text("OK = True\n", encoding="utf-8")
    sha = auto_commit_subtask(sub["id"], "Implement feature")
    assert sha
    # Parent commit_sha stays None; subtask holds commit_sha
    assert _card_row(parent["id"])["commit_sha"] is None
    assert _card_row(sub["id"])["commit_sha"] == sha

    # Merge task branch into main and push origin/main
    _git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "merge",
        "--no-ff",
        "-m",
        "Merge feat/merged-regular",
        "feat/merged-regular",
    )
    _git(repo, "push", "origin", "main")
    assert _git(bare, "rev-parse", "refs/heads/main") == _git(repo, "rev-parse", "main")

    with patch.object(agent, "_run_fresh_llm_review", new_callable=AsyncMock) as mock_review:
        with pytest.raises(RuntimeError, match="already merged into upstream"):
            await agent.finalize_kanban_card(parent)

    mock_review.assert_not_awaited()
    assert _card_row(parent["id"])["status"] == "done"


@pytest.mark.asyncio
async def test_finalize_empty_diff_squash_merge_returns_done(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    _, parent = _insert_project_and_parent(repo, branch_name="feat/merged-squash")
    wt = ensure_parent_worktree(parent["id"])
    (wt / "squash.py").write_text("SQUASH = 1\n", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Squash feature")

    # Squash-merge into main and push origin/main
    _git(repo, "merge", "--squash", "feat/merged-squash")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Squash merge")
    _git(repo, "push", "origin", "main")

    with patch.object(agent, "_run_fresh_llm_review", new_callable=AsyncMock) as mock_review:
        with pytest.raises(RuntimeError, match="already merged into upstream"):
            await agent.finalize_kanban_card(parent)

    mock_review.assert_not_awaited()
    assert _card_row(parent["id"])["status"] == "done"


@pytest.mark.asyncio
async def test_finalize_empty_diff_no_changes_moves_to_reviewing(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    _, parent = _insert_project_and_parent(repo, branch_name="feat/empty-branch")
    ensure_parent_worktree(parent["id"])

    with patch.object(agent, "_run_fresh_llm_review", new_callable=AsyncMock) as mock_review:
        with pytest.raises(RuntimeError, match="no committed changes"):
            await agent.finalize_kanban_card(parent)

    mock_review.assert_not_awaited()
    assert _card_row(parent["id"])["status"] == "reviewing"


@pytest.mark.asyncio
async def test_finalize_stub_scan_hit_routes_to_reviewing(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    _, parent = _insert_project_and_parent(repo, branch_name="feat/stubbed")
    wt = ensure_parent_worktree(parent["id"])
    (wt / "stub.py").write_text("def run():\n    # TODO: implement later\n    pass\n", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Add stub")

    with (
        patch.object(agent, "_run_automated_checks", return_value=[]),
        patch.object(
            agent,
            "_run_fresh_llm_review",
            new_callable=AsyncMock,
            return_value={"passed": True, "summary": "LGTM", "issues": []},
        ),
    ):
        with pytest.raises(RuntimeError, match="Stub & Incomplete Code Scan"):
            await agent.finalize_kanban_card(parent)

    row = _card_row(parent["id"])
    assert row["status"] == "reviewing"
    report = json.loads(row["pre_review_report_json"])
    assert report["passed"] is False
    assert any(c["name"] == "Stub & Incomplete Code Scan" and not c["passed"] for c in report["checks"])


@pytest.mark.asyncio
async def test_finalize_review_rejection_routes_to_reviewing(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    _, parent = _insert_project_and_parent(repo, branch_name="feat/reject")
    wt = ensure_parent_worktree(parent["id"])
    (wt / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Change app")

    with (
        patch.object(agent, "_run_automated_checks", return_value=[]),
        patch.object(
            agent,
            "_run_fresh_llm_review",
            new_callable=AsyncMock,
            return_value={"passed": False, "summary": "Missing validation", "issues": ["Validate input x"]},
        ),
    ):
        with pytest.raises(RuntimeError, match="Validate input x"):
            await agent.finalize_kanban_card(parent)

    assert _card_row(parent["id"])["status"] == "reviewing"


@pytest.mark.asyncio
async def test_finalize_review_error_with_passing_checks_returns_done(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    _, parent = _insert_project_and_parent(repo, branch_name="feat/rev-err")
    wt = ensure_parent_worktree(parent["id"])
    (wt / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Update app")

    with (
        patch.object(agent, "_run_automated_checks", return_value=[]),
        patch.object(
            agent,
            "_run_fresh_llm_review",
            new_callable=AsyncMock,
            return_value={
                "passed": False,
                "summary": "Reviewer unavailable",
                "issues": ["Fresh-context LLM review error: timeout"],
                "review_error": True,
            },
        ),
    ):
        with pytest.raises(RuntimeError, match="blocked by reviewer error"):
            await agent.finalize_kanban_card(parent)

    assert _card_row(parent["id"])["status"] == "done"


@pytest.mark.asyncio
async def test_finalize_failed_checks_plus_review_error_routes_reviewing_without_noise(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    _, parent = _insert_project_and_parent(repo, branch_name="feat/check-and-err")
    wt = ensure_parent_worktree(parent["id"])
    (wt / "app.py").write_text("x = 3\n", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Break check")

    with (
        patch.object(
            agent,
            "_run_automated_checks",
            return_value=[{"name": "pytest", "command": "pytest -q", "passed": False, "output": "AssertionError"}],
        ),
        patch.object(
            agent,
            "_run_fresh_llm_review",
            new_callable=AsyncMock,
            return_value={
                "passed": False,
                "summary": "Reviewer unavailable",
                "issues": ["Fresh-context LLM review error: timeout"],
                "review_error": True,
            },
        ),
    ):
        with pytest.raises(RuntimeError, match="Failed checks: pytest") as exc_info:
            await agent.finalize_kanban_card(parent)

    assert "Review issues:" not in str(exc_info.value)
    assert "Fresh-context LLM review error" not in str(exc_info.value)
    assert _card_row(parent["id"])["status"] == "reviewing"
    comments = _card_comments(parent["id"])
    assert any("Failed checks: pytest" in c and "Fresh-context LLM review error" not in c for c in comments)


@pytest.mark.asyncio
async def test_finalize_unresolved_conflicts_aborts_merge_and_routes_reviewing(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    _, parent = _insert_project_and_parent(repo, branch_name="feat/conflict")
    wt = ensure_parent_worktree(parent["id"])
    (wt / "README.md").write_text("# Feature change\n", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Feature readme")

    (repo / "README.md").write_text("# Upstream change\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Upstream readme")
    _git(repo, "push", "origin", "main")

    with patch.object(agent, "_resolve_merge_conflicts_with_agent", new_callable=AsyncMock):
        with pytest.raises(RuntimeError, match="Unresolved merge conflicts remain"):
            await agent.finalize_kanban_card(parent)

    assert _card_row(parent["id"])["status"] == "reviewing"
    assert _git(wt, "status", "--porcelain") == ""


@pytest.mark.asyncio
async def test_finalize_rejects_subtask_and_general_workspace_to_done(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    proj_id, parent = _insert_project_and_parent(repo, branch_name="feat/parent-only")
    subtask = _insert_subtask(proj_id, parent["id"], "Child task", status="ready_to_merge")

    with pytest.raises(RuntimeError, match=f"parent card #{parent['id']}"):
        await agent.finalize_kanban_card(subtask)
    assert _card_row(subtask["id"])["status"] == "done"

    gen_dir = tmp_path / "projects" / "general-ws"
    gen_dir.mkdir(parents=True, exist_ok=True)
    _, gen_card = _insert_project_and_parent(gen_dir, name="gen-proj", workspace_type="general")
    with pytest.raises(RuntimeError, match="General workspaces"):
        await agent.finalize_kanban_card(gen_card)
    assert _card_row(gen_card["id"])["status"] == "done"


def test_api_subtask_ready_to_merge_guard_and_merged_cascade_and_blockers(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    proj_id, parent = _insert_project_and_parent(repo, status="safe_to_merge", branch_name="feat/api-test")
    sub_safe = _insert_subtask(proj_id, parent["id"], "Sub safe", status="safe_to_merge")
    sub_done = _insert_subtask(proj_id, parent["id"], "Sub done", status="done")
    sub_rev = _insert_subtask(proj_id, parent["id"], "Sub reviewing", status="reviewing")
    dependent = _insert_subtask(proj_id, parent["id"], "Dependent", status="on_deck")

    with get_conn() as conn:
        conn.execute(
            "INSERT INTO card_dependencies (card_id, blocker_card_id, created_at) VALUES (?, ?, ?)",
            (dependent["id"], sub_safe["id"], utc_now()),
        )
        assert get_unmet_blockers(conn, dependent["id"]) == []
        enriched = enrich_card_dependencies(conn, dict(conn.execute("SELECT * FROM cards WHERE id = ?", (dependent["id"],)).fetchone()))
        assert enriched["is_blocked"] is False

    client = TestClient(app)
    for target, label in (("ready_to_merge", "Ready to Merge"), ("finalizing", "Finalizing")):
        res = client.patch(f"/api/cards/{sub_done['id']}", json={"status": target})
        assert res.status_code == 409
        assert label in res.json()["detail"]
        assert f"parent card #{parent['id']}" in res.json()["detail"]

    # Non-status PATCH on a subtask already in ready_to_merge is allowed
    with get_conn() as conn:
        conn.execute("UPDATE cards SET status = 'ready_to_merge' WHERE id = ?", (sub_rev["id"],))
    res_patch = client.patch(f"/api/cards/{sub_rev['id']}", json={"description": "Updated note"})
    assert res_patch.status_code == 200
    with get_conn() as conn:
        conn.execute("UPDATE cards SET status = 'reviewing' WHERE id = ?", (sub_rev["id"],))

    events: list[dict[str, Any]] = []

    async def listener(ev: dict[str, Any]) -> None:
        events.append(ev)

    agent.register_listener(listener)
    try:
        res_merge = client.patch(f"/api/cards/{parent['id']}", json={"status": "merged"})
    finally:
        agent.unregister_listener(listener)

    assert res_merge.status_code == 200
    assert _card_row(parent["id"])["status"] == "merged"
    assert _card_row(sub_safe["id"])["status"] == "merged"
    assert _card_row(sub_done["id"])["status"] == "merged"
    assert _card_row(sub_rev["id"])["status"] == "reviewing"

    merged_events = {
        (e["data"]["id"], e["data"].get("status"))
        for e in events
        if e["type"] == "card_updated" and e["data"].get("status") == "merged"
    }
    assert (parent["id"], "merged") in merged_events
    assert (sub_safe["id"], "merged") in merged_events
    assert (sub_done["id"], "merged") in merged_events

    with get_conn() as conn:
        assert get_unmet_blockers(conn, dependent["id"]) == []
        enriched = enrich_card_dependencies(conn, dict(conn.execute("SELECT * FROM cards WHERE id = ?", (dependent["id"],)).fetchone()))
        assert enriched["is_blocked"] is False

    # Parent in on_deck auto-promotes to reviewing when all siblings reach safe_to_merge/merged
    _, deck_parent = _insert_project_and_parent(repo, name="promo-proj", status="on_deck", branch_name="feat/promo")
    promo_sub = _insert_subtask(
        _card_row(deck_parent["id"])["project_id"], deck_parent["id"], "Promo child", status="done"
    )
    res_promo = client.patch(f"/api/cards/{promo_sub['id']}", json={"status": "safe_to_merge"})
    assert res_promo.status_code == 200
    assert _card_row(deck_parent["id"])["status"] == "reviewing"


@pytest.mark.asyncio
async def test_finalize_skips_when_card_moved_before_claim(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    _, parent = _insert_project_and_parent(repo, status="backlog", branch_name="feat/moved-away")
    ensure_parent_worktree(parent["id"])

    with (
        patch.object(agent, "ensure_existing_branch_worktree") as mock_wt,
        patch.object(agent, "push_branch_to_origin") as mock_push,
    ):
        await agent.finalize_kanban_card(parent)

    mock_wt.assert_not_called()
    mock_push.assert_not_called()
    assert _card_row(parent["id"])["status"] == "backlog"


@pytest.mark.asyncio
async def test_finalize_rejects_dirty_alternate_worktree_without_removing(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    _, parent = _insert_project_and_parent(repo, branch_name="feat/alt-dirty")
    alt_wt = tmp_path / "alt-worktree"
    _git(repo, "worktree", "add", "-b", "feat/alt-dirty", str(alt_wt), "main")
    dirty_file = alt_wt / "keep-me.txt"
    dirty_file.write_text("important wip\n", encoding="utf-8")

    # Point DB worktree_path to None so _ensure_existing_branch_worktree_locked attempts to replace alt_wt
    with get_conn() as conn:
        conn.execute("UPDATE cards SET worktree_path = NULL WHERE id = ?", (parent["id"],))

    with pytest.raises(DirtyWorktreeError, match="uncommitted changes"):
        await agent.finalize_kanban_card(parent)

    assert _card_row(parent["id"])["status"] == "reviewing"
    assert alt_wt.exists()
    assert dirty_file.read_text(encoding="utf-8") == "important wip\n"


@pytest.mark.asyncio
async def test_finalize_empty_diff_no_ff_merge_without_recorded_sha_returns_done(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    _, parent = _insert_project_and_parent(repo, branch_name="feat/no-ff-no-sha")
    wt = ensure_parent_worktree(parent["id"])
    (wt / "noff.py").write_text("NOFF = True\n", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Add noff")

    # Merge into main with --no-ff and push origin/main (parent commit_sha stays None, no subtasks)
    _git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "merge",
        "--no-ff",
        "-m",
        "Merge feat/no-ff-no-sha",
        "feat/no-ff-no-sha",
    )
    _git(repo, "push", "origin", "main")
    assert _card_row(parent["id"])["commit_sha"] is None

    with patch.object(agent, "_run_fresh_llm_review", new_callable=AsyncMock) as mock_review:
        with pytest.raises(RuntimeError, match="already merged into upstream"):
            await agent.finalize_kanban_card(parent)

    mock_review.assert_not_awaited()
    assert _card_row(parent["id"])["status"] == "done"


def test_archive_merged_and_archive_done_endpoints(tmp_path: Path) -> None:
    repo1, _ = _init_repo_with_origin(tmp_path, name="arch-repo-1")
    repo2, _ = _init_repo_with_origin(tmp_path, name="arch-repo-2")
    proj1_id, p1_merged = _insert_project_and_parent(repo1, name="arch-proj-1", status="merged", branch_name="feat/m1")
    p1_merged_sub = _insert_subtask(proj1_id, p1_merged["id"], "Merged sub", status="merged")
    _, p1b_done_parent = _insert_project_and_parent(repo1, name="arch-proj-1b", status="done", branch_name="feat/d1")
    p1b_done_sub = _insert_subtask(
        _card_row(p1b_done_parent["id"])["project_id"], p1b_done_parent["id"], "Done sub", status="done"
    )
    now = utc_now()
    with get_conn() as conn:
        p1_safe_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (?, 'Safe card', '', 'safe_to_merge', 0, ?, ?)",
            (proj1_id, now, now),
        ).lastrowid
        p1_done_card_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (?, 'Done card', '', 'done', 0, ?, ?)",
            (proj1_id, now, now),
        ).lastrowid
        p1_guarded_parent_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (?, 'Guarded shipping', '', 'merged', 0, ?, ?)",
            (proj1_id, now, now),
        ).lastrowid
        p1_shipping_child_id = conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, priority, created_at, updated_at) VALUES (?, ?, 'Shipping child', '', 'shipping', 0, ?, ?)",
            (proj1_id, p1_guarded_parent_id, now, now),
        ).lastrowid
        p1_guarded_inprog_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (?, 'Guarded in_progress', '', 'merged', 0, ?, ?)",
            (proj1_id, now, now),
        ).lastrowid
        conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, priority, created_at, updated_at) VALUES (?, ?, 'Running child', '', 'in_progress', 0, ?, ?)",
            (proj1_id, p1_guarded_inprog_id, now, now),
        )
        p1_guarded_fin_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) VALUES (?, 'Guarded finalizing', '', 'merged', 0, ?, ?)",
            (proj1_id, now, now),
        ).lastrowid
        conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, priority, created_at, updated_at) VALUES (?, ?, 'Finalizing child', '', 'finalizing', 0, ?, ?)",
            (proj1_id, p1_guarded_fin_id, now, now),
        )

    _, p2_merged = _insert_project_and_parent(repo2, name="arch-proj-2", status="merged", branch_name="feat/m2")

    client = TestClient(app)
    events: list[dict[str, Any]] = []

    async def listener(ev: dict[str, Any]) -> None:
        events.append(ev)

    agent.register_listener(listener)
    try:
        res = client.post(f"/api/cards/archive-merged?project_id={proj1_id}")
    finally:
        agent.unregister_listener(listener)

    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert sorted(body["archived_ids"]) == sorted([p1_merged["id"], p1_merged_sub["id"]])
    assert len(body["archived_ids"]) == len(set(body["archived_ids"]))

    emitted_ids = [e["data"]["id"] for e in events if e["type"] == "card_updated"]
    assert sorted(emitted_ids) == sorted([p1_merged["id"], p1_merged_sub["id"]])
    assert len(emitted_ids) == len(set(emitted_ids))

    assert _card_row(p1_merged["id"])["archived"] == 1
    assert _card_row(p1_merged_sub["id"])["archived"] == 1
    assert _card_row(p1_done_card_id)["archived"] == 0
    assert _card_row(p1_safe_id)["archived"] == 0
    assert _card_row(p1_guarded_parent_id)["archived"] == 0
    assert _card_row(p1_shipping_child_id)["archived"] == 0
    assert _card_row(p1_guarded_inprog_id)["archived"] == 0
    assert _card_row(p1_guarded_fin_id)["archived"] == 0
    assert _card_row(p2_merged["id"])["archived"] == 0

    res_done = client.post(f"/api/cards/archive-done?project_id={proj1_id}")
    assert res_done.status_code == 200
    assert res_done.json()["archived_ids"] == [p1_done_card_id]
    assert _card_row(p1_done_card_id)["archived"] == 1
    assert _card_row(p2_merged["id"])["archived"] == 0
    assert _card_row(p1b_done_sub["id"])["archived"] == 0
