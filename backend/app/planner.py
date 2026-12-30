import asyncio
from dataclasses import dataclass, field
import json
import re
from pathlib import Path
from typing import Any, Awaitable, Callable

from .config import settings
from .db import (
    add_card_dependency,
    get_conn,
    is_preserved_subtask,
    is_replaceable_subtask,
    is_review_subtask,
    utc_now,
)
from .git_ops import resolve_card_workspace
from .inbox import create_inbox_item
from .llm import Priority, chat_completion, compute_context_budget, is_local_url, probe_ctx_size, resolve_llm_target
from .repomap import _iter_files, build_repo_map, get_repo_map
from .tools import TOOL_DEFINITIONS, execute_tool

_READ_ONLY_TOOLS = {"list_files", "read_file", "search_code"}
_TRIAGE_TOOLS = _READ_ONLY_TOOLS | {"finish_task"}

# Strictly read-only tools (+ finish_task) for Triage discovery & review passes
DISCOVERY_TOOLS: list[dict[str, Any]] = [
    t for t in TOOL_DEFINITIONS if t["function"]["name"] in _TRIAGE_TOOLS
]

_REQUIRED_PLAN_SECTIONS = (
    "### Overview & Goals\n"
    "### Relevant Files & Current Behavior\n"
    "### Architecture & Implementation Approach\n"
    "### Step-by-Step Implementation Plan\n"
    "### Edge Cases & Risks\n"
    "### Verification & Test Plan"
)

_PLAN_SECTION_HEADER = "## Discovery & Implementation Plan"
_PLAN_SECTION_RE = re.compile(r"(?:^|\n)##\s+Discovery\s*&\s*Implementation\s+Plan\b", re.IGNORECASE)


def _split_plan_description(description: str) -> tuple[str, str]:
    """Split a card description into (user_base_description, previous_plan_body)."""
    text = (description or "").strip()
    if not text:
        return "", ""
    match = _PLAN_SECTION_RE.search(text)
    if not match:
        return text, ""
    base = text[:match.start()].strip()
    prev_plan = text[match.end():].strip()
    return base, prev_plan


def _normalize_title(title: str) -> str:
    return re.sub(r"\W+", "", (title or "").lower())


def _format_subtask_summary(card: dict[str, Any]) -> str:
    tags = [card["status"]]
    if card.get("commit_sha"):
        tags.append(f"commit {card['commit_sha']}")
    if is_review_subtask(card):
        tags.append("review")
    meta = ", ".join(tags)
    first_desc = ""
    raw_desc = (card.get("description") or "").strip()
    if raw_desc:
        first_desc = " — " + raw_desc.splitlines()[0][:140]
    return f"- #{card['id']} [{meta}] {card['title']}{first_desc}"


def _list_project_paths(root: Path, limit: int = 300) -> list[str]:
    return [str(p.relative_to(root)) for p in _iter_files(root, limit=limit)]


def _load_project_files_and_map(
    project_id: int,
    workspace_path: Path,
    main_project_path: Path | None = None,
    limit: int = 300,
    ctx_size: int | None = None,
) -> tuple[list[str], str]:
    """Enumerate workspace files once and build/fetch the repo map (uncached when inspecting a worktree)."""
    raw_files = _iter_files(workspace_path)
    files = [str(p.relative_to(workspace_path)) for p in raw_files[:limit]]
    use_cache = main_project_path is None or workspace_path.resolve() == main_project_path.resolve()
    if use_cache:
        repo_map = get_repo_map(project_id, workspace_path, files=raw_files, ctx_size=ctx_size)
    else:
        repo_map = build_repo_map(
            workspace_path,
            max_chars=compute_context_budget(ctx_size).repomap_max_chars,
            files=raw_files,
        )
    return files, repo_map


def _strip_thinking(text: str) -> str:
    """Remove Qwen/reasoning <think>...</think> blocks (including unclosed trailing ones)."""
    if not text:
        return ""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    if "<think>" in cleaned:
        cleaned = cleaned.split("<think>", 1)[0]
    cleaned = cleaned.replace("</think>", "")
    return cleaned.strip()


def _parse_fallback_tool_calls(text: str) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    for match in re.finditer(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", text or "", re.DOTALL):
        try:
            data = json.loads(match.group(1))
            name = data.get("name")
            args = data.get("arguments", {})
            if isinstance(args, str):
                args = json.loads(args)
            if name in _TRIAGE_TOOLS and isinstance(args, dict):
                calls.append((name, args))
        except Exception:
            continue
    return calls


def _parse_fallback_tool_call(text: str) -> tuple[str, dict[str, Any]] | None:
    calls = _parse_fallback_tool_calls(text)
    return calls[0] if calls else None


def _clean_plan_text(text: str) -> str:
    """Strip reasoning & tool-call markup, rescuing finish_task summaries if wrapped as a tool call."""
    raw = text or ""
    for fn_name, args in _parse_fallback_tool_calls(raw):
        if fn_name == "finish_task":
            rescued = str(args.get("summary") or "").strip()
            if rescued:
                return _strip_thinking(rescued)

    t = _strip_thinking(raw)
    t = re.sub(r"<tool_call>.*?(</tool_call>|$)", "", t, flags=re.S)
    t = re.sub(r"</?tool_call>", "", t).strip()

    if t.startswith("{") and '"name"' in t and '"arguments"' in t:
        try:
            data = json.loads(t)
            if data.get("name") == "finish_task":
                args = data.get("arguments", {})
                if isinstance(args, str):
                    args = json.loads(args)
                if isinstance(args, dict):
                    rescued = str(args.get("summary") or "").strip()
                    if rescued:
                        return _strip_thinking(rescued)
        except Exception:
            pass
        return ""
    return t


def _is_substantive_plan(text: str, title: str) -> bool:
    """Check whether a generated plan has real detail rather than a stub or bare title."""
    cleaned = (text or "").strip()
    if len(cleaned) < 160:
        return False
    non_empty_lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if len(non_empty_lines) < 3:
        return False
    norm_title = re.sub(r"\W+", "", title.lower())
    norm_body = re.sub(r"\W+", "", cleaned.lower())
    if norm_title and norm_body == norm_title:
        return False
    return True


@dataclass
class _EvidenceLedger:
    """Tracks read-only codebase inspection outputs across triage passes without duplication."""

    entries: list[dict[str, str]] = field(default_factory=list)
    files_read: list[str] = field(default_factory=list)
    searches: list[str] = field(default_factory=list)
    seen_calls: set[str] = field(default_factory=set)

    @staticmethod
    def canonical_key(fn_name: str, args: dict[str, Any]) -> str:
        return f"{fn_name}:{json.dumps(args, sort_keys=True, default=str)}"

    def has_seen(self, fn_name: str, args: dict[str, Any]) -> bool:
        return self.canonical_key(fn_name, args) in self.seen_calls

    def record(self, pass_tag: str, fn_name: str, args: dict[str, Any], output: str) -> None:
        self.seen_calls.add(self.canonical_key(fn_name, args))
        if fn_name == "read_file":
            path = str(args.get("path") or "").strip()
            start = args.get("start_line", 1)
            end = args.get("end_line", 200)
            target = f"{path} (L{start}-L{end})"
            if path and not output.startswith("Error:") and path not in self.files_read:
                self.files_read.append(path)
        elif fn_name == "search_code":
            pattern = str(args.get("pattern") or "")
            scope = str(args.get("path") or ".")
            target = f"pattern={pattern!r} path={scope}"
            if pattern and pattern not in self.searches:
                self.searches.append(pattern)
        else:
            target = str(args.get("path") or ".")

        self.entries.append(
            {
                "pass": pass_tag,
                "tool": fn_name,
                "target": target,
                "output": (output or "").strip()[:6000],
            }
        )

    def format_inventory(self) -> str:
        lines: list[str] = []
        if self.files_read:
            lines.append("Files already read: " + ", ".join(self.files_read))
        else:
            lines.append("Files already read: (none)")
        if self.searches:
            lines.append("Search patterns run: " + ", ".join(repr(s) for s in self.searches))
        return "\n".join(lines)

    def format_for_prompt(self, max_chars: int = 12000, pass_filter: str | None = None) -> str:
        selected = [e for e in self.entries if pass_filter is None or e["pass"] == pass_filter]
        if not selected:
            return "(No files or searches inspected yet.)"

        has_reads = any(e["tool"] == "read_file" for e in selected)
        if has_reads:
            # Drop superseded directory listings once we have actual file reads
            selected = [e for e in selected if e["tool"] != "list_files"]

        # Prioritize read_file (most recent first) over search_code
        reads = [e for e in reversed(selected) if e["tool"] == "read_file"]
        searches = [e for e in selected if e["tool"] != "read_file"]
        ranked = reads + searches

        chunks: list[str] = []
        total = 0
        remaining_entries = len(ranked)
        for e in ranked:
            remaining_budget = max(0, max_chars - total)
            if remaining_budget < 200 and chunks:
                break
            if e["tool"] == "search_code" and has_reads:
                cap = min(500, remaining_budget)
            else:
                cap = max(1200, remaining_budget // max(1, remaining_entries))
            body = e["output"]
            if len(body) > cap:
                body = body[:cap].rstrip() + "\n...(truncated)"
            chunk = f"#### [{e['tool']}] {e['target']}\n{body}"
            if total + len(chunk) > max_chars and chunks:
                break
            chunks.append(chunk)
            total += len(chunk) + 2
            remaining_entries -= 1
        return "\n\n".join(chunks)


def _log_card_message(project_id: int, card_id: int, role: str, content: str) -> dict[str, Any]:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO messages (project_id, card_id, role, content, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (project_id, card_id, role, content, utc_now()),
        )
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


async def _emit_card_message(project_id: int, card_id: int, role: str, content: str) -> None:
    msg = _log_card_message(project_id, card_id, role, content)
    from .agent import emit
    await emit({"type": "message", "data": msg})


async def _update_triage_stage(card_id: int, label: str) -> None:
    from .worker import update_current_job_label
    await update_current_job_label(card_id, label)


def _memory_block(
    project_id: int,
    query: str,
    *,
    brief_max_chars: int = 1200,
    memory_max_chars: int = 1600,
) -> str:
    """Relevant project brief & memories (incl. past review feedback) for planning."""
    from .knowledge import get_project_brief
    from .memory import retrieve_context
    parts: list[str] = []
    brief = get_project_brief(project_id, max_chars=brief_max_chars)
    if brief:
        parts.append(f"Project Brief:\n{brief}")
    ctx = retrieve_context(project_id, query, limit_memories=6, limit_skills=0, max_chars=memory_max_chars)
    mems = ctx["memories"]
    if mems:
        parts.append("Known project knowledge:\n" + "\n".join(f"- {m['content']}" for m in mems))
    return ("\n\n".join(parts) + "\n\n") if parts else ""


async def _run_readonly_pass(
    *,
    project_id: int,
    card_id: int,
    project_path: Path,
    pass_tag: str,
    system_msg: str,
    user_msg: str,
    max_tool_steps: int,
    ledger: _EvidenceLedger,
    on_token: Callable[[str], Awaitable[None]],
    require_inspection: bool = False,
    finalize_prompt: str | None = None,
    tool_output_chars: int = 5000,
) -> str:
    """Run a bounded read-only tool loop (Pass 1 Discovery or Pass 3 Gap Review)."""
    llm_messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": user_msg},
    ]
    notes_text = ""
    nudged = False

    for step in range(max_tool_steps):
        resp = await chat_completion(
            llm_messages,
            temperature=0.15,
            max_tokens=1600,
            tools=DISCOVERY_TOOLS,
            priority=Priority.NORMAL,
            on_token=on_token,
            route_key="triage",
        )
        choice = resp["choices"][0]["message"]
        content = choice.get("content") or ""
        tool_calls = list(choice.get("tool_calls") or [])

        if not tool_calls and content:
            fb_calls = _parse_fallback_tool_calls(content)
            if fb_calls:
                tool_calls = [
                    {"id": f"{pass_tag}_{step}_{idx}", "function": {"name": name, "arguments": json.dumps(args)}}
                    for idx, (name, args) in enumerate(fb_calls)
                ]

        if not tool_calls:
            has_pass_entries = any(e["pass"] == pass_tag for e in ledger.entries)
            if require_inspection and not has_pass_entries and not nudged and step + 1 < max_tool_steps:
                nudged = True
                llm_messages.append({"role": "assistant", "content": content})
                llm_messages.append(
                    {
                        "role": "user",
                        "content": (
                            "You have not inspected any files yet. Use search_code or read_file to inspect "
                            "at least 1-2 relevant files before finishing discovery."
                        ),
                    }
                )
                continue
            notes_text = _clean_plan_text(content)
            break

        finish_tc = next((tc for tc in tool_calls if tc["function"]["name"] == "finish_task"), None)
        if finish_tc is not None:
            has_pass_entries = any(e["pass"] == pass_tag for e in ledger.entries)
            if require_inspection and not has_pass_entries and not nudged and step + 1 < max_tool_steps:
                nudged = True
                llm_messages.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
                for tc in tool_calls:
                    llm_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.get("id", f"{pass_tag}_{step}"),
                            "content": (
                                "Inspection required before finishing: use search_code or read_file to read "
                                "at least 1-2 relevant files first, then call finish_task."
                            ),
                        }
                    )
                continue

            raw_args = finish_tc["function"].get("arguments", "{}")
            try:
                f_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except Exception:
                f_args = {}
            summary = _clean_plan_text(str((f_args or {}).get("summary") or ""))
            cleaned_content = _clean_plan_text(content)
            notes_text = summary if len(summary) >= len(cleaned_content) else cleaned_content
            break

        cleaned_thought = _clean_plan_text(content)
        if cleaned_thought:
            await _emit_card_message(project_id, card_id, "assistant", cleaned_thought[:1500])

        llm_messages.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
        prepared: list[tuple[int, dict[str, Any], str, dict[str, Any], str | None]] = []
        pending_indices: list[int] = []
        for idx, tc in enumerate(tool_calls):
            fn_name = tc["function"]["name"]
            if fn_name not in _READ_ONLY_TOOLS:
                prepared.append((idx, tc, fn_name, {}, f"Error: tool '{fn_name}' is not allowed during read-only Triage."))
                continue
            raw_args = tc["function"].get("arguments", "{}")
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                if not isinstance(args, dict):
                    args = {}
            except Exception:
                args = {}
            if ledger.has_seen(fn_name, args):
                prepared.append(
                    (
                        idx,
                        tc,
                        fn_name,
                        args,
                        "Already inspected this exact file/query earlier. Inspect a different file/line range "
                        "or call finish_task with your findings.",
                    )
                )
            else:
                pending_indices.append(len(prepared))
                prepared.append((idx, tc, fn_name, args, None))

        if pending_indices:
            fetched = await asyncio.gather(
                *[
                    asyncio.to_thread(execute_tool, project_path, prepared[i][2], prepared[i][3])
                    for i in pending_indices
                ]
            )
            for i, result in zip(pending_indices, fetched):
                idx, tc, fn_name, args, _ = prepared[i]
                ledger.record(pass_tag, fn_name, args, result)
                await _emit_card_message(
                    project_id,
                    card_id,
                    "tool",
                    f"[triage:{pass_tag}:{fn_name}] {result[:1200]}",
                )
                prepared[i] = (idx, tc, fn_name, args, result)

        for idx, tc, _fn_name, _args, result in prepared:
            llm_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.get("id", f"{pass_tag}_{step}_{idx}"),
                    "content": (result or "")[:tool_output_chars],
                }
            )

    if not notes_text and finalize_prompt:
        llm_messages.append({"role": "user", "content": finalize_prompt})
        resp = await chat_completion(
            llm_messages,
            temperature=0.15,
            max_tokens=1400,
            tools=None,
            priority=Priority.NORMAL,
            on_token=on_token,
            route_key="triage",
        )
        notes_text = _extract_synthesis_text(resp["choices"][0]["message"])

    return notes_text


def _extract_synthesis_text(msg: dict[str, Any]) -> str:
    content = _clean_plan_text(msg.get("content") or "")
    if content:
        return content
    for tc in msg.get("tool_calls") or []:
        if (tc.get("function") or {}).get("name") == "finish_task":
            raw_args = tc["function"].get("arguments", "{}")
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except Exception:
                args = {}
            if isinstance(args, dict):
                rescued = _clean_plan_text(str(args.get("summary") or ""))
                if rescued:
                    return rescued
    return ""


async def _run_synthesis_pass(
    *,
    system_msg: str,
    user_msg: str,
    on_token: Callable[[str], Awaitable[None]],
    max_tokens: int | None = None,
) -> tuple[str, str | None]:
    """Run a clean, tool-free Markdown synthesis or refinement pass."""
    resp = await chat_completion(
        [
            {"role": "system", "content": system_msg},
            {"role": "user", "content": user_msg},
        ],
        temperature=0.15,
        max_tokens=max_tokens or settings.triage_max_tokens,
        tools=None,
        priority=Priority.NORMAL,
        on_token=on_token,
        route_key="triage",
    )
    message = resp["choices"][0]["message"]
    return _extract_synthesis_text(message), message.get("finish_reason")


async def _continue_synthesis(
    *,
    system_msg: str,
    partial_text: str,
    on_token: Callable[[str], Awaitable[None]],
    max_continuations: int = 2,
) -> str:
    """Continue a token-capped plan in bounded, independent synthesis calls."""
    complete_text = partial_text.rstrip()
    continuation_prompt = (
        "Continue the Markdown plan from the exact point where it ends. Do not repeat or rewrite any earlier text. "
        "Finish the current section and include any remaining required sections. Return only the continuation.\n\n"
        f"Plan completed so far (for continuity; do not repeat):\n{complete_text}"
    )
    for _ in range(max_continuations):
        try:
            continuation, finish_reason = await _run_synthesis_pass(
                system_msg=system_msg,
                user_msg=continuation_prompt,
                on_token=on_token,
                max_tokens=4096,
            )
        except Exception:
            break
        continuation = continuation.strip()
        if not continuation:
            break
        # Avoid repeating an overlap when the model ignores the continuation instruction.
        overlap = min(len(complete_text), len(continuation), 1200)
        while overlap > 0 and complete_text[-overlap:] != continuation[:overlap]:
            overlap -= 1
        if overlap:
            continuation = continuation[overlap:].lstrip()
        if not continuation:
            break
        complete_text = f"{complete_text}\n\n{continuation}".strip()
        if finish_reason != "length":
            break
        continuation_prompt = (
            "Continue this Markdown plan from its exact ending, without repeating prior content. Return only the continuation.\n\n"
            f"Plan completed so far (for continuity; do not repeat):\n{complete_text}"
        )
    return complete_text


def _build_evidence_fallback(
    title: str,
    original_desc: str,
    files: list[str],
    ledger: _EvidenceLedger,
    discovery_notes: str,
    critique_notes: str,
) -> str:
    """Last-resort structured plan grounded in whatever evidence/notes were gathered."""
    inspected = ledger.files_read or files[:12]
    file_bullets = "\n".join(f"- `{f}`" for f in inspected) if inspected else "- (empty workspace)"
    parts = [
        f"### Overview & Goals\n{title}" + (f"\n\n{original_desc}" if original_desc else ""),
        f"### Relevant Files & Current Behavior\n{file_bullets}",
    ]
    if discovery_notes:
        parts.append(f"### Discovery Findings\n{discovery_notes}")
    if critique_notes:
        parts.append(f"### Review Notes & Gaps\n{critique_notes}")
    parts.append(
        "### Step-by-Step Implementation Plan\n"
        f"1. Inspect the relevant files listed above and implement: {title}\n"
        "2. Add or update test code as part of implementation when appropriate; do not create a separate task to execute tests.\n"
        "3. Perform an additional static code-quality and consistency review by reading the relevant code. Do not create tasks to execute tests, lint, typecheck, or builds."
    )
    if ledger.entries:
        parts.append(f"### Inspected Code Excerpts\n{ledger.format_for_prompt(max_chars=2400)}")
    return "\n\n".join(parts)


_PREFETCH_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "when", "where",
        "what", "which", "should", "could", "would", "have", "has", "had", "not",
        "are", "was", "were", "been", "being", "will", "can", "all", "any", "but",
        "use", "using", "used", "add", "update", "fix", "make", "get", "set", "new",
    }
)


def _prefetch_ticket_context(
    project_path: Path,
    files: list[str],
    title: str,
    description: str,
    ledger: _EvidenceLedger,
) -> str:
    """Deterministically pre-fetch likely relevant files based on ticket keywords."""
    if not files:
        return ""
    raw_tokens = re.findall(r"[A-Za-z0-9_./-]{3,}", f"{title} {description}")
    keywords: list[str] = []
    seen_kw: set[str] = set()
    for tok in raw_tokens:
        low = tok.lower().strip("./-_")
        if len(low) < 3 or low in _PREFETCH_STOPWORDS or low in seen_kw:
            continue
        seen_kw.add(low)
        keywords.append(tok)

    if not keywords:
        return ""

    # Score files by keyword matches in their path
    scored: list[tuple[int, str]] = []
    for fpath in files:
        low_path = fpath.lower()
        score = sum(2 if kw.lower() in low_path else 0 for kw in keywords[:10])
        if score > 0:
            scored.append((score, fpath))
    scored.sort(key=lambda item: (-item[0], len(item[1])))
    candidate_files = [fpath for _, fpath in scored[:3]]

    # If path matching found fewer than 2 files, run a quick search_code for the top keyword
    if len(candidate_files) < 2 and keywords:
        top_kw = max(keywords[:6], key=lambda k: (1 if "_" in k or "/" in k else 0, len(k)))
        search_res = execute_tool(project_path, "search_code", {"pattern": top_kw, "path": "."})
        ledger.record("prefetch", "search_code", {"pattern": top_kw, "path": "."}, search_res)
        for line in search_res.splitlines():
            m = re.match(r"^([^\s:]+):\d+:", line)
            if m:
                cand = m.group(1)
                if cand in files and cand not in candidate_files:
                    candidate_files.append(cand)
                    if len(candidate_files) >= 3:
                        break

    for fpath in candidate_files[:3]:
        args = {"path": fpath, "start_line": 1, "end_line": 150}
        if not ledger.has_seen("read_file", args):
            out = execute_tool(project_path, "read_file", args)
            ledger.record("prefetch", "read_file", args, out)

    return ledger.format_for_prompt(max_chars=6000, pass_filter="prefetch")


async def run_triage_discovery(card_id: int) -> dict[str, Any] | None:
    """
    Run a 4-pass read-only discovery, drafting, gap-review, and refinement pipeline on a 'triage'
    ticket, refresh its implementation notes in-place (without stacking duplicate plans), and
    advance top-level tickets to 'breakdown' or subtasks straight back to 'on_deck'.
    """
    with get_conn() as conn:
        card = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not card or card["status"] != "triage":
            return None
        project_id = card["project_id"]
        parent_card_id = card["parent_card_id"]
        is_subtask = parent_card_id is not None
        title = card["title"]
        raw_desc = (card["description"] or "").strip()
        retriage_feedback = (card["retriage_feedback"] if "retriage_feedback" in card.keys() else "" or "").strip()
        proj = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not proj:
            return None

        parent_row: dict[str, Any] | None = None
        sibling_rows: list[dict[str, Any]] = []
        preserved_children: list[dict[str, Any]] = []
        if is_subtask:
            p_row = conn.execute(
                "SELECT id, title, description, status FROM cards WHERE id = ?",
                (parent_card_id,),
            ).fetchone()
            parent_row = dict(p_row) if p_row else None
            sibling_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, title, description, status, commit_sha, run_attempts FROM cards "
                    "WHERE parent_card_id = ? AND id != ? ORDER BY id ASC",
                    (parent_card_id, card_id),
                ).fetchall()
            ]
        else:
            child_rows = conn.execute(
                "SELECT * FROM cards WHERE parent_card_id = ? ORDER BY id ASC",
                (card_id,),
            ).fetchall()
            preserved_children = [dict(r) for r in child_rows if is_preserved_subtask(r)]

    target = resolve_llm_target("triage")
    if not target.ctx_explicit and (target.is_local_default or is_local_url(target.base_url)):
        probed_ctx = await probe_ctx_size(target.base_url, target.api_key, target.model)
        if probed_ctx:
            target.ctx_size = probed_ctx
    budget = compute_context_budget(target.ctx_size)
    tool_output_chars = max(2500, min(32000, int(5000 * (budget.ctx_size / 16384.0))))

    base_desc, prev_plan = _split_plan_description(raw_desc)
    main_project_path = Path(proj["path"]).resolve()
    workspace_path = await asyncio.to_thread(resolve_card_workspace, project_id, card_id)
    files, raw_repo_map = await asyncio.to_thread(
        _load_project_files_and_map,
        project_id,
        workspace_path,
        main_project_path,
        ctx_size=target.ctx_size,
    )
    repo_map = raw_repo_map or "\n".join(files) or "(empty workspace)"
    compact_repo_map = repo_map[:3000]
    memory_block = await asyncio.to_thread(
        _memory_block,
        project_id,
        f"{title} {base_desc}",
        brief_max_chars=budget.brief_max_chars,
        memory_max_chars=budget.memory_max_chars,
    )
    ledger = _EvidenceLedger()
    prefetch_block = await asyncio.to_thread(
        _prefetch_ticket_context, workspace_path, files, title, base_desc, ledger
    )

    context_sections: list[str] = []
    if is_subtask:
        scope_lines = [
            "Subtask Mode: This card is an atomic subtask being re-triaged in-place (it will return directly to On Deck and will NOT be split into grandchildren)."
        ]
        if parent_row:
            p_base, _ = _split_plan_description(parent_row.get("description") or "")
            scope_lines.append(f"Parent Ticket (#{parent_row['id']} [{parent_row['status']}]): {parent_row['title']}")
            if p_base:
                scope_lines.append(f"Parent Details: {p_base[:800]}")
        if sibling_rows:
            scope_lines.append("Sibling Subtasks (keep this plan scoped strictly to this subtask; do not duplicate sibling work):")
            scope_lines.extend(_format_subtask_summary(s) for s in sibling_rows[:20])
        context_sections.append("\n".join(scope_lines))
    elif preserved_children:
        child_lines = [
            "Existing Preserved Subtasks (already started, completed, or code-review tracked — DO NOT re-plan or duplicate this work; focus on remaining work and integration):"
        ]
        child_lines.extend(_format_subtask_summary(c) for c in preserved_children[:20])
        context_sections.append("\n".join(child_lines))

    if retriage_feedback:
        context_sections.append(
            "User Re-triage Feedback (WHY this task was sent back — address every point in your revised plan):\n"
            f"{retriage_feedback}"
        )

    if prev_plan:
        context_sections.append(
            "Previous Implementation Plan (for reference — verify against the current codebase and update/supersede as needed):\n"
            f"{prev_plan[:4000]}"
        )

    prior_context_block = ("\n\n".join(context_sections) + "\n\n") if context_sections else ""

    async def _on_token(delta: str) -> None:
        from .agent import emit
        await emit({"type": "token", "data": {"project_id": project_id, "card_id": card_id, "delta": delta}})

    # ------------------------------------------------------------------
    # Pass 1/4: Codebase Discovery (read-only exploration)
    # ------------------------------------------------------------------
    await _update_triage_stage(card_id, "Triage 1/4: Discovery")
    pass1_system = (
        f"You are Local Forge's Discovery Architect for project '{proj['name']}' (Triage Pass 1 of 4).\n"
        "Your ONLY job in this pass is to investigate the codebase thoroughly using READ-ONLY tools "
        "(search_code, list_files, read_file) and gather real code context for the ticket.\n"
        "Rules:\n"
        "- Prefer search_code to locate symbols, routes, components, and usages across the repo.\n"
        "- Use read_file to inspect the actual implementations, data models/types, and existing tests or build configs.\n"
        "- Never guess behavior or file paths from conventions alone (e.g. do not assume a `src/` directory exists). "
        "All paths are relative to the workspace root—never prefix them with the project name. "
        "Verify uncertain paths with list_files, and do not re-read the exact same line range twice.\n"
        "- Once you have inspected the relevant files, call finish_task(summary) with factual discovery notes "
        "(exact verified file paths, key symbols/functions, how the code currently works, and constraints found)."
    )
    prefetch_section = (
        f"Pre-fetched relevant files (already read; do not re-read these same ranges):\n{prefetch_block}\n\n"
        if prefetch_block
        else ""
    )
    pass1_user = (
        f"Ticket: {title}\n"
        f"Initial Details: {base_desc or '(none provided)'}\n\n"
        f"{prior_context_block}"
        f"Repo map (files and key symbols):\n{repo_map}\n\n"
        f"{prefetch_section}"
        f"{memory_block}"
        "Inspect any remaining relevant source files, callers, and test/config files, then call finish_task with your discovery notes."
    )
    await _emit_card_message(
        project_id,
        card_id,
        "user",
        f"[Triage Pass 1/4 · Discovery]\nTicket: {title}\n{base_desc or '(no initial details)'}",
    )
    discovery_notes = await _run_readonly_pass(
        project_id=project_id,
        card_id=card_id,
        project_path=workspace_path,
        pass_tag="pass1",
        system_msg=pass1_system,
        user_msg=pass1_user,
        max_tool_steps=max(1, settings.triage_discovery_steps),
        ledger=ledger,
        on_token=_on_token,
        require_inspection=bool(files),
        tool_output_chars=tool_output_chars,
    )
    if discovery_notes:
        await _emit_card_message(
            project_id,
            card_id,
            "assistant",
            f"[Triage Pass 1/4 Findings]\n{discovery_notes[:1800]}",
        )

    # ------------------------------------------------------------------
    # Pass 2/4: Technical Analysis & Draft Implementation Plan (tool-free)
    # ------------------------------------------------------------------
    await _update_triage_stage(card_id, "Triage 2/4: Drafting Plan")
    await _emit_card_message(
        project_id,
        card_id,
        "user",
        f"[Triage Pass 2/4 · Drafting Implementation Plan]\nSynthesizing plan from {len(ledger.entries)} inspection result(s).",
    )
    pass2_system = (
        f"You are a Senior Staff Software Architect for project '{proj['name']}' (Triage Pass 2 of 4).\n"
        "Write thorough, concrete, well-structured Implementation Notes in plain Markdown.\n"
        "Strict rules:\n"
        "- Respond ONLY in clean Markdown. Do NOT emit tool calls or JSON.\n"
        "- Ground every statement in the actual files and code evidence provided—never invent filenames or symbols.\n"
        "- Do NOT just repeat the ticket title or dump bare filenames. Explain what each relevant file currently does "
        "and exactly what logic, signatures, data flow, API/UI behavior, or tests need to change.\n"
        f"- Use these exact section headings:\n{_REQUIRED_PLAN_SECTIONS}"
    )
    pass2_user = (
        f"Ticket: {title}\n"
        f"Initial Details: {base_desc or '(none provided)'}\n\n"
        f"{prior_context_block}"
        f"{memory_block}"
        f"Repo map (compact):\n{compact_repo_map}\n\n"
        f"Discovery Notes (Pass 1):\n{discovery_notes or '(See inspected code evidence below.)'}\n\n"
        f"Codebase Evidence Inspected:\n{ledger.format_for_prompt(max_chars=12000)}\n\n"
        "Write a detailed, concrete draft Implementation Plan covering all 6 required sections:\n"
        "1. Overview & Goals: problem statement, desired behavior, scope boundaries.\n"
        "2. Relevant Files & Current Behavior: specific files, key symbols/functions, and how they currently work.\n"
        "3. Architecture & Implementation Approach: design choices, data flow, interfaces/schemas/UI contracts.\n"
        "4. Step-by-Step Implementation Plan: numbered steps with exact file paths, symbols to edit/add, and specific logic changes.\n"
        "5. Edge Cases & Risks: error handling, backward compatibility, state/concurrency constraints, open questions.\n"
        "6. Verification & Test Plan: exact commands to run (tests, typecheck, lint/build) and specific test cases to add or verify."
    )
    draft_plan = ""
    try:
        draft_plan, _ = await _run_synthesis_pass(
            system_msg=pass2_system,
            user_msg=pass2_user,
            on_token=_on_token,
        )
    except Exception as exc:
        await _emit_card_message(project_id, card_id, "assistant", f"[Triage Pass 2/4 warning] Draft pass failed: {exc}")
        if not discovery_notes and not ledger.entries:
            raise

    if draft_plan:
        await _emit_card_message(
            project_id,
            card_id,
            "assistant",
            f"[Triage Pass 2/4 Draft Plan]\n{draft_plan[:1800]}",
        )

    # ------------------------------------------------------------------
    # Pass 3/4: Plan Critique & Targeted Gap-Check (read-only follow-up)
    # ------------------------------------------------------------------
    await _update_triage_stage(card_id, "Triage 3/4: Gap Review")
    await _emit_card_message(
        project_id,
        card_id,
        "user",
        "[Triage Pass 3/4 · Gap Review & Verification]\nAuditing draft for missing callers, types, edge cases, vague steps, or test gaps.",
    )
    pass3_target_stage = "execution" if is_subtask else "Breakdown"
    pass3_system = (
        f"You are a Principal Engineer reviewing a draft implementation plan for project '{proj['name']}' (Triage Pass 3 of 4).\n"
        f"Inspect the draft for gaps before it goes to {pass3_target_stage}:\n"
        "1. Any uninspected callers, types, schemas, routes, UI components, or test files that the plan touches or depends on.\n"
        "2. Any vague or shallow steps (e.g., 'update X' without specifying exact functions, parameters, or behavior).\n"
        "3. Missing edge cases, error handling, or missing/inaccurate verification commands.\n"
        "You have read-only tools (search_code, read_file, list_files) to check 1-3 missing files if needed. "
        "As soon as you have checked any gaps (or immediately if no more reads are needed), call finish_task(summary) "
        "with a concrete, bulleted critique of specific additions and corrections to fold into the final plan."
    )
    pass3_user = (
        f"Ticket: {title}\n"
        f"Initial Details: {base_desc or '(none provided)'}\n\n"
        f"{prior_context_block}"
        f"Inspection Inventory:\n{ledger.format_inventory()}\n\n"
        f"Repo map (compact):\n{repo_map[:2800]}\n\n"
        f"Draft Implementation Plan (Pass 2):\n{(draft_plan or discovery_notes or '(empty draft)')[:7500]}\n\n"
        "Verify any missing files/callers/tests if needed, then call finish_task(summary) with specific critique & enrichment items."
    )
    critique_notes = ""
    try:
        critique_notes = await _run_readonly_pass(
            project_id=project_id,
            card_id=card_id,
            project_path=workspace_path,
            pass_tag="pass3",
            system_msg=pass3_system,
            user_msg=pass3_user,
            max_tool_steps=max(1, settings.triage_followup_steps),
            ledger=ledger,
            on_token=_on_token,
            require_inspection=False,
            tool_output_chars=tool_output_chars,
            finalize_prompt=(
                "Stop using tools. Write a concise bulleted critique listing specific missing details, "
                "corrections, edge cases, and test commands to fold into the final implementation plan."
            ),
        )
    except Exception as exc:
        await _emit_card_message(project_id, card_id, "assistant", f"[Triage Pass 3/4 warning] Review pass skipped: {exc}")

    if critique_notes:
        await _emit_card_message(
            project_id,
            card_id,
            "assistant",
            f"[Triage Pass 3/4 Critique]\n{critique_notes[:1800]}",
        )

    # ------------------------------------------------------------------
    # Pass 4/5: Devil's Advocate Review (edge cases, breaking changes, deps)
    # ------------------------------------------------------------------
    await _update_triage_stage(card_id, "Triage 4/5: Devil's Advocate")
    await _emit_card_message(
        project_id,
        card_id,
        "user",
        "[Triage Pass 4/5 · Devil's Advocate Review]\nStress-testing the plan for edge cases, breaking changes, and missing dependencies.",
    )
    pass4_da_system = (
        f"You are an adversarial Staff Engineer playing Devil's Advocate on a proposed implementation plan for project '{proj['name']}' (Triage Pass 4 of 5).\n"
        "SCOPE CONSTRAINT: Limit your review strictly to the context of the current task—specifically the files and modules "
        "referenced in the ticket or Draft Implementation Plan, plus their direct callers/dependents within this project.\n"
        "Do NOT inspect, cite, or flag unrelated subsystems or any files/paths outside this project.\n"
        "Your job is to try to BREAK this plan before it is finalized. Specifically check for:\n"
        "1. Edge cases & failure modes (null/empty inputs, concurrency/race conditions, partial failures, state transitions, error paths).\n"
        "2. Breaking changes (API contracts, DB schemas/migrations, existing callers, backward compatibility, UI regressions).\n"
        "3. Missing dependencies or ordering hazards (packages, env vars, config, cross-module assumptions, circular imports).\n"
        "You have read-only tools (search_code, read_file, list_files) to verify any risky assumptions within the task scope. "
        "Call finish_task(summary) with a concise, bulleted list of concrete risks, edge cases, and required mitigations."
    )
    pass4_da_user = (
        f"Ticket: {title}\n"
        f"Initial Details: {base_desc or '(none provided)'}\n\n"
        f"{prior_context_block}"
        f"Draft Implementation Plan (Pass 2):\n{(draft_plan or discovery_notes or '(empty draft)')[:6500]}\n\n"
        f"Gap Review Critique (Pass 3):\n{critique_notes or '(none)'}\n\n"
        "Stress-test this plan for edge cases, breaking changes, and missing dependencies within the scope of this task and project, then call finish_task(summary)."
    )
    devils_advocate_notes = ""
    try:
        devils_advocate_notes = await _run_readonly_pass(
            project_id=project_id,
            card_id=card_id,
            project_path=workspace_path,
            pass_tag="pass4",
            system_msg=pass4_da_system,
            user_msg=pass4_da_user,
            max_tool_steps=max(1, settings.triage_followup_steps),
            ledger=ledger,
            on_token=_on_token,
            require_inspection=False,
            tool_output_chars=tool_output_chars,
            finalize_prompt=(
                "Stop using tools. Write a concise bulleted list of edge cases, breaking changes, "
                "missing dependencies, and concrete mitigations to fold into the final plan."
            ),
        )
    except Exception as exc:
        await _emit_card_message(project_id, card_id, "assistant", f"[Triage Pass 4/5 warning] Devil's Advocate pass skipped: {exc}")

    if devils_advocate_notes:
        await _emit_card_message(
            project_id,
            card_id,
            "assistant",
            f"[Triage Pass 4/5 Devil's Advocate]\n{devils_advocate_notes[:1800]}",
        )

    # ------------------------------------------------------------------
    # Pass 5/5: Final Plan Refinement & Enrichment (tool-free)
    # ------------------------------------------------------------------
    await _update_triage_stage(card_id, "Triage 5/5: Refining Plan")
    await _emit_card_message(
        project_id,
        card_id,
        "user",
        "[Triage Pass 5/5 · Finalizing Implementation Notes]\nMerging draft plan, gap critique, devil's advocate risks, and follow-up code findings.",
    )
    pass3_evidence = ledger.format_for_prompt(max_chars=6000, pass_filter="pass3")
    pass4_evidence = ledger.format_for_prompt(max_chars=4000, pass_filter="pass4")
    has_pass3_reads = any(e["pass"] == "pass3" for e in ledger.entries)
    has_pass4_reads = any(e["pass"] == "pass4" for e in ledger.entries)
    extra_evidence_parts: list[str] = []
    if has_pass3_reads:
        extra_evidence_parts.append(f"Newly Inspected Code Evidence (Pass 3):\n{pass3_evidence}\n\n")
    if has_pass4_reads:
        extra_evidence_parts.append(f"Newly Inspected Code Evidence (Pass 4):\n{pass4_evidence}\n\n")
    if not extra_evidence_parts and not _is_substantive_plan(draft_plan, title):
        extra_evidence_parts.append(f"Key Inspected Code Evidence (Pass 1):\n{ledger.format_for_prompt(max_chars=6000)}\n\n")
    extra_evidence_block = "".join(extra_evidence_parts)
    pass4_goal = (
        "focused, directly executable technical specification for this atomic subtask (it will return to On Deck without further splitting)."
        if is_subtask
        else "deeply filled-out technical specification ready for Breakdown into atomic coding subtasks."
    )
    pass4_system = (
        f"You are a Senior Staff Software Architect producing the FINAL authoritative Implementation Notes for project '{proj['name']}' (Triage Pass 5 of 5).\n"
        f"Merge the Draft Plan, the Principal Engineer's Gap Critique, the Devil's Advocate Risks, and any newly inspected code into a single cohesive, {pass4_goal}\n"
        "Strict rules:\n"
        "- Respond ONLY in clean Markdown with no preamble ('Here is the updated plan...') and NO tool calls.\n"
        "- Every section must be concrete and substantive: cite exact file paths, function/class/component names, "
        "behavioral changes, data flow, edge cases, and runnable verification commands.\n"
        "- Expand any terse or generic bullet points into explicit implementation guidance.\n"
        f"- Use these exact section headings:\n{_REQUIRED_PLAN_SECTIONS}"
    )
    pass4_user = (
        f"Ticket: {title}\n"
        f"Initial Details: {base_desc or '(none provided)'}\n\n"
        f"{prior_context_block}"
        f"Draft Implementation Plan (Pass 2):\n{(draft_plan or discovery_notes or '(no draft produced)')[:8000]}\n\n"
        f"Gap Review Critique & Additions (Pass 3):\n{critique_notes or '(no additional critique notes)'}\n\n"
        f"Devil's Advocate Risks & Mitigations (Pass 4):\n{devils_advocate_notes or '(no additional risks identified)'}\n\n"
        f"{extra_evidence_block}"
        "Produce the final, complete, thoroughly filled-out Implementation Plan in clean Markdown."
    )
    final_plan = ""
    try:
        final_plan, finish_reason = await _run_synthesis_pass(
            system_msg=pass4_system,
            user_msg=pass4_user,
            on_token=_on_token,
            max_tokens=6144,
        )
        if finish_reason == "length" and final_plan:
            final_plan = await _continue_synthesis(
                system_msg=pass4_system,
                partial_text=final_plan,
                on_token=_on_token,
            )
    except Exception as exc:
        await _emit_card_message(project_id, card_id, "assistant", f"[Triage Pass 5/5 warning] Refinement pass failed: {exc}")

    # ------------------------------------------------------------------
    # Select the richest valid plan (never regress from a good draft!)
    # ------------------------------------------------------------------
    plan_text = ""
    if _is_substantive_plan(final_plan, title):
        plan_text = final_plan
    elif _is_substantive_plan(draft_plan, title):
        plan_text = draft_plan
        if critique_notes and len(critique_notes) > 40:
            plan_text = f"{draft_plan}\n\n### Review Notes & Follow-Up Considerations\n{critique_notes}"
    else:
        candidates = [c for c in (final_plan, draft_plan, discovery_notes) if c.strip()]
        if candidates:
            plan_text = max(candidates, key=len)

    if not plan_text:
        plan_text = _build_evidence_fallback(
            title=title,
            original_desc=base_desc,
            files=files,
            ledger=ledger,
            discovery_notes=discovery_notes,
            critique_notes=critique_notes,
        )

    enriched_desc = (
        f"{base_desc}\n\n{_PLAN_SECTION_HEADER}\n{plan_text}".strip()
        if base_desc
        else f"{_PLAN_SECTION_HEADER}\n{plan_text}"
    )
    next_status = "on_deck" if is_subtask else "breakdown"

    now = utc_now()
    with get_conn() as conn:
        current = conn.execute("SELECT status FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not current or current["status"] != "triage":
            return None
        conn.execute(
            "UPDATE cards SET description = ?, status = ?, updated_at = ? WHERE id = ?",
            (enriched_desc, next_status, now, card_id),
        )
        updated_card = dict(conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone())

    await _emit_card_message(project_id, card_id, "assistant", f"Triage Discovery & Plan completed:\n\n{plan_text}")
    advance_note = (
        f"In-place triage refinement finished for subtask #{card_id}. Returned directly to On Deck (no further breakdown)."
        if is_subtask
        else f"Multi-pass discovery and planning finished for ticket #{card_id}. Advancing to Breakdown."
    )
    create_inbox_item(
        project_id=project_id,
        card_id=card_id,
        category="triage",
        title=f"Triage Plan Complete: {title}",
        body=f"{advance_note}\n\n{plan_text}",
    )
    return updated_card


async def decompose_breakdown_card(card_id: int) -> list[dict[str, Any]]:
    """
    Decompose a top-level ticket ONLY if it is currently in 'breakdown', reconciling any existing
    subtasks (preserving started/completed/review subtasks and atomically replacing unstarted ones),
    then move parent and atomic subtasks to 'on_deck' (or 'reviewing' if all work is already covered).
    """
    with get_conn() as conn:
        card = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not card or card["status"] != "breakdown":
            return []
        project_id = card["project_id"]
        title = card["title"]
        description = card["description"] or ""
        if card["parent_card_id"] is not None:
            # Defensive guard: never create grandchildren from a subtask
            conn.execute(
                "UPDATE cards SET status = 'on_deck', updated_at = ? WHERE id = ? AND status = 'breakdown'",
                (utc_now(), card_id),
            )
            return []
        proj = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not proj:
            return []
        existing_children = conn.execute(
            "SELECT * FROM cards WHERE parent_card_id = ? ORDER BY id ASC",
            (card_id,),
        ).fetchall()
        preserved_children = [dict(c) for c in existing_children if is_preserved_subtask(c)]

    target = resolve_llm_target("breakdown")
    if not target.ctx_explicit and (target.is_local_default or is_local_url(target.base_url)):
        probed_ctx = await probe_ctx_size(target.base_url, target.api_key, target.model)
        if probed_ctx:
            target.ctx_size = probed_ctx
    budget = compute_context_budget(target.ctx_size)

    main_project_path = Path(proj["path"]).resolve()
    workspace_path = await asyncio.to_thread(resolve_card_workspace, project_id, card_id)
    files, raw_repo_map = await asyncio.to_thread(
        _load_project_files_and_map,
        project_id,
        workspace_path,
        main_project_path,
        ctx_size=target.ctx_size,
    )
    repo_map = raw_repo_map or "\n".join(files) or "(empty)"
    memory_block = await asyncio.to_thread(
        _memory_block,
        project_id,
        title + " " + description[:300],
        brief_max_chars=budget.brief_max_chars,
        memory_max_chars=budget.memory_max_chars,
    )

    preserved_block = ""
    if preserved_children:
        preserved_lines = "\n".join(_format_subtask_summary(c) for c in preserved_children)
        preserved_block = (
            "Existing Preserved Subtasks (already started, completed, or code-review tracked — "
            "DO NOT recreate, duplicate, or overlap with these; emit ONLY net-new subtasks needed for remaining work, "
            "or [] if all work is already covered):\n"
            f"{preserved_lines}\n\n"
        )

    prompt = (
        "You are an Aider-style task decomposer for a low-RAM, CPU-bound 9B coding agent.\n"
        "Convert the fleshed-out implementation plan below into the SMALLEST POSSIBLE atomic subtasks.\n"
        "Rules:\n"
        "- Each subtask must touch at most 1-2 files and have 1 clear, single-responsibility goal.\n"
        "- Order subtasks sequentially (dependencies first).\n"
        "- Include exact target file paths. Use verify_cmd only for deterministic checks that do not run tests, lint, typecheck, or builds. For static-review subtasks, leave verify_cmd empty and name the files, symbols, and consistency/quality questions to inspect.\n"
        "- Do not create subtasks whose purpose is to run tests, lint, typecheck, or builds. Instead, add an independent static code-quality and consistency review subtask, scoped to reading the relevant implementation and callers, with dependencies on the implementation subtasks it reviews.\n"
        "- If a subtask depends on earlier subtasks, list their 0-based indices in \"depends_on\" (e.g. [0]).\n"
        + (
            "- If existing preserved subtasks already cover all remaining work, respond with an empty JSON array `[]`.\n"
            if preserved_children
            else ""
        )
        + "\n"
        f"Repo map (files and key symbols):\n{repo_map}\n\n"
        f"{memory_block}"
        f"{preserved_block}"
        f"Parent Ticket: {title}\n"
        f"Fleshed-Out Plan:\n{description}\n\n"
        "Respond ONLY with a JSON array:\n"
        '[{"title": "short atomic action", "target_files": ["path/file"], "instructions": "exact surgical change", "verify_cmd": "optional command", "depends_on": [0]}]'
    )

    resp = await chat_completion(
        [{"role": "user", "content": prompt}],
        temperature=0.1,
        max_tokens=2560,
        priority=Priority.NORMAL,
        route_key="breakdown",
    )
    raw = _strip_thinking(resp["choices"][0]["message"]["content"] or "[]")
    match = re.search(r"\[.*\]", raw, re.DOTALL)
    parsed_items: Any = None
    if match:
        try:
            parsed_items = json.loads(match.group(0))
        except Exception:
            parsed_items = None

    items: list[dict[str, Any]] = [it for it in parsed_items if isinstance(it, dict)] if isinstance(parsed_items, list) else []
    if items:
        await _emit_card_message(
            project_id,
            card_id,
            "user",
            "[Breakdown Pass 2/2 · Subtask Plan Review]\nReviewing proposed subtasks for completeness, dependency ordering, scope overlap, and alignment with the Triage plan.",
        )
        review_prompt = (
            "You are a Staff Engineer reviewing a proposed subtask breakdown before subtasks are created.\n"
            "Check the proposed JSON subtask list against the Fleshed-Out Plan and Preserved Subtasks for:\n"
            "1. Completeness: every requirement and edge-case mitigation from the Fleshed-Out Plan is covered, including its requested static code-quality and consistency review. Do not require dedicated test, lint, typecheck, or build execution subtasks.\n"
            "2. Dependency ordering: `depends_on` indices are valid 0-based integers referencing earlier/other subtasks, acyclic, and logically ordered.\n"
            "3. Scope & atomicity: no duplicate or overlapping subtasks, and no overly broad subtasks that should be split.\n"
            "4. Alignment: no duplication of any Preserved Subtasks.\n\n"
            f"{preserved_block}"
            f"Parent Ticket: {title}\n"
            f"Fleshed-Out Plan:\n{description}\n\n"
            f"Proposed Subtasks (Pass 1):\n{json.dumps(items, indent=2)}\n\n"
            "Return the final, refined JSON array (same schema). If no changes are needed, return the array as-is.\n"
            "Respond ONLY with a JSON array."
        )
        try:
            review_resp = await chat_completion(
                [{"role": "user", "content": review_prompt}],
                temperature=0.1,
                max_tokens=2560,
                priority=Priority.NORMAL,
                route_key="breakdown",
            )
            review_raw = _strip_thinking(review_resp["choices"][0]["message"]["content"] or "")
            review_match = re.search(r"\[.*\]", review_raw, re.DOTALL)
            if review_match:
                reviewed_items = json.loads(review_match.group(0))
                if isinstance(reviewed_items, list):
                    valid_reviewed = [it for it in reviewed_items if isinstance(it, dict)]
                    if valid_reviewed:
                        items = valid_reviewed
        except Exception as exc:
            await _emit_card_message(
                project_id,
                card_id,
                "assistant",
                f"[Breakdown Pass 2/2 warning] Subtask review pass skipped: {exc}",
            )

    if not items and not preserved_children:
        items = [{"title": title, "target_files": [], "instructions": description or title, "verify_cmd": ""}]

    now = utc_now()
    created: list[dict[str, Any]] = []
    replaceable_ids: list[int] = []
    latest_preserved: list[dict[str, Any]] = []
    next_parent_status = "on_deck"

    with get_conn() as conn:
        # Re-check that the card is still a top-level card in 'breakdown'
        current = conn.execute("SELECT status, parent_card_id FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not current or current["status"] != "breakdown" or current["parent_card_id"] is not None:
            return []

        latest_children = conn.execute(
            "SELECT * FROM cards WHERE parent_card_id = ? ORDER BY id ASC",
            (card_id,),
        ).fetchall()
        latest_preserved = [dict(c) for c in latest_children if is_preserved_subtask(c)]
        replaceable_ids = [c["id"] for c in latest_children if is_replaceable_subtask(c)]

        if replaceable_ids:
            placeholders = ",".join("?" for _ in replaceable_ids)
            conn.execute(f"DELETE FROM cards WHERE id IN ({placeholders})", tuple(replaceable_ids))

        preserved_norm_titles = {_normalize_title(c["title"]) for c in latest_preserved if _normalize_title(c["title"])}
        seen_new_titles: set[str] = set()
        kept_items: list[tuple[int, dict[str, Any]]] = []
        for orig_idx, item in enumerate(items):
            sub_title = str(item.get("title", f"Step {orig_idx + 1}"))[:80]
            norm = _normalize_title(sub_title)
            if norm and (norm in preserved_norm_titles or norm in seen_new_titles):
                continue
            if norm:
                seen_new_titles.add(norm)
            kept_items.append((orig_idx, item))

        if not kept_items and not latest_preserved:
            kept_items = [(0, {"title": title, "target_files": [], "instructions": description or title, "verify_cmd": ""})]

        orig_to_created_idx: dict[int, int] = {}
        for orig_idx, item in kept_items:
            sub_title = str(item.get("title", f"Step {orig_idx + 1}"))[:80]
            targets = ", ".join(item.get("target_files") or [])
            instr = str(item.get("instructions", ""))
            verify = str(item.get("verify_cmd", ""))
            sub_desc = (
                f"Target files: {targets or 'auto'}\n"
                f"Instructions: {instr}\n"
                + (f"Verify: {verify}" if verify else "")
            ).strip()
            prio = card["priority"]
            cur = conn.execute(
                """
                INSERT INTO cards (project_id, parent_card_id, title, description, status, priority, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'on_deck', ?, ?, ?)
                """,
                (project_id, card_id, sub_title, sub_desc, prio, now, now),
            )
            orig_to_created_idx[orig_idx] = len(created)
            created.append(dict(conn.execute("SELECT * FROM cards WHERE id = ?", (cur.lastrowid,)).fetchone()))

        for orig_idx, item in kept_items:
            deps = item.get("depends_on") or []
            if isinstance(deps, list):
                new_idx = orig_to_created_idx[orig_idx]
                for dep_idx in deps:
                    if isinstance(dep_idx, int) and dep_idx in orig_to_created_idx and dep_idx != orig_idx:
                        dep_new_idx = orig_to_created_idx[dep_idx]
                        try:
                            add_card_dependency(conn, created[new_idx]["id"], created[dep_new_idx]["id"])
                        except ValueError:
                            pass

        if not created and latest_preserved and all(c["status"] in ("reviewing", "done") for c in latest_preserved):
            next_parent_status = "reviewing"
        else:
            next_parent_status = "on_deck"
        conn.execute("UPDATE cards SET status = ?, updated_at = ? WHERE id = ?", (next_parent_status, now, card_id))

    if replaceable_ids:
        from .worker import clear_failed_card
        for rid in replaceable_ids:
            clear_failed_card(rid)

    notes: list[str] = []
    if replaceable_ids:
        notes.append(f"Replaced {len(replaceable_ids)} unstarted subtask(s).")
    if latest_preserved:
        notes.append(f"Preserved {len(latest_preserved)} started/completed/review subtask(s).")
    note_line = (" " + " ".join(notes)) if notes else ""

    if created:
        bullets = "\n".join(f"{idx + 1}. {c['title']}" for idx, c in enumerate(created))
        create_inbox_item(
            project_id=project_id,
            card_id=card_id,
            category="breakdown",
            title=f"Breakdown Complete: {title} ({len(created)} atomic subtasks)",
            body=(
                f"Split plan for ticket #{card_id} into {len(created)} atomic subtasks staged in On Deck.{note_line}\n\n"
                f"{bullets}\n\n"
                "Review and promote subtasks to Ready when you want execution to begin."
            ),
        )
    else:
        create_inbox_item(
            project_id=project_id,
            card_id=card_id,
            category="breakdown",
            title=f"Breakdown Complete: {title} (no new subtasks needed)",
            body=(
                f"Re-breakdown for ticket #{card_id} determined all work is already covered by existing subtasks.{note_line}\n\n"
                f"Parent moved to {next_parent_status.replace('_', ' ').title()}."
            ),
        )

    return created
