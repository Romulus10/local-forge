"""Deterministic (zero-LLM) repo map: files + top-level symbols, cached per project and refreshed on change."""
import hashlib
import os
import re
from pathlib import Path

from .db import get_conn

IGNORE_DIRS = {
    "node_modules",
    "__pycache__",
    "dist",
    "build",
    ".venv",
    "venv",
    "target",
    ".git",
    "bin",
    "obj",
    "coverage",
    "vendor",
    "TestResults",
}
SYMBOL_PATTERNS: dict[str, re.Pattern[str]] = {
    ".py": re.compile(r"^(?:async\s+)?(?:def|class)\s+([A-Za-z_]\w*)", re.M),
    ".ts": re.compile(r"^export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const|interface|type|enum)\s+([A-Za-z_]\w*)", re.M),
    ".go": re.compile(r"^(?:func(?:\s*\([^)]*\))?|type)\s+([A-Za-z_]\w*)", re.M),
    ".rs": re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?(?:fn|struct|enum|trait)\s+([A-Za-z_]\w*)", re.M),
    ".java": re.compile(r"^\s*(?:public\s+)?(?:abstract\s+)?(?:class|interface|enum)\s+([A-Za-z_]\w*)", re.M),
}
SYMBOL_PATTERNS[".tsx"] = SYMBOL_PATTERNS[".ts"]
SYMBOL_PATTERNS[".js"] = SYMBOL_PATTERNS[".ts"]
SYMBOL_PATTERNS[".jsx"] = SYMBOL_PATTERNS[".ts"]
DOC_NAMES = {"readme.md", "package.json", "pyproject.toml", "requirements.txt", "makefile", "compose.yaml", "go.mod", "cargo.toml"}
MAX_FILES = 400


def _iter_files(root: Path, limit: int = MAX_FILES) -> list[Path]:
    """Walk root while pruning ignored/hidden directories in-place so huge trees (node_modules, .git, obj/bin) are never traversed."""
    out: list[Path] = []
    if not root.exists():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and d not in IGNORE_DIRS
        )
        base = Path(dirpath)
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            out.append(base / fname)
            if len(out) >= limit:
                return out
    return out


def _signature(root: Path, files: list[Path]) -> str:
    h = hashlib.sha1()
    for p in files:
        try:
            st = p.stat()
            h.update(f"{p.relative_to(root)}:{st.st_size}:{int(st.st_mtime)}".encode())
        except OSError:
            pass
    return h.hexdigest()


def build_repo_map(root: Path, max_chars: int = 5500, files: list[Path] | None = None) -> str:
    target_files = _iter_files(root) if files is None else files
    lines: list[str] = []
    for p in target_files:
        rel = str(p.relative_to(root))
        syms: list[str] = []
        pat = SYMBOL_PATTERNS.get(p.suffix.lower())
        if pat:
            try:
                if p.stat().st_size < 300_000:
                    syms = list(dict.fromkeys(pat.findall(p.read_text(encoding="utf-8", errors="ignore"))))[:8]
            except OSError:
                pass
        note = " — " + ", ".join(syms) if syms else ""
        prefix = "* " if p.name.lower() in DOC_NAMES else "- "
        lines.append(f"{prefix}{rel}{note}")
    text = "\n".join(lines)
    if len(text) > max_chars:
        # drop symbol detail first, then truncate
        text = "\n".join(l.split(" — ")[0] for l in lines)
        if len(text) > max_chars:
            text = text[:max_chars].rsplit("\n", 1)[0] + "\n...(truncated; use list_files on subdirectories)"
    return text


def get_repo_map(
    project_id: int,
    root: Path,
    max_chars: int | None = None,
    files: list[Path] | None = None,
    ctx_size: int | None = None,
) -> str:
    """Cached by a cheap file signature (size+mtime) and budget; rebuilds only when the repo or budget changed."""
    if not root.exists():
        return ""
    if max_chars is None:
        from .llm import compute_context_budget
        max_chars = compute_context_budget(ctx_size).repomap_max_chars
    target_files = _iter_files(root) if files is None else files
    sig = f"{_signature(root, target_files)}:{max_chars}"
    key = f"repomap:{project_id}"
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (key,)).fetchone()
        if row:
            cached_sig, _, cached_text = row["value"].partition("\n")
            if cached_sig == sig:
                return cached_text[:max_chars + 80]
        text = build_repo_map(root, max_chars, files=target_files)
        conn.execute(
            "INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, f"{sig}\n{text}"),
        )
    return text
