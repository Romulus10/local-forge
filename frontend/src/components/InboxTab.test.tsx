import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../api";
import { InboxItem } from "../types";
import { InboxTab } from "./InboxTab";

const sampleItems: InboxItem[] = [
  {
    id: 1,
    project_id: 1,
    project_name: "Demo",
    card_id: 101,
    card_title: "Task 101",
    card_status: "in_progress",
    category: "review",
    title: "PR Ready for Review",
    body: "All checks passed",
    is_read: 0,
    archived: 0,
    created_at: "2026-12-14T10:00:00Z",
  },
  {
    id: 2,
    project_id: 1,
    project_name: "Demo",
    card_id: 102,
    card_title: "Task 102",
    card_status: "in_progress",
    category: "verify_failed",
    title: "Build Failed",
    body: "Type error in App.tsx",
    is_read: 1,
    archived: 0,
    created_at: "2026-12-14T11:00:00Z",
  },
];

describe("InboxTab", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("filters by unread and archived, and supports archive and delete", async () => {
    const listInboxSpy = vi.spyOn(api, "listInbox").mockResolvedValue([
      {
        id: 3,
        project_id: 1,
        project_name: "Demo",
        card_id: 103,
        card_title: "Task 103",
        card_status: "done",
        category: "review",
        title: "Archived Dispatch",
        body: "Old item",
        is_read: 1,
        archived: 1,
        created_at: "2026-12-13T10:00:00Z",
      },
    ]);
    const updateSpy = vi.spyOn(api, "updateInboxItem").mockResolvedValue({ ...sampleItems[0], archived: 1 });
    const deleteSpy = vi.spyOn(api, "deleteInboxItem").mockResolvedValue({ ok: true });
    const onRefresh = vi.fn();

    render(
      <InboxTab
        items={sampleItems}
        onRefresh={onRefresh}
        onJumpToCard={vi.fn()}
        onOpenReview={vi.fn()}
      />
    );

    expect(screen.getByText("AGENT DISPATCHES (2)")).toBeTruthy();

    // Filter to unread
    fireEvent.click(screen.getByRole("button", { name: /Unread/i }));
    expect(screen.getByText("AGENT DISPATCHES (1)")).toBeTruthy();

    // Archive selected item
    const archiveBtn = screen.getByRole("button", { name: /^Archive$/i });
    fireEvent.click(archiveBtn);
    await waitFor(() => {
      expect(updateSpy).toHaveBeenCalledWith(1, { archived: true, is_read: true });
      expect(onRefresh).toHaveBeenCalled();
    });

    // Delete selected item
    fireEvent.click(archiveBtn.nextElementSibling as HTMLButtonElement);
    await waitFor(() => {
      expect(deleteSpy).toHaveBeenCalledWith(1);
    });

    // Filter to archived
    fireEvent.click(screen.getByRole("button", { name: /Archived/i }));
    await waitFor(() => {
      expect(listInboxSpy).toHaveBeenCalledWith(null, true);
      expect(screen.getAllByText("Archived Dispatch").length).toBeGreaterThan(0);
    });
  });
});
