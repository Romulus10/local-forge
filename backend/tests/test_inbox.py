import json
from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from app.agent import execute_kanban_card
from app.main import app
from app.planner import decompose_triage_card
from app.tools import execute_tool


def test_send_inbox_report_tool_and_rest_lifecycle(tmp_path: Path) -> None:
    client = TestClient(app)
    proj2 = client.post("/api/projects", json={"name": "beta-service"}).json()

    # Agent tool dispatches report into global Inbox
    proj1_path = tmp_path / "projects" / "demo"
    out = execute_tool(
        proj1_path,
        "send_inbox_report",
        {"title": "Database migration note", "body": "Added index on users.email", "category": "report"},
        project_id=1,
        card_id=None,
    )
    assert "Dispatched Inbox report" in out

    # Post report in second project
    r2 = client.post(
        "/api/inbox",
        json={"project_id": proj2["id"], "category": "blocker", "title": "Missing API key", "body": "Need SMTP_HOST"},
    )
    assert r2.status_code == 200

    # Global inbox returns both projects' items
    all_items = client.get("/api/inbox").json()
    assert len(all_items) == 2
    assert {i["project_name"] for i in all_items} == {"demo", "beta-service"}

    # Project filter returns only beta-service
    filtered = client.get(f"/api/inbox?project_id={proj2['id']}").json()
    assert len(filtered) == 1
    assert filtered[0]["title"] == "Missing API key"

    # Patch read + archive
    item_id = filtered[0]["id"]
    patched = client.patch(f"/api/inbox/{item_id}", json={"is_read": True, "archived": True})
    assert patched.status_code == 200
    assert patched.json()["is_read"] == 1
    assert patched.json()["archived"] == 1

    # Archived items excluded by default
    after_archive = client.get("/api/inbox").json()
    assert len(after_archive) == 1

    # Mark all read + delete
    mark = client.post("/api/inbox/mark-all-read")
    assert mark.status_code == 200
    assert client.get("/api/inbox").json()[0]["is_read"] == 1

    rem_id = after_archive[0]["id"]
    assert client.delete(f"/api/inbox/{rem_id}").status_code == 200
    assert client.get("/api/inbox").json() == []


@pytest.mark.asyncio
async def test_triage_and_execution_emit_deterministic_inbox_reports(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "projects" / "demo" / "app.py").write_text("x = 1\n", encoding="utf-8")

    async def fake_planner_chat(*args, **kwargs):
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
        return {"choices": [{"message": {"content": "Updated x to 2 cleanly."}}]}

    monkeypatch.setattr("app.planner.chat_completion", fake_planner_chat)
    monkeypatch.setattr("app.agent.chat_completion", fake_agent_chat)
    monkeypatch.setattr("app.memory.chat_completion", fake_agent_chat)

    client = TestClient(app)
    epic = client.post("/api/projects/1/plan", json={"title": "Upgrade x", "description": ""}).json()
    children = await decompose_triage_card(epic["id"])
    assert len(children) == 1

    # Triage report created
    inbox_after_triage = client.get("/api/inbox").json()
    assert any(i["category"] == "triage" and "Triage Split: Upgrade x" in i["title"] for i in inbox_after_triage)

    # Promote and execute child -> generates both task 'review' report and parent 'epic' report
    client.post(f"/api/cards/{epic['id']}/promote-subtasks")
    cards = client.get("/api/projects/1/cards").json()
    ready_child = next(c for c in cards if c["id"] == children[0]["id"])
    await execute_kanban_card(ready_child)

    inbox_final = client.get("/api/inbox").json()
    categories = [i["category"] for i in inbox_final]
    assert "review" in categories
    assert "epic" in categories
