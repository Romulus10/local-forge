import subprocess
from pathlib import Path
from fastapi.testclient import TestClient

from app.git_ops import auto_commit_subtask, ensure_parent_worktree
from app.main import app


def test_git_settings_mask_token() -> None:
    client = TestClient(app)
    res = client.put(
        "/api/git/settings",
        json={
            "author_name": "Jean-Luc Picard",
            "author_email": "picard@enterprise.starfleet",
            "https_token": "ghp_supersecrettoken123456",
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["author_name"] == "Jean-Luc Picard"
    assert body["has_token"] is True
    assert "supersecret" not in body["token_preview"]
    assert body["token_preview"] == "ghp_…456"


def test_isolated_parent_worktrees_subtask_commits_and_squash_ship_push(tmp_path: Path) -> None:
    proj = tmp_path / "projects" / "demo"
    (proj / "core.py").write_text("VALUE = 0\n", encoding="utf-8")

    # Set up a local bare 'origin' remote to test real git push end-to-end!
    bare_origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(bare_origin)], check=True, capture_output=True)

    client = TestClient(app)
    parent1 = client.post("/api/projects/1/cards", json={"title": "Feature Alpha", "status": "on_deck"}).json()
    parent2 = client.post("/api/projects/1/cards", json={"title": "Feature Beta", "status": "on_deck"}).json()

    # Create two subtasks under Parent 1 via DB/API
    sub1 = client.post("/api/projects/1/cards", json={"title": "Step 1", "status": "ready"}).json()
    sub2 = client.post("/api/projects/1/cards", json={"title": "Step 2", "status": "ready"}).json()
    # Link sub1 and sub2 to parent1 via SQLite
    from app.db import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE cards SET parent_card_id = ? WHERE id IN (?, ?)", (parent1["id"], sub1["id"], sub2["id"]))

    # Provision worktrees: sub1 & sub2 must share parent1's worktree, while parent2 gets its own isolated worktree
    wt1_a = ensure_parent_worktree(sub1["id"])
    wt1_b = ensure_parent_worktree(sub2["id"])
    wt2 = ensure_parent_worktree(parent2["id"])
    assert wt1_a == wt1_b
    assert wt1_a != wt2

    # Add origin remote to main repo and push initial main branch
    subprocess.run(["git", "remote", "add", "origin", str(bare_origin)], cwd=proj, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=proj, check=True, capture_output=True)

    # Subtask 1 modifies core.py and auto-commits
    (wt1_a / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
    sha1 = auto_commit_subtask(sub1["id"], "Set VALUE = 1")
    assert sha1 is not None

    # Subtask 2 adds helper.py and auto-commits
    (wt1_b / "helper.py").write_text("HELPER = True\n", encoding="utf-8")
    sha2 = auto_commit_subtask(sub2["id"], "Add helper.py")
    assert sha2 is not None
    assert sha1 != sha2

    # Main repo still untouched before shipping!
    assert (proj / "core.py").read_text(encoding="utf-8") == "VALUE = 0\n"
    assert not (proj / "helper.py").exists()

    # Inline edit via PUT /api/projects/1/file with card_id edits the worktree, NOT main!
    edit_res = client.put(
        "/api/projects/1/file",
        json={"path": "core.py", "content": "VALUE = 99\n", "card_id": parent1["id"]},
    )
    assert edit_res.status_code == 200
    assert (proj / "core.py").read_text(encoding="utf-8") == "VALUE = 0\n"
    assert (wt1_a / "core.py").read_text(encoding="utf-8") == "VALUE = 99\n"

    # Parent diff shows cumulative changes across all subtasks + inline edit + commit history
    diff_data = client.get(f"/api/cards/{parent1['id']}/diff").json()
    assert diff_data["worktree_active"] is True
    assert diff_data["has_origin"] is True
    assert len(diff_data["commits"]) == 2
    assert {f["path"] for f in diff_data["files"]} == {"core.py", "helper.py"}

    # Ship parent1: commit inline edit + squash-merge into main + push to origin + clean up worktree!
    ship_res = client.post(
        f"/api/cards/{parent1['id']}/ship",
        json={
            "commit_message": "feat: complete Feature Alpha (#1)",
            "merge_to_base": True,
            "squash": True,
            "push_to_origin": True,
            "cleanup_worktree": True,
        },
    )
    assert ship_res.status_code == 200, ship_res.text
    ship_body = ship_res.json()
    assert ship_body["merged"] is True
    assert ship_body["pushed_ref"] == "origin/main"
    assert ship_body["worktree_cleaned"] is True
    assert not wt1_a.exists()

    # Main repo AND bare origin remote now have the squashed changes!
    assert (proj / "core.py").read_text(encoding="utf-8") == "VALUE = 99\n"
    assert (proj / "helper.py").read_text(encoding="utf-8") == "HELPER = True\n"
    origin_log = subprocess.run(
        ["git", "log", "--oneline", "-n", "2", "main"],
        cwd=bare_origin,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "feat: complete Feature Alpha (#1)" in origin_log

    # Parent2's isolated worktree is completely unaffected and still intact
    assert wt2.exists()


def test_ship_card_worktree_non_fast_forward_push_failure(tmp_path: Path) -> None:
    import pytest
    from app.git_ops import ship_card_worktree

    proj = tmp_path / "projects" / "demo"
    (proj / "core.py").write_text("VALUE = 0\n", encoding="utf-8")

    client = TestClient(app)
    card = client.post("/api/projects/1/cards", json={"title": "NFF Card", "status": "on_deck"}).json()
    wt = ensure_parent_worktree(card["id"])

    bare_origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(bare_origin)], check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare_origin)], cwd=proj, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=proj, check=True, capture_output=True)

    # Advance origin/main from another clone so proj's push is non-fast-forward
    other = tmp_path / "other_clone"
    subprocess.run(["git", "clone", "-b", "main", str(bare_origin), str(other)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Other"], cwd=other, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "other@example.com"], cwd=other, check=True, capture_output=True)
    (other / "remote_only.txt").write_text("ahead\n", encoding="utf-8")
    subprocess.run(["git", "add", "remote_only.txt"], cwd=other, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "remote ahead"], cwd=other, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "HEAD:main"], cwd=other, check=True, capture_output=True)

    (wt / "feature.py").write_text("X = 1\n", encoding="utf-8")
    auto_commit_subtask(card["id"], "Add feature.py")

    with pytest.raises(RuntimeError, match="push|rejected|failed"):
        ship_card_worktree(
            card["id"],
            commit_message="feat: nff",
            merge_to_base=True,
            squash=True,
            push_to_origin=True,
            cleanup_worktree=False,
        )


def test_ship_card_worktree_merge_conflict(tmp_path: Path) -> None:
    import pytest
    from app.git_ops import ship_card_worktree

    proj = tmp_path / "projects" / "demo"
    (proj / "conflict.py").write_text("LINE = 0\n", encoding="utf-8")

    client = TestClient(app)
    card = client.post("/api/projects/1/cards", json={"title": "Conflict Card", "status": "on_deck"}).json()
    wt = ensure_parent_worktree(card["id"])
    (wt / "conflict.py").write_text("LINE = 1\n", encoding="utf-8")
    auto_commit_subtask(card["id"], "Worktree change")

    # Conflicting commit on main
    (proj / "conflict.py").write_text("LINE = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "conflict.py"], cwd=proj, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "main conflicting change"],
        cwd=proj,
        check=True,
        capture_output=True,
    )

    with pytest.raises(RuntimeError, match="conflict"):
        ship_card_worktree(
            card["id"],
            commit_message="feat: conflict",
            merge_to_base=True,
            squash=True,
            push_to_origin=False,
            cleanup_worktree=False,
        )

