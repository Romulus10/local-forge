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

describe("KanbanBoard shipping", () => {
  afterEach(cleanup);

  it("allows shipping a parent while a child is incomplete", () => {
    renderBoard([parent, child]);
    const shipButton = screen.getAllByTitle("Ship task")[0];
    expect((shipButton as HTMLButtonElement).disabled).toBe(false);
  });

  it("shows a ship action for subtasks", () => {
    renderBoard([parent, child]);
    expect(screen.getAllByTitle("Ship task")).toHaveLength(2);
  });

  it("ships an eligible parent when clicked", async () => {
    const { api } = await import("../api");
    vi.mocked(api.updateCard).mockResolvedValue({ ...parent, status: "shipping" });
    renderBoard([parent, child]);
    fireEvent.click(screen.getAllByTitle("Ship task")[1]);
    await waitFor(() => expect(api.updateCard).toHaveBeenCalledWith(child.id, { status: "shipping" }));
  });
});
