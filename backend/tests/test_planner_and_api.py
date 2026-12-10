import json
from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.planner import decompose_breakdown_card, run_triage_discovery


@pytest.mark.asyncio
async def test_triage_discovery_to_breakdown_to_on_deck_and_promote(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "projects" / "demo" / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

    step = 0

    async def fake_chat(messages, tools=None, **kwargs):
        nonlocal step
        step += 1
        # Step 1: Triage read-only discovery uses read_file
        if tools and step == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "disc_1",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": json.dumps({"path": "app.py", "start_line": 1, "end_line": 10}),
                                    },
                                }
                            ],
                        }
                    }
                ]
            }
        # Step 2: Triage outputs fleshed-out plan
        if tools is not None and step == 2:
            return {
                "choices": [
                    {
                        "message": {
                            "content": "1) app.py currently returns 'hi'.\n2) Update greet(name) in app.py.\n3) Verify with python3 -m py_compile app.py."
                        }
                    }
                ]
            }
        # Step 3: Breakdown splits plan into atomic subtasks
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            [
                                {
                                    "title": "Update greet signature in app.py",
                                    "target_files": ["app.py"],
                                    "instructions": "Add name parameter to greet()",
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

    # Backlog tickets are ignored by both Triage and Breakdown
    backlog_card = client.post("/api/projects/1/cards", json={"title": "Raw idea", "status": "backlog"}).json()
    assert await run_triage_discovery(backlog_card["id"]) is None
    assert await decompose_breakdown_card(backlog_card["id"]) == []

    # Add to Triage -> run_triage_discovery enriches description with plan and moves card to 'breakdown'
    triage_card = client.post("/api/projects/1/plan", json={"title": "Big feature", "description": "Initial note"}).json()
    assert triage_card["status"] == "triage"

    # Breakdown must NOT run while card is still in 'triage'
    assert await decompose_breakdown_card(triage_card["id"]) == []

    enriched = await run_triage_discovery(triage_card["id"])
    assert enriched is not None
    assert enriched["status"] == "breakdown"
    assert "## Discovery & Implementation Plan" in enriched["description"]
    assert "Initial note" in enriched["description"]

    # Breakdown splits the fleshed-out plan into atomic subtasks and moves parent + subtasks to 'on_deck'
    children = await decompose_breakdown_card(triage_card["id"])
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

    put_res = client.put("/api/projects/1/file", json={"path": "main.py", "content": "def foo():\n    return 2\n"})
    assert put_res.status_code == 200
    assert "return 2" in (proj / "main.py").read_text(encoding="utf-8")

    card = client.post("/api/projects/1/cards", json={"title": "Reviewable", "status": "reviewing"}).json()
    diff_res = client.get(f"/api/cards/{card['id']}/diff")
    assert diff_res.status_code == 200
    assert any(f["path"] == "main.py" for f in diff_res.json()["files"])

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

    approve = client.post(f"/api/cards/{card['id']}/review", json={"comments": [], "approve": True})
    assert approve.status_code == 200
    cards = client.get("/api/projects/1/cards").json()
    parent_after = next(c for c in cards if c["id"] == card["id"])
    assert parent_after["status"] == "done"


def test_work_queue_orders_single_file(tmp_path, monkeypatch):
    from app import agent
    from app.db import get_conn, utc_now, init_db
    init_db()
    now = utc_now()
    with get_conn() as conn:
        pid = conn.execute("INSERT INTO projects (name, path, created_at) VALUES ('q', ?, ?)", (str(tmp_path), now)).lastrowid
        for t, st in [("a", "ready"), ("b", "triage"), ("c", "breakdown"), ("d", "backlog")]:
            conn.execute("INSERT INTO cards (project_id, title, description, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                         (pid, t, "", st, now, now))
    q = agent.get_work_queue()
    assert q["current"] is None
    assert [p["stage"] for p in q["pending"]] == ["triage", "breakdown", "ready"]
    assert [p["position"] for p in q["pending"]] == [1, 2, 3]


def test_recover_interrupted_in_progress_cards(tmp_path):
    from app import agent
    from app.db import get_conn, utc_now, init_db
    init_db()
    now = utc_now()
    with get_conn() as conn:
        pid = conn.execute("INSERT INTO projects (name, path, created_at) VALUES ('r', ?, ?)", (str(tmp_path), now)).lastrowid
        a = conn.execute("INSERT INTO cards (project_id, title, description, status, run_attempts, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                         (pid, "fresh", "", "in_progress", 1, now, now)).lastrowid
        b = conn.execute("INSERT INTO cards (project_id, title, description, status, run_attempts, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                         (pid, "stuck", "", "in_progress", 3, now, now)).lastrowid
    agent.recover_interrupted_work()
    with get_conn() as conn:
        assert conn.execute("SELECT status FROM cards WHERE id=?", (a,)).fetchone()["status"] == "ready"
        assert conn.execute("SELECT status FROM cards WHERE id=?", (b,)).fetchone()["status"] == "on_deck"


@pytest.mark.asyncio
async def test_next_job_picks_up_triage_card(tmp_path):
    from app import agent
    from app.db import get_conn, utc_now, init_db
    init_db()
    now = utc_now()
    with get_conn() as conn:
        pid = conn.execute("INSERT INTO projects (name, path, created_at) VALUES ('nj', ?, ?)", (str(tmp_path), now)).lastrowid
        cid = conn.execute("INSERT INTO cards (project_id, title, description, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                           (pid, "triage-job", "", "triage", now, now)).lastrowid
    job = await agent._next_job()
    assert job is not None
    assert job["card"]["id"] == cid
    assert job["stage"] == "triage"


@pytest.mark.asyncio
async def test_triage_stops_immediately_on_finish_task(tmp_path, monkeypatch):
    from app import planner
    from app.db import get_conn, utc_now, init_db
    init_db()
    now = utc_now()
    with get_conn() as conn:
        pid = conn.execute("INSERT INTO projects (name, path, created_at) VALUES ('ft', ?, ?)", (str(tmp_path), now)).lastrowid
        cid = conn.execute("INSERT INTO cards (project_id, title, description, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                           (pid, "Finish early", "", "triage", now, now)).lastrowid

    calls = 0

    async def fake_chat(*args, **kwargs):
        nonlocal calls
        calls += 1
        return {
            "choices": [{
                "message": {
                    "content": "",
                    "tool_calls": [{
                        "id": "tc1",
                        "function": {
                            "name": "finish_task",
                            "arguments": '{"summary": "## Plan\\n1. Do the thing\\n2. Verify"}',
                        },
                    }],
                }
            }]
        }

    monkeypatch.setattr(planner, "chat_completion", fake_chat)
    res = await planner.run_triage_discovery(cid)
    assert calls == 1
    assert res is not None
    assert res["status"] == "breakdown"
    assert "1. Do the thing" in res["description"]


def test_list_all_cards_across_projects(tmp_path: Path) -> None:
    client = TestClient(app)
    p2 = client.post("/api/projects", json={"name": "beta-service"}).json()

    c1 = client.post("/api/projects/1/cards", json={"title": "Demo task", "status": "in_progress", "priority": 2}).json()
    c2 = client.post(f"/api/projects/{p2['id']}/cards", json={"title": "Beta task", "status": "reviewing", "priority": 5}).json()

    resp = client.get("/api/cards")
    assert resp.status_code == 200
    all_cards = resp.json()
    by_id = {c["id"]: c for c in all_cards}
    assert c1["id"] in by_id and c2["id"] in by_id
    assert by_id[c1["id"]]["project_name"] == "demo"
    assert by_id[c2["id"]]["project_name"] == "beta-service"
    # Higher priority card appears first
    ids = [c["id"] for c in all_cards]
    assert ids.index(c2["id"]) < ids.index(c1["id"])

    filtered = client.get(f"/api/cards?project_id={p2['id']}").json()
    assert [c["id"] for c in filtered] == [c2["id"]]
    assert filtered[0]["project_name"] == "beta-service"
