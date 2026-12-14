---
name: local-forge-testing-and-ci
description: Project-specific testing, CI, and architectural invariants for Romulus10/local-forge (backend pytest, frontend Vitest, git test config, SQLite PRAGMAs, and nginx/Docker integration).
---

# local-forge Testing & CI Invariants

## Running Tests Locally
- **Backend**: `cd backend && PYTHONPATH=. pytest -v` (requires `ripgrep` on `PATH` and `requirements.txt` + `requirements-dev.txt`).
- **Frontend**: `cd frontend && npm ci && npm test && npm run build` (runs Vitest + `tsc && vite build`).

## Key Architectural Invariants
1. **SQLite Connections (`backend/app/db.py`)**:
   - `get_conn()` must set `PRAGMA foreign_keys=ON` and `PRAGMA busy_timeout=5000` on every connection so `ON DELETE CASCADE` and concurrent writes work reliably.
2. **Worker-vs-REST Race Guard (`backend/app/agent.py`)**:
   - When `execute_kanban_card` updates a card's status (e.g. returning to `on_deck`), always guard with `AND status = 'in_progress'` so concurrent `PATCH /api/cards/{id}` user moves are not overwritten.
3. **Git Tests in CI (`backend/tests/test_git_worktrees.py`)**:
   - Always pass `-c user.name=Test -c user.email=test@example.com` to `git commit` in tests; GitHub Actions runners do not have global git identity configured.
4. **Frontend Error Parsing (`frontend/src/api.ts`)**:
   - `req()` already extracts `{"detail": "..."}` into `Error.message`. Components should display `err.message` directly rather than calling `JSON.parse(err.message)` again.
5. **Nginx & Docker Compose (`frontend/nginx.conf`, `compose.yaml`)**:
   - `/api/` and `/ws` require `proxy_read_timeout 300s;` and `proxy_buffering off;` to avoid 60s 504 timeouts on long-running LLM/ship requests or idle WebSockets.

6. **Branch-Only Workflow & Code Review Snapshots (`backend/app/git_ops.py`)**:
   - Tasks run on branches directly in the main project repo (`ensure_parent_branch`) rather than Git worktrees, and always branch off `main`/`master` (failing fast if the repo has uncommitted changes).
   - `auto_commit_subtask` captures `diff_snapshot` in SQLite before committing so `inspect_card_diff` can serve read-only diffs (`editable: false`) without touching the live working tree.
