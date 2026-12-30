import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AutomationModal } from "./AutomationModal";
import { api } from "../api";

vi.mock("../api", () => ({
  api: {
    getPermissionSettings: vi.fn(),
    savePermissionSettings: vi.fn(),
    listMCPServers: vi.fn(),
    createMCPServer: vi.fn(),
    toggleMCPServer: vi.fn(),
    deleteMCPServer: vi.fn(),
    listSchedules: vi.fn(),
    createSchedule: vi.fn(),
    updateSchedule: vi.fn(),
    deleteSchedule: vi.fn(),
    runScheduleNow: vi.fn(),
  },
}));

describe("AutomationModal", () => {
  afterEach(() => cleanup());

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getPermissionSettings).mockResolvedValue({
      approval_policy: "off",
      valid_policies: ["off", "interactive_only", "always"],
    });
    vi.mocked(api.savePermissionSettings).mockResolvedValue({
      approval_policy: "interactive_only",
      valid_policies: ["off", "interactive_only", "always"],
    });
    vi.mocked(api.listMCPServers).mockResolvedValue([]);
    vi.mocked(api.listSchedules).mockResolvedValue([]);
  });

  it("saves approval policy, manages MCP servers, and runs schedules", async () => {
    vi.mocked(api.createMCPServer).mockResolvedValue({
      id: 1,
      name: "notes",
      command: "python3",
      args: ["notes.py"],
      env: {},
      enabled: true,
      created_at: "2026-01-01",
      updated_at: "2026-01-01",
    });
    vi.mocked(api.deleteMCPServer).mockResolvedValue({ ok: true });
    vi.mocked(api.createSchedule).mockResolvedValue({
      id: 10,
      project_id: 1,
      name: "Reindex",
      prompt: "",
      job_type: "rag_reindex",
      interval_seconds: 3600,
      enabled: true,
      last_run_at: null,
      last_result: "",
      last_error: "",
      created_at: "2026-01-01",
      updated_at: "2026-01-01",
    });
    vi.mocked(api.runScheduleNow).mockResolvedValue({
      id: 10,
      project_id: 1,
      name: "Reindex",
      prompt: "",
      job_type: "rag_reindex",
      interval_seconds: 3600,
      enabled: true,
      last_run_at: "2026-01-01T00:00:00Z",
      last_result: "Indexed 2 files.",
      last_error: "",
      created_at: "2026-01-01",
      updated_at: "2026-01-01",
    });

    render(
      <AutomationModal
        open
        activeProjectId={1}
        projects={[{ id: 1, name: "demo", path: "/p/demo", description: "", created_at: "2026-01-01" }]}
        onClose={vi.fn()}
      />
    );

    // Safety policy tab
    fireEvent.change(screen.getByLabelText("Approval Policy"), { target: { value: "interactive_only" } });
    fireEvent.click(screen.getByRole("button", { name: "Save Policy" }));
    await waitFor(() => expect(api.savePermissionSettings).toHaveBeenCalledWith("interactive_only"));

    // MCP Servers tab
    fireEvent.click(screen.getByRole("button", { name: /MCP Servers/ }));
    fireEvent.change(screen.getByPlaceholderText("Name (e.g. fs)"), { target: { value: "notes" } });
    fireEvent.change(screen.getByPlaceholderText("Command (e.g. npx)"), { target: { value: "python3" } });
    fireEvent.change(screen.getByPlaceholderText("Args (space-sep)"), { target: { value: "notes.py" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    await waitFor(() => expect(screen.getByText("notes")).toBeTruthy());

    fireEvent.click(screen.getByRole("button", { name: "Delete MCP server notes" }));
    await waitFor(() => expect(api.deleteMCPServer).toHaveBeenCalledWith(1));

    // Scheduled Jobs tab
    fireEvent.click(screen.getByRole("button", { name: /Scheduled Jobs/ }));
    fireEvent.change(screen.getByPlaceholderText("Job name"), { target: { value: "Reindex" } });
    fireEvent.click(screen.getByRole("button", { name: "Add Schedule" }));
    await waitFor(() => expect(screen.getByText("Reindex")).toBeTruthy());

    fireEvent.click(screen.getByRole("button", { name: "Run schedule Reindex" }));
    await waitFor(() => expect(screen.getByText("Indexed 2 files.")).toBeTruthy());
  });
});
