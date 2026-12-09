import os
import subprocess
from pathlib import Path
from typing import Any

from .inbox import create_inbox_item

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List files and directories in the workspace. Set recursive=true to list the whole tree below path (skips .git, node_modules, etc.). Use path to drill into a subdirectory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path (default '.')"},
                    "recursive": {"type": "boolean", "description": "List all files in subdirectories too (default false)"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read lines from a file in the project workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path"},
                    "start_line": {"type": "integer", "description": "1-indexed start line (default 1)"},
                    "end_line": {"type": "integer", "description": "1-indexed end line (default 200)"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "replace_in_file",
            "description": "Surgically replace an exact block of text in an existing file. Prefer this over write_file when modifying existing files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path"},
                    "search": {"type": "string", "description": "Exact existing lines/text to find (must match uniquely)"},
                    "replace": {"type": "string", "description": "Replacement lines/text"},
                },
                "required": ["path", "search", "replace"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create a new file or overwrite an entire file in the project workspace (use replace_in_file for partial edits).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path"},
                    "content": {"type": "string", "description": "Full file content"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_code",
            "description": "Search for a regex/text pattern in the project using ripgrep.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Search pattern"},
                    "path": {"type": "string", "description": "Relative path (default '.')"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command inside the project workspace (30s timeout).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to execute"}
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_inbox_report",
            "description": "Send a structured report, blocker alert, or status update to the user's global Inbox.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Short report subject"},
                    "body": {"type": "string", "description": "Detailed report or blocker summary"},
                    "category": {
                        "type": "string",
                        "description": "Category: 'report', 'blocker', or 'question' (default 'report')",
                    },
                },
                "required": ["title", "body"],
            },
        },
    },
]


def _resolve_safe(project_root: Path, rel_path: str) -> Path:
    root = project_root.resolve()
    target = (root / rel_path).resolve()
    if target != root and root not in target.parents:
        raise ValueError(f"Path '{rel_path}' escapes project workspace")
    return target


def execute_tool(
    project_root: Path,
    name: str,
    args: dict[str, Any],
    project_id: int | None = None,
    card_id: int | None = None,
) -> str:
    try:
        if name == "send_inbox_report":
            if project_id is None:
                return "Error: send_inbox_report requires an active project."
            cat = str(args.get("category") or "report").strip().lower()
            item = create_inbox_item(
                project_id=project_id,
                card_id=card_id,
                category=cat,
                title=str(args["title"]).strip()[:140],
                body=str(args["body"]).strip(),
            )
            return f"Dispatched Inbox report #{item['id']}: {item['title']}"

        if name == "list_files":
            target = _resolve_safe(project_root, args.get("path", "."))
            if not target.exists():
                return f"Error: path does not exist: {args.get('path', '.')}"
            items = []
            skip = {"node_modules", "__pycache__", "dist", "build", ".venv", "venv", ".git"}
            rec = args.get("recursive")
            if isinstance(rec, str):
                rec = rec.strip().lower() == "true"
            if not target.is_dir():
                return f"{args.get('path', '.')} (file)"
            if rec:
                for dp, dns, fns in os.walk(target):
                    dns[:] = sorted(d for d in dns if d not in skip and not d.startswith("."))
                    for fn in sorted(fns):
                        if fn.startswith(".") and fn != ".env.example":
                            continue
                        items.append(str((Path(dp) / fn).relative_to(target)))
                    if len(items) > 400:
                        break
                extra = "\n...(truncated; list a subdirectory)" if len(items) > 400 else ""
                return "\n".join(items[:400]) + extra if items else "(empty directory)"
            for p in sorted(target.iterdir()):
                if p.name.startswith(".") and p.name not in {".env.example"}:
                    continue
                suffix = "/" if p.is_dir() else ""
                items.append(f"{p.name}{suffix}")
            return "\n".join(items[:200]) or "(empty directory)"

        if name == "read_file":
            target = _resolve_safe(project_root, args["path"])
            if not target.is_file():
                return f"Error: file not found: {args['path']}"
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
            start = max(1, int(args.get("start_line", 1)))
            end = min(len(lines), int(args.get("end_line", 200)))
            numbered = [f"{i}: {lines[i - 1]}" for i in range(start, end + 1)]
            return "\n".join(numbered) or "(empty file)"

        if name == "replace_in_file":
            target = _resolve_safe(project_root, args["path"])
            if not target.is_file():
                return f"Error: file not found: {args['path']}"
            original = target.read_text(encoding="utf-8", errors="replace")
            search = args["search"]
            replace = args["replace"]
            if not search:
                return "Error: 'search' string cannot be empty."
            count = original.count(search)
            if count == 0:
                return f"Error: exact search block not found in {args['path']}. Use read_file to inspect exact lines."
            if count > 1:
                return f"Error: search block matched {count} locations in {args['path']}; include more surrounding context lines."
            updated = original.replace(search, replace, 1)
            target.write_text(updated, encoding="utf-8")
            return f"Replaced 1 block in {args['path']} ({len(search)} -> {len(replace)} chars)"

        if name == "write_file":
            target = _resolve_safe(project_root, args["path"])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(args["content"], encoding="utf-8")
            return f"Wrote {len(args['content'])} bytes to {args['path']}"

        if name == "search_code":
            target = _resolve_safe(project_root, args.get("path", "."))
            proc = subprocess.run(
                ["rg", "-n", "--max-count", "50", args["pattern"], str(target)],
                cwd=project_root,
                capture_output=True,
                text=True,
                timeout=15,
            )
            out = proc.stdout.strip() or proc.stderr.strip()
            return out[:4000] if out else "No matches found."

        if name == "run_command":
            proc = subprocess.run(
                args["command"],
                shell=True,
                cwd=project_root,
                capture_output=True,
                text=True,
                timeout=30,
            )
            combined = f"exit={proc.returncode}\n"
            if proc.stdout:
                combined += f"STDOUT:\n{proc.stdout}\n"
            if proc.stderr:
                combined += f"STDERR:\n{proc.stderr}\n"
            return combined[:4000]

        return f"Unknown tool: {name}"
    except Exception as exc:
        return f"Tool error ({name}): {exc}"
