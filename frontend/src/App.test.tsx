import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { ReviewModal } from "./components/ReviewModal";
import { api } from "./api";

vi.mock("./api", () => ({
  api: {
    health: vi.fn(),
    listProjects: vi.fn(),
    createProject: vi.fn(),
    listCards: vi.fn(),
    createCard: vi.fn(),
    planTask: vi.fn(),
    promoteSubtasks: vi.fn(),
    updateCard: vi.fn(),
    deleteCard: vi.fn(),
    listMessages: vi.fn(),
    sendChat: vi.fn(),
    listMemories: vi.fn(),
    deleteMemory: vi.fn(),
    listSkills: vi.fn(),
    toggleSkill: vi.fn(),
    deleteSkill: vi.fn(),
    getCardDiff: vi.fn(),
    saveFile: vi.fn(),
    submitReview: vi.fn(),
    shipCard: vi.fn(),
    getGitSettings: vi.fn(),
    saveGitSettings: vi.fn(),
    getMindMap: vi.fn(),
    annotateMindMapNode: vi.fn(),
    listInbox: vi.fn(),
    getQueue: vi.fn().mockResolvedValue({ current: null, pending: [], llm: { queued: 0, in_flight: false } }),
    updateInboxItem: vi.fn(),
    markAllInboxRead: vi.fn(),
    deleteInboxItem: vi.fn(),
  },
}));

describe("Local Forge UI", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    Element.prototype.scrollIntoView = vi.fn();
    (globalThis as unknown as { WebSocket: unknown }).WebSocket = vi.fn(() => ({
      close: vi.fn(),
      onmessage: null,
    }));

    vi.mocked(api.health).mockResolvedValue({ status: "ok", llm_connected: true, model: "qwen3.5-9b-q3_k_m" });
    vi.mocked(api.listProjects).mockResolvedValue([
      { id: 1, name: "demo", path: "/projects/demo", description: "", created_at: "2026-01-01" },
    ]);
    vi.mocked(api.listCards).mockResolvedValue([
      {
        id: 100,
        project_id: 1,
        parent_card_id: null,
        title: "Decomposed Epic",
        description: "",
        status: "on_deck",
        priority: 0,
        created_at: "2026-01-01",
        updated_at: "2026-01-01",
      },
      {
        id: 101,
        project_id: 1,
        parent_card_id: 100,
        title: "Atomic Step 1",
        description: "",
        status: "on_deck",
        priority: 101,
        created_at: "2026-01-01",
        updated_at: "2026-01-01",
      },
    ]);
    vi.mocked(api.listMessages).mockResolvedValue([]);
    vi.mocked(api.listMemories).mockResolvedValue([]);
    vi.mocked(api.listSkills).mockResolvedValue([]);
    vi.mocked(api.getMindMap).mockResolvedValue({
      root: { id: ".", name: "demo", kind: "dir", children: [], symbols: [] },
    });
    vi.mocked(api.listInbox).mockResolvedValue([
      {
        id: 7,
        project_id: 1,
        project_name: "demo",
        card_id: 100,
        card_title: "Decomposed Epic",
        card_status: "on_deck",
        category: "triage",
        title: "Triage Split: Decomposed Epic (1 subtasks)",
        body: "Decomposed ticket #100 into 1 atomic subtasks staged in On Deck.",
        is_read: 0,
        archived: 0,
        created_at: "2026-01-01",
      },
    ]);
    vi.mocked(api.updateInboxItem).mockResolvedValue({
      id: 7,
      project_id: 1,
      project_name: "demo",
      card_id: 100,
      card_title: "Decomposed Epic",
      card_status: "on_deck",
      category: "triage",
      title: "Triage Split: Decomposed Epic (1 subtasks)",
      body: "Decomposed ticket #100 into 1 atomic subtasks staged in On Deck.",
      is_read: 1,
      archived: 0,
      created_at: "2026-01-01",
    });
  });

  it("renders 8-column Kanban workflow (including Triage & Breakdown) and Promote Subtasks to Ready", async () => {
    vi.mocked(api.planTask).mockResolvedValue({
      id: 10,
      project_id: 1,
      parent_card_id: null,
      title: "Build auth",
      description: "",
      status: "triage",
      priority: 0,
      created_at: "2026-01-01",
      updated_at: "2026-01-01",
    });
    vi.mocked(api.promoteSubtasks).mockResolvedValue({ ok: true, promoted: 1 });

    render(<App />);
    await waitFor(() => expect(screen.getByText("CODEBASE MIND MAP")).toBeTruthy());

    fireEvent.click(screen.getByText("Kanban & Comms"));

    for (const col of ["Backlog", "Triage", "Breakdown", "On Deck", "Ready", "In Progress", "Reviewing", "Done"]) {
      expect(screen.getAllByText(col).length).toBeGreaterThan(0);
    }

    const titleInput = screen.getByPlaceholderText("New task title...");
    fireEvent.change(titleInput, { target: { value: "Build auth" } });
    fireEvent.click(screen.getByText("Add to Triage"));
    await waitFor(() => expect(api.planTask).toHaveBeenCalledWith(1, "Build auth", ""));

    fireEvent.click(screen.getByText("Promote 1 Subtasks to Ready"));
    await waitFor(() => expect(api.promoteSubtasks).toHaveBeenCalledWith(100));
  });

  it("displays unread Inbox count and allows inline Promote Subtasks and Jump to Card from Inbox", async () => {
    vi.mocked(api.promoteSubtasks).mockResolvedValue({ ok: true, promoted: 1 });

    render(<App />);
    await waitFor(() => expect(screen.getAllByText("Inbox (1)").length).toBeGreaterThan(0));

    fireEvent.click(screen.getAllByText("Inbox (1)")[0]);
    await waitFor(() => expect(screen.getByText("AGENT DISPATCHES (1)")).toBeTruthy());
    expect(screen.getByText(/Decomposed ticket #100/)).toBeTruthy();

    fireEvent.click(screen.getByText("Promote Subtasks to Ready"));
    await waitFor(() => expect(api.promoteSubtasks).toHaveBeenCalledWith(100));

    fireEvent.click(screen.getByText("Jump to Card"));
    await waitFor(() => expect(screen.getByText("TASK #100 COMMS")).toBeTruthy());
  });

  it("submits review comments as child tasks in ReviewModal", async () => {
    vi.mocked(api.getCardDiff).mockResolvedValue({
      is_git: true,
      files: [{ path: "app.py", status: "M", diff: "+return 1", content: "return 1" }],
    });
    vi.mocked(api.submitReview).mockResolvedValue({ ok: true, created_children: [] });

    const onClose = vi.fn();
    const onSubmitted = vi.fn();
    render(
      <ReviewModal
        card={{
          id: 5,
          project_id: 1,
          parent_card_id: null,
          title: "Fix bug",
          description: "",
          status: "reviewing",
          priority: 0,
          created_at: "2026-01-01",
          updated_at: "2026-01-01",
        }}
        onClose={onClose}
        onSubmitted={onSubmitted}
      />
    );

    await waitFor(() => expect(screen.getByText("+return 1")).toBeTruthy());
    fireEvent.change(screen.getByPlaceholderText("Line #"), { target: { value: "12" } });
    fireEvent.change(screen.getByPlaceholderText("Comment..."), { target: { value: "Handle None" } });
    fireEvent.keyDown(screen.getByPlaceholderText("Comment..."), { key: "Enter" });

    fireEvent.click(screen.getByText("Submit Review (1 task)"));
    await waitFor(() =>
      expect(api.submitReview).toHaveBeenCalledWith(
        5,
        [{ file_path: "app.py", line_number: 12, comment: "Handle None" }],
        false
      )
    );
  });

  it("allows Commit & Ship on a root parent card with an active Git worktree", async () => {
    vi.mocked(api.getCardDiff).mockResolvedValue({
      is_git: true,
      is_root_card: true,
      worktree_active: true,
      branch_name: "forge/task-100-epic",
      base_branch: "main",
      has_origin: true,
      commits: ["a1b2c3d task(#101): Step 1"],
      files: [{ path: "app.py", status: "M", diff: "+VALUE = 42", content: "VALUE = 42" }],
    });
    vi.mocked(api.shipCard).mockResolvedValue({
      ok: true,
      merged: true,
      pushed_ref: "origin/main",
      worktree_cleaned: true,
    });

    const onClose = vi.fn();
    const onSubmitted = vi.fn();
    render(
      <ReviewModal
        card={{
          id: 100,
          project_id: 1,
          parent_card_id: null,
          title: "Epic Feature",
          description: "",
          status: "reviewing",
          priority: 0,
          branch_name: "forge/task-100-epic",
          base_branch: "main",
          created_at: "2026-01-01",
          updated_at: "2026-01-01",
        }}
        onClose={onClose}
        onSubmitted={onSubmitted}
      />
    );

    await waitFor(() => expect(screen.getByText("Commit & Ship Worktree")).toBeTruthy());
    expect(screen.getByText("a1b2c3d task(#101): Step 1")).toBeTruthy();

    fireEvent.click(screen.getByText("Commit & Ship"));
    await waitFor(() =>
      expect(api.shipCard).toHaveBeenCalledWith(100, {
        commit_message: "feat: Epic Feature (#100)",
        merge_to_base: true,
        squash: false,
        push_to_origin: false,
        cleanup_worktree: true,
      })
    );
  });
});
