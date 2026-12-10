"""Deterministic (zero-LLM) repo map: files + top-level symbols, cached per project and refreshed on change."""
import hashlib
import re
import subprocess
from pathlib import Path

from .db import get_conn

IGNORE_DIRS = {"node_modules", "__pycache__", "dist", "build", ".venv", "venv", "target", ".git"}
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


def _iter_files(root: Path) -> list[Path]:
    out: list[Path] = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).parts
        if any(part in IGNORE_DIRS or part.startswith(".") for part in rel):
            continue
        if p.is_file():
            out.append(p)
            if len(out) >= MAX_FILES:
                break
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


def build_repo_map(root: Path, max_chars: int = 5500) -> str:
    files = _iter_files(root)
    lines: list[str] = []
    for p in files:
        rel = str(p.relative_to(root))
        syms: list[str] = []
        pat = SYMBOL_PATTERNS.get(p.suffix.lower())
        if pat and p.stat().st_size < 300_000:
            try:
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


def get_repo_map(project_id: int, root: Path, max_chars: int = 5500) -> str:
    """Cached by a cheap file signature (size+mtime); rebuilds only when the repo changed."""
    if not root.exists():
        return ""
    files = _iter_files(root)
    sig = _signature(root, files)
    key = f"repomap:{project_id}"
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (key,)).fetchone()
        if row:
            cached_sig, _, cached_text = row["value"].partition("\n")
            if cached_sig == sig:
                return cached_text[:max_chars + 80]
        text = build_repo_map(root, max_chars)
        conn.execute(
            "INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, f"{sig}\n{text}"),
        )
    return text
