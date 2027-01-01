import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any, Callable, Coroutine

from .config import settings
from .db import SIBLING_READY_STATUSES, get_conn, get_project_workspace_type, utc_now
from .git_ops import (
    DirtyWorktreeError,
    ShippingWorktree,
    abort_merge,
    auto_commit_subtask,
    classify_empty_branch_diff,
    ensure_existing_branch_worktree,
    ensure_parent_branch,
    fetch_and_detect_upstream,
    get_conflicted_files,
    get_git_diff,
    get_root_card,
    merge_upstream_branch,
    push_branch_to_origin,
    resolve_card_workspace,
    snapshot_branch_merge_state,
)
from .inbox import create_inbox_item
from .llm import (
    Priority,
    chat_completion,
    compute_context_budget,
    extract_finish_reason,
    extract_json_value,
    extract_message_content,
    extract_reasoning_content,
    is_local_url,
    probe_ctx_size,
    resolve_llm_target,
)
from .memory import add_memory, extract_existing_paths, record_skill_outcome, reflect_and_learn, retrieve_context
from .planner import decompose_breakdown_card, run_triage_discovery
from .tools import TOOL_DEFINITIONS, execute_tool

logger = logging.getLogger(__name__)

EventCallback = Callable[[dict[str, Any]], Coroutine[Any, Any, None]]
_listeners: set[EventCallback] = set()
_kanban_running = False
_active_agent_ops = 0
_active_agent_meta: dict[str, Any] = {"project_id": None, "card_id": None}


def configure_logging() -> None:
    """Ensure app.* loggers emit INFO+ logs when running under Uvicorn/Docker."""
    app_logger = logging.getLogger("app")
    app_logger.setLevel(logging.INFO)
    if not logging.getLogger().handlers and not app_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s [%(name)s] %(message)s"))
        app_logger.addHandler(handler)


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


def get_agent_status() -> dict[str, Any]:
    """Return the current aggregated agent busy status for newly connected clients."""
    busy = _active_agent_ops > 0
    return {
        "busy": busy,
        "project_id": _active_agent_meta["project_id"] if busy else None,
        "card_id": _active_agent_meta["card_id"] if busy else None,
    }


async def acquire_agent_busy(project_id: int | None = None, card_id: int | None = None) -> None:
    """Increment active agent work counter and emit busy=True on 0 -> 1 transition."""
    global _active_agent_ops
    was_busy = _active_agent_ops > 0
    _active_agent_ops += 1
    _active_agent_meta["project_id"] = project_id
    _active_agent_meta["card_id"] = card_id
    if not was_busy:
        await emit({"type": "agent_status", "data": {"busy": True, "project_id": project_id, "card_id": card_id}})


async def release_agent_busy(project_id: int | None = None, card_id: int | None = None) -> None:
    """Decrement active agent work counter and emit busy=False only when all work finishes."""
    global _active_agent_ops
    _active_agent_ops = max(0, _active_agent_ops - 1)
    if _active_agent_ops == 0:
        _active_agent_meta["project_id"] = None
        _active_agent_meta["card_id"] = None
        await emit({"type": "agent_status", "data": {"busy": False, "project_id": project_id, "card_id": card_id}})


def reset_agent_busy_state() -> None:
    """Reset in-memory busy tracking (primarily for test isolation)."""
    global _active_agent_ops
    _active_agent_ops = 0
    _active_agent_meta["project_id"] = None
    _active_agent_meta["card_id"] = None


def _save_message(
    project_id: int,
    card_id: int | None,
    role: str,
    content: str,
    tool_calls_json: str | None = None,
    attachments_json: str | None = None,
) -> dict[str, Any]:
    now = utc_now()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO messages (project_id, card_id, role, content, tool_calls_json, attachments_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (project_id, card_id, role, content, tool_calls_json, attachments_json, now),
        )
        msg_id = cur.lastrowid
    return {
        "id": msg_id,
        "project_id": project_id,
        "card_id": card_id,
        "role": role,
        "content": content,
        "tool_calls_json": tool_calls_json,
        "attachments_json": attachments_json,
        "created_at": now,
    }


def _build_static_system_prompt(project_name: str, project_path: str, workspace_type: str = "git") -> str:
    """100% static per-project system prompt so llama.cpp can reuse prompt KV cache across turns."""
    if workspace_type == "general":
        return (
            f"You are Local Forge, a concise, local-first multipurpose AI assistant working in general workspace '{project_name}' at {project_path}.\n"
            "Use the provided tools (search_code, list_files, read_file, parse_document, search_knowledge_base, replace_in_file, write_file, run_command, lan_http_fetch, spawn_subagent, send_inbox_report, finish_task) to inspect, organize, analyze, and update files or documents.\n"
            "This is a non-Git document/automation workspace; do not run Git commands unless the user explicitly asks.\n"
            "Use search_knowledge_base to query indexed workspace documents and project memories, parse_document for CSV/JSON/Markdown/text documents, and lan_http_fetch only for local/LAN services.\n"
            "Use send_inbox_report when you want to send a formal summary, blocker, or question to the user's Inbox.\n"
            "Verify your results when appropriate, then call finish_task(summary) as soon as the job is complete."
        )
    return (
        f"You are Local Forge, a concise, self-improving local coding agent working on project '{project_name}' at {project_path}.\n"
        "Use the provided tools (search_code, list_files, read_file, replace_in_file, write_file, run_command, send_inbox_report, finish_task) to inspect and modify code.\n"
        "Available container runtimes for building and testing projects: Python 3.12 (python3, pytest), Node.js 22 (node, npm, npx, tsc), and .NET 8.0 & 10.0 SDKs (dotnet).\n"
        "Prefer search_code to locate symbols or text across the repo instead of listing everything. list_files only lists a single directory—pass a subdirectory path to drill down if needed.\n"
        "Before building, testing, or running code, discover the project's actual directory from its project files. For .NET, locate the relevant .sln/.slnx or .csproj; for npm, locate package.json. Repositories may contain several sibling projects, so select the directory relevant to the task and run relevant projects separately. Do not assume the repository root is a project when its project files are in subdirectories. Use run_command with a relative 'cd <project-directory> && <command>' so commands run from the directory containing the project file.\n"
        "Prefer replace_in_file over write_file whenever editing existing files to save tokens and avoid dropping lines.\n"
        "For Kanban task execution, Local Forge manages the task branch and commits completed changes automatically. Do not run Git commands to switch branches, stage files, commit, merge, or push; use run_command for build and verification commands only.\n"
        "Use send_inbox_report when you want to send a formal summary, blocker, or question to the user's Inbox.\n"
        "Verify your changes when appropriate, then call finish_task(summary) as soon as the job is complete."
    )


def _format_dynamic_context(ctx: dict[str, list[dict[str, Any]]], rag_hits: list[dict[str, Any]] | None = None) -> str:
    parts: list[str] = []
    if rag_hits:
        parts.append("[Relevant Workspace Documents]")
        for h in rag_hits:
            src = h.get("source_path") or "document"
            parts.append(f"- ({src}) {str(h.get('text') or '')[:350]}")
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


_SUBAGENT_READ_ONLY_TOOLS = frozenset({
    "list_files",
    "read_file",
    "search_code",
    "parse_document",
    "search_knowledge_base",
    "finish_task",
})


async def _run_subagent(
    project_id: int,
    workspace_path: Path,
    task: str,
    workspace_type: str = "git",
    max_steps: int = 6,
) -> str:
    """Run an isolated read-only subagent loop without writing to main chat messages."""
    from .tool_registry import tool_registry

    if not task or not task.strip():
        return "Error: spawn_subagent requires a non-empty 'task'."

    sub_tools = [
        t for t in tool_registry.list_definitions(workspace_type)
        if t.get("function", {}).get("name") in _SUBAGENT_READ_ONLY_TOOLS
    ]
    sub_messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                "You are a focused read-only research subagent for Local Forge. "
                "Inspect the workspace with your read-only tools and return a concise, factual summary. "
                "Call finish_task(summary) as soon as you have the answer."
            ),
        },
        {"role": "user", "content": task.strip()},
    ]

    for _ in range(max_steps):
        resp = await chat_completion(
            sub_messages,
            tools=sub_tools,
            priority=Priority.NORMAL,
            route_key="chat",
        )
        choice = resp["choices"][0]["message"]
        content = choice.get("content") or ""
        tool_calls = choice.get("tool_calls") or []
        if not tool_calls and content:
            fb = _parse_fallback_tool_call(content)
            if fb:
                tool_calls = [{"id": "sub_fb_1", "function": {"name": fb[0], "arguments": json.dumps(fb[1])}}]
        if not tool_calls:
            return content.strip() or "(Subagent returned empty summary.)"

        finish_tc = next((tc for tc in tool_calls if tc["function"]["name"] == "finish_task"), None)
        if finish_tc is not None:
            raw_args = finish_tc["function"].get("arguments", "{}")
            try:
                f_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except Exception:
                f_args = {}
            summary = str(f_args.get("summary") or "").strip() or content.strip()
            return summary or "(Subagent completed.)"

        sub_messages.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
        for tc in tool_calls:
            fn_name = tc["function"]["name"]
            if fn_name not in _SUBAGENT_READ_ONLY_TOOLS:
                res = f"Error: subagent tool '{fn_name}' is not permitted (read-only)."
            else:
                raw_args = tc["function"].get("arguments", "{}")
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    if not isinstance(args, dict):
                        res = f"Error: expected JSON object for {fn_name}."
                    elif tool_registry.get(fn_name) is not None:
                        res = await tool_registry.execute(workspace_path, fn_name, args, project_id, None)
                    else:
                        res = await asyncio.to_thread(execute_tool, workspace_path, fn_name, args, project_id, None)
                except Exception as exc:
                    res = f"Tool error ({fn_name}): {exc}"
            sub_messages.append({
                "role": "tool",
                "tool_call_id": tc.get("id", "sub_call_1"),
                "content": res[:2400],
            })
    return "Subagent reached step limit without finishing."


def _build_user_message_content(
    dynamic_prefix: str,
    user_text: str,
    attachments: list[dict[str, Any]] | None,
) -> str | list[dict[str, Any]]:
    text_parts = [f"{dynamic_prefix}{user_text}"]
    image_parts: list[dict[str, Any]] = []
    for att in attachments or []:
        name = str(att.get("name") or "attachment")
        mime = str(att.get("mime_type") or "")
        text_content = att.get("text_content")
        data_url = att.get("data_url")
        if mime.startswith("image/") and data_url:
            image_parts.append({"type": "image_url", "image_url": {"url": str(data_url)}})
        elif isinstance(text_content, str) and text_content:
            text_parts.append(f"\n[Attached file: {name}]\n{text_content[:8000]}")
    combined_text = "\n".join(text_parts)
    if image_parts:
        return [{"type": "text", "text": combined_text}, *image_parts]
    return combined_text


async def run_agent_turn(
    project_id: int,
    card_id: int | None,
    user_text: str,
    used_skill_ids: list[int] | None = None,
    attachments: list[dict[str, Any]] | None = None,
) -> str:
    from .mcp_client import mcp_manager
    from .permissions import approval_manager, get_tool_tier, requires_approval
    from .rag import search_documents
    from .tool_registry import tool_registry

    route_key = "in_progress" if card_id is not None else "chat"
    target = resolve_llm_target(route_key)
    if not target.ctx_explicit and (target.is_local_default or is_local_url(target.base_url)):
        probed_ctx = await probe_ctx_size(target.base_url, target.api_key, target.model)
        if probed_ctx:
            target.ctx_size = probed_ctx
    budget = compute_context_budget(target.ctx_size)

    with get_conn() as conn:
        proj = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not proj:
            raise ValueError(f"Project {project_id} not found")
        project_name = proj["name"]
        project_path = Path(proj["path"])
        workspace_type = proj["workspace_type"] if "workspace_type" in proj.keys() else "git"

        history_rows = conn.execute(
            """
            SELECT role, content FROM messages
            WHERE project_id = ? AND (card_id IS ? OR card_id = ?)
            ORDER BY id DESC LIMIT ?
            """,
            (project_id, card_id, card_id, budget.history_limit),
        ).fetchall()

    workspace_path = resolve_card_workspace(project_id, card_id)
    att_meta = None
    if attachments:
        att_meta = json.dumps([
            {
                "name": str(a.get("name") or "file"),
                "mime_type": str(a.get("mime_type") or ""),
                **({"data_url": a["data_url"]} if str(a.get("mime_type") or "").startswith("image/") and a.get("data_url") else {}),
                **({"preview": str(a["text_content"])[:200]} if a.get("text_content") else {}),
            }
            for a in attachments
        ])
    user_msg = _save_message(project_id, card_id, "user", user_text, attachments_json=att_meta)
    await emit({"type": "message", "data": user_msg})

    ctx = await asyncio.to_thread(
        retrieve_context, project_id, user_text, max_chars=budget.memory_max_chars
    )
    if used_skill_ids is not None:
        for s in ctx["skills"]:
            if s["id"] not in used_skill_ids:
                used_skill_ids.append(s["id"])

    rag_hits: list[dict[str, Any]] = []
    try:
        rag_hits = await search_documents(project_id, user_text, limit=3)
    except Exception:
        rag_hits = []

    from .knowledge import get_project_brief
    brief = await asyncio.to_thread(get_project_brief, project_id, budget.brief_max_chars)
    system_prompt = _build_static_system_prompt(project_name, str(project_path), workspace_type=workspace_type)
    dynamic_prefix = _format_dynamic_context(ctx, rag_hits=rag_hits)
    if brief:
        dynamic_prefix = f"Project Brief:\n{brief}\n\n{dynamic_prefix}"

    llm_messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    for r in reversed(history_rows):
        if r["role"] in ("user", "assistant"):
            llm_messages.append({"role": r["role"], "content": r["content"]})
    llm_messages.append({"role": "user", "content": _build_user_message_content(dynamic_prefix, user_text, attachments)})

    tools = tool_registry.list_definitions(workspace_type)
    try:
        mcp_tools = await mcp_manager.list_all_tools()
        if mcp_tools:
            tools = [*tools, *mcp_tools]
    except Exception:
        pass

    final_reply = ""
    transcript_parts = [f"User: {user_text}"]

    await acquire_agent_busy(project_id, card_id)

    prio = Priority.HIGH if card_id is None else Priority.NORMAL
    max_steps = settings.max_agent_steps
    custom_tiers = tool_registry.tier_map()
    is_interactive = card_id is None

    async def _on_token(delta: str) -> None:
        await emit({"type": "token", "data": {"project_id": project_id, "card_id": card_id, "delta": delta}})

    try:
        for step_idx in range(max_steps):
            remaining = max_steps - step_idx
            if remaining == 3 and max_steps >= 6:
                llm_messages.append({
                    "role": "user",
                    "content": (
                        "[Budget Warning] You have 3 tool-call steps remaining in this turn. "
                        "Prioritize applying your file edits now or wrapping up."
                    ),
                })
            resp = await chat_completion(
                llm_messages,
                tools=tools,
                priority=prio,
                on_token=_on_token,
                route_key="in_progress" if card_id is not None else "chat",
            )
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
                args_error: str | None = None
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    if not isinstance(args, dict):
                        args_error = f"Error: malformed JSON arguments for {fn_name} (expected JSON object, got {type(args).__name__}). Please retry with valid JSON."
                except Exception as exc:
                    args_error = f"Error: malformed JSON arguments for {fn_name}: {exc}. Please retry with valid JSON."
                    args = {}

                if args_error is not None:
                    result = args_error
                elif requires_approval(fn_name, is_interactive=is_interactive, custom_tiers=custom_tiers):
                    tier = get_tool_tier(fn_name, custom_tiers)
                    approved = await approval_manager.request_approval(
                        fn_name,
                        args,
                        tier,
                        broadcaster=emit,
                        context={"project_id": project_id, "card_id": card_id},
                    )
                    if not approved:
                        result = f"Tool execution denied by user or timed out: {fn_name}"
                    else:
                        result = await _dispatch_agent_tool(
                            workspace_path, fn_name, args, project_id, card_id, workspace_type
                        )
                else:
                    result = await _dispatch_agent_tool(
                        workspace_path, fn_name, args, project_id, card_id, workspace_type
                    )

                tool_msg = _save_message(project_id, card_id, "tool", f"[{fn_name}] {result[:1500]}")
                await emit({"type": "message", "data": tool_msg})
                if fn_name == "send_inbox_report":
                    await emit({"type": "inbox_updated", "data": {"project_id": project_id, "card_id": card_id}})
                transcript_parts.append(f"Tool {fn_name}({args}): {result[:500]}")

                llm_messages.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", "call_1"),
                    "content": result[:budget.tool_output_chars],
                })
        else:
            final_reply = "Reached maximum agent steps for this turn."
            msg = _save_message(project_id, card_id, "assistant", final_reply)
            await emit({"type": "message", "data": msg})
    except asyncio.CancelledError:
        cancel_msg = _save_message(project_id, card_id, "assistant", "(Turn cancelled by user)")
        await emit({"type": "message", "data": cancel_msg})
        raise
    finally:
        await release_agent_busy(project_id, card_id)

    return "\n".join(transcript_parts)


async def _dispatch_agent_tool(
    workspace_path: Path,
    fn_name: str,
    args: dict[str, Any],
    project_id: int,
    card_id: int | None,
    workspace_type: str,
) -> str:
    """Dispatch tool calls preserving app.agent.execute_tool patching compatibility for built-ins."""
    from .mcp_client import mcp_manager
    from .tool_registry import tool_registry

    if fn_name == "spawn_subagent":
        return await _run_subagent(
            project_id=project_id,
            workspace_path=workspace_path,
            task=str(args.get("task") or ""),
            workspace_type=workspace_type,
        )
    if mcp_manager.has_tool(fn_name):
        return await mcp_manager.call_tool(fn_name, args)
    if tool_registry.get(fn_name) is not None:
        return await tool_registry.execute(workspace_path, fn_name, args, project_id, card_id)
    return await asyncio.to_thread(execute_tool, workspace_path, fn_name, args, project_id, card_id)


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


def _detect_automated_checks(repo_path: str) -> list[tuple[str, str, str]]:
    """Return list of (name, command, cwd) for auto-detected repo checks."""
    checks: list[tuple[str, str, str]] = []
    root = Path(repo_path)
    if not root.exists():
        return checks

    # Python / pytest detection (root or backend/)
    for rel in ("", "backend"):
        base = root / rel if rel else root
        if (base / "pytest.ini").exists() or (base / "pyproject.toml").exists() or (base / "tests").is_dir():
            if (base / "requirements.txt").exists() or (base / "pyproject.toml").exists():
                label = f"pytest ({rel})" if rel else "pytest"
                checks.append((label, "PYTHONPATH=. pytest -q", str(base)))

    # Node / TypeScript detection (root or frontend/)
    for rel in ("", "frontend"):
        base = root / rel if rel else root
        pkg_file = base / "package.json"
        if pkg_file.exists():
            try:
                pkg = json.loads(pkg_file.read_text(encoding="utf-8"))
                scripts = pkg.get("scripts") or {}
                prefix = f"{rel} " if rel else ""
                if "test" in scripts and (base / "node_modules").is_dir():
                    test_cmd = "npm test -- --run" if "vitest" in str(scripts["test"]) else "npm test"
                    checks.append((f"{prefix}test", test_cmd, str(base)))
                if "lint" in scripts and (base / "node_modules").is_dir():
                    checks.append((f"{prefix}lint", "npm run lint", str(base)))
                if (base / "tsconfig.json").exists() and (base / "node_modules").is_dir():
                    checks.append((f"{prefix}typecheck", "npx tsc --noEmit", str(base)))
            except Exception:
                pass
    return checks


def _run_automated_checks(repo_path: str) -> list[dict[str, Any]]:
    import subprocess

    detected = _detect_automated_checks(repo_path)
    results: list[dict[str, Any]] = []
    for name, cmd, cwd in detected:
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=120,
            )
            output = (proc.stdout + "\n" + proc.stderr).strip()[-3000:]
            results.append({
                "name": name,
                "command": cmd,
                "passed": proc.returncode == 0,
                "output": output,
            })
        except subprocess.TimeoutExpired:
            results.append({
                "name": name,
                "command": cmd,
                "passed": False,
                "output": "Timed out after 120s",
            })
        except Exception as exc:
            results.append({
                "name": name,
                "command": cmd,
                "passed": False,
                "output": str(exc),
            })
    return results


def _scan_diff_for_stubs(diff_text: str) -> dict[str, Any]:
    """Deterministically scan added lines in a git diff for stubs/incomplete code."""
    from .tools import scan_stubs_in_text

    current_file = ""
    added_lines: list[tuple[str, str]] = []
    for line in (diff_text or "").splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:]
        elif line.startswith("+") and not line.startswith("+++"):
            added_lines.append((current_file, line[1:]))

    hits: list[str] = []
    by_file: dict[str, list[str]] = {}
    for fname, content in added_lines:
        by_file.setdefault(fname, []).append(content)
    for fname, lines in by_file.items():
        hits.extend(scan_stubs_in_text("\n".join(lines), fname))

    return {
        "name": "Stub & Incomplete Code Scan",
        "command": "deterministic-diff-stub-scan",
        "passed": len(hits) == 0,
        "output": "No stubs or placeholders found." if not hits else "\n".join(hits[:20]),
    }


class _ReviewParseError(ValueError):
    """Structured parse failure carrying response diagnostics for logging and reporting."""

    def __init__(self, detail: str, content: str, reasoning: str, finish_reason: str | None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.content = content
        self.reasoning = reasoning
        self.finish_reason = finish_reason


def _coerce_passed(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        lowered = val.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    raise ValueError(f"Invalid 'passed' value: {val!r}")


def _is_coercible_review_payload(obj: Any) -> bool:
    if not isinstance(obj, dict) or "passed" not in obj:
        return False
    try:
        _coerce_passed(obj.get("passed"))
    except ValueError:
        return False
    return True


def _is_strict_review_payload(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and isinstance(obj.get("passed"), bool)
        and isinstance(obj.get("summary"), str)
        and isinstance(obj.get("issues"), list)
    )


def _normalize_review_payload(parsed: dict[str, Any]) -> dict[str, Any]:
    raw_issues = parsed.get("issues")
    issues = [str(i) for i in raw_issues] if isinstance(raw_issues, list) else []
    return {
        "passed": _coerce_passed(parsed.get("passed")),
        "summary": str(parsed.get("summary") or ""),
        "issues": issues,
        "review_error": False,
    }


def _parse_review_response(resp: dict[str, Any] | None) -> dict[str, Any]:
    content = extract_message_content(resp)
    reasoning = extract_reasoning_content(resp)
    finish_reason = extract_finish_reason(resp)

    if content.strip():
        try:
            parsed = extract_json_value(
                content,
                expected_type=dict,
                required_keys=("passed",),
                validator=_is_coercible_review_payload,
            )
            return _normalize_review_payload(parsed)
        except ValueError:
            pass

    if finish_reason != "length" and reasoning.strip():
        try:
            parsed = extract_json_value(
                reasoning,
                expected_type=dict,
                validator=_is_strict_review_payload,
            )
            return _normalize_review_payload(parsed)
        except ValueError:
            pass

    if not content.strip():
        detail = (
            f"LLM returned empty content (finish_reason={finish_reason or 'unknown'}, "
            f"reasoning_chars={len(reasoning)})"
        )
    else:
        preview = " ".join(content.strip()[:120].split())
        detail = (
            f"LLM returned non-JSON output (finish_reason={finish_reason or 'unknown'}, "
            f"preview={preview!r})"
        )
    raise _ReviewParseError(detail, content, reasoning, finish_reason)


async def _run_fresh_llm_review(
    title: str,
    desc: str,
    diff_text: str,
    check_results: list[dict[str, Any]],
    *, shipping: bool = False,
) -> dict[str, Any]:
    """Run a fresh-context LLM review using the 'reviewing' route key."""
    checks_summary = "\n".join(
        f"- {c['name']} (`{c['command']}`): {'PASS' if c['passed'] else 'FAIL'}\n  Output tail: {c['output'][-400:]}"
        for c in check_results
    ) or "(no automated checks configured/detected)"
    checks_summary = checks_summary[:2500]
    checks_passed = all(c.get("passed", False) for c in check_results) if check_results else True

    target_label = "unknown"
    target_model = "unknown"
    try:
        target = resolve_llm_target("reviewing")
        target_label = target.provider_name or target.base_url
        target_model = target.model
    except Exception:
        pass

    review_system = (
        "You are an independent code reviewer evaluating a completed task before human review. "
        "Respond ONLY with a single valid JSON object matching "
        '{"passed": true/false, "summary": "brief 1-2 sentence summary", "issues": ["issue 1", ...]}. '
        "Do not include prose, explanations, or markdown code fences outside the JSON object."
    )

    if shipping:
        review_system += (
            " For Shipping, report only unresolved actionable issues in the current diff. "
            "Omit already fixed findings. A passing verdict requires an empty issues list."
        )

    def _build_review_user_prompt(diff_limit: int) -> str:
        return (
            f"Task: {title}\n"
            f"Requirements:\n{desc[:2000]}\n\n"
            f"Automated Check Results:\n{checks_summary}\n\n"
            f"Git Diff:\n{diff_text[:diff_limit] if diff_text else '(no diff)'}\n\n"
            "Evaluate:\n"
            "1. Consistency with codebase patterns and conventions\n"
            "2. Correctness, edge cases, and error handling\n"
            "3. Adherence to original task requirements/acceptance criteria\n"
            "4. Security and performance anti-patterns\n"
            "5. Completeness (no stubbed-out functions, TODOs, or placeholders)\n\n"
            'Respond ONLY with valid JSON: {"passed": true/false, "summary": "brief 1-2 sentence summary", "issues": ["issue 1", ...]}'
        )

    last_error_detail = "unknown error"
    seed_text = ""

    # Attempt 1: full fresh review
    try:
        resp = await chat_completion(
            messages=[
                {"role": "system", "content": review_system},
                {"role": "user", "content": _build_review_user_prompt(8000)},
            ],
            temperature=0.0,
            max_tokens=3072,
            route_key="reviewing",
            priority=Priority.HIGH,
        )
        if shipping:
            verdict = json.loads(extract_message_content(resp))
            if not _is_strict_review_payload(verdict) or not all(
                isinstance(issue, str) and issue.strip() for issue in verdict["issues"]
            ):
                raise ValueError("Invalid Shipping review verdict")
            return _normalize_review_payload(verdict)
        return _parse_review_response(resp)
    except _ReviewParseError as exc:
        last_error_detail = exc.detail
        seed_text = exc.content.strip() or exc.reasoning.strip()
        logger.warning(
            "Fresh LLM review parse failed (provider=%s model=%s attempt=1/2 finish_reason=%s "
            "content_len=%d content_preview=%r reasoning_len=%d reasoning_preview=%r detail=%s)",
            target_label,
            target_model,
            exc.finish_reason or "unknown",
            len(exc.content),
            exc.content[:200],
            len(exc.reasoning),
            exc.reasoning[:200],
            exc.detail,
        )
    except Exception as exc:
        last_error_detail = str(exc)
        seed_text = ""
        logger.warning(
            "Fresh LLM review request failed (provider=%s model=%s attempt=1/2 error=%s)",
            target_label,
            target_model,
            exc,
        )

    if shipping:
        # Never convert malformed notes or reasoning into approval.
        return {"passed": False, "summary": last_error_detail, "issues": [], "review_error": True}

    # Attempt 2: compact JSON repair pass if Attempt 1 yielded text/reasoning, else tighter fresh retry
    try:
        if seed_text:
            repair_system = (
                "Convert the provided code review notes into ONLY a single valid JSON object matching "
                '{"passed": true/false, "summary": "brief 1-2 sentence summary", "issues": ["issue 1", ...]}. '
                'If the notes are incomplete, cut off, or inconclusive, set "passed": false and add an issue '
                "explaining what needs re-checking. Do not include markdown or extra commentary."
            )
            repair_user = (
                f"Task: {title}\n"
                f"Automated checks passed: {checks_passed}\n\n"
                f"Review notes to convert:\n{seed_text[-4000:]}"
            )
            resp2 = await chat_completion(
                messages=[
                    {"role": "system", "content": repair_system},
                    {"role": "user", "content": repair_user},
                ],
                temperature=0.0,
                max_tokens=2048,
                route_key="reviewing",
                priority=Priority.HIGH,
            )
        else:
            resp2 = await chat_completion(
                messages=[
                    {"role": "system", "content": review_system},
                    {"role": "user", "content": _build_review_user_prompt(4000)},
                ],
                temperature=0.0,
                max_tokens=3072,
                route_key="reviewing",
                priority=Priority.HIGH,
            )
        return _parse_review_response(resp2)
    except _ReviewParseError as exc:
        last_error_detail = exc.detail
        logger.warning(
            "Fresh LLM review parse failed (provider=%s model=%s attempt=2/2 finish_reason=%s "
            "content_len=%d content_preview=%r reasoning_len=%d reasoning_preview=%r detail=%s)",
            target_label,
            target_model,
            exc.finish_reason or "unknown",
            len(exc.content),
            exc.content[:200],
            len(exc.reasoning),
            exc.reasoning[:200],
            exc.detail,
        )
    except Exception as exc:
        last_error_detail = str(exc)
        logger.warning(
            "Fresh LLM review request failed (provider=%s model=%s attempt=2/2 error=%s)",
            target_label,
            target_model,
            exc,
        )

    return {
        "passed": False,
        "summary": f"Fresh-context review failed/unavailable ({last_error_detail}); flagged for re-check.",
        "issues": [f"Fresh-context LLM review error: {last_error_detail}"],
        "review_error": True,
    }


async def execute_kanban_card(card: Any) -> None:
    card_id = card["id"]
    project_id = card["project_id"]
    parent_card_id = card["parent_card_id"]
    now = utc_now()
    with get_conn() as conn:
        current = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not current or current["status"] not in ("ready", "in_progress"):
            logger.warning(
                "Skipping execution for card #%s: status is %r (expected 'ready' or 'in_progress')",
                card_id,
                current["status"] if current else None,
            )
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

    def _get_head_sha(path: str) -> str | None:
        import subprocess
        try:
            res = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=path, capture_output=True, text=True, timeout=10,
            )
            return res.stdout.strip() if res.returncode == 0 else None
        except Exception:
            return None

    workspace_type = get_project_workspace_type(project_id)
    is_general = workspace_type == "general"

    # Provision (or reuse) the top-level parent's Git branch (or return project folder for general workspaces)
    repo_path = await asyncio.to_thread(ensure_parent_branch, card_id)
    before_head = None if is_general else await asyncio.to_thread(_get_head_sha, repo_path)
    await emit({"type": "card_updated", "data": {"id": card_id, "status": "in_progress"}})

    desc = card["description"] or "No extra details."
    preflight_ctx = ""
    target_files: list[str] = []
    m_files = re.search(r"Target files:\s*(.+)", desc)
    if m_files and m_files.group(1).strip() != "auto":
        target_files = [x.strip() for x in m_files.group(1).split(",") if x.strip()][:5]
        workspace_path = await asyncio.to_thread(resolve_card_workspace, project_id, card_id)
        snippets = []
        for rel in target_files[:3]:
            file_content = await asyncio.to_thread(
                execute_tool, workspace_path, "read_file", {"path": rel, "start_line": 1, "end_line": 180}
            )
            snippets.append(f"--- {rel} ---\n{file_content}")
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
    retriage_feedback = (card.get("retriage_feedback") if isinstance(card, dict) else (card["retriage_feedback"] if "retriage_feedback" in card.keys() else "")) or ""
    retriage_ctx = ""
    if retriage_feedback.strip():
        retriage_ctx = (
            "\n\nUser Re-triage Feedback (WHY a previous attempt was sent back — make sure your implementation addresses this):\n"
            f"{retriage_feedback.strip()}"
        )
    if len(target_files) >= 2 and not prior:
        from .worker import update_current_job_label

        transcript_parts: list[str] = []
        total_steps = len(target_files)
        for idx, tf in enumerate(target_files, start=1):
            await update_current_job_label(card_id, f"Micro-step {idx}/{total_steps}: {tf}")
            step_prompt = (
                f"Execute Kanban task (Micro-step {idx}/{total_steps}): {card['title']}\n\n"
                f"Focus ONLY on implementing/updating `{tf}` for this micro-step, then verify it.\n"
                f"Overall Details:\n{desc}{retriage_ctx}{preflight_ctx}"
            )
            part = await run_agent_turn(project_id, card_id, step_prompt, used_skill_ids=used_skills)
            transcript_parts.append(part)
        transcript = "\n".join(transcript_parts)
    else:
        prompt = f"Execute Kanban task: {card['title']}\n\nDetails:\n{desc}{retriage_ctx}{preflight_ctx}{resume_ctx}"
        transcript = await run_agent_turn(project_id, card_id, prompt, used_skill_ids=used_skills)

    max_review_passes = 0 if is_general else max(0, settings.execution_review_passes)
    if max_review_passes > 0:
        from .worker import update_current_job_label

        def _get_worktree_diff(path: str) -> tuple[str, str]:
            import subprocess
            from .git_ops import _git_env

            env = _git_env()
            timeout = settings.git_command_timeout
            st = subprocess.run(
                ["git", "status", "--porcelain"], cwd=path, env=env, capture_output=True, text=True, timeout=timeout
            )
            df = subprocess.run(
                ["git", "diff", "HEAD"], cwd=path, env=env, capture_output=True, text=True, timeout=timeout
            )
            status_out = st.stdout.strip()
            diff_out = df.stdout.strip()
            if not diff_out:
                diff_out = subprocess.run(
                    ["git", "diff"], cwd=path, env=env, capture_output=True, text=True, timeout=timeout
                ).stdout.strip()
            return status_out, diff_out

        for pass_idx in range(1, max_review_passes + 1):
            before_status, before_diff = await asyncio.to_thread(_get_worktree_diff, repo_path)
            await update_current_job_label(card_id, f"Execution (Review {pass_idx}/{max_review_passes})")
            r_msg = _save_message(
                project_id, card_id, "tool",
                f"[self-review {pass_idx}/{max_review_passes}] Reviewing changes against ticket requirements..."
            )
            await emit({"type": "message", "data": r_msg})

            diff_section = before_diff[:6000] if before_diff else "(no tracked diff)"
            if before_status:
                diff_section = f"Git status:\n{before_status[:1500]}\n\nGit diff:\n{diff_section}"
            else:
                diff_section = "(no uncommitted changes in worktree yet)"

            review_prompt = (
                f"Self-review pass {pass_idx}/{max_review_passes} for Kanban task: {card['title']}\n\n"
                f"Ticket details:\n{desc}\n\n"
                f"Current worktree changes:\n{diff_section}\n\n"
                "Critically review the implementation against the ticket requirements. "
                "Check for bugs, edge cases, missing requirements, or code quality issues. "
                "If you find any issues, fix them directly using your file editing tools. "
                "If everything is complete and looks good with no changes needed, reply with LGTM and make no edits."
            )
            review_transcript = await run_agent_turn(project_id, card_id, review_prompt, used_skill_ids=used_skills)
            transcript += "\n" + review_transcript

            after_status, after_diff = await asyncio.to_thread(_get_worktree_diff, repo_path)
            if (after_status, after_diff) == (before_status, before_diff):
                break

        # Dedicated Codebase Consistency review pass
        cons_status, cons_diff = await asyncio.to_thread(_get_worktree_diff, repo_path)
        if cons_status or cons_diff:
            await update_current_job_label(card_id, "Execution (Codebase Consistency Review)")
            c_msg = _save_message(
                project_id, card_id, "tool",
                "[codebase-consistency-review] Checking changes against existing patterns, imports, types, and conventions..."
            )
            await emit({"type": "message", "data": c_msg})

            cons_diff_section = cons_diff[:6000] if cons_diff else "(no tracked diff)"
            if cons_status:
                cons_diff_section = f"Git status:\n{cons_status[:1500]}\n\nGit diff:\n{cons_diff_section}"

            consistency_prompt = (
                f"Codebase Consistency Review for Kanban task: {card['title']}\n\n"
                f"Current worktree changes:\n{cons_diff_section}\n\n"
                "Double-check that the solution is consistent with the reality of the codebase:\n"
                "1. Verify all imports, symbol names, function signatures, and types match actual definitions in the repo.\n"
                "2. Check that error handling, naming, logging, and architectural patterns match surrounding code.\n"
                "3. Ensure no stale references, unused imports, or unintended side effects remain.\n"
                "Use your read/search tools to verify against the codebase if needed, and fix any inconsistencies directly. "
                "If everything is consistent with the codebase, reply with LGTM and make no edits."
            )
            cons_transcript = await run_agent_turn(project_id, card_id, consistency_prompt, used_skill_ids=used_skills)
            transcript += "\n" + cons_transcript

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
            if not verify_passed:
                try:  # learn from failures only when verification remains broken
                    paths = extract_existing_paths(first_fail or "", repo_path)
                    add_memory(project_id, f"Verify `{verify_cmd}` failed and was NOT fixed on retry while doing '{card['title']}'. "
                               f"Output tail: {(first_fail or '')[-300:]}", "verify,failure,gotcha", card_id, paths, repo_path)
                except Exception:
                    pass

    # Final pre-review gate: automated checks + stub scan + fresh-context LLM review (Git workspaces only)
    if not is_general:
        max_gate_retries = 5
        last_failure_sig = ""
        identical_failure_count = 0
        for gate_attempt in range(1, max_gate_retries + 2):
            from .worker import is_execution_enabled, update_current_job_label

            # Respect user pause / status change between gate iterations
            with get_conn() as conn:
                card_row = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
            if not is_execution_enabled() or (card_row and card_row["status"] != "in_progress"):
                break

            await update_current_job_label(card_id, f"Execution (Pre-Review Gate {gate_attempt}/{max_gate_retries + 1})")
            check_results = await asyncio.to_thread(_run_automated_checks, repo_path)

            gate_diff = await asyncio.to_thread(get_git_diff, repo_path, "HEAD")
            stub_check = _scan_diff_for_stubs(gate_diff)
            check_results.append(stub_check)
            checks_passed = all(c["passed"] for c in check_results)

            llm_review = await _run_fresh_llm_review(card["title"], desc, gate_diff, check_results)
            review_errored = bool(llm_review.get("review_error"))
            gate_passed = checks_passed and llm_review["passed"] and not review_errored

            pre_review_report = {
                "passed": gate_passed,
                "attempts": gate_attempt,
                "checks": check_results,
                "llm_review": llm_review,
                "updated_at": utc_now(),
            }
            with get_conn() as conn:
                conn.execute(
                    "UPDATE cards SET pre_review_report_json = ? WHERE id = ?",
                    (json.dumps(pre_review_report), card_id),
                )

            gate_status = "PASS" if gate_passed else "FAIL"
            g_msg = _save_message(
                project_id,
                card_id,
                "tool",
                f"[pre-review gate {gate_attempt}/{max_gate_retries + 1}: {gate_status}] {llm_review.get('summary', '')}",
            )
            await emit({"type": "message", "data": g_msg})

            if gate_passed or gate_attempt > max_gate_retries:
                break
            if checks_passed and review_errored:
                logger.warning(
                    "Stopping pre-review gate for card #%s after reviewer error without invoking coding agent: %s",
                    card_id,
                    llm_review.get("summary") or "LLM review unavailable",
                )
                break

            code_review_issues = [] if review_errored else (llm_review.get("issues") or [])

            # Anti-spinning: detect repeated identical failures
            failure_sig = "|".join(
                f"{c['name']}:{c['output'][-200:]}" for c in check_results if not c["passed"]
            ) + "|" + "|".join(code_review_issues)
            if failure_sig == last_failure_sig:
                identical_failure_count += 1
            else:
                last_failure_sig = failure_sig
                identical_failure_count = 1

            failed_checks_txt = "\n".join(
                f"- {c['name']} (`{c['command']}`):\n{c['output'][-800:]}"
                for c in check_results
                if not c["passed"]
            )
            issues_txt = "\n".join(f"- {i}" for i in code_review_issues)

            if identical_failure_count >= 3:
                await asyncio.sleep(2)
                fix_instructions = (
                    f"ROOT-CAUSE RE-APPROACH (identical failure repeated {identical_failure_count} times):\n"
                    "Stop repeating the same edit. Step back, re-read the failing files and tests from scratch, "
                    "identify the underlying root cause, and try a fundamentally different fix.\n\n"
                    + (f"Failed Automated Checks:\n{failed_checks_txt}\n\n" if failed_checks_txt else "")
                    + (f"Code Review Issues:\n{issues_txt}\n\n" if issues_txt else "")
                )
            else:
                fix_instructions = (
                    f"Pre-review gate failed (attempt {gate_attempt}/{max_gate_retries + 1}). "
                    "Please fix the following issues before this task can move to Reviewing:\n\n"
                    + (f"Failed Automated Checks:\n{failed_checks_txt}\n\n" if failed_checks_txt else "")
                    + (f"Code Review Issues:\n{issues_txt}\n\n" if issues_txt else "")
                    + "Fix all reported issues and verify your changes."
                )
            gate_fix_transcript = await run_agent_turn(project_id, card_id, fix_instructions, used_skill_ids=used_skills)
            transcript += "\n" + gate_fix_transcript

    # Auto-commit completed subtask changes onto the parent worktree branch (Git workspaces only)
    commit_sha = None if is_general else await asyncio.to_thread(auto_commit_subtask, card_id, card["title"])
    if commit_sha:
        c_msg = _save_message(project_id, card_id, "tool", f"[git worktree commit] {commit_sha} — task(#{card_id}): {card['title']}")
        await emit({"type": "message", "data": c_msg})

    def _detect_no_change_failure(full_transcript: str, did_verify_pass: bool) -> tuple[bool, str | None]:
        if "Reached maximum agent steps for this turn." in full_transcript:
            return True, "Execution hit the step budget limit without modifying any files"
        if not did_verify_pass:
            return True, "Deterministic verification failed without modifying any files"
        last_asst = next(
            (line.removeprefix("Assistant: ") for line in reversed(full_transcript.splitlines()) if line.startswith("Assistant: ")),
            "",
        ).lower()
        blocker_markers = ("blocked", "cannot complete", "unable to complete", "failed to", "blocker:")
        if last_asst and "lgtm" not in last_asst and any(m in last_asst for m in blocker_markers):
            return True, "Agent reported a blocker or failure without modifying any files"
        return False, None

    after_head = None if is_general else await asyncio.to_thread(_get_head_sha, repo_path)
    made_changes = is_general or bool(commit_sha) or (
        before_head is not None and after_head is not None and after_head != before_head
    )
    if is_general:
        is_failure, failure_reason = _detect_no_change_failure(transcript, verify_passed)
        if is_failure:
            made_changes = False
    if not made_changes:
        is_failure, failure_reason = _detect_no_change_failure(transcript, verify_passed)
        if is_failure:
            requeue_now = utc_now()
            with get_conn() as conn:
                cur = conn.execute(
                    "UPDATE cards SET status = 'on_deck', updated_at = ? WHERE id = ? AND status = 'in_progress'",
                    (requeue_now, card_id),
                )
                moved = cur.rowcount > 0
            if moved:
                noop_msg = _save_message(
                    project_id, card_id, "tool",
                    f"[no changes] {failure_reason}; returning ticket to On Deck.",
                )
                await emit({"type": "message", "data": noop_msg})
                await emit({"type": "card_updated", "data": {"id": card_id, "status": "on_deck"}})
                blocker_item = create_inbox_item(
                    project_id,
                    card_id,
                    "blocker",
                    f"Blocked (No Changes): {card['title']}",
                    f"Ticket #{card_id} ({card['title']}) was returned to On Deck.\n\nReason: {failure_reason}.",
                )
                await emit({"type": "inbox_updated", "data": blocker_item})
            return

    disabled = record_skill_outcome(used_skills, passed=verify_passed)
    if disabled:
        await emit({"type": "learning_saved", "data": {"disabled_skills": disabled}})

    learned = await reflect_and_learn(project_id, card_id, card["title"], transcript)
    if learned:
        await emit({"type": "learning_saved", "data": learned})

    finish_now = utc_now()
    parent_advanced = False
    parent_title = ""
    with get_conn() as conn:
        conn.execute(
            "UPDATE cards SET status = 'reviewing', updated_at = ? WHERE id = ? AND status = 'in_progress'",
            (finish_now, card_id),
        )
        if parent_card_id is not None:
            siblings = conn.execute(
                "SELECT status FROM cards WHERE parent_card_id = ?",
                (parent_card_id,),
            ).fetchall()
            if siblings and all(s["status"] in SIBLING_READY_STATUSES for s in siblings):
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


async def _resolve_merge_conflicts_with_agent(
    repo_path: Path,
    card_id: int,
    branch_name: str,
    upstream_ref: str,
    conflicts: list[str],
) -> None:
    """Use the LLM agent with workspace tools to resolve git merge conflicts and commit."""
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                "You are a senior software engineer resolving git merge conflicts. "
                "Inspect the conflicted files, resolve all conflict markers (<<<<<<<, =======, >>>>>>>) cleanly, "
                "stage the resolved files with `git add`, and complete the merge commit with `git commit --no-edit`."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Branch '{branch_name}' is merging '{upstream_ref}' and hit merge conflicts in:\n"
                + "\n".join(f"- {f}" for f in conflicts)
                + "\n\nPlease resolve all conflicts, stage the files, and commit the merge."
            ),
        },
    ]

    for _ in range(12):
        resp = await chat_completion(
            messages=messages,
            tools=TOOL_DEFINITIONS,
            priority=Priority.NORMAL,
            route_key="reviewing",
        )
        msg = resp["choices"][0]["message"]
        messages.append(msg)
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            break
        for tc in tool_calls:
            fn_name = tc["function"]["name"]
            try:
                fn_args = json.loads(tc["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                fn_args = {}
            result = await asyncio.to_thread(execute_tool, repo_path, fn_name, fn_args)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": result if isinstance(result, str) else json.dumps(result),
                }
            )
        await emit({"type": "agent_step", "data": {"card_id": card_id, "message": f"Resolving merge conflicts ({len(conflicts)} file(s))"}})


class _FinalizeReviewFailure(RuntimeError):
    """Final review, check, or conflict failure that routes the card to reviewing."""


class _FinalizeRetryableError(RuntimeError):
    """Non-code finalization error that returns the card to done."""


def _card_tree_has_recorded_commits(root_card_id: int) -> bool:
    """Return True if the root card or any of its subtasks has a recorded commit_sha."""
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM cards
            WHERE (id = ? OR parent_card_id = ?)
              AND commit_sha IS NOT NULL
              AND TRIM(commit_sha) != ''
            LIMIT 1
            """,
            (root_card_id, root_card_id),
        ).fetchone()
    return row is not None


def _build_parent_review_description(card_id: int, base_desc: str) -> str:
    """Include non-archived subtask titles/statuses in a parent card's final review context."""
    with get_conn() as conn:
        children = conn.execute(
            "SELECT id, title, status FROM cards WHERE parent_card_id = ? AND archived = 0 ORDER BY id ASC",
            (card_id,),
        ).fetchall()
    if not children:
        return base_desc
    parent_part = (base_desc or "").strip()[:1300].rstrip()
    header = "Subtasks:\n"
    budget = max(300, 1950 - (len(parent_part) + 2 if parent_part else 0) - len(header))
    kept: list[str] = []
    used = 0
    for idx, c in enumerate(children):
        line = f"- #{c['id']} [{c['status']}] {c['title']}"
        cost = len(line) + (1 if kept else 0)
        remaining = len(children) - idx
        if kept and used + cost > budget:
            kept.append(f"- ... (+{remaining} more)")
            break
        if not kept and len(line) > budget:
            kept.append(line[: max(10, budget - 3)] + "...")
            if remaining > 1:
                kept.append(f"- ... (+{remaining - 1} more)")
            break
        kept.append(line)
        used += cost
    subtask_block = header + "\n".join(kept)
    if not parent_part:
        return subtask_block
    return f"{parent_part}\n\n{subtask_block}"


async def ship_kanban_card(card: Any) -> None:
    """Checkout card branch, merge upstream (main/master), resolve conflicts, push to origin, and mark done."""
    card = dict(card)
    card_id = card["id"]
    project_id = card["project_id"]

    try:
        if get_project_workspace_type(project_id) == "general":
            now = utc_now()
            ship_comment = "[Ship] Completed general workspace task (no Git push required)."
            with get_conn() as conn:
                conn.execute(
                    "UPDATE cards SET status = 'done', updated_at = ? WHERE id = ? AND status = 'shipping'",
                    (now, card_id),
                )
                child_rows = conn.execute(
                    "SELECT id FROM cards WHERE parent_card_id = ? AND status = 'reviewing'",
                    (card_id,),
                ).fetchall()
                shipped_children = [r["id"] for r in child_rows]
                if shipped_children:
                    conn.execute(
                        "UPDATE cards SET status = 'done', updated_at = ? WHERE parent_card_id = ? AND status = 'reviewing'",
                        (now, card_id),
                    )
                comment_id = conn.execute(
                    "INSERT INTO card_comments (card_id, author, body, created_at) VALUES (?, 'agent', ?, ?)",
                    (card_id, ship_comment, now),
                ).lastrowid
            inbox_item = create_inbox_item(
                project_id, card_id, "report", f"Shipped: {card['title']}", ship_comment
            )
            await emit({"type": "card_updated", "data": {"id": card_id, "status": "done"}})
            for child_id in shipped_children:
                await emit({"type": "card_updated", "data": {"id": child_id, "status": "done"}})
            await emit({"type": "comment_added", "data": {"id": comment_id, "card_id": card_id, "author": "agent", "body": ship_comment, "created_at": now}})
            await emit({"type": "inbox_updated", "data": inbox_item})
            return

        root_info = await asyncio.to_thread(get_root_card, card_id)
        branch_name = root_info.get("branch_name") if root_info else None
        if not root_info or not branch_name:
            raise RuntimeError("Card has no associated git branch to ship.")

        worktree = await asyncio.to_thread(ShippingWorktree, root_info, project_id)
        repo_path = worktree.path
        base_branch = root_info.get("base_branch")
        await emit({"type": "agent_step", "data": {"card_id": card_id, "message": f"Fetching upstream for {branch_name}"}})
        upstream_ref = await asyncio.to_thread(fetch_and_detect_upstream, repo_path, base_branch)
        pre_merge = await asyncio.to_thread(snapshot_branch_merge_state, repo_path, upstream_ref, base_branch)

        await emit({"type": "agent_step", "data": {"card_id": card_id, "message": f"Merging {upstream_ref} into {branch_name}"}})
        conflicts = await asyncio.to_thread(merge_upstream_branch, repo_path, upstream_ref)
        if conflicts:
            await emit({"type": "agent_step", "data": {"card_id": card_id, "message": f"Resolving merge conflicts ({len(conflicts)} file(s))"}})
            await _resolve_merge_conflicts_with_agent(repo_path, card_id, branch_name, upstream_ref, conflicts)
            remaining = await asyncio.to_thread(get_conflicted_files, repo_path)
            if remaining:
                await asyncio.to_thread(abort_merge, repo_path)
                raise RuntimeError(f"Unresolved merge conflicts remain after agent resolution: {', '.join(remaining)}")

        # Pre-push QA loop: automated checks + stub scan + fresh-context LLM review
        upstream_sha = await asyncio.to_thread(worktree.resolve_upstream, upstream_ref)
        reviewed_head = await asyncio.to_thread(worktree.clean_head)
        max_qa_retries = 2
        for qa_attempt in range(1, max_qa_retries + 2):
            await emit({"type": "agent_step", "data": {"card_id": card_id, "message": f"Running pre-push QA ({qa_attempt}/{max_qa_retries + 1})"}})
            await asyncio.to_thread(worktree.clean_head, reviewed_head)
            branch_diff = await asyncio.to_thread(get_git_diff, repo_path, f"{upstream_sha}...{reviewed_head}")
            if not branch_diff:
                if qa_attempt > 1:
                    raise RuntimeError(
                        f"Branch '{branch_name}' has no diff relative to '{upstream_ref}' "
                        "after QA fixes; nothing to review or ship."
                    )
                empty_kind = classify_empty_branch_diff(
                    pre_merge,
                    has_recorded_commits=_card_tree_has_recorded_commits(root_info.get("id") or card_id),
                )
                if empty_kind == "already_merged":
                    raise RuntimeError(
                        f"Branch '{branch_name}' has no diff relative to '{upstream_ref}' "
                        "because its changes are already merged into upstream."
                    )
                raise RuntimeError(
                    f"Branch '{branch_name}' has no committed changes relative to '{upstream_ref}'; "
                    "nothing to review or ship."
                )
            await asyncio.to_thread(worktree.clean_head, reviewed_head)
            check_results = await asyncio.to_thread(_run_automated_checks, repo_path)
            check_results.append(_scan_diff_for_stubs(branch_diff))
            checks_passed = all(c["passed"] for c in check_results)
            await asyncio.to_thread(worktree.clean_head, reviewed_head)
            llm_review = await _run_fresh_llm_review(card.get("title", ""), card.get("description", ""), branch_diff, check_results, shipping=True)
            await asyncio.to_thread(worktree.clean_head, reviewed_head)
            review_errored = bool(llm_review.get("review_error"))
            issues = llm_review.get("issues")
            if (not _is_strict_review_payload(llm_review) or not llm_review["summary"].strip()
                    or not all(isinstance(i, str) and i.strip() for i in issues)
                    or (llm_review["passed"] and issues)):
                review_errored = True
            qa_passed = checks_passed and not review_errored and llm_review["passed"] is True

            qa_report = {
                "passed": qa_passed,
                "attempts": qa_attempt,
                "checks": check_results,
                "llm_review": llm_review,
                "updated_at": utc_now(),
            }
            with get_conn() as conn:
                conn.execute(
                    "UPDATE cards SET pre_review_report_json = ? WHERE id = ?",
                    (json.dumps(qa_report), card_id),
                )

            if qa_passed:
                break
            if checks_passed and review_errored:
                raise RuntimeError(
                    f"Pre-push QA blocked by reviewer error: {llm_review.get('summary') or 'LLM review unavailable'}"
                )
            if checks_passed and not issues:
                raise RuntimeError("Pre-push QA failed without actionable review issues.")
            if qa_attempt > max_qa_retries:
                failed_names = ", ".join(c["name"] for c in check_results if not c["passed"]) or "LLM review"
                raise RuntimeError(f"Pre-push QA failed after {qa_attempt} attempts ({failed_names}).")

            failed_checks_txt = "\n".join(
                f"- {c['name']} (`{c['command']}`):\n{c['output'][-800:]}"
                for c in check_results
                if not c["passed"]
            )
            code_review_issues = [] if review_errored else (llm_review.get("issues") or [])
            issues_txt = "\n".join(f"- {i}" for i in code_review_issues)
            fix_prompt = (
                f"Pre-push QA failed (attempt {qa_attempt}/{max_qa_retries + 1}) before pushing '{branch_name}'.\n"
                "Fix all reported issues:\n\n"
                + (f"Failed Checks:\n{failed_checks_txt}\n\n" if failed_checks_txt else "")
                + (f"Review Issues:\n{issues_txt}\n\n" if issues_txt else "")
            )
            await asyncio.to_thread(worktree.clean_head, reviewed_head)
            await run_agent_turn(project_id, card_id, fix_prompt)
            reviewed_head = await asyncio.to_thread(worktree.persist_repair, reviewed_head, upstream_sha)

        await emit({"type": "agent_step", "data": {"card_id": card_id, "message": f"Pushing current commits from {branch_name} to origin"}})
        await asyncio.to_thread(worktree.clean_head, reviewed_head)
        await asyncio.to_thread(push_branch_to_origin, repo_path, branch_name, revision=reviewed_head)

        now = utc_now()
        shipped_children: list[int] = []
        ship_comment = f"[Ship] Merged '{upstream_ref}' and pushed '{branch_name}' to origin."
        with get_conn() as conn:
            conn.execute(
                "UPDATE cards SET status = 'done', updated_at = ? WHERE id = ? AND status = 'shipping'",
                (now, card_id),
            )
            child_rows = conn.execute(
                "SELECT id FROM cards WHERE parent_card_id = ? AND status = 'reviewing'",
                (card_id,),
            ).fetchall()
            shipped_children = [r["id"] for r in child_rows]
            if shipped_children:
                conn.execute(
                    "UPDATE cards SET status = 'done', updated_at = ? WHERE parent_card_id = ? AND status = 'reviewing'",
                    (now, card_id),
                )
            comment_id = conn.execute(
                "INSERT INTO card_comments (card_id, author, body, created_at) VALUES (?, 'agent', ?, ?)",
                (card_id, ship_comment, now),
            ).lastrowid

        inbox_item = create_inbox_item(
            project_id,
            card_id,
            "report",
            f"Shipped: {card['title']}",
            ship_comment,
        )
        await emit({"type": "card_updated", "data": {"id": card_id, "status": "done"}})
        for child_id in shipped_children:
            await emit({"type": "card_updated", "data": {"id": child_id, "status": "done"}})
        await emit({"type": "comment_added", "data": {"id": comment_id, "card_id": card_id, "author": "agent", "body": ship_comment, "created_at": now}})
        await emit({"type": "inbox_updated", "data": inbox_item})
    except Exception as exc:
        now = utc_now()
        err_comment = f"[Ship Error] {exc}"
        with get_conn() as conn:
            conn.execute(
                "UPDATE cards SET status = 'reviewing', updated_at = ? WHERE id = ? AND status = 'shipping'",
                (now, card_id),
            )
            comment_id = conn.execute(
                "INSERT INTO card_comments (card_id, author, body, created_at) VALUES (?, 'agent', ?, ?)",
                (card_id, err_comment, now),
            ).lastrowid
        await emit({"type": "card_updated", "data": {"id": card_id, "status": "reviewing"}})
        await emit({"type": "comment_added", "data": {"id": comment_id, "card_id": card_id, "author": "agent", "body": err_comment, "created_at": now}})
        raise


async def _fail_invalid_finalize_target(card: dict[str, Any], reason: str) -> None:
    """Return an invalid finalize target (if still ready_to_merge/finalizing) to done and notify."""
    card_id = card["id"]
    project_id = card["project_id"]
    now = utc_now()
    err_comment = f"[Finalize Error] {reason}"
    with get_conn() as conn:
        moved = conn.execute(
            "UPDATE cards SET status = 'done', updated_at = ? WHERE id = ? AND status IN ('ready_to_merge', 'finalizing')",
            (now, card_id),
        ).rowcount
        comment_id = (
            conn.execute(
                "INSERT INTO card_comments (card_id, author, body, created_at) VALUES (?, 'agent', ?, ?)",
                (card_id, err_comment, now),
            ).lastrowid
            if moved
            else None
        )
    if moved:
        inbox_item = create_inbox_item(
            project_id,
            card_id,
            "blocker",
            f"Finalize Failed: {card['title']}",
            reason,
        )
        await emit({"type": "card_updated", "data": {"id": card_id, "status": "done"}})
        await emit({"type": "comment_added", "data": {"id": comment_id, "card_id": card_id, "author": "agent", "body": err_comment, "created_at": now}})
        await emit({"type": "inbox_updated", "data": inbox_item})
    raise _FinalizeRetryableError(reason)


async def finalize_kanban_card(card: Any) -> None:
    """Pull upstream, resolve conflicts, run final review & checks, push, and mark safe_to_merge."""
    card = dict(card)
    card_id = card["id"]
    project_id = card["project_id"]

    # Validate target eligibility before claiming finalizing so invalid cards are never left in-flight
    if card.get("parent_card_id") is not None:
        await _fail_invalid_finalize_target(
            card,
            f"Subtask #{card_id} cannot be finalized directly. "
            f"Run Prepare Merge on parent card #{card['parent_card_id']} instead.",
        )
    if get_project_workspace_type(project_id) == "general":
        await _fail_invalid_finalize_target(
            card,
            "General workspaces do not use Git merge preparation.",
        )
    root_info = await asyncio.to_thread(get_root_card, card_id)
    if not root_info or not root_info.get("branch_name"):
        await _fail_invalid_finalize_target(
            card,
            "Card has no associated git branch to finalize.",
        )

    now = utc_now()
    with get_conn() as conn:
        updated = conn.execute(
            "UPDATE cards SET status = 'finalizing', updated_at = ? WHERE id = ? AND status = 'ready_to_merge'",
            (now, card_id),
        ).rowcount
        if not updated:
            current = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
            current_status = current["status"] if current else None
        else:
            current_status = "finalizing"
    if updated:
        await emit({"type": "card_updated", "data": {"id": card_id, "status": "finalizing"}})
    elif current_status != "finalizing":
        logger.warning(
            "Skipping finalization for card #%s: status is %r (expected 'ready_to_merge' or 'finalizing')",
            card_id,
            current_status,
        )
        return

    try:
        repo_path = await asyncio.to_thread(ensure_existing_branch_worktree, card_id)
        root_info = await asyncio.to_thread(get_root_card, card_id) or root_info
        branch_name = root_info["branch_name"]
        base_branch = root_info.get("base_branch")

        await emit({"type": "agent_step", "data": {"card_id": card_id, "message": f"Fetching upstream for {branch_name}"}})
        upstream_ref = await asyncio.to_thread(fetch_and_detect_upstream, repo_path, base_branch)
        pre_merge = await asyncio.to_thread(snapshot_branch_merge_state, repo_path, upstream_ref, base_branch)

        await emit({"type": "agent_step", "data": {"card_id": card_id, "message": f"Merging {upstream_ref} into {branch_name}"}})
        conflicts = await asyncio.to_thread(merge_upstream_branch, repo_path, upstream_ref)
        if conflicts:
            await emit({"type": "agent_step", "data": {"card_id": card_id, "message": f"Resolving merge conflicts ({len(conflicts)} file(s))"}})
            await _resolve_merge_conflicts_with_agent(repo_path, card_id, branch_name, upstream_ref, conflicts)
            remaining = await asyncio.to_thread(get_conflicted_files, repo_path)
            if remaining:
                await asyncio.to_thread(abort_merge, repo_path)
                raise _FinalizeReviewFailure(
                    f"Unresolved merge conflicts remain after agent resolution: {', '.join(remaining)}"
                )

        gate_diff = await asyncio.to_thread(get_git_diff, repo_path, f"{upstream_ref}...HEAD")
        if not gate_diff:
            empty_kind = classify_empty_branch_diff(
                pre_merge,
                has_recorded_commits=_card_tree_has_recorded_commits(root_info.get("id") or card_id),
            )
            if empty_kind == "already_merged":
                raise _FinalizeRetryableError(
                    f"Branch '{branch_name}' has no diff relative to '{upstream_ref}' "
                    "because its changes are already merged into upstream. You can move this card to Merged."
                )
            raise _FinalizeReviewFailure(
                f"Branch '{branch_name}' has no committed changes relative to '{upstream_ref}'; "
                "cannot run final review."
            )

        await emit({"type": "agent_step", "data": {"card_id": card_id, "message": "Running final automated checks and code review"}})
        check_results = await asyncio.to_thread(_run_automated_checks, repo_path)
        check_results.append(_scan_diff_for_stubs(gate_diff))
        checks_passed = all(c["passed"] for c in check_results)

        review_desc = _build_parent_review_description(card_id, card.get("description") or "")
        review_diff = gate_diff
        if len(gate_diff) > 4000:
            diff_stat = await asyncio.to_thread(get_git_diff, repo_path, f"{upstream_ref}...HEAD", stat=True)
            if diff_stat:
                stat_lines = diff_stat.splitlines()
                clipped_stat: list[str] = []
                used_stat = 0
                for idx, sline in enumerate(stat_lines):
                    if clipped_stat and used_stat + len(sline) + 1 > 1000:
                        clipped_stat.append(f"... (+{len(stat_lines) - idx} more lines)")
                        break
                    clipped_stat.append(sline)
                    used_stat += len(sline) + 1
                review_diff = (
                    f"Diff overview (git diff --stat {upstream_ref}...HEAD):\n"
                    f"{chr(10).join(clipped_stat)}\n\nDiff excerpt:\n{gate_diff}"
                )

        llm_review = await _run_fresh_llm_review(card["title"], review_desc, review_diff, check_results)
        review_errored = bool(llm_review.get("review_error"))
        gate_passed = checks_passed and llm_review["passed"] and not review_errored

        pre_review_report = {
            "passed": gate_passed,
            "attempts": 1,
            "checks": check_results,
            "llm_review": llm_review,
            "updated_at": utc_now(),
        }
        with get_conn() as conn:
            conn.execute(
                "UPDATE cards SET pre_review_report_json = ? WHERE id = ?",
                (json.dumps(pre_review_report), card_id),
            )
        if not gate_passed:
            if checks_passed and review_errored:
                raise _FinalizeRetryableError(
                    f"Final review blocked by reviewer error: {llm_review.get('summary') or 'LLM review unavailable'}"
                )
            failed_checks = [c["name"] for c in check_results if not c["passed"]]
            reasons = []
            if failed_checks:
                reasons.append(f"Failed checks: {', '.join(failed_checks)}")
            if not review_errored and not llm_review["passed"]:
                issues = llm_review.get("issues") or []
                reasons.append(f"Review issues: {'; '.join(issues) if issues else llm_review.get('summary', 'Review failed')}")
            raise _FinalizeReviewFailure("Final review/checks failed: " + " | ".join(reasons))

        await emit({"type": "agent_step", "data": {"card_id": card_id, "message": f"Pushing {branch_name} to origin"}})
        await asyncio.to_thread(push_branch_to_origin, repo_path, branch_name)

        now = utc_now()
        cascaded_children: list[int] = []
        finalize_comment = f"[Finalize] Merged '{upstream_ref}', passed final review & checks, and pushed '{branch_name}' to origin. Safe to merge PR."
        with get_conn() as conn:
            moved = conn.execute(
                "UPDATE cards SET status = 'safe_to_merge', updated_at = ? WHERE id = ? AND status = 'finalizing'",
                (now, card_id),
            ).rowcount
            if moved:
                child_rows = conn.execute(
                    "SELECT id FROM cards WHERE parent_card_id = ? AND status IN ('done', 'reviewing')",
                    (card_id,),
                ).fetchall()
                cascaded_children = [r["id"] for r in child_rows]
                if cascaded_children:
                    placeholders = ",".join("?" for _ in cascaded_children)
                    conn.execute(
                        f"UPDATE cards SET status = 'safe_to_merge', updated_at = ? WHERE id IN ({placeholders})",
                        (now, *cascaded_children),
                    )
                comment_id = conn.execute(
                    "INSERT INTO card_comments (card_id, author, body, created_at) VALUES (?, 'agent', ?, ?)",
                    (card_id, finalize_comment, now),
                ).lastrowid
        if not moved:
            return

        if cascaded_children:
            from .worker import clear_failed_card
            for child_id in cascaded_children:
                clear_failed_card(child_id)

        inbox_item = create_inbox_item(
            project_id,
            card_id,
            "report",
            f"Safe to Merge: {card['title']}",
            finalize_comment,
        )
        await emit({"type": "card_updated", "data": {"id": card_id, "status": "safe_to_merge"}})
        for child_id in cascaded_children:
            await emit({"type": "card_updated", "data": {"id": child_id, "status": "safe_to_merge"}})
        await emit({"type": "comment_added", "data": {"id": comment_id, "card_id": card_id, "author": "agent", "body": finalize_comment, "created_at": now}})
        await emit({"type": "inbox_updated", "data": inbox_item})
        await emit({"type": "queue_updated", "data": {}})
    except Exception as exc:
        fail_status = "reviewing" if isinstance(exc, (_FinalizeReviewFailure, DirtyWorktreeError)) else "done"
        now = utc_now()
        err_comment = f"[Finalize Error] {exc}"
        with get_conn() as conn:
            moved = conn.execute(
                "UPDATE cards SET status = ?, updated_at = ? WHERE id = ? AND status = 'finalizing'",
                (fail_status, now, card_id),
            ).rowcount
            comment_id = (
                conn.execute(
                    "INSERT INTO card_comments (card_id, author, body, created_at) VALUES (?, 'agent', ?, ?)",
                    (card_id, err_comment, now),
                ).lastrowid
                if moved
                else None
            )
        if not moved:
            logger.warning(
                "Skipping finalize error update for card #%s: status is no longer 'finalizing' (%s)",
                card_id,
                exc,
            )
            return
        inbox_item = create_inbox_item(
            project_id,
            card_id,
            "blocker",
            f"Finalize Failed: {card['title']}",
            f"Moved to {fail_status.title()}.\n\n{exc}",
        )
        await emit({"type": "card_updated", "data": {"id": card_id, "status": fail_status}})
        await emit({"type": "comment_added", "data": {"id": comment_id, "card_id": card_id, "author": "agent", "body": err_comment, "created_at": now}})
        await emit({"type": "inbox_updated", "data": inbox_item})
        raise


from .worker import _current_job, _next_job, _retry_state, _run_job, _run_worker_iteration, _STAGE_ORDER, clear_failed_card, get_work_queue, kanban_worker_loop, recover_interrupted_work, reset_retry_state  # noqa: E402,F401
