import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import KanbanBoard from "./KanbanBoard";
import type { Card } from "../types";

vi.mock("../api", () => ({ api: { updateCard: vi.fn(), archiveMergedCards: vi.fn() } }));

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

describe("KanbanBoard merge preparation and subtask completion", () => {
  afterEach(cleanup);

  it("shows Prepare Merge only on top-level done cards and disables merge prep options on subtasks", () => {
    const doneParent: Card = { ...parent, status: "done" };
    const doneChild: Card = { ...child, status: "done" };
    renderBoard([doneParent, doneChild]);

    const prepButtons = screen.getAllByRole("button", { name: /Prepare Merge/i });
    expect(prepButtons).toHaveLength(1);

    const parentCardEl = screen.getByText("Parent task").closest("[draggable='true']") as HTMLElement;
    const childCardEl = screen.getByText("Incomplete child").closest("[draggable='true']") as HTMLElement;
    const parentSelect = parentCardEl.querySelector("select[aria-label='Card status']") as HTMLSelectElement;
    const childSelect = childCardEl.querySelector("select[aria-label='Card status']") as HTMLSelectElement;

    expect((parentSelect.querySelector("option[value='ready_to_merge']") as HTMLOptionElement).disabled).toBe(false);
    expect((parentSelect.querySelector("option[value='finalizing']") as HTMLOptionElement).disabled).toBe(false);
    expect((childSelect.querySelector("option[value='ready_to_merge']") as HTMLOptionElement).disabled).toBe(true);
    expect((childSelect.querySelector("option[value='finalizing']") as HTMLOptionElement).disabled).toBe(true);
  });

  it("counts done, safe_to_merge, and merged subtasks as complete and hides completed blockers", () => {
    const doneParent: Card = { ...parent, status: "safe_to_merge" };
    const cDone: Card = { ...child, id: 201, title: "Done child", status: "done" };
    const cSafe: Card = { ...child, id: 202, title: "Safe child", status: "safe_to_merge" };
    const cMerged: Card = { ...child, id: 203, title: "Merged child", status: "merged" };
    const cReview: Card = { ...child, id: 204, title: "Review child", status: "reviewing" };
    const blockedCard: Card = {
      ...parent,
      id: 300,
      title: "Blocked task",
      status: "on_deck",
      is_blocked: true,
      blocked_by: [
        { id: 202, title: "Safe child", status: "safe_to_merge" },
        { id: 203, title: "Merged child", status: "merged" },
        { id: 204, title: "Review child", status: "reviewing" },
      ],
    };
    const clearedBlockedCard: Card = {
      ...parent,
      id: 301,
      title: "Cleared task",
      status: "on_deck",
      is_blocked: true,
      blocked_by: [
        { id: 202, title: "Safe child", status: "safe_to_merge" },
        { id: 203, title: "Merged child", status: "merged" },
      ],
    };

    renderBoard([doneParent, cDone, cSafe, cMerged, cReview, blockedCard, clearedBlockedCard]);

    expect(screen.getByText("Subtasks: 3/4 complete")).toBeTruthy();
    expect(screen.getByText("Blocked by #204")).toBeTruthy();
    expect(screen.queryByText(/#202/)).toBeNull();
    expect(screen.queryByText(/#203/)).toBeNull();
    const clearedEl = screen.getByText("Cleared task").closest("[draggable='true']") as HTMLElement;
    expect(clearedEl.textContent).not.toContain("Blocked by");
  });

  it("blocks dragging a subtask into Ready to Merge without calling updateCard", async () => {
    const { api } = await import("../api");
    vi.mocked(api.updateCard).mockClear();
    const onError = vi.fn();
    const doneChild: Card = { ...child, status: "done" };
    render(
      <KanbanBoard
        cards={[parent, doneChild]}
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
        onError={onError}
      />,
    );

    const childCardEl = screen.getByText("Incomplete child").closest("[draggable='true']") as HTMLElement;
    const readyToMergeCol = screen.getByText("Ready to Merge", { selector: "span" }).parentElement?.parentElement as HTMLElement;
    const dataTransfer = {
      getData: () => String(doneChild.id),
      setData: vi.fn(),
      effectAllowed: "move",
    };
    fireEvent.dragStart(childCardEl, { dataTransfer });
    fireEvent.drop(readyToMergeCol, { dataTransfer });

    expect(api.updateCard).not.toHaveBeenCalled();
    expect(onError).toHaveBeenCalledWith(expect.stringContaining(`parent card #${parent.id}`));
  });

  it("archives merged cards scoped to projectId in workspace mode and projectFilterId in global mode", async () => {
    const { api } = await import("../api");
    vi.mocked(api.archiveMergedCards).mockResolvedValue({ ok: true, archived_ids: [401] });
    const setCards = vi.fn();
    const mergedCard: Card = { ...parent, id: 401, project_id: 7, title: "Merged item", status: "merged", archived: 0 };

    render(
      <KanbanBoard
        projectId={7}
        cards={[mergedCard]}
        setCards={setCards}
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

    fireEvent.click(screen.getByTitle("Archive all merged tasks"));
    await waitFor(() => expect(api.archiveMergedCards).toHaveBeenCalledWith(7));
    await waitFor(() => expect(setCards).toHaveBeenCalled());
    const updater = setCards.mock.calls[0][0] as (prev: Card[]) => Card[];
    expect(updater([mergedCard])).toEqual([{ ...mergedCard, archived: 1 }]);

    cleanup();
    vi.mocked(api.archiveMergedCards).mockClear();
    const globalMergedCard: Card = { ...mergedCard, id: 402, project_id: 12 };
    render(
      <KanbanBoard
        globalMode
        projectFilterId={12}
        cards={[globalMergedCard]}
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

    fireEvent.click(screen.getByTitle("Archive all merged tasks"));
    await waitFor(() => expect(api.archiveMergedCards).toHaveBeenCalledWith(12));
  });
});
