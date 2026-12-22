import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import worker
from app.db import get_conn, utc_now
from app.git_ops import ensure_parent_branch
from app.main import app
from app.planner import _EvidenceLedger, _build_evidence_fallback, decompose_breakdown_card, run_triage_discovery
from app.repomap import get_repo_map


def test_evidence_fallback_requests_static_review_without_test_execution_task() -> None:
    fallback = _build_evidence_fallback(
        title="Update greeting",
        original_desc="",
        files=["app.py"],
        ledger=_EvidenceLedger(),
        discovery_notes="",
        critique_notes="",
    )

    assert "Add or update test code as part of implementation when appropriate" in fallback
    assert "Do not create tasks to execute tests, lint, typecheck, or builds" in fallback
    assert "additional static code-quality and consistency review" in fallback


def _make_triage_fake_chat(plan_text: str, captured_prompts: list[str] | None = None):
    async def fake_chat(messages: list[dict[str, Any]], tools=None, **kwargs):
        sys_prompt = messages[0]["content"] if messages and messages[0]["role"] == "system" else ""
        user_prompt = messages[-1]["content"] if messages else ""
        if captured_prompts is not None:
            captured_prompts.append(f"{sys_prompt}\n---\n{user_prompt}")

        if "Triage Pass 1 of 4" in sys_prompt:
            if not any(m.get("role") == "tool" for m in messages):
                return {
                    "choices": [{
                        "message": {
                            "content": "",
                            "tool_calls": [{
                                "id": "p1_read",
                                "function": {"name": "read_file", "arguments": json.dumps({"path": "app.py", "start_line": 1, "end_line": 50})},
                            }],
                        }
                    }]
                }
            return {
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "p1_done",
                            "function": {"name": "finish_task", "arguments": json.dumps({"summary": "Inspected app.py successfully."})},
                        }],
                    }
                }]
            }

        if "Triage Pass 3 of 4" in sys_prompt:
            return {
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "p3_done",
                            "function": {"name": "finish_task", "arguments": json.dumps({"summary": "- Verified callers and test coverage."})},
                        }],
                    }
                }]
            }

        return {"choices": [{"message": {"content": plan_text}}]}

    return fake_chat


@pytest.mark.asyncio
async def test_retriage_replaces_plan_in_place_and_passes_previous_plan_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    proj = tmp_path / "projects" / "demo"
    (proj / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

    client = TestClient(app)
    card = client.post(
        "/api/projects/1/plan",
        json={"title": "Greet enhancement", "description": "Original user requirement"},
    ).json()

    plan_v1 = (
        "### Overview & Goals\nFirst draft plan for greeting feature with optional name.\n\n"
        "### Relevant Files & Current Behavior\n- `app.py`: defines `greet()` returning `'hi'`.\n\n"
        "### Step-by-Step Implementation Plan\n1. Update `greet()` in `app.py` with v1 logic.\n\n"
        "### Verification & Test Plan\n- Run `pytest`."
    )
    monkeypatch.setattr("app.planner.chat_completion", _make_triage_fake_chat(plan_v1))
    first = await run_triage_discovery(card["id"])
    assert first is not None
    assert first["status"] == "breakdown"
    assert first["description"].count("## Discovery & Implementation Plan") == 1
    assert "Original user requirement" in first["description"]
    assert "v1 logic" in first["description"]

    # Move back to triage for a second pass
    moved = client.patch(f"/api/cards/{card['id']}", json={"status": "triage"})
    assert moved.status_code == 200

    plan_v2 = (
        "### Overview & Goals\nUpdated v2 plan for greeting feature with strict whitespace handling.\n\n"
        "### Relevant Files & Current Behavior\n- `app.py`: defines `greet()` returning `'hi'`.\n\n"
        "### Step-by-Step Implementation Plan\n1. Implement v2 greeting logic in `app.py`.\n\n"
        "### Verification & Test Plan\n- Run `pytest`."
    )
    prompts_v2: list[str] = []
    monkeypatch.setattr("app.planner.chat_completion", _make_triage_fake_chat(plan_v2, prompts_v2))
    second = await run_triage_discovery(card["id"])
    assert second is not None
    assert second["status"] == "breakdown"
    assert second["description"].count("## Discovery & Implementation Plan") == 1
    assert "Original user requirement" in second["description"]
    assert "v2 greeting logic" in second["description"]
    assert "v1 logic" not in second["description"]
    assert any("Previous Implementation Plan" in p and "v1 logic" in p for p in prompts_v2)


@pytest.mark.asyncio
async def test_rebreakdown_replaces_unstarted_and_preserves_started_committed_and_review_subtasks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    proj = tmp_path / "projects" / "demo"
    (proj / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

    now = utc_now()
    with get_conn() as conn:
        parent_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) "
            "VALUES (1, 'Big Epic', 'Full implementation plan', 'breakdown', 2, ?, ?)",
            (now, now),
        ).lastrowid

        # Preserved subtasks: done+commit, reviewing, [Review], and previously attempted
        done_id = conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, commit_sha, run_attempts, created_at, updated_at) "
            "VALUES (1, ?, 'Add greet parameter', 'Target files: app.py', 'done', 'abc1234', 1, ?, ?)",
            (parent_id, now, now),
        ).lastrowid
        reviewing_id = conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, created_at, updated_at) "
            "VALUES (1, ?, 'Update CLI caller', 'Target files: cli.py', 'reviewing', ?, ?)",
            (parent_id, now, now),
        ).lastrowid
        review_comment_id = conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, created_at, updated_at) "
            "VALUES (1, ?, '[Review] app.py:2 — Handle blank names', 'Review comment', 'on_deck', ?, ?)",
            (parent_id, now, now),
        ).lastrowid
        attempted_id = conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, run_attempts, created_at, updated_at) "
            "VALUES (1, ?, 'Previously attempted step', 'Target files: utils.py', 'on_deck', 1, ?, ?)",
            (parent_id, now, now),
        ).lastrowid

        # Replaceable unstarted auto-generated subtasks
        old_on_deck_id = conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, created_at, updated_at) "
            "VALUES (1, ?, 'Stale unstarted task', 'Old instructions', 'on_deck', ?, ?)",
            (parent_id, now, now),
        ).lastrowid
        old_backlog_id = conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, created_at, updated_at) "
            "VALUES (1, ?, 'Stale backlog task', 'Old instructions', 'backlog', ?, ?)",
            (parent_id, now, now),
        ).lastrowid

    seen_prompts: list[str] = []

    async def fake_breakdown_chat(messages, **kwargs):
        seen_prompts.append(messages[-1]["content"])
        return {
            "choices": [{
                "message": {
                    "content": json.dumps([
                        # Duplicate of preserved done task -> should be deterministically skipped!
                        {"title": "Add greet parameter", "target_files": ["app.py"], "instructions": "dup", "verify_cmd": ""},
                        # Implementation, static review, then docs; review depends on implementation.
                        {"title": "Handle blank names in greet", "target_files": ["app.py"], "instructions": "Trim names and preserve the no-argument behavior", "verify_cmd": ""},
                        {"title": "Review greet implementation for code quality and consistency", "target_files": ["app.py", "cli.py"], "instructions": "Read the implementation and caller; report concrete consistency or quality issues", "verify_cmd": "", "depends_on": [1]},
                        {"title": "Document greet usage", "target_files": ["README.md"], "instructions": "Update docs", "verify_cmd": "", "depends_on": [2]},
                    ])
                }
            }]
        }

    monkeypatch.setattr("app.planner.chat_completion", fake_breakdown_chat)
    created = await decompose_breakdown_card(parent_id)

    assert len(created) == 3
    assert [c["title"] for c in created] == [
        "Handle blank names in greet",
        "Review greet implementation for code quality and consistency",
        "Document greet usage",
    ]

    # Prompt included all 4 preserved subtasks (Pass 1 + Pass 2 review)
    assert len(seen_prompts) == 2
    assert "Do not create subtasks whose purpose is to run tests, lint, typecheck, or builds" in seen_prompts[0]
    assert "For static-review subtasks, leave verify_cmd empty" in seen_prompts[0]
    assert "Do not require dedicated test, lint, typecheck, or build execution subtasks" in seen_prompts[1]
    for label in ("Add greet parameter", "Update CLI caller", "[Review] app.py:2", "Previously attempted step"):
        assert label in seen_prompts[0]

    with get_conn() as conn:
        parent = conn.execute("SELECT status FROM cards WHERE id = ?", (parent_id,)).fetchone()
        children = conn.execute("SELECT id, title, status FROM cards WHERE parent_card_id = ? ORDER BY id ASC", (parent_id,)).fetchall()
        child_ids = {c["id"] for c in children}
        deps = {
            row["id"]: [r["blocker_card_id"] for r in conn.execute(
                "SELECT blocker_card_id FROM card_dependencies WHERE card_id = ?", (row["id"],)
            ).fetchall()]
            for row in created[1:]
        }

    assert parent["status"] == "on_deck"
    # Preserved subtasks intact
    assert {done_id, reviewing_id, review_comment_id, attempted_id}.issubset(child_ids)
    # Stale unstarted subtasks replaced
    assert old_on_deck_id not in child_ids
    assert old_backlog_id not in child_ids
    # Dependency index remapped cleanly even after dropping index 0 duplicate
    assert deps[created[1]["id"]] == [created[0]["id"]]
    assert deps[created[2]["id"]] == [created[1]["id"]]


@pytest.mark.asyncio
async def test_rebreakdown_empty_delta_advances_parent_to_reviewing_without_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now = utc_now()
    with get_conn() as conn:
        parent_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, created_at, updated_at) "
            "VALUES (1, 'Finished Epic', 'Plan', 'breakdown', ?, ?)",
            (now, now),
        ).lastrowid
        done_id = conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, commit_sha, created_at, updated_at) "
            "VALUES (1, ?, 'Completed work', 'Done', 'done', 'def5678', ?, ?)",
            (parent_id, now, now),
        ).lastrowid
        stale_id = conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, created_at, updated_at) "
            "VALUES (1, ?, 'Obsolete step', 'Old', 'on_deck', ?, ?)",
            (parent_id, now, now),
        ).lastrowid

    async def fake_empty_chat(messages, **kwargs):
        return {"choices": [{"message": {"content": "[]"}}]}

    monkeypatch.setattr("app.planner.chat_completion", fake_empty_chat)
    created = await decompose_breakdown_card(parent_id)
    assert created == []

    with get_conn() as conn:
        parent = conn.execute("SELECT status FROM cards WHERE id = ?", (parent_id,)).fetchone()
        children = conn.execute("SELECT id FROM cards WHERE parent_card_id = ?", (parent_id,)).fetchall()
        child_ids = [c["id"] for c in children]

    assert parent["status"] == "reviewing"
    assert child_ids == [done_id]
    assert stale_id not in child_ids


@pytest.mark.asyncio
async def test_subtask_retriage_runs_in_place_returns_to_on_deck_and_blocks_breakdown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    proj = tmp_path / "projects" / "demo"
    (proj / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

    now = utc_now()
    with get_conn() as conn:
        parent_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, created_at, updated_at) "
            "VALUES (1, 'Parent Epic', 'Overall epic goal', 'on_deck', ?, ?)",
            (now, now),
        ).lastrowid
        sub_id = conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, created_at, updated_at) "
            "VALUES (1, ?, 'Refine greet()', 'Target files: app.py\nInstructions: Old step\nVerify: pytest', 'on_deck', ?, ?)",
            (parent_id, now, now),
        ).lastrowid
        conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, created_at, updated_at) "
            "VALUES (1, ?, 'Sibling step', 'Target files: other.py', 'on_deck', ?, ?)",
            (parent_id, now, now),
        )

    client = TestClient(app)

    # Subtask cannot be moved directly to breakdown
    bad = client.patch(f"/api/cards/{sub_id}", json={"status": "breakdown"})
    assert bad.status_code == 409
    assert "cannot move to Breakdown" in bad.json()["detail"]

    # Defensive guard: even if forced into breakdown in DB, decompose_breakdown_card never creates grandchildren
    with get_conn() as conn:
        conn.execute("UPDATE cards SET status = 'breakdown' WHERE id = ?", (sub_id,))
    assert await decompose_breakdown_card(sub_id) == []
    with get_conn() as conn:
        assert conn.execute("SELECT status FROM cards WHERE id = ?", (sub_id,)).fetchone()["status"] == "on_deck"
        assert conn.execute("SELECT COUNT(*) AS n FROM cards WHERE parent_card_id = ?", (sub_id,)).fetchone()["n"] == 0

    # Moving subtask to triage succeeds and refines in-place directly back to on_deck
    ok = client.patch(f"/api/cards/{sub_id}", json={"status": "triage"})
    assert ok.status_code == 200

    sub_plan = (
        "### Overview & Goals\nRefine `greet()` in `app.py` without touching sibling files.\n\n"
        "### Relevant Files & Current Behavior\n- `app.py`: returns `'hi'`.\n\n"
        "### Step-by-Step Implementation Plan\n1. Update `greet()` return value cleanly.\n\n"
        "### Verification & Test Plan\n- Run `pytest`."
    )
    prompts: list[str] = []
    monkeypatch.setattr("app.planner.chat_completion", _make_triage_fake_chat(sub_plan, prompts))
    res = await run_triage_discovery(sub_id)
    assert res is not None
    assert res["status"] == "on_deck"
    assert res["description"].count("## Discovery & Implementation Plan") == 1
    assert "Target files: app.py" in res["description"]
    assert "Verify: pytest" in res["description"]
    assert any("Subtask Mode" in p and "Parent Epic" in p and "Sibling step" in p for p in prompts)

    with get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM cards WHERE parent_card_id = ?", (sub_id,)).fetchone()["n"] == 0


@pytest.mark.asyncio
async def test_lifecycle_guards_and_parent_replan_pauses_and_holds_children() -> None:
    now = utc_now()
    with get_conn() as conn:
        done_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, created_at, updated_at) "
            "VALUES (1, 'Done task', '', 'done', ?, ?)",
            (now, now),
        ).lastrowid
        running_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, created_at, updated_at) "
            "VALUES (1, 'Running task', '', 'in_progress', ?, ?)",
            (now, now),
        ).lastrowid
        parent_active_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, created_at, updated_at) "
            "VALUES (1, 'Parent with active child', '', 'on_deck', ?, ?)",
            (now, now),
        ).lastrowid
        conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, created_at, updated_at) "
            "VALUES (1, ?, 'Active child', '', 'in_progress', ?, ?)",
            (parent_active_id, now, now),
        )

        parent_replan_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, priority, created_at, updated_at) "
            "VALUES (1, 'Parent to replan', '', 'on_deck', 1, ?, ?)",
            (now, now),
        ).lastrowid
        unstarted_ready_id = conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, priority, created_at, updated_at) "
            "VALUES (1, ?, 'Unstarted ready child', '', 'ready', 5, ?, ?)",
            (parent_replan_id, now, now),
        ).lastrowid
        review_ready_id = conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, priority, created_at, updated_at) "
            "VALUES (1, ?, '[Review] app.py:1 — Fix typo', '', 'ready', 5, ?, ?)",
            (parent_replan_id, now, now),
        ).lastrowid

    client = TestClient(app)

    # Done card cannot move directly to triage or breakdown
    assert client.patch(f"/api/cards/{done_id}", json={"status": "triage"}).status_code == 409
    assert client.patch(f"/api/cards/{done_id}", json={"status": "breakdown"}).status_code == 409

    # Running card cannot move to triage or breakdown
    assert client.patch(f"/api/cards/{running_id}", json={"status": "triage"}).status_code == 409
    assert client.patch(f"/api/cards/{running_id}", json={"status": "breakdown"}).status_code == 409

    # Parent with an in_progress child cannot move to triage or breakdown
    resp_active = client.patch(f"/api/cards/{parent_active_id}", json={"status": "triage"})
    assert resp_active.status_code == 409
    assert "In Progress" in resp_active.json()["detail"]

    # Moving parent with ready children to triage succeeds, demotes unstarted ready child,
    # and holds preserved [Review] ready child out of the worker queue until replan finishes
    resp_replan = client.patch(f"/api/cards/{parent_replan_id}", json={"status": "triage"})
    assert resp_replan.status_code == 200

    with get_conn() as conn:
        assert conn.execute("SELECT status FROM cards WHERE id = ?", (unstarted_ready_id,)).fetchone()["status"] == "on_deck"
        assert conn.execute("SELECT status FROM cards WHERE id = ?", (review_ready_id,)).fetchone()["status"] == "ready"

    q = worker.get_work_queue()
    pending_ids = [p["card_id"] for p in q["pending"]]
    assert parent_replan_id in pending_ids
    assert review_ready_id not in pending_ids

    # Even though review_ready_id has higher priority (5 vs 1), _next_job must NOT pick it while parent is in triage
    with get_conn() as conn:
        # Clear unrelated running_id/active_child from queue check by marking them done
        conn.execute("UPDATE cards SET status = 'done' WHERE status = 'in_progress'")
    nxt = await worker._next_job()
    assert nxt is not None
    assert nxt["card"]["id"] == parent_replan_id


@pytest.mark.asyncio
async def test_retriage_inspects_active_parent_worktree_without_polluting_main_repomap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    proj = tmp_path / "projects" / "demo"
    (proj / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

    # Prime main repo map cache before worktree exists
    main_map_before = get_repo_map(1, proj)
    assert "worktree_only.py" not in main_map_before

    now = utc_now()
    with get_conn() as conn:
        parent_id = conn.execute(
            "INSERT INTO cards (project_id, title, description, status, created_at, updated_at) "
            "VALUES (1, 'Worktree Epic', 'Epic details', 'on_deck', ?, ?)",
            (now, now),
        ).lastrowid
        sub_id = conn.execute(
            "INSERT INTO cards (project_id, parent_card_id, title, description, status, created_at, updated_at) "
            "VALUES (1, ?, 'Follow-up subtask', 'Target files: worktree_only.py', 'triage', ?, ?)",
            (parent_id, now, now),
        ).lastrowid

    wt_path = ensure_parent_branch(parent_id)
    (wt_path / "worktree_only.py").write_text("def from_worktree():\n    return 42\n", encoding="utf-8")

    prompts: list[str] = []
    plan_text = (
        "### Overview & Goals\nExtend `from_worktree()` in `worktree_only.py`.\n\n"
        "### Relevant Files & Current Behavior\n- `worktree_only.py`: returns `42`.\n\n"
        "### Step-by-Step Implementation Plan\n1. Update `from_worktree()`.\n\n"
        "### Verification & Test Plan\n- Run `pytest`."
    )
    monkeypatch.setattr("app.planner.chat_completion", _make_triage_fake_chat(plan_text, prompts))
    res = await run_triage_discovery(sub_id)
    assert res is not None
    assert res["status"] == "on_deck"
    assert any("worktree_only.py" in p and "def from_worktree():" in p for p in prompts)
