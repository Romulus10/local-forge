import json
from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from app.agent import execute_kanban_card
from app.main import app
from app.planner import decompose_breakdown_card, run_triage_discovery
from app.tools import execute_tool
from app.db import get_conn


def test_send_inbox_report_tool_and_rest_lifecycle(tmp_path: Path) -> None:
    client = TestClient(app)
    proj2 = client.post("/api/projects", json={"name": "beta-service"}).json()

    proj1_path = tmp_path / "projects" / "demo"
    out = execute_tool(
        proj1_path,
        "send_inbox_report",
        {"title": "Database migration note", "body": "Added index on users.email", "category": "report"},
        project_id=1,
        card_id=None,
    )
    assert "Dispatched Inbox report" in out

    r2 = client.post(
        "/api/inbox",
        json={"project_id": proj2["id"], "category": "blocker", "title": "Missing API key", "body": "Need SMTP_HOST"},
    )
    assert r2.status_code == 200

    all_items = client.get("/api/inbox").json()
    assert len(all_items) == 2
    assert {i["project_name"] for i in all_items} == {"demo", "beta-service"}

    filtered = client.get(f"/api/inbox?project_id={proj2['id']}").json()
    assert len(filtered) == 1
    assert filtered[0]["title"] == "Missing API key"

    item_id = filtered[0]["id"]
    patched = client.patch(f"/api/inbox/{item_id}", json={"is_read": True, "archived": True})
    assert patched.status_code == 200
    assert patched.json()["is_read"] == 1
    assert patched.json()["archived"] == 1

    after_archive = client.get("/api/inbox").json()
    assert len(after_archive) == 1

    mark = client.post("/api/inbox/mark-all-read")
    assert mark.status_code == 200
    assert client.get("/api/inbox").json()[0]["is_read"] == 1

    rem_id = after_archive[0]["id"]
    assert client.delete(f"/api/inbox/{rem_id}").status_code == 200
    assert client.get("/api/inbox").json() == []


def test_delete_project_removes_forge_data_and_keeps_project_folder(tmp_path: Path) -> None:
    client = TestClient(app)
    project = client.post("/api/projects", json={"name": "delete-me"}).json()
    client.post(f"/api/projects/{project['id']}/cards", json={"title": "Task"})
    client.post(
        "/api/inbox",
        json={"project_id": project["id"], "category": "report", "title": "Note", "body": "Details"},
    ).json()
    project_folder = tmp_path / "projects" / "delete-me"
    (project_folder / "keep.txt").write_text("workspace content", encoding="utf-8")

    response = client.delete(f"/api/projects/{project['id']}")

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert [p["id"] for p in client.get("/api/projects").json()] == [1]
    assert client.get(f"/api/cards?project_id={project['id']}").json() == []
    assert client.get(f"/api/inbox?project_id={project['id']}").json() == []
    assert project_folder.joinpath("keep.txt").read_text(encoding="utf-8") == "workspace content"
    assert client.delete(f"/api/projects/{project['id']}").status_code == 404


@pytest.mark.asyncio
async def test_triage_breakdown_and_execution_emit_inbox_reports(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "projects" / "demo" / "app.py").write_text("x = 1\n", encoding="utf-8")

    async def fake_planner_chat(messages, tools=None, **kwargs):
        if tools is not None:
            return {"choices": [{"message": {"content": "Plan: update x in app.py and verify import."}}]}
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            [
                                {
                                    "title": "Set x = 2",
                                    "target_files": ["app.py"],
                                    "instructions": "Set x to 2",
                                    "verify_cmd": "python3 -c 'import app'",
                                }
                            ]
                        )
                    }
                }
            ]
        }

    async def fake_agent_chat(*args, **kwargs):
        if kwargs.get("route_key") == "reviewing":
            return {"choices": [{"message": {"content": '{"passed": true, "summary": "LGTM", "issues": []}'}}]}
        return {"choices": [{"message": {"content": "Updated x to 2 cleanly."}}]}

    monkeypatch.setattr("app.planner.chat_completion", fake_planner_chat)
    monkeypatch.setattr("app.agent.chat_completion", fake_agent_chat)
    monkeypatch.setattr("app.memory.chat_completion", fake_agent_chat)

    client = TestClient(app)
    epic = client.post("/api/projects/1/plan", json={"title": "Upgrade x", "description": ""}).json()

    # Triage discovery -> Breakdown
    enriched = await run_triage_discovery(epic["id"])
    assert enriched is not None and enriched["status"] == "breakdown"

    # Breakdown -> On Deck
    children = await decompose_breakdown_card(epic["id"])
    assert len(children) == 1

    inbox_after_plan = client.get("/api/inbox").json()
    cats_plan = {i["category"] for i in inbox_after_plan}
    assert "triage" in cats_plan
    assert "breakdown" in cats_plan

    # Promote and execute child -> it completes on the shared parent worktree.
    # Shipping any card pushes the shared worktree's current branch.
    client.post(f"/api/cards/{epic['id']}/promote-subtasks")
    cards = client.get("/api/projects/1/cards").json()
    ready_child = next(c for c in cards if c["id"] == children[0]["id"])
    await execute_kanban_card(ready_child)
    child_review = client.post(
        f"/api/cards/{ready_child['id']}/review",
        json={"comments": [], "approve": True},
    )
    assert child_review.status_code == 200
    child_ship = client.patch(f"/api/cards/{ready_child['id']}", json={"status": "shipping"})
    assert child_ship.status_code == 200
    child_card = client.get("/api/projects/1/cards").json()
    assert next(c for c in child_card if c["id"] == ready_child["id"])["status"] == "shipping"
    assert next(c for c in child_card if c["id"] == epic["id"])["status"] == "reviewing"
    inbox_final = client.get("/api/inbox").json()
    categories = {i["category"] for i in inbox_final}
    assert {"triage", "breakdown"}.issubset(categories)


def test_archive_read_and_unarchive_inbox_items() -> None:
    client = TestClient(app)
    r1 = client.post(
        "/api/inbox",
        json={"project_id": 1, "category": "report", "title": "Read item", "body": "Done"},
    ).json()
    r2 = client.post(
        "/api/inbox",
        json={"project_id": 1, "category": "report", "title": "Unread item", "body": "Pending"},
    ).json()

    # Mark only r1 as read
    assert client.patch(f"/api/inbox/{r1['id']}", json={"is_read": True}).status_code == 200

    # Archive all read items
    res = client.post("/api/inbox/archive-read")
    assert res.status_code == 200
    assert res.json()["archived_read"] == 1

    # Only r2 remains unarchived
    active = client.get("/api/inbox").json()
    assert [i["id"] for i in active] == [r2["id"]]

    # Archived item is visible when include_archived=true
    with_archived = client.get("/api/inbox?include_archived=true").json()
    assert len(with_archived) == 2

    # Unarchive r1
    unarchived = client.patch(f"/api/inbox/{r1['id']}", json={"archived": False})
    assert unarchived.status_code == 200
    assert unarchived.json()["archived"] == 0
    assert len(client.get("/api/inbox").json()) == 2
