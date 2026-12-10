# Local Forge — Self-Improving Local Coding Agent

A local-only, self-improving coding agent system built to run in **Podman** containers using `llama.cpp` (Qwen 3.5 9B Q3_K_M on CPU), FastAPI + SQLite/FTS5, and a React/TypeScript workspace combining an Open WebUI-style chat, Kanban board, multi-project tracking, and an automatic memory & skill/workflow self-improvement loop.

## Quick Start (Podman)

1. **Place your GGUF model** in `./models/`:
   ```bash
   cp /path/to/qwen3.5-9b-q3_k_m.gguf ./models/
   ```
   *(Optionally copy `.env.example` to `.env` and adjust `LLAMA_THREADS` or `LLAMA_CTX_SIZE` for your CPU.)*

2. **Add projects** to `./projects/` (e.g., `./projects/my-app`). A `sample-project` is included.

3. **Start the stack** (pulls prebuilt images from GitHub Container Registry):
   ```bash
   podman compose pull
   podman compose up -d
   ```
   *(To build images locally instead during development, use the dev override: `podman compose -f compose.yaml -f compose.dev.yaml up --build -d`.)*

4. **Open the UI**:
   Navigate to `http://localhost:3000`.

## Architecture

- **`llama-cpp`**: `ghcr.io/ggml-org/llama.cpp:full` (`--server --parallel 1` with `q8_0` KV cache to serialize CPU inference cleanly while keeping conversion/quantize/bench tools available).
- **`backend`**: `ghcr.io/romulus10/local-forge-backend` — FastAPI + SQLite (FTS5 for episodic memory & skills) + ReAct coding agent loop + background Kanban worker, bundled with Python 3.12 (`pytest`), Node.js 22 (`npm`, `tsc`), and .NET 8.0 & 10.0 SDKs (`dotnet`) for running project tests inside the container.
- **`frontend`**: `ghcr.io/romulus10/local-forge-frontend` — React + Vite + TypeScript UI served via Nginx, proxying `/api` and `/ws` to `backend`.
