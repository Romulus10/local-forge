import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../api";
import LearningTab from "./LearningTab";

describe("LearningTab", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders memories and skills, deletes memory, and toggles skill", async () => {
    const deleteMemorySpy = vi.spyOn(api, "deleteMemory").mockResolvedValue({ ok: true });
    const toggleSkillSpy = vi.spyOn(api, "toggleSkill").mockResolvedValue({
      id: 10,
      name: "Run Vitest",
      description: "Verify frontend tests",
      instructions: "npm test",
      enabled: 0,
      use_count: 3,
      fail_count: 0,
      triggers: "",
      updated_at: "2026-12-14T00:00:00Z",
    });

    const onMemoryDeleted = vi.fn();
    const onSkillUpdated = vi.fn();

    render(
      <LearningTab
        activeProject={{
          id: 1,
          name: "Demo",
          description: "",
          path: "/tmp/demo",
          created_at: "2026-12-14T00:00:00Z",
        }}
        memories={[
          {
            id: 5,
            project_id: 1,
            content: "Always run npm test after edits",
            tags: "testing",
            created_at: "2026-12-14T00:00:00Z",
          },
        ]}
        skills={[
          {
            id: 10,
            name: "Run Vitest",
            description: "Verify frontend tests",
            instructions: "npm test",
            enabled: 1,
            use_count: 3,
            fail_count: 0,
            triggers: "",
            updated_at: "2026-12-14T00:00:00Z",
          },
        ]}
        onMemoryDeleted={onMemoryDeleted}
        onSkillUpdated={onSkillUpdated}
      />
    );

    expect(screen.getByText("Project Memories (Demo)")).toBeTruthy();
    expect(screen.getByText("Always run npm test after edits")).toBeTruthy();
    expect(screen.getByText("Run Vitest")).toBeTruthy();

    // Delete memory
    const buttons = screen.getAllByRole("button");
    fireEvent.click(buttons[0]);
    await waitFor(() => {
      expect(deleteMemorySpy).toHaveBeenCalledWith(5);
      expect(onMemoryDeleted).toHaveBeenCalledWith(5);
    });

    // Toggle skill
    fireEvent.click(screen.getByRole("button", { name: "Enabled" }));
    await waitFor(() => {
      expect(toggleSkillSpy).toHaveBeenCalledWith(10, false);
      expect(onSkillUpdated).toHaveBeenCalledWith(expect.objectContaining({ id: 10, enabled: 0 }));
    });
  });

  it("renders empty states when no memories or skills exist", () => {
    render(
      <LearningTab
        activeProject={null}
        memories={[]}
        skills={[]}
        onMemoryDeleted={vi.fn()}
        onSkillUpdated={vi.fn()}
      />
    );

    expect(screen.getByText(/No memories yet/i)).toBeTruthy();
    expect(screen.getByText(/No skills learned yet/i)).toBeTruthy();
  });
});
