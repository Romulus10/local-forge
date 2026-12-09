import asyncio
import json
import re
from pathlib import Path
from typing import Any, Callable, Coroutine

from .config import settings
from .db import get_conn, utc_now
from .git_ops import auto_commit_subtask, ensure_parent_worktree, get_root_card, resolve_card_workspace
from .inbox import create_inbox_item
from .llm import Priority, chat_completion
from .memory import add_memory, extract_existing_paths, record_skill_outcome, reflect_and_learn, retrieve_context
from .planner import decompose_breakdown_card, run_triage_discovery
from .tools import TOOL_DEFINITIONS, execute_tool

EventCallback = Callable[[dict[str, Any]], Coroutine[Any, Any, None]]
_listeners: set[EventCallback] = set()
_kanban_running = False


def register_listener(cb: EventCallback) -> None:
    _listeners.add(cb)


def unregister_listener(cb: EventCallback) -> None:
    _listeners.discard(cb)


async def emit(event: dict[str, Any]) -> None:
    for cb in list(_listeners):
        try:
            await cb(event)
        except Exception:
            pass


def _save_message(
    project_id: int,
    card_id: int | None,
    role: str,
    content: str,
    tool_calls_json: str | None = None,
) -> dict[str, Any]:
    now = utc_now()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO messages (project_id, card_id, role, content, tool_calls_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (project_id, card_id, role, content, tool_calls_json, now),
        )
        msg_id = cur.lastrowid
    return {
        "id": msg_id,
        "project_id": project_id,
        "card_id": card_id,
        "role": role,
        "content": content,
        "tool_calls_json": tool_calls_json,
        "created_at": now,
    }


def _build_static_system_prompt(project_name: str, project_path: str) -> str:
    """100% static per-project system prompt so llama.cpp can reuse prompt KV cache across turns."""
    return (
        f"You are Local Forge, a concise, self-improving local coding agent working on project '{project_name}' at {project_path}.\n"
        "Use the provided tools (search_code, list_files, read_file, replace_in_file, write_file, run_command, send_inbox_report, finish_task) to inspect and modify code.\n"
        "Prefer search_code to locate symbols or text across the repo instead of listing everything. list_files only lists a single directory—pass a subdirectory path to drill down if needed.\n"
        "Prefer replace_in_file over write_file whenever editing existing files to save tokens and avoid dropping lines.\n"
        "Use send_inbox_report when you want to send a formal summary, blocker, or question to the user's Inbox.\n"
        "Verify your changes when appropriate, then call finish_task(summary) as soon as the job is complete."
    )


def _format_dynamic_context(ctx: dict[str, list[dict[str, Any]]]) -> str:
    parts: list[str] = []
    if ctx["memories"]:
        parts.append("[Relevant Project Memories]")
        for m in ctx["memories"]:
            parts.append(f"- {m['content']}")
    if ctx["skills"]:
        parts.append("[Active Learned Skills]")
        for s in ctx["skills"]:
            parts.append(f"### {s['name']}: {s['description']}\n{s['instructions']}")
    return ("\n".join(parts) + "\n\n") if parts else ""


def _parse_fallback_tool_call(text: str) -> tuple[str, dict[str, Any]] | None:
    match = re.search(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", text, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
        name = data.get("name")
        args = data.get("arguments", {})
        if isinstance(args, str):
            args = json.loads(args)
        if name:
            return name, args
    except Exception:
        return None
    return None


async def run_agent_turn(
    project_id: int,
    card_id: int | None,
    user_text: str,
    used_skill_ids: list[int] | None = None,
) -> str:
    with get_conn() as conn:
        proj = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not proj:
            raise ValueError(f"Project {project_id} not found")
        project_name = proj["name"]
        project_path = Path(proj["path"])

        history_rows = conn.execute(
            """
            SELECT role, content FROM messages
            WHERE project_id = ? AND (card_id IS ? OR card_id = ?)
            ORDER BY id DESC LIMIT 12
            """,
            (project_id, card_id, card_id),
        ).fetchall()

    workspace_path = resolve_card_workspace(project_id, card_id)
    user_msg = _save_message(project_id, card_id, "user", user_text)
    await emit({"type": "message", "data": user_msg})

    ctx = retrieve_context(project_id, user_text)
    if used_skill_ids is not None:
        for s in ctx["skills"]:
            if s["id"] not in used_skill_ids:
                used_skill_ids.append(s["id"])

    system_prompt = _build_static_system_prompt(project_name, str(project_path))
    dynamic_prefix = _format_dynamic_context(ctx)

    llm_messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    for r in reversed(history_rows):
        if r["role"] in ("user", "assistant"):
            llm_messages.append({"role": r["role"], "content": r["content"]})
    llm_messages.append({"role": "user", "content": f"{dynamic_prefix}{user_text}"})

    final_reply = ""
    transcript_parts = [f"User: {user_text}"]

    await emit({"type": "agent_status", "data": {"busy": True, "project_id": project_id, "card_id": card_id}})

    prio = Priority.HIGH if card_id is None else Priority.NORMAL
    max_steps = 8 if card_id is not None else settings.max_agent_steps

    async def _on_token(delta: str) -> None:
        await emit({"type": "token", "data": {"project_id": project_id, "card_id": card_id, "delta": delta}})

    try:
        for _ in range(max_steps):
            resp = await chat_completion(llm_messages, tools=TOOL_DEFINITIONS, priority=prio, on_token=_on_token)
            choice = resp["choices"][0]["message"]
            content = choice.get("content") or ""
            tool_calls = choice.get("tool_calls") or []

            if not tool_calls and content:
                fb = _parse_fallback_tool_call(content)
                if fb:
                    tool_calls = [{"id": "fb_1", "function": {"name": fb[0], "arguments": json.dumps(fb[1])}}]

            if not tool_calls:
                final_reply = content.strip() or "(Done)"
                msg = _save_message(project_id, card_id, "assistant", final_reply)
                await emit({"type": "message", "data": msg})
                transcript_parts.append(f"Assistant: {final_reply}")
                break

            finish_tc = next((tc for tc in tool_calls if tc["function"]["name"] == "finish_task"), None)
            if finish_tc is not None:
                raw_args = finish_tc["function"].get("arguments", "{}")
                try:
                    f_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except Exception:
                    f_args = {}
                summary = str(f_args.get("summary") or "").strip()
                text = content.strip()
                final_reply = summary if len(summary) >= len(text) else text
                final_reply = final_reply or "(Done)"
                msg = _save_message(project_id, card_id, "assistant", final_reply)
                await emit({"type": "message", "data": msg})
                transcript_parts.append(f"Assistant: {final_reply}")
                break

            llm_messages.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
            if content.strip():
                msg = _save_message(project_id, card_id, "assistant", content.strip(), json.dumps(tool_calls))
                await emit({"type": "message", "data": msg})

            for tc in tool_calls:
                fn_name = tc["function"]["name"]
                raw_args = tc["function"].get("arguments", "{}")
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except Exception:
                    args = {}

                result = await asyncio.to_thread(execute_tool, workspace_path, fn_name, args, project_id, card_id)
                tool_msg = _save_message(project_id, card_id, "tool", f"[{fn_name}] {result[:1500]}")
                await emit({"type": "message", "data": tool_msg})
                if fn_name == "send_inbox_report":
                    await emit({"type": "inbox_updated", "data": {"project_id": project_id, "card_id": card_id}})
                transcript_parts.append(f"Tool {fn_name}({args}): {result[:500]}")

                llm_messages.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", "call_1"),
                    "content": result[:3000],
                })
        else:
            final_reply = "Reached maximum agent steps for this turn."
            msg = _save_message(project_id, card_id, "assistant", final_reply)
            await emit({"type": "message", "data": msg})
    finally:
        await emit({"type": "agent_status", "data": {"busy": False, "project_id": project_id, "card_id": card_id}})

    return "\n".join(transcript_parts)


async def _run_deterministic_verify(project_id: int, card_id: int, verify_cmd: str) -> tuple[bool, str]:
    workspace_path = resolve_card_workspace(project_id, card_id)
    v_res = await asyncio.to_thread(
        execute_tool,
        workspace_path,
        "run_command",
        {"command": verify_cmd},
    )
    passed = v_res.startswith("exit=0")
    tag = "PASS" if passed else "FAIL"
    v_msg = _save_message(project_id, card_id, "tool", f"[deterministic verify: {tag}] {v_res[:1000]}")
    await emit({"type": "message", "data": v_msg})
    return passed, v_res


async def execute_kanban_card(card: Any) -> None:
    card_id = card["id"]
    project_id = card["project_id"]
    parent_card_id = card["parent_card_id"]
    now = utc_now()
    with get_conn() as conn:
        current = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not current or current["status"] != "ready":
            return
        conn.execute(
            "UPDATE cards SET status = 'in_progress', run_attempts = run_attempts + 1, updated_at = ? WHERE id = ?",
            (now, card_id),
        )
        attempts = conn.execute("SELECT run_attempts FROM cards WHERE id = ?", (card_id,)).fetchone()["run_attempts"]
        prior = conn.execute(
            "SELECT role, content FROM messages WHERE card_id = ? AND role IN ('tool','assistant') ORDER BY id DESC LIMIT 8",
            (card_id,),
        ).fetchall() if attempts > 1 else []

    # Provision (or reuse) the top-level parent's isolated Git worktree
    wt_path = await asyncio.to_thread(ensure_parent_worktree, card_id)
    await emit({"type": "card_updated", "data": {"id": card_id, "status": "in_progress"}})

    desc = card["description"] or "No extra details."
    preflight_ctx = ""
    m_files = re.search(r"Target files:\s*(.+)", desc)
    if m_files and m_files.group(1).strip() != "auto":
        snippets = []
        for rel in [x.strip() for x in m_files.group(1).split(",") if x.strip()][:3]:
            snippets.append(
                f"--- {rel} ---\n"
                f"{execute_tool(wt_path, 'read_file', {'path': rel, 'start_line': 1, 'end_line': 120})}"
            )
        if snippets:
            preflight_ctx = "\n\nPre-loaded target files:\n" + "\n".join(snippets)

    used_skills: list[int] = []
    resume_ctx = ""
    if prior:
        recap = "\n".join(f"- [{r['role']}] {r['content'][:300]}" for r in reversed(prior))
        resume_ctx = (
            "\n\nRESUMING: a previous attempt was interrupted (app restart/crash). The workspace may already contain "
            "some of its edits. Inspect current file contents before changing anything and do NOT redo finished work. "
            f"Most recent activity:\n{recap}"
        )
    prompt = f"Execute Kanban task: {card['title']}\n\nDetails:\n{desc}{preflight_ctx}{resume_ctx}"
    transcript = await run_agent_turn(project_id, card_id, prompt, used_skill_ids=used_skills)

    verify_passed = True
    m_verify = re.search(r"Verify:\s*(.+)", desc)
    if m_verify and m_verify.group(1).strip():
        verify_cmd = m_verify.group(1).strip()
        verify_passed, v_res = await _run_deterministic_verify(project_id, card_id, verify_cmd)
        first_fail = None if verify_passed else v_res
        if not verify_passed:
            fix_prompt = (
                f"Deterministic verification failed (`{verify_cmd}`):\n{v_res[:1200]}\n\n"
                "Fix the root cause using replace_in_file."
            )
            retry_transcript = await run_agent_turn(project_id, card_id, fix_prompt, used_skill_ids=used_skills)
            transcript += "\n" + retry_transcript
            verify_passed, v_res2 = await _run_deterministic_verify(project_id, card_id, verify_cmd)
            try:  # learn from the failure (zero LLM): what broke, and whether the retry fixed it
                paths = extract_existing_paths(first_fail or "", wt_path)
                outcome = "then fixed on retry" if verify_passed else "and was NOT fixed on retry"
                add_memory(project_id, f"Verify `{verify_cmd}` failed ({outcome}) while doing '{card['title']}'. "
                           f"Output tail: {(first_fail or '')[-300:]}", "verify,failure,gotcha", card_id, paths, wt_path)
            except Exception:
                pass

    # Auto-commit completed subtask changes onto the parent worktree branch
    commit_sha = await asyncio.to_thread(auto_commit_subtask, card_id, card["title"])
    if commit_sha:
        c_msg = _save_message(project_id, card_id, "tool", f"[git worktree commit] {commit_sha} — task(#{card_id}): {card['title']}")
        await emit({"type": "message", "data": c_msg})

    disabled = record_skill_outcome(used_skills, passed=verify_passed)
    if disabled:
        await emit({"type": "learning_saved", "data": {"disabled_skills": disabled}})

    learned: dict[str, Any] | None = None
    if verify_passed:
        learned = await reflect_and_learn(project_id, card_id, card["title"], transcript)
        if learned:
            await emit({"type": "learning_saved", "data": learned})

    finish_now = utc_now()
    parent_advanced = False
    parent_title = ""
    with get_conn() as conn:
        conn.execute(
            "UPDATE cards SET status = 'reviewing', updated_at = ? WHERE id = ?",
            (finish_now, card_id),
        )
        if parent_card_id is not None:
            siblings = conn.execute(
                "SELECT status FROM cards WHERE parent_card_id = ?",
                (parent_card_id,),
            ).fetchall()
            if siblings and all(s["status"] in ("reviewing", "done") for s in siblings):
                cur = conn.execute(
                    "UPDATE cards SET status = 'reviewing', updated_at = ? WHERE id = ? AND status = 'on_deck'",
                    (finish_now, parent_card_id),
                )
                parent_advanced = cur.rowcount > 0
                if parent_advanced:
                    p_row = conn.execute("SELECT title FROM cards WHERE id = ?", (parent_card_id,)).fetchone()
                    parent_title = p_row["title"] if p_row else f"#{parent_card_id}"

    root_info = get_root_card(card_id) or {}
    branch_label = root_info.get("branch_name") or "main"

    # Build deterministic zero-LLM Inbox completion report
    has_verify = bool(m_verify and m_verify.group(1).strip())
    verify_line = "PASS" if (has_verify and verify_passed) else ("FAIL" if has_verify else "Not configured")
    last_assistant = next(
        (line.removeprefix("Assistant: ") for line in reversed(transcript.splitlines()) if line.startswith("Assistant: ")),
        "Completed execution.",
    )
    report_lines = [
        f"Ticket #{card_id} ({card['title']}) moved to Reviewing.",
        f"Worktree Branch: {branch_label}" + (f" (commit {commit_sha})" if commit_sha else ""),
        f"Verification: {verify_line}",
        "",
        "Agent Summary:",
        last_assistant,
    ]
    if learned:
        report_lines.append(f"\nLearned: {json.dumps(learned)}")
    if disabled:
        report_lines.append(f"\nAuto-disabled failing skills: {', '.join(disabled)}")

    cat = "review" if verify_passed else "verify_failed"
    subj = f"Ready for Review: {card['title']}" if verify_passed else f"Verify Failed: {card['title']}"
    inbox_item = create_inbox_item(project_id, card_id, cat, subj, "\n".join(report_lines))

    await emit({"type": "card_updated", "data": {"id": card_id, "status": "reviewing"}})
    await emit({"type": "inbox_updated", "data": inbox_item})

    if parent_advanced and parent_card_id is not None:
        epic_item = create_inbox_item(
            project_id,
            parent_card_id,
            "epic",
            f"Epic Ready to Ship: {parent_title}",
            f"All subtasks under #{parent_card_id} ({parent_title}) are complete on worktree branch '{branch_label}'. Open Code Review on the parent card to Commit, Merge, or Push.",
        )
        await emit({"type": "card_updated", "data": {"id": parent_card_id, "status": "reviewing"}})
        await emit({"type": "inbox_updated", "data": epic_item})


_STAGE_ORDER = [("triage", "Discovery & Planning"), ("breakdown", "Breakdown"), ("ready", "Execution")]
_current_job: dict[str, Any] | None = None
_failed_cards: set[tuple[int, str]] = set()  # skipped until restart so one bad ticket cannot block the queue


def get_work_queue() -> dict[str, Any]:
    """Single-file ticket queue: one active job, everything else waits in order."""
    from .llm import get_queue_stats
    pending: list[dict[str, Any]] = []
    with get_conn() as conn:
        for status, label in _STAGE_ORDER:
            rows = conn.execute(
                "SELECT id, project_id, title, priority FROM cards WHERE status = ? ORDER BY priority DESC, id ASC",
                (status,),
            ).fetchall()
            for r in rows:
                if _current_job and _current_job["card_id"] == r["id"]:
                    continue
                if (r["id"], status) in _failed_cards:
                    continue
                pending.append({"card_id": r["id"], "project_id": r["project_id"], "title": r["title"],
                                "stage": status, "stage_label": label, "priority": r["priority"]})
    for n, item in enumerate(pending, 1):
        item["position"] = n
    return {"current": _current_job, "pending": pending, "llm": get_queue_stats()}


async def _next_job() -> dict[str, Any] | None:
    with get_conn() as conn:
        for status, label in _STAGE_ORDER:
            rows = conn.execute(
                "SELECT * FROM cards WHERE status = ? ORDER BY priority DESC, id ASC", (status,)
            ).fetchall()
            for row in rows:
                if (row["id"], status) in _failed_cards:
                    continue
                return {"card": row, "stage": status, "stage_label": label}
    return None


async def _run_job(job: dict[str, Any]) -> None:
    card = job["card"]
    stage = job["stage"]
    if stage == "triage":
        enriched = await run_triage_discovery(card["id"])
        if enriched:
            await emit({"type": "card_updated", "data": enriched})
            await emit({"type": "inbox_updated", "data": {"card_id": card["id"]}})
    elif stage == "breakdown":
        created = await decompose_breakdown_card(card["id"])
        await emit({"type": "card_updated", "data": {"id": card["id"], "status": "on_deck"}})
        if created:
            await emit({"type": "inbox_updated", "data": {"card_id": card["id"]}})
    else:
        await execute_kanban_card(card)


MAX_RUN_ATTEMPTS = 3


def recover_interrupted_work() -> list[dict[str, Any]]:
    """
    Run once at startup. Cards left 'in_progress' by a crash/quit are re-queued to 'ready' so the
    worker resumes them (edits already made in the worktree are kept; the prompt tells the agent
    to inspect before redoing). After MAX_RUN_ATTEMPTS they go to 'on_deck' with an Inbox blocker.
    Triage/Breakdown are stateless (card stays in its column), so they simply re-run.
    """
    recovered: list[dict[str, Any]] = []
    now = utc_now()
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM cards WHERE status = 'in_progress'").fetchall()
        for r in rows:
            if r["run_attempts"] >= MAX_RUN_ATTEMPTS:
                new_status = "on_deck"
            else:
                new_status = "ready"
            conn.execute("UPDATE cards SET status = ?, updated_at = ? WHERE id = ?", (new_status, now, r["id"]))
            recovered.append({"card": dict(r), "status": new_status})
    for item in recovered:
        c = item["card"]
        if item["status"] == "ready":
            body = (f"Ticket #{c['id']} ({c['title']}) was interrupted by an app restart. It has been re-queued "
                    f"(attempt {c['run_attempts'] + 1}/{MAX_RUN_ATTEMPTS}) and will resume from the worktree's current state.")
            create_inbox_item(c["project_id"], c["id"], "report", f"Resumed after restart: {c['title']}", body)
        else:
            body = (f"Ticket #{c['id']} ({c['title']}) was interrupted {c['run_attempts']} times and was moved back to "
                    "On Deck for human review. Check its worktree and promote it to Ready to retry.")
            create_inbox_item(c["project_id"], c["id"], "blocker", f"Needs attention: {c['title']}", body)
    return recovered


async def kanban_worker_loop() -> None:
    """Process exactly ONE ticket at a time, in queue order (triage -> breakdown -> ready)."""
    global _kanban_running, _current_job
    _kanban_running = True
    try:
        recover_interrupted_work()
    except Exception as exc:
        await emit({"type": "error", "data": f"recovery failed: {exc}"})
    while _kanban_running:
        worked = False
        try:
            job = await _next_job()
            if job:
                worked = True
                card = job["card"]
                _current_job = {
                    "card_id": card["id"], "project_id": card["project_id"], "title": card["title"],
                    "stage": job["stage"], "stage_label": job["stage_label"], "started_at": utc_now(),
                }
                await emit({"type": "agent_status", "data": {"busy": True, "project_id": card["project_id"], "card_id": card["id"]}})
                await emit({"type": "queue_updated", "data": {}})
                try:
                    await _run_job(job)
                finally:
                    _current_job = None
                    await emit({"type": "agent_status", "data": {"busy": False, "project_id": card["project_id"], "card_id": card["id"]}})
                    await emit({"type": "queue_updated", "data": {}})
        except Exception as exc:
            if _current_job:
                _failed_cards.add((_current_job["card_id"], _current_job["stage"]))
                with get_conn() as conn:
                    conn.execute(
                        "UPDATE cards SET status = 'on_deck', updated_at = ? WHERE id = ? AND status IN ('triage', 'breakdown', 'ready', 'in_progress')",
                        (utc_now(), _current_job["card_id"]),
                    )
                create_inbox_item(
                    _current_job["project_id"],
                    _current_job["card_id"],
                    "blocker",
                    f"{_current_job['stage_label']} failed: {_current_job['title']}",
                    f"Moved back to On Deck. Error: {exc}",
                )
                await emit({"type": "card_updated", "data": {"id": _current_job["card_id"], "status": "on_deck"}})
            _current_job = None
            await emit({"type": "error", "data": str(exc)})
            await emit({"type": "queue_updated", "data": {}})

        await asyncio.sleep(1.0 if worked else 3.0)
