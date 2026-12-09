import json
from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.planner import decompose_triage_card


@pytest.mark.asyncio
async def test_triage_only_decomposition_and_promote_to_ready(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "projects" / "demo" / "app.py").write_text("print('hello')\n", encoding="utf-8")

    async def fake_chat(*args, **kwargs):
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            [
                                {
                                    "title": "Update app.py",
                                    "target_files": ["app.py"],
                                    "instructions": "Add greeting function",
                                    "verify_cmd": "python3 -m py_compile app.py",
                                }
                            ]
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr("app.planner.chat_completion", fake_chat)

    client = TestClient(app)

    # Backlog tickets MUST NOT be decomposed
    backlog_card = client.post("/api/projects/1/cards", json={"title": "Raw idea", "status": "backlog"}).json()
    assert await decompose_triage_card(backlog_card["id"]) == []

    # Triage tickets ARE decomposed and move parent + subtasks to 'on_deck'
    triage_card = client.post("/api/projects/1/plan", json={"title": "Big feature", "description": "Add greeting"}).json()
    assert triage_card["status"] == "triage"

    children = await decompose_triage_card(triage_card["id"])
    assert len(children) == 1
    assert children[0]["parent_card_id"] == triage_card["id"]
    assert children[0]["status"] == "on_deck"
    assert "Target files: app.py" in children[0]["description"]

    cards = client.get("/api/projects/1/cards").json()
    parent_on_deck = next(c for c in cards if c["id"] == triage_card["id"])
    assert parent_on_deck["status"] == "on_deck"

    # Promoting subtasks moves children to 'ready' while parent stays in 'on_deck'
    prom = client.post(f"/api/cards/{triage_card['id']}/promote-subtasks")
    assert prom.status_code == 200
    assert prom.json()["promoted"] == 1

    cards_after = client.get("/api/projects/1/cards").json()
    parent_still = next(c for c in cards_after if c["id"] == triage_card["id"])
    child_ready = next(c for c in cards_after if c["id"] == children[0]["id"])
    assert parent_still["status"] == "on_deck"
    assert child_ready["status"] == "ready"


def test_mindmap_file_edit_diff_and_review(tmp_path: Path) -> None:
    proj = tmp_path / "projects" / "demo"
    (proj / "main.py").write_text("def foo():\n    return 1\n", encoding="utf-8")

    client = TestClient(app)
    mm = client.get("/api/projects/1/mindmap")
    assert mm.status_code == 200
    names = [c["name"] for c in mm.json()["root"]["children"]]
    assert "main.py" in names

    # Edit file via review endpoint
    put_res = client.put("/api/projects/1/file", json={"path": "main.py", "content": "def foo():\n    return 2\n"})
    assert put_res.status_code == 200
    assert "return 2" in (proj / "main.py").read_text(encoding="utf-8")

    # Create parent card in 'reviewing' & inspect diff
    card = client.post("/api/projects/1/cards", json={"title": "Reviewable", "status": "reviewing"}).json()
    diff_res = client.get(f"/api/cards/{card['id']}/diff")
    assert diff_res.status_code == 200
    assert any(f["path"] == "main.py" for f in diff_res.json()["files"])

    # Submit review with 1 comment -> creates 1 child task in 'on_deck' (human-gated)
    rev = client.post(
        f"/api/cards/{card['id']}/review",
        json={"comments": [{"file_path": "main.py", "line_number": 2, "comment": "Return 42 instead"}], "approve": False},
    )
    assert rev.status_code == 200
    children = rev.json()["created_children"]
    assert len(children) == 1
    assert children[0]["parent_card_id"] == card["id"]
    assert children[0]["status"] == "on_deck"
    assert "[Review] main.py:2" in children[0]["title"]

    # Approve with 0 comments -> marks card done
    approve = client.post(f"/api/cards/{card['id']}/review", json={"comments": [], "approve": True})
    assert approve.status_code == 200
    cards = client.get("/api/projects/1/cards").json()
    parent_after = next(c for c in cards if c["id"] == card["id"])
    assert parent_after["status"] == "done"
