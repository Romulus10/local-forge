from pathlib import Path
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.git_ops import DirtyWorktreeError, _run_git, auto_commit_subtask, ensure_parent_branch, ensure_repo_initialized
from app.main import app
from conftest import ORIG_GENERATE_BRANCH_SLUG_LLM, ORIG_GENERATE_COMMIT_MESSAGE_LLM


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def test_git_commands_are_serialized_per_repository(tmp_path: Path) -> None:
    active = 0
    max_active = 0
    state_lock = threading.Lock()

    def fake_run(*args, **kwargs):
        nonlocal active, max_active
        with state_lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.03)
        with state_lock:
            active -= 1
        return subprocess.CompletedProcess(args[0], 0, "", "")

    with patch("app.git_ops.subprocess.run", side_effect=fake_run):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: _run_git(tmp_path, ["status"]), range(2)))

    assert all(result.returncode == 0 for result in results)
    assert max_active == 1



def test_worktree_workflow_subtask_commits_and_diff() -> None:
    client = TestClient(app)
    p_res = client.post("/api/projects", json={"name": "repo-wt"})
    assert p_res.status_code == 200
    proj = Path(p_res.json()["path"]).resolve()
    project_id = p_res.json()["id"]

    (proj / "README.md").write_text("# Demo\n", encoding="utf-8")
    ensure_repo_initialized(proj)

    parent1 = client.post(f"/api/projects/{project_id}/cards", json={"project_id": project_id, "title": "Auth feature", "description": ""}).json()
    parent2 = client.post(f"/api/projects/{project_id}/cards", json={"project_id": project_id, "title": "Billing feature", "description": ""}).json()
    c1 = client.post(f"/api/projects/{project_id}/cards", json={"project_id": project_id, "parent_card_id": parent1["id"], "title": "Task A", "description": ""}).json()

    wt1 = ensure_parent_branch(parent1["id"])
    assert wt1 != proj
    assert wt1.exists()
    (wt1 / "a.py").write_text("print('a')\n", encoding="utf-8")
    sha1 = auto_commit_subtask(parent1["id"], "Task A")
    assert sha1 is not None

    # Starting parent2 in its own worktree works cleanly even if wt1 has uncommitted edits
    (wt1 / "uncommitted.txt").write_text("wip\n", encoding="utf-8")
    wt2 = ensure_parent_branch(parent2["id"])
    assert wt2 != proj
    assert wt2 != wt1
    assert wt2.exists()

    # Parent diff shows changes from the worktree
    dp1 = client.get(f"/api/cards/{parent1['id']}/diff")
    assert dp1.status_code == 200
    assert any(f["path"] == "a.py" for f in dp1.json()["files"])


def test_worktree_succeeds_with_dirty_repo_root() -> None:
    client = TestClient(app)
    p_res = client.post("/api/projects", json={"name": "dirty-repo-wt"})
    assert p_res.status_code == 200
    proj = Path(p_res.json()["path"]).resolve()
    project_id = p_res.json()["id"]

    (proj / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    ensure_repo_initialized(proj)

    # Leave uncommitted changes in repo_root
    (proj / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    card_res = client.post(f"/api/projects/{project_id}/cards", json={"project_id": project_id, "title": "Isolated Task", "description": ""}).json()
    card = card_res.get("card", card_res)

    wt = ensure_parent_branch(card["id"])
    assert wt != proj
    assert wt.exists()
    # repo_root still has its uncommitted edits untouched
    assert "VALUE = 2" in (proj / "app.py").read_text(encoding="utf-8")


def test_worktree_created_on_card_creation_and_removed_on_delete() -> None:
    client = TestClient(app)
    p_res = client.post("/api/projects", json={"name": "lifecycle-wt"})
    assert p_res.status_code == 200
    proj = Path(p_res.json()["path"]).resolve()
    project_id = p_res.json()["id"]

    (proj / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    ensure_repo_initialized(proj)

    card_res = client.post(f"/api/projects/{project_id}/cards", json={"project_id": project_id, "title": "Lifecycle Task", "description": ""}).json()
    card = card_res.get("card", card_res)
    assert card["worktree_path"] is not None
    wt = Path(card["worktree_path"])
    assert wt.exists()

    del_res = client.delete(f"/api/cards/{card['id']}")
    assert del_res.status_code == 200
    assert not wt.exists()


def test_worktree_detects_non_main_default_branch() -> None:
    client = TestClient(app)
    p_res = client.post("/api/projects", json={"name": "develop-default-wt"})
    assert p_res.status_code == 200
    proj = Path(p_res.json()["path"]).resolve()
    project_id = p_res.json()["id"]

    _run_git(proj, ["init", "-b", "develop"])
    (proj / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _run_git(proj, ["add", "-A"])
    _run_git(proj, ["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Initial commit"])

    card_res = client.post(f"/api/projects/{project_id}/cards", json={"project_id": project_id, "title": "Develop Branch Task", "description": ""}).json()
    card = card_res.get("card", card_res)

    assert card["base_branch"] == "develop"
    wt = Path(card["worktree_path"])
    assert wt.exists()


def test_worktree_recovers_when_stored_base_branch_is_invalid() -> None:
    from app.db import get_conn

    client = TestClient(app)
    p_res = client.post("/api/projects", json={"name": "invalid-base-branch-wt"})
    assert p_res.status_code == 200
    proj = Path(p_res.json()["path"]).resolve()
    project_id = p_res.json()["id"]

    _run_git(proj, ["init", "-b", "trunk"])
    (proj / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _run_git(proj, ["add", "-A"])
    _run_git(proj, ["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Initial commit"])

    card_res = client.post(f"/api/projects/{project_id}/cards", json={"project_id": project_id, "title": "Recover Base Task", "description": ""}).json()
    card = card_res.get("card", card_res)

    # Simulate a stale/invalid base_branch stored on the card and remove the worktree
    wt = Path(card["worktree_path"])
    _run_git(proj, ["worktree", "remove", "--force", str(wt)])
    with get_conn() as conn:
        conn.execute("UPDATE cards SET base_branch = 'main', worktree_path = NULL WHERE id = ?", (card["id"],))

    recovered_wt = ensure_parent_branch(card["id"])
    assert recovered_wt.exists()
    with get_conn() as conn:
        updated = conn.execute("SELECT base_branch FROM cards WHERE id = ?", (card["id"],)).fetchone()
        assert updated["base_branch"] == "trunk"



def test_scope_worktree_to_project_fallback_search(tmp_path: Path, caplog) -> None:
    from app.git_ops import _scope_worktree_to_project

    repo = tmp_path / "repo"
    sub = repo / "packages" / "web"
    sub.mkdir(parents=True)
    _run_git(repo, ["init", "-b", "main"])
    (sub / "index.ts").write_text("export const x = 1;\n", encoding="utf-8")
    _run_git(repo, ["add", "-A"])
    _run_git(repo, ["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "init"])

    wt = tmp_path / "wt"
    # Direct relative path missing, but 'web' exists at a different path inside worktree
    (wt / "apps" / "web").mkdir(parents=True)
    (wt / "nested" / "deep" / "web").mkdir(parents=True)

    with caplog.at_level("WARNING"):
        resolved = _scope_worktree_to_project(wt, sub)

    assert resolved == wt / "apps" / "web"
    assert "Multiple directories named 'web'" in caplog.text


def test_scope_worktree_to_project_raises_when_missing(tmp_path: Path) -> None:
    from app.git_ops import _scope_worktree_to_project

    repo = tmp_path / "repo"
    sub = repo / "missing_pkg"
    sub.mkdir(parents=True)
    _run_git(repo, ["init", "-b", "main"])
    (sub / "a.txt").write_text("a\n", encoding="utf-8")
    _run_git(repo, ["add", "-A"])
    _run_git(repo, ["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "init"])

    wt = tmp_path / "wt"
    wt.mkdir(parents=True)

    with pytest.raises(ValueError, match="not found in worktree"):
        _scope_worktree_to_project(wt, sub)


@pytest.mark.asyncio
async def test_llm_branch_slug_and_commit_message_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_kwargs: list[dict] = []

    async def fake_slug_chat(messages, **kwargs):
        captured_kwargs.append(kwargs)
        return {
            "choices": [
                {
                    "message": {
                        "content": "<think>picking a concise slug</think>\n`auth-token-refresh`\nextra text"
                    }
                }
            ]
        }

    monkeypatch.setattr("app.llm.chat_completion", fake_slug_chat)
    slug = await ORIG_GENERATE_BRANCH_SLUG_LLM("Fix auth token refresh", "Renew tokens cleanly")
    assert slug == "auth-token-refresh"
    assert captured_kwargs[-1]["wait_timeout"] == 0.0

    # Thinking-only response returns None rather than falling back to "task"
    async def fake_empty_slug_chat(messages, **kwargs):
        return {"choices": [{"message": {"content": "<think>still thinking</think>"}}]}

    monkeypatch.setattr("app.llm.chat_completion", fake_empty_slug_chat)
    assert await ORIG_GENERATE_BRANCH_SLUG_LLM("Empty slug case") is None

    async def fake_commit_chat(messages, **kwargs):
        captured_kwargs.append(kwargs)
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            "<think>summarizing staged diff</think>\n"
                            "```\n"
                            "fix(auth): refresh expired bearer tokens\n\n"
                            "Retry token renewal once before failing the request.\n"
                            "```"
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr("app.llm.chat_completion", fake_commit_chat)
    commit_msg = await ORIG_GENERATE_COMMIT_MESSAGE_LLM(
        "Fix auth token refresh",
        "diff --git a/auth.py b/auth.py",
    )
    assert commit_msg == (
        "fix(auth): refresh expired bearer tokens\n\n"
        "Retry token renewal once before failing the request."
    )
    assert captured_kwargs[-1]["wait_timeout"] == 0.0

