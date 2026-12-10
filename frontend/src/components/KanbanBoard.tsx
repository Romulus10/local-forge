import { useState } from "react";
import { Eye, GitBranch, Trash2 } from "lucide-react";
import { api } from "../api";
import { Card, CardStatus } from "../types";

export const COLUMNS: { key: CardStatus; label: string; accent: string; badge: string }[] = [
  { key: "backlog", label: "Backlog", accent: "var(--muted)", badge: "HUMAN" },
  { key: "triage", label: "Triage", accent: "var(--amber)", badge: "AUTO PLAN" },
  { key: "breakdown", label: "Breakdown", accent: "var(--cyan)", badge: "AUTO SPLIT" },
  { key: "on_deck", label: "On Deck", accent: "var(--cyan)", badge: "HUMAN" },
  { key: "ready", label: "Ready", accent: "var(--lavender)", badge: "AUTO RUN" },
  { key: "in_progress", label: "In Progress", accent: "var(--amber)", badge: "RUNNING" },
  { key: "reviewing", label: "Reviewing", accent: "var(--lavender)", badge: "HUMAN" },
  { key: "done", label: "Done", accent: "var(--cyan)", badge: "DONE" },
];

interface Props {
  cards: Card[];
  setCards: React.Dispatch<React.SetStateAction<Card[]>>;
  selectedCardId: number | null;
  onSelectCard: (id: number | null) => void;
  newCardTitle: string;
  onNewCardTitleChange: (v: string) => void;
  onCreateCard: () => void;
  onPlanTask: () => void;
  onOpenReview: (c: Card) => void;
  onPromoteSubtasks: (cardId: number) => void;
  onDeleteCard: (cardId: number) => void;
  mobileHidden: boolean;
}

export default function KanbanBoard({
  cards,
  setCards,
  selectedCardId,
  onSelectCard,
  newCardTitle,
  onNewCardTitleChange,
  onCreateCard,
  onPlanTask,
  onOpenReview,
  onPromoteSubtasks,
  onDeleteCard,
  mobileHidden,
}: Props) {
  const [draggingCardId, setDraggingCardId] = useState<number | null>(null);
  const [dragOverCol, setDragOverCol] = useState<CardStatus | null>(null);

  return (
    <section className="kanban-pane" style={{ display: mobileHidden ? "none" : undefined }}>
      <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
        <input
          value={newCardTitle}
          onChange={(e) => onNewCardTitleChange(e.target.value)}
          placeholder="New task title..."
          style={{ flex: 1, minWidth: 160 }}
        />
        <button onClick={onCreateCard}>Add to Backlog</button>
        <button className="primary" onClick={onPlanTask}>Add to Triage</button>
      </div>

      <div className="kanban-columns">
        {COLUMNS.map((col) => (
          <div
            key={col.key}
            onDragOver={(e) => {
              e.preventDefault();
              if (dragOverCol !== col.key) setDragOverCol(col.key);
            }}
            onDragLeave={() => {
              if (dragOverCol === col.key) setDragOverCol(null);
            }}
            onDrop={async (e) => {
              e.preventDefault();
              setDragOverCol(null);
              const raw = e.dataTransfer.getData("text/plain");
              const cid = draggingCardId ?? (raw ? Number(raw) : null);
              setDraggingCardId(null);
              if (!cid) return;
              const card = cards.find((x) => x.id === cid);
              if (!card || card.status === col.key) return;
              const prevStatus = card.status;
              setCards((prev) => prev.map((x) => (x.id === cid ? { ...x, status: col.key } : x)));
              try {
                await api.updateCard(cid, { status: col.key });
              } catch {
                setCards((prev) => prev.map((x) => (x.id === cid ? { ...x, status: prevStatus } : x)));
              }
            }}
            style={{
              background: dragOverCol === col.key ? "rgba(80, 200, 220, 0.08)" : "var(--panel)",
              border: `1px solid ${dragOverCol === col.key ? col.accent : "var(--border)"}`,
              borderTop: `3px solid ${col.accent}`,
              borderRadius: 10,
              padding: 8,
              display: "flex",
              flexDirection: "column",
              gap: 8,
              overflowY: "auto",
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <span style={{ fontSize: 11, fontWeight: 700, color: col.accent, textTransform: "uppercase", letterSpacing: "0.06em" }}>{col.label}</span>
              <span style={{ fontSize: 9, color: "var(--muted)", letterSpacing: "0.05em" }}>{col.badge}</span>
            </div>
            {cards
              .filter((c) => c.status === col.key)
              .map((c) => {
                const children = cards.filter((ch) => ch.parent_card_id === c.id);
                const doneChildren = children.filter((ch) => ch.status === "done" || ch.status === "reviewing").length;
                const onDeckChildren = children.filter((ch) => ch.status === "on_deck");
                return (
                  <div
                    key={c.id}
                    draggable
                    onDragStart={(e) => {
                      setDraggingCardId(c.id);
                      e.dataTransfer.setData("text/plain", String(c.id));
                      e.dataTransfer.effectAllowed = "move";
                    }}
                    onDragEnd={() => {
                      setDraggingCardId(null);
                      setDragOverCol(null);
                    }}
                    onClick={() => onSelectCard(c.id)}
                    style={{
                      padding: 9,
                      borderRadius: 8,
                      background: "var(--bg)",
                      border: `1px solid ${selectedCardId === c.id ? "var(--cyan)" : "var(--border)"}`,
                      opacity: draggingCardId === c.id ? 0.5 : 1,
                      cursor: "grab",
                      fontSize: 12,
                    }}
                  >
                    {c.parent_card_id && (
                      <div style={{ fontSize: 10, color: "var(--cyan)", marginBottom: 2, display: "flex", justifyContent: "space-between" }}>
                        <span>↳ Subtask of #{c.parent_card_id}</span>
                        {c.commit_sha && <span style={{ color: "var(--amber)", fontFamily: "monospace" }}>{c.commit_sha}</span>}
                      </div>
                    )}
                    {c.branch_name && (
                      <div style={{ fontSize: 10, color: "var(--cyan)", marginBottom: 3, display: "flex", alignItems: "center", gap: 4 }}>
                        <GitBranch size={10} /> {c.branch_name}
                      </div>
                    )}
                    <div style={{ fontWeight: 600, marginBottom: 4 }}>{c.title}</div>
                    {c.description && (
                      <div style={{ fontSize: 11, color: "var(--muted)", marginBottom: 6, whiteSpace: "pre-wrap", maxHeight: selectedCardId === c.id ? 260 : 72, overflow: "auto" }}>
                        {c.description}
                      </div>
                    )}
                    {children.length > 0 && (
                      <div style={{ fontSize: 10, color: "var(--muted)", marginBottom: 6 }}>
                        Subtasks: {doneChildren}/{children.length} complete
                      </div>
                    )}
                    <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
                      <select
                        value={c.status}
                        onClick={(e) => e.stopPropagation()}
                        onChange={(e) => {
                          const next = e.target.value as CardStatus;
                          setCards((prev) => prev.map((x) => (x.id === c.id ? { ...x, status: next } : x)));
                          api.updateCard(c.id, { status: next });
                        }}
                        style={{ fontSize: 11, padding: "2px 6px", borderRadius: 999 }}
                      >
                        {COLUMNS.map((opt) => (
                          <option key={opt.key} value={opt.key}>{opt.label}</option>
                        ))}
                      </select>
                      {(c.status === "reviewing" || c.status === "done") && (
                        <button
                          className="accent-cyan"
                          onClick={(e) => {
                            e.stopPropagation();
                            onOpenReview(c);
                          }}
                          style={{ fontSize: 11, padding: "2px 8px" }}
                        >
                          <Eye size={11} style={{ verticalAlign: "middle", marginRight: 3 }} />
                          Code Review
                        </button>
                      )}
                      {c.status === "on_deck" && onDeckChildren.length > 0 && (
                        <button
                          className="primary"
                          onClick={(e) => {
                            e.stopPropagation();
                            onPromoteSubtasks(c.id);
                          }}
                          style={{ fontSize: 11, padding: "2px 8px" }}
                        >
                          Promote {onDeckChildren.length} Subtasks to Ready
                        </button>
                      )}
                      <button
                        onClick={(e) => {
                          e.stopPropagation();
                          onDeleteCard(c.id);
                        }}
                        style={{ fontSize: 11, padding: "2px 6px" }}
                      >
                        <Trash2 size={11} />
                      </button>
                    </div>
                  </div>
                );
              })}
          </div>
        ))}
      </div>
    </section>
  );
}
