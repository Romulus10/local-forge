import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { ReviewModal } from "./components/ReviewModal";
import { api } from "./api";

vi.mock("./api", () => ({
  api: {
    health: vi.fn(),
    listProjects: vi.fn(),
    listProjectDirectories: vi.fn(),
    createProject: vi.fn(),
    listAllCards: vi.fn(),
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
    getGitSettings: vi.fn(),
    saveGitSettings: vi.fn(),
    getMindMap: vi.fn(),
    annotateMindMapNode: vi.fn(),
    listInbox: vi.fn(),
    getQueue: vi.fn().mockResolvedValue({ current: null, pending: [], llm: { queued: 0, in_flight: false } }),
    updateInboxItem: vi.fn(),
    markAllInboxRead: vi.fn(),
    deleteInboxItem: vi.fn(),
    listApprovals: vi.fn().mockResolvedValue([]),
    resolveApproval: vi.fn().mockResolvedValue({ ok: true, approved: true }),
    cancelActiveTask: vi.fn().mockResolvedValue({ ok: true, cancelled: true }),
    getPermissionSettings: vi.fn().mockResolvedValue({ approval_policy: "off", valid_policies: ["off", "interactive_only", "always"] }),
    savePermissionSettings: vi.fn(),
    listMCPServers: vi.fn().mockResolvedValue([]),
    createMCPServer: vi.fn(),
    deleteMCPServer: vi.fn(),
    toggleMCPServer: vi.fn(),
    listSchedules: vi.fn().mockResolvedValue([]),
    createSchedule: vi.fn(),
    updateSchedule: vi.fn(),
    deleteSchedule: vi.fn(),
    runScheduleNow: vi.fn(),
    indexProjectRag: vi.fn(),
    searchProjectRag: vi.fn(),
    listProjectRagDocuments: vi.fn().mockResolvedValue([]),
  },
}));

describe("Local Forge UI", () => {
  afterEach(() => {
    cleanup();
  });

  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    Element.prototype.scrollIntoView = vi.fn();
    (globalThis as unknown as { WebSocket: unknown }).WebSocket = vi.fn(() => ({
      close: vi.fn(),
      onmessage: null,
    }));

    vi.mocked(api.health).mockResolvedValue({ status: "ok", llm_connected: true, model: "qwen3.5-9b-q3_k_m" });
    vi.mocked(api.listProjects).mockResolvedValue([
      { id: 1, name: "demo", path: "/projects/demo", relative_path: "demo", description: "", created_at: "2026-01-01" },
      { id: 2, name: "beta-service", path: "/projects/beta-service", relative_path: "beta-service", description: "", created_at: "2026-01-01" },
    ]);
    vi.mocked(api.listProjectDirectories).mockResolvedValue({
      current_path: "",
      parent_path: null,
      directories: [
        { name: "demo", path: "demo" },
        { name: "beta-service", path: "beta-service" },
      ],
    });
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
    vi.mocked(api.listAllCards).mockResolvedValue([
      {
        id: 100,
        project_id: 1,
        project_name: "demo",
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
        project_name: "demo",
        parent_card_id: 100,
        title: "Atomic Step 1",
        description: "",
        status: "on_deck",
        priority: 101,
        created_at: "2026-01-01",
        updated_at: "2026-01-01",
      },
      {
        id: 205,
        project_id: 2,
        project_name: "beta-service",
        parent_card_id: null,
        title: "Deploy pipeline",
        description: "Ship pipeline updates",
        status: "reviewing",
        priority: 5,
        created_at: "2026-01-02",
        updated_at: "2026-01-02",
      },
      {
        id: 206,
        project_id: 2,
        project_name: "beta-service",
        parent_card_id: null,
        title: "Old finished job",
        description: "",
        status: "done",
        priority: 1,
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
      {
        id: 8,
        project_id: 2,
        project_name: "beta-service",
        card_id: 205,
        card_title: "Deploy pipeline",
        card_status: "reviewing",
        category: "review",
        title: "Ready for Review: Deploy pipeline",
        body: "Completed pipeline updates for beta-service.",
        is_read: 0,
        archived: 0,
        created_at: "2026-01-02",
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
    vi.mocked(api.markAllInboxRead).mockResolvedValue({ ok: true, marked_read: 2 });
  });

  it("browses mounted project directories and opens an existing project", async () => {
    render(<App />);
    fireEvent.click(screen.getByRole("button", { name: "Browse mounted project directories" }));
    const picker = screen.getByRole("dialog", { name: "Browse mounted directories" });
    await waitFor(() => expect(picker.textContent).toContain("beta-service"));
    expect(picker.textContent).toContain("demo");

    fireEvent.click(screen.getAllByRole("button", { name: "Open project" })[1]);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Browse mounted directories" })).toBeNull());
    await waitFor(() => expect(api.listCards).toHaveBeenCalledWith(2));
    expect(api.listProjectDirectories).toHaveBeenCalledWith("");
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
    await waitFor(() => expect(api.planTask).toHaveBeenCalledWith(1, "Build auth", "", 0));

    fireEvent.click(screen.getByText("Promote 1 Subtasks to Ready"));
    await waitFor(() => expect(api.promoteSubtasks).toHaveBeenCalledWith(100));
  });

  it("places unified all-projects Inbox above Projects in sidebar and supports inline actions", async () => {
    vi.mocked(api.promoteSubtasks).mockResolvedValue({ ok: true, promoted: 1 });

    const { container } = render(<App />);
    const sidebar = container.querySelector("aside.sidebar") as HTMLElement;
    const header = container.querySelector("header") as HTMLElement;

    await waitFor(() => expect(sidebar.textContent).toContain("Inbox"));
    expect(sidebar.textContent).toContain("2");
    expect(header.textContent).not.toContain("Inbox");

    const sidebarInboxBtn = Array.from(sidebar.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Inbox")
    ) as HTMLButtonElement;
    const projectsHeading = Array.from(sidebar.querySelectorAll("div")).find(
      (d) => d.textContent?.trim() === "Projects"
    ) as HTMLElement;

    expect(sidebarInboxBtn).toBeTruthy();
    expect(projectsHeading).toBeTruthy();
    expect(
      Boolean(sidebarInboxBtn.compareDocumentPosition(projectsHeading) & Node.DOCUMENT_POSITION_FOLLOWING)
    ).toBe(true);

    fireEvent.click(sidebarInboxBtn);
    await waitFor(() => expect(screen.getByText("AGENT DISPATCHES (2)")).toBeTruthy());
    expect(header.textContent).toContain("INBOX");
    expect(header.textContent).toContain("All Projects");
    expect(screen.queryByText("Kanban & Comms")).toBeNull();

    // Shows dispatches from all projects together without per-project split scope buttons
    expect(screen.getAllByText("Triage Split: Decomposed Epic (1 subtasks)").length).toBeGreaterThan(0);
    expect(screen.getByText("Ready for Review: Deploy pipeline")).toBeTruthy();
    expect(screen.getByText(/Decomposed ticket #100/)).toBeTruthy();

    fireEvent.click(screen.getByText("Mark All Read"));
    await waitFor(() => expect(api.markAllInboxRead).toHaveBeenCalledWith());

    fireEvent.click(screen.getByText("Promote Subtasks to Ready"));
    await waitFor(() => expect(api.promoteSubtasks).toHaveBeenCalledWith(100));

    fireEvent.click(screen.getByText("Jump to Card"));
    await waitFor(() => expect(screen.getByText("TASK #100 COMMS")).toBeTruthy());

    // Clicking a project from global Inbox returns to the project workspace
    fireEvent.click(sidebarInboxBtn);
    await waitFor(() => expect(screen.getByText("AGENT DISPATCHES (2)")).toBeTruthy());
    const betaProjBtn = Array.from(sidebar.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("beta-service")
    ) as HTMLButtonElement;
    fireEvent.click(betaProjBtn);
    await waitFor(() => expect(header.textContent).toContain("BETA-SERVICE"));
    expect(screen.getByText("Kanban & Comms")).toBeTruthy();
  });

  it("places Global Kanban between Inbox and Projects with project tags, filtering, in-flight toggle, and jump-to-card", async () => {
    vi.mocked(api.planTask).mockResolvedValue({
      id: 300,
      project_id: 2,
      parent_card_id: null,
      title: "New beta task",
      description: "",
      status: "triage",
      priority: 0,
      created_at: "2026-01-03",
      updated_at: "2026-01-03",
    });

    const { container, unmount } = render(<App />);
    const sidebar = container.querySelector("aside.sidebar") as HTMLElement;
    const header = container.querySelector("header") as HTMLElement;

    await waitFor(() => expect(sidebar.textContent).toContain("Global Kanban"));

    const sidebarInboxBtn = Array.from(sidebar.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Inbox")
    ) as HTMLButtonElement;
    const sidebarGlobalKanbanBtn = Array.from(sidebar.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Global Kanban")
    ) as HTMLButtonElement;
    const projectsHeading = Array.from(sidebar.querySelectorAll("div")).find(
      (d) => d.textContent?.trim() === "Projects"
    ) as HTMLElement;

    // Sidebar ordering: Inbox -> Global Kanban -> Projects
    expect(
      Boolean(sidebarInboxBtn.compareDocumentPosition(sidebarGlobalKanbanBtn) & Node.DOCUMENT_POSITION_FOLLOWING)
    ).toBe(true);
    expect(
      Boolean(sidebarGlobalKanbanBtn.compareDocumentPosition(projectsHeading) & Node.DOCUMENT_POSITION_FOLLOWING)
    ).toBe(true);
    // In-flight badge counts 3 (2 on_deck + 1 reviewing; excludes 1 done card)
    expect(sidebarGlobalKanbanBtn.textContent).toContain("3");

    // Per-project Kanban remains unchanged (no project tags)
    fireEvent.click(screen.getByText("Kanban & Comms"));
    await waitFor(() => expect(screen.getByText("Decomposed Epic")).toBeTruthy());
    expect(screen.queryByTitle(/Open in .* workspace/)).toBeNull();

    // Open Global Kanban
    fireEvent.click(sidebarGlobalKanbanBtn);
    await waitFor(() => expect(header.textContent).toContain("GLOBAL KANBAN"));
    expect(header.textContent).toContain("All Projects");
    expect(container.querySelector(".chat-pane")).toBeNull();

    // All 8 columns + cards from both projects appear
    expect(screen.getByText("Decomposed Epic")).toBeTruthy();
    expect(screen.getByText("Deploy pipeline")).toBeTruthy();
    expect(screen.getByText("Old finished job")).toBeTruthy();

    // Project tags with deterministic per-project colors are rendered on tickets
    const demoTags = screen.getAllByTitle("Open in demo workspace");
    const betaTags = screen.getAllByTitle("Open in beta-service workspace");
    expect(demoTags.length).toBe(2);
    expect(betaTags.length).toBe(2);
    expect(demoTags[0].style.color).not.toEqual(betaTags[0].style.color);

    // Filter by project updates visible cards and syncs creation target project
    const filterSelect = screen.getByLabelText("Filter by project") as HTMLSelectElement;
    fireEvent.change(filterSelect, { target: { value: "2" } });
    expect(screen.queryByText("Decomposed Epic")).toBeNull();
    expect(screen.getByText("Deploy pipeline")).toBeTruthy();
    expect((screen.getByLabelText("Target project") as HTMLSelectElement).value).toBe("2");

    // Create a task in Triage for the selected target project
    fireEvent.change(screen.getByPlaceholderText("New task title..."), { target: { value: "New beta task" } });
    fireEvent.click(screen.getByText("Add to Triage"));
    await waitFor(() => expect(api.planTask).toHaveBeenCalledWith(2, "New beta task", "", 0));

    // Reset filter to All Projects and toggle In-flight only (hides Backlog & Done, persists in localStorage)
    fireEvent.change(filterSelect, { target: { value: "" } });
    const inFlightBtn = screen.getByText("In-flight only (3)");
    fireEvent.click(inFlightBtn);
    expect(localStorage.getItem("globalKanbanInFlightOnly")).toBe("1");
    expect(screen.queryByText("Old finished job")).toBeNull();
    expect(screen.getByText("Deploy pipeline")).toBeTruthy();

    // Clicking a card's project tag jumps directly to that card in its project Kanban & Comms workspace
    fireEvent.click(screen.getByTitle("Open in beta-service workspace"));
    await waitFor(() => expect(screen.getByText("TASK #205 COMMS")).toBeTruthy());
    expect(header.textContent).toContain("BETA-SERVICE");

    // Remounting preserves persisted In-flight only preference from localStorage
    unmount();
    const remount = render(<App />);
    const remountSidebar = remount.container.querySelector("aside.sidebar") as HTMLElement;
    await waitFor(() => expect(remountSidebar.textContent).toContain("Global Kanban"));
    const remountGlobalBtn = Array.from(remountSidebar.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Global Kanban")
    ) as HTMLButtonElement;
    fireEvent.click(remountGlobalBtn);
    await waitFor(() => expect(screen.getByText("Deploy pipeline")).toBeTruthy());
    expect(screen.queryByText("Old finished job")).toBeNull();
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

  it("displays and dismisses worker error banner from WebSocket error events", async () => {
    const sockets: Array<{ close: ReturnType<typeof vi.fn>; onmessage: ((ev: { data: string }) => void) | null }> = [];
    (globalThis as unknown as { WebSocket: unknown }).WebSocket = vi.fn(() => {
      const ws = { close: vi.fn(), onmessage: null as ((ev: { data: string }) => void) | null };
      sockets.push(ws);
      return ws;
    });

    render(<App />);
    await waitFor(() => expect(screen.getByText("CODEBASE MIND MAP")).toBeTruthy());
    expect(sockets.length).toBeGreaterThan(0);

    const activeWs = sockets[sockets.length - 1];
    expect(activeWs.onmessage).toBeTypeOf("function");

    activeWs.onmessage?.({
      data: JSON.stringify({ type: "error", data: "Card #101 (Execution) failed: LLM offline" }),
    });

    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("Card #101 (Execution) failed: LLM offline"));

    fireEvent.click(screen.getByLabelText("Dismiss error"));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  });

  it("displays retry badge and backoff countdown on re-queued chips in QueueBar", async () => {
    vi.mocked(api.getQueue).mockResolvedValueOnce({
      current: null,
      pending: [
        {
          card_id: 201,
          project_id: 1,
          title: "Retry triage task",
          stage: "triage",
          stage_label: "Discovery & Planning",
          priority: 3,
          position: 1,
          retry_count: 2,
          retry_after: "2026-12-12T15:00:00Z",
          retry_in_seconds: 45,
          last_error: "Error: LLM offline",
        },
        {
          card_id: 202,
          project_id: 1,
          title: "Ready retry task",
          stage: "breakdown",
          stage_label: "Breakdown",
          priority: 1,
          position: 2,
          retry_count: 1,
          retry_after: null,
          retry_in_seconds: 0,
          last_error: "Error: timeout",
        },
      ],
      llm: { queued: 0, in_flight: false },
    });

    render(<App />);
    await waitFor(() => expect(screen.getByTestId("queue-retry-201")).toBeTruthy());
    expect(screen.getByTestId("queue-retry-201").textContent).toBe("retry #2 · 45s");
    expect(screen.getByTestId("queue-retry-202").textContent).toBe("retry #1");
  });

  it("updates sidebar LLM status and QueueBar live over WebSocket from starting to loading to ready without error banner", async () => {
    const sockets: Array<{ close: ReturnType<typeof vi.fn>; onmessage: ((ev: { data: string }) => void) | null }> = [];
    (globalThis as unknown as { WebSocket: unknown }).WebSocket = vi.fn(() => {
      const ws = { close: vi.fn(), onmessage: null as ((ev: { data: string }) => void) | null };
      sockets.push(ws);
      return ws;
    });

    vi.mocked(api.health).mockResolvedValue({
      status: "ok",
      llm_connected: false,
      llm_state: "starting",
      model: "qwen3.5-9b-q3_k_m",
    });
    vi.mocked(api.getQueue).mockResolvedValue({
      current: null,
      pending: [
        {
          card_id: 101,
          project_id: 1,
          title: "Atomic Step 1",
          stage: "ready",
          stage_label: "Execution",
          priority: 1,
          position: 1,
          retry_count: 0,
          retry_after: null,
          retry_in_seconds: 0,
          last_error: null,
        },
      ],
      llm: { queued: 0, in_flight: false },
    });

    render(<App />);
    await waitFor(() => expect(screen.getByTestId("llm-status-badge").textContent).toContain("STARTING LLM: qwen3.5-9b-q3_k_m"));
    await waitFor(() => expect(screen.getByTestId("queue-status-text").textContent).toContain("waiting for LLM (starting)"));
    expect(screen.queryByRole("alert")).toBeNull();

    const activeWs = sockets[sockets.length - 1];
    activeWs.onmessage?.({
      data: JSON.stringify({
        type: "llm_status",
        data: { state: "loading", connected: false, model: "qwen3.5-9b-q3_k_m" },
      }),
    });

    await waitFor(() => expect(screen.getByTestId("llm-status-badge").textContent).toContain("LOADING MODEL: qwen3.5-9b-q3_k_m"));
    await waitFor(() => expect(screen.getByTestId("queue-status-text").textContent).toContain("waiting for LLM (loading model)"));

    activeWs.onmessage?.({
      data: JSON.stringify({
        type: "llm_status",
        data: { state: "ready", connected: true, model: "qwen3.5-9b-q3_k_m" },
      }),
    });

    await waitFor(() => expect(screen.getByTestId("llm-status-badge").textContent).toContain("ONLINE: qwen3.5-9b-q3_k_m"));
    await waitFor(() => expect(screen.getByTestId("queue-status-text").textContent).toContain("idle · 1 waiting"));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("allows queueing chat while LLM is loading and handles Mind Map annotate 503 gracefully", async () => {
    const sockets: Array<{ close: ReturnType<typeof vi.fn>; onmessage: ((ev: { data: string }) => void) | null }> = [];
    (globalThis as unknown as { WebSocket: unknown }).WebSocket = vi.fn(() => {
      const ws = { close: vi.fn(), onmessage: null as ((ev: { data: string }) => void) | null };
      sockets.push(ws);
      return ws;
    });

    vi.mocked(api.health).mockResolvedValue({
      status: "ok",
      llm_connected: false,
      llm_state: "loading",
      model: "qwen3.5-9b-q3_k_m",
    });
    vi.mocked(api.annotateMindMapNode).mockRejectedValueOnce(
      new Error(JSON.stringify({ detail: "LLM is still loading the model; please try again shortly." }))
    );
    vi.mocked(api.sendChat).mockResolvedValue({ status: "started" });

    render(<App />);
    await waitFor(() => expect(screen.getByText("CODEBASE MIND MAP")).toBeTruthy());

    fireEvent.click(screen.getByText("AI Annotate"));
    await waitFor(() =>
      expect(screen.getByTestId("mindmap-annotate-notice").textContent).toContain(
        "LLM is still loading the model; please try again shortly."
      )
    );
    expect(screen.queryByRole("alert")).toBeNull();

    fireEvent.click(screen.getByText("Kanban & Comms"));
    const input = await waitFor(() => screen.getByPlaceholderText("Message the agent (queues until LLM is ready)..."));
    fireEvent.change(input, { target: { value: "Hello while warming up" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(api.sendChat).toHaveBeenCalledWith(1, "Hello while warming up", null));

    const activeWs = sockets[sockets.length - 1];
    activeWs.onmessage?.({
      data: JSON.stringify({ type: "agent_status", data: { busy: true, project_id: 1, card_id: null } }),
    });

    await waitFor(() => expect(screen.getByTestId("comms-waiting-llm").textContent).toContain("Model is still loading"));
    expect(screen.getByText(/WAITING FOR LLM/)).toBeTruthy();
  });

  it("disables invalid triage/breakdown options and surfaces API 409 errors in the alert banner", async () => {
    vi.mocked(api.updateCard).mockRejectedValueOnce(
      new Error(JSON.stringify({ detail: "Subtask #101 cannot move to Breakdown." }))
    );
    vi.mocked(api.listCards).mockResolvedValueOnce([
      { id: 100, project_id: 1, parent_card_id: null, title: "Decomposed Epic", description: "", status: "on_deck", priority: 0, created_at: "2026-01-01", updated_at: "2026-01-01" },
      { id: 101, project_id: 1, parent_card_id: 100, title: "Atomic Step 1", description: "", status: "reviewing", priority: 101, created_at: "2026-01-01", updated_at: "2026-01-01" },
    ]);

    render(<App />);
    await waitFor(() => expect(screen.getByText("CODEBASE MIND MAP")).toBeTruthy());

    // Switch to Workspace Kanban where Parent #100 and Subtask #101 are shown
    fireEvent.click(screen.getByText("Kanban & Comms"));
    await waitFor(() => expect(screen.getByText("Atomic Step 1")).toBeTruthy());

    const subtaskCard = screen.getByText("Atomic Step 1").closest("[draggable='true']") as HTMLElement;
    const subtaskSelect = subtaskCard.querySelector("select[aria-label='Card status']") as HTMLSelectElement;
    const subtaskBreakdownOpt = subtaskSelect.querySelector("option[value='breakdown']") as HTMLOptionElement;
    const subtaskTriageOpt = subtaskSelect.querySelector("option[value='triage']") as HTMLOptionElement;
    expect(subtaskBreakdownOpt.disabled).toBe(true);
    expect(subtaskTriageOpt.disabled).toBe(false);
    expect((subtaskSelect.querySelector("option[value='shipping']") as HTMLOptionElement).disabled).toBe(false);
    // Parent card #100 can move to both Triage and Breakdown.
    const parentCard = screen.getByText("Decomposed Epic").closest("[draggable='true']") as HTMLElement;
    const parentSelect = parentCard.querySelector("select[aria-label='Card status']") as HTMLSelectElement;
    expect((parentSelect.querySelector("option[value='triage']") as HTMLOptionElement).disabled).toBe(false);
    expect((parentSelect.querySelector("option[value='breakdown']") as HTMLOptionElement).disabled).toBe(false);

    // Failed move reverts status and surfaces the 409 detail in the alert banner.
    fireEvent.change(subtaskSelect, { target: { value: "triage" } });
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("Subtask #101 cannot move to Breakdown."));
    const revertedCard = screen.getByText("Atomic Step 1").closest("[draggable='true']") as HTMLElement;
    const revertedSelect = revertedCard.querySelector("select[aria-label='Card status']") as HTMLSelectElement;
    expect(revertedSelect.value).toBe("reviewing");

    // In Global Kanban, Done card #206 has both Triage and Breakdown disabled
    fireEvent.click(screen.getByText("Global Kanban"));
    await waitFor(() => expect(screen.getByText("Old finished job")).toBeTruthy());
    const doneCard = screen.getByText("Old finished job").closest("[draggable='true']") as HTMLElement;
    const doneSelect = doneCard.querySelector("select[aria-label='Card status']") as HTMLSelectElement;
    expect((doneSelect.querySelector("option[value='triage']") as HTMLOptionElement).disabled).toBe(true);
    expect((doneSelect.querySelector("option[value='breakdown']") as HTMLOptionElement).disabled).toBe(true);
  });

  it("handles WebSocket approval_requested, Approve click, and mid-turn Stop cancel", async () => {
    const sockets: Array<{ close: ReturnType<typeof vi.fn>; onmessage: ((ev: { data: string }) => void) | null }> = [];
    (globalThis as unknown as { WebSocket: unknown }).WebSocket = vi.fn(() => {
      const ws = { close: vi.fn(), onmessage: null };
      sockets.push(ws);
      return ws;
    });

    render(<App />);
    await waitFor(() => expect(screen.getByText("CODEBASE MIND MAP")).toBeTruthy());

    const ws = sockets[sockets.length - 1];
    ws.onmessage?.({
      data: JSON.stringify({
        type: "approval_requested",
        data: {
          approval_id: "apr-ws-1",
          tool_name: "run_command",
          arguments: { command: "echo ok" },
          tier: "system_exec",
        },
      }),
    });

    await waitFor(() => expect(screen.getByRole("region", { name: "Pending Tool Approvals" })).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(api.resolveApproval).toHaveBeenCalledWith("apr-ws-1", true));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Pending Tool Approvals" })).toBeNull());

    // Switch to Kanban & Comms and verify Stop button triggers cancelActiveTask
    fireEvent.click(screen.getByText("Kanban & Comms"));
    ws.onmessage?.({
      data: JSON.stringify({ type: "agent_status", data: { busy: true, project_id: 1, card_id: null } }),
    });
    const stopBtn = await waitFor(() => screen.getByRole("button", { name: "Stop generation" }));
    fireEvent.click(stopBtn);
    await waitFor(() => expect(api.cancelActiveTask).toHaveBeenCalledWith("chat:1"));
  });

  it("creates a general workspace and shows its DOCS badge", async () => {
    vi.mocked(api.createProject).mockResolvedValueOnce({
      id: 9,
      name: "Notes",
      path: "/projects/Notes",
      relative_path: "Notes",
      description: "",
      workspace_type: "general",
      created_at: "2026-01-01",
    });

    render(<App />);
    await waitFor(() => expect(screen.getByText("CODEBASE MIND MAP")).toBeTruthy());

    fireEvent.change(screen.getByPlaceholderText("New project..."), { target: { value: "Notes" } });
    fireEvent.change(screen.getByLabelText("Workspace type"), { target: { value: "general" } });
    fireEvent.click(screen.getByRole("button", { name: "Add project" }));

    await waitFor(() => expect(api.createProject).toHaveBeenCalledWith("Notes", "", undefined, "general"));
    await waitFor(() => expect(screen.getByText("DOCS")).toBeTruthy());
  });
});
