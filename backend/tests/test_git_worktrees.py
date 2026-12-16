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


def test_branch_only_workflow_subtask_commits_and_diff() -> None:
    client = TestClient(app)
    p_res = client.post("/api/projects", json={"name": "demo-branch"})
    assert p_res.status_code == 200
    proj = Path(p_res.json()["path"]).resolve()
    project_id = p_res.json()["id"]

    (proj / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    base_branch = ensure_repo_initialized(proj)

    parent1_res = client.post(f"/api/projects/{project_id}/cards", json={"project_id": project_id, "title": "Epic Feature", "description": "Parent 1"}).json()
    parent1 = parent1_res.get("card", parent1_res)
    sub1_res = client.post(
        f"/api/projects/{project_id}/cards",
        json={"project_id": project_id, "parent_card_id": parent1["id"], "title": "Step 1", "description": "Part 1"},
    ).json()
    sub1 = sub1_res.get("card", sub1_res)
    parent2_res = client.post(f"/api/projects/{project_id}/cards", json={"project_id": project_id, "title": "Second Task", "description": "Parent 2"}).json()
    parent2 = parent2_res.get("card", parent2_res)

    # Provision branch for parent1
    repo_p1 = ensure_parent_branch(parent1["id"])
    assert repo_p1 == proj
    assert _git(proj, "rev-parse", "--abbrev-ref", "HEAD") == f"forge/task-{parent1['id']}-epic-feature"

    # Modify file and auto-commit
    (proj / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
    sha1 = auto_commit_subtask(parent1["id"], "Step 1")
    assert sha1 is not None

    # Inspect diff shows the commit and changed file
    diff_res = client.get(f"/api/cards/{parent1['id']}/diff")
    assert diff_res.status_code == 200
    diff_data = diff_res.json()
    assert diff_data["branch_name"] == f"forge/task-{parent1['id']}-epic-feature"
    assert diff_data["base_branch"] == base_branch
    assert len(diff_data["commits"]) == 1
    assert any(f["path"] == "app.py" for f in diff_data["files"])

    # Starting parent2 switches back to base_branch and creates parent2's branch
    ensure_parent_branch(parent2["id"])
    assert _git(proj, "rev-parse", "--abbrev-ref", "HEAD") == f"forge/task-{parent2['id']}-second-task"
    assert (proj / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"

    # Reviewing parent1 while parent2 is checked out serves diff_snapshot as read-only
    p1_diff = client.get(f"/api/cards/{parent1['id']}/diff").json()
    assert p1_diff["editable"] is False
    assert any(f["path"] == "app.py" for f in p1_diff["files"])

    # A later task must never silently commit to whichever branch is currently checked out.
    with pytest.raises(RuntimeError, match="expected task branch"):
        auto_commit_subtask(parent1["id"], "Unexpected commit")


def test_ensure_parent_branch_fails_fast_on_dirty_repo() -> None:
    client = TestClient(app)
    p_res = client.post("/api/projects", json={"name": "dirty-branch"})
    assert p_res.status_code == 200
    proj = Path(p_res.json()["path"]).resolve()
    project_id = p_res.json()["id"]

    (proj / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    ensure_repo_initialized(proj)

    card_res = client.post(f"/api/projects/{project_id}/cards", json={"project_id": project_id, "title": "Task", "description": ""}).json()
    card = card_res.get("card", card_res)

    (proj / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="uncommitted changes"):
        ensure_parent_branch(card["id"])


def test_ship_branch_switch_preserves_dirty_master_tree() -> None:
    client = TestClient(app)
    p_res = client.post("/api/projects", json={"name": "ship-dirty-master"})
    assert p_res.status_code == 200
    proj = Path(p_res.json()["path"]).resolve()
    project_id = p_res.json()["id"]

    tracked = proj / "app.py"
    tracked.write_text("VALUE = 1\n", encoding="utf-8")
    ensure_repo_initialized(proj)
    _git(proj, "branch", "-m", "master")

    card_res = client.post(
        f"/api/projects/{project_id}/cards",
        json={"project_id": project_id, "title": "Ship Task", "description": ""},
    ).json()
    card = card_res.get("card", card_res)

    tracked.write_text("uncommitted edit\n", encoding="utf-8")
    (proj / "leftover.txt").write_text("untracked detritus\n", encoding="utf-8")

    with pytest.raises(DirtyWorktreeError, match="uncommitted changes"):
        ensure_parent_branch(card["id"])

    assert _git(proj, "rev-parse", "--abbrev-ref", "HEAD") == "master"
    assert tracked.read_text(encoding="utf-8") == "uncommitted edit\n"
    assert (proj / "leftover.txt").read_text(encoding="utf-8") == "untracked detritus\n"


def test_ensure_parent_branch_removes_stale_worktree(tmp_path: Path) -> None:
    client = TestClient(app)
    p_res = client.post("/api/projects", json={"name": "stale-wt-branch"})
    assert p_res.status_code == 200
    proj = Path(p_res.json()["path"]).resolve()
    project_id = p_res.json()["id"]

    (proj / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    ensure_repo_initialized(proj)

    card_res = client.post(f"/api/projects/{project_id}/cards", json={"project_id": project_id, "title": "Stale WT Task", "description": ""}).json()
    card = card_res.get("card", card_res)
    branch_name = f"forge/task-{card['id']}-stale-wt-task"

    # Simulate a leftover worktree holding the branch (even with uncommitted changes)
    wt_dir = tmp_path / "leftover-wt"
    _git(proj, "worktree", "add", "-b", branch_name, str(wt_dir))
    (wt_dir / "dirty.txt").write_text("leftover\n", encoding="utf-8")

    repo_root = ensure_parent_branch(card["id"])
    assert repo_root == proj
    assert _git(proj, "rev-parse", "--abbrev-ref", "HEAD") == branch_name
    assert not wt_dir.exists()

