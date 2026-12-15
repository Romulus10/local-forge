import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../api";
import { Card } from "../types";
import { ReviewModal } from "./ReviewModal";

const sampleCard: Card = {
  id: 77,
  project_id: 1,
  parent_card_id: null,
  title: "Implement auth",
  description: "Add login",
  status: "in_progress",
  priority: 1,
  branch_name: "feat/auth",
  blocked_by: [],
  created_at: "2026-12-14T10:00:00Z",
  updated_at: "2026-12-14T10:00:00Z",
};

describe("ReviewModal", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("supports edit mode saveFile", async () => {
    vi.spyOn(api, "getCardDiff").mockResolvedValue({
      is_git: true,
      branch_name: "feat/auth",
      files: [
        {
          path: "src/auth.ts",
          status: "modified",
          diff: "@@ -1 +1 @@\n-old\n+new",
          content: "export const auth = true;",
        },
      ],
    });
    const saveFileSpy = vi.spyOn(api, "saveFile").mockResolvedValue({ ok: true });

    render(<ReviewModal card={sampleCard} onClose={vi.fn()} onSubmitted={vi.fn()} />);

    await screen.findAllByText("src/auth.ts");

    // Switch to Edit mode
    fireEvent.click(screen.getByRole("button", { name: /^Edit$/i }));
    const editor = screen.getByDisplayValue("export const auth = true;");
    fireEvent.change(editor, { target: { value: "export const auth = false;" } });

    fireEvent.click(screen.getByRole("button", { name: /^Save$/i }));
    await waitFor(() => {
      expect(saveFileSpy).toHaveBeenCalledWith(1, "src/auth.ts", "export const auth = false;", 77);
    });
  });

  it("approves the review and starts shipping", async () => {
    vi.spyOn(api, "getCardDiff").mockResolvedValue({ is_git: true, files: [] });
    const submitReviewSpy = vi.spyOn(api, "submitReview").mockResolvedValue({ ok: true, created_children: [] });
    const onClose = vi.fn();
    const onSubmitted = vi.fn();

    render(<ReviewModal card={sampleCard} onClose={onClose} onSubmitted={onSubmitted} />);

    fireEvent.click((await screen.findAllByRole("button", { name: "Approve & Ship" }))[0]);
    await waitFor(() => {
      expect(submitReviewSpy).toHaveBeenCalledWith(77, [], true);
    });
  });
});
