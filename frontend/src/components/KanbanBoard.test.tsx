import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import KanbanBoard from "./KanbanBoard";
import type { Card } from "../types";

vi.mock("../api", () => ({ api: { updateCard: vi.fn() } }));

const parent: Card = {
  id: 100,
  project_id: 1,
  parent_card_id: null,
  title: "Parent task",
  description: "",
  status: "reviewing",
  priority: 0,
  blocked_by: [],
  created_at: "2026-01-01",
  updated_at: "2026-01-01",
};
const child: Card = {
  ...parent,
  id: 101,
  parent_card_id: parent.id,
  title: "Incomplete child",
  status: "reviewing",
};

function renderBoard(cards: Card[]) {
  return render(
    <KanbanBoard
      cards={cards}
      setCards={vi.fn()}
      selectedCardId={null}
      onSelectCard={vi.fn()}
      newCardTitle=""
      onNewCardTitleChange={vi.fn()}
      onCreateCard={vi.fn()}
      onPlanTask={vi.fn()}
      onOpenReview={vi.fn()}
      onPromoteSubtasks={vi.fn()}
      onDeleteCard={vi.fn()}
      mobileHidden={false}
    />,
  );
}

describe("KanbanBoard parent shipping eligibility", () => {
  afterEach(cleanup);

  it("disables parent shipping while a child is incomplete", () => {
    renderBoard([parent, child]);
    const shipButton = screen.getByTitle("Complete all subtasks before shipping");
    expect((shipButton as HTMLButtonElement).disabled).toBe(true);
  });

  it("allows parent shipping when every child is done", () => {
    renderBoard([parent, { ...child, status: "done" }]);
    const shipButton = screen.getByTitle("Ship task");
    expect((shipButton as HTMLButtonElement).disabled).toBe(false);
  });

  it("ships an eligible parent when clicked", async () => {
    const { api } = await import("../api");
    vi.mocked(api.updateCard).mockResolvedValue({ ...parent, status: "shipping" });
    renderBoard([parent, { ...child, status: "done" }]);
    fireEvent.click(screen.getByTitle("Ship task"));
    await waitFor(() => expect(api.updateCard).toHaveBeenCalledWith(parent.id, { status: "shipping" }));
  });
});
