import { useState } from "react";
import { Archive, ArchiveRestore, ArrowUpRight, Copy, Eye, FolderGit2, GitBranch, Pencil, RotateCcw, Save, Trash2 } from "lucide-react";
import { api } from "../api";
import { Card, CardStatus, Project } from "../types";
import { PRIORITY_OPTIONS, getPriorityMeta } from "../priority";

export const COLUMNS: { key: CardStatus; label: string; accent: string; badge: string }[] = [
  { key: "backlog", label: "Backlog", accent: "var(--muted)", badge: "HUMAN" },
  { key: "triage", label: "Triage", accent: "var(--amber)", badge: "AUTO PLAN" },
  { key: "breakdown", label: "Breakdown", accent: "var(--cyan)", badge: "AUTO SPLIT" },
  { key: "on_deck", label: "On Deck", accent: "var(--cyan)", badge: "HUMAN" },
  { key: "ready", label: "Ready", accent: "var(--lavender)", badge: "AUTO RUN" },
  { key: "in_progress", label: "In Progress", accent: "var(--amber)", badge: "RUNNING" },
  { key: "reviewing", label: "Reviewing", accent: "var(--lavender)", badge: "HUMAN" },
  { key: "shipping", label: "Shipping", accent: "var(--green)", badge: "AUTO SHIP" },
  { key: "done", label: "Done", accent: "var(--cyan)", badge: "DONE" },
  { key: "ready_to_merge", label: "Ready to Merge", accent: "var(--lavender)", badge: "AUTO PREP" },
  { key: "finalizing", label: "Finalizing", accent: "var(--amber)", badge: "RUNNING" },
  { key: "safe_to_merge", label: "Safe to Merge", accent: "var(--green)", badge: "PR READY" },
  { key: "merged", label: "Merged", accent: "var(--cyan)", badge: "MERGED" },
];

export const IN_FLIGHT_STATUSES: CardStatus[] = [
  "triage",
  "breakdown",
  "on_deck",
  "ready",
  "in_progress",
  "reviewing",
  "shipping",
  "ready_to_merge",
  "finalizing",
];

const PROJECT_TAG_COLORS = [
  "var(--cyan)",
  "var(--amber)",
  "var(--lavender)",
  "var(--green)",
  "#f368e0",
  "#48dbfb",
  "#feca57",
  "var(--red)",
];

export function projectTagColor(projectId: number): string {
  const idx = Math.abs(projectId - 1) % PROJECT_TAG_COLORS.length;
  return PROJECT_TAG_COLORS[idx];
}

function extractErrorMessage(err: unknown): string {
  if (err instanceof Error && err.message.trim()) {
    return err.message;
  }
  const raw = typeof err === "string" ? err : "";
  return raw.trim() || "Failed to update card status";
}

const COMPLETED_CARD_STATUSES = new Set<CardStatus>(["done", "safe_to_merge", "merged"]);

function isStatusOptionDisabled(card: Card, target: CardStatus, children: Card[]): boolean {
  if (target === card.status) return false;
  if (card.parent_card_id !== null && (target === "ready_to_merge" || target === "finalizing")) return true;
  if (target !== "triage" && target !== "breakdown") return false;
  if (card.parent_card_id !== null && target === "breakdown") return true;
  if (card.status === "in_progress" || card.status === "done") return true;
  if (card.parent_card_id === null && children.some((ch) => ch.status === "in_progress")) return true;
  return false;
}

interface Props {
  cards: Card[];
  setCards: React.Dispatch<React.SetStateAction<Card[]>>;
  selectedCardId: number | null;
  onSelectCard: (id: number | null) => void;
  newCardTitle: string;
  onNewCardTitleChange: (v: string) => void;
  newCardPriority?: number;
  onNewCardPriorityChange?: (p: number) => void;
  onCreateCard: () => void;
  onPlanTask: () => void;
  onOpenReview: (c: Card) => void;
  onPromoteSubtasks: (cardId: number) => void;
  onDeleteCard: (cardId: number) => void;
  mobileHidden: boolean;
  globalMode?: boolean;
  projectId?: number | null;
  projects?: Project[];
  projectFilterId?: number | null;
  onProjectFilterChange?: (projectId: number | null) => void;
  createProjectId?: number | null;
  onCreateProjectChange?: (projectId: number) => void;
  inFlightOnly?: boolean;
  onToggleInFlightOnly?: () => void;
  onJumpToCard?: (projectId: number, cardId: number) => void;
  onCardStatusUpdated?: (cardId: number, status: CardStatus) => void;
  onError?: (message: string) => void;
}

export default function KanbanBoard({
  cards,
  setCards,
  selectedCardId,
  onSelectCard,
  newCardTitle,
  onNewCardTitleChange,
  newCardPriority = 0,
  onNewCardPriorityChange,
  onCreateCard,
  onPlanTask,
  onOpenReview,
  onPromoteSubtasks,
  onDeleteCard,
  mobileHidden,
  globalMode = false,
  projectId = null,
  projects = [],
  projectFilterId = null,
  onProjectFilterChange,
  createProjectId = null,
  onCreateProjectChange,
  inFlightOnly = false,
  onToggleInFlightOnly,
  onJumpToCard,
  onCardStatusUpdated,
  onError,
}: Props) {
  const [draggingCardId, setDraggingCardId] = useState<number | null>(null);
  const [dragOverCol, setDragOverCol] = useState<CardStatus | null>(null);
  const [showArchived, setShowArchived] = useState(false);
  const [expandedCardId, setExpandedCardId] = useState<number | null>(null);
  const [retriageTarget, setRetriageTarget] = useState<Card | null>(null);
  const [retriageFeedback, setRetriageFeedback] = useState("");
  const [retriageSubmitting, setRetriageSubmitting] = useState(false);
  const [editingDescriptionId, setEditingDescriptionId] = useState<number | null>(null);
  const [descriptionDraft, setDescriptionDraft] = useState("");

  const projectNamesById = new Map(projects.map((p) => [p.id, p.name]));
  const visibleColumns =
    globalMode && inFlightOnly
      ? COLUMNS.filter((col) => IN_FLIGHT_STATUSES.includes(col.key))
      : COLUMNS;
  const projectFilteredCards =
    globalMode && projectFilterId !== null
      ? cards.filter((c) => c.project_id === projectFilterId)
      : cards;
  const filteredCards = showArchived
    ? projectFilteredCards
    : projectFilteredCards.filter((c) => !c.archived);
  const inFlightCount = filteredCards.filter((c) => IN_FLIGHT_STATUSES.includes(c.status)).length;

  return (
    <section
      className={`kanban-pane${globalMode ? " global-kanban-pane" : ""}`}
      style={{ display: mobileHidden ? "none" : undefined }}
    >
      <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
        {globalMode && (
          <select
            aria-label="Target project"
            value={createProjectId ?? ""}
            onChange={(e) => {
              const val = Number(e.target.value);
              if (!Number.isNaN(val) && val > 0) onCreateProjectChange?.(val);
            }}
            style={{ fontSize: 12, padding: "6px 8px" }}
          >
            {projects.length === 0 && <option value="">No projects</option>}
            {projects.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        )}
        <input
          value={newCardTitle}
          onChange={(e) => onNewCardTitleChange(e.target.value)}
          placeholder="New task title..."
          style={{ flex: 1, minWidth: 160 }}
        />
        <select
          aria-label="New task priority"
          value={newCardPriority}
          onChange={(e) => onNewCardPriorityChange?.(Number(e.target.value))}
          style={{ width: "auto" }}
        >
          {PRIORITY_OPTIONS.map((opt) => (
            <option key={opt.value} value={opt.value}>
              Priority: {opt.label}
            </option>
          ))}
        </select>
        <button onClick={onCreateCard} disabled={globalMode && !createProjectId}>
          Add to Backlog
        </button>
        <button className="primary" onClick={onPlanTask} disabled={globalMode && !createProjectId}>
          Add to Triage
        </button>
        {globalMode && (
          <div style={{ display: "flex", gap: 6, alignItems: "center", marginLeft: "auto", flexWrap: "wrap" }}>
            <select
              aria-label="Filter by project"
              value={projectFilterId ?? ""}
              onChange={(e) => {
                const raw = e.target.value;
                onProjectFilterChange?.(raw ? Number(raw) : null);
              }}
              style={{ fontSize: 12, padding: "6px 8px" }}
            >
              <option value="">All Projects ({cards.length})</option>
              {projects.map((p) => {
                const count = cards.filter((c) => c.project_id === p.id).length;
                return (
                  <option key={p.id} value={p.id}>
                    {p.name} ({count})
                  </option>
                );
              })}
            </select>
            <button
              type="button"
              className={inFlightOnly ? "accent-cyan" : ""}
              aria-pressed={inFlightOnly}
              onClick={onToggleInFlightOnly}
              title="Hide Backlog and Done columns"
            >
              In-flight only ({inFlightCount})
            </button>
          </div>
        )}
        <button
          type="button"
          className={showArchived ? "accent-cyan" : ""}
          aria-pressed={showArchived}
          onClick={async () => {
            const next = !showArchived;
            setShowArchived(next);
            if (next) {
              try {
                const all = await api.listAllCards(globalMode ? projectFilterId : null, true);
                setCards(all);
              } catch (err) {
                onError?.(extractErrorMessage(err));
              }
            }
          }}
          title="Show archived tasks"
          style={{ fontSize: 12, padding: "5px 10px" }}
        >
          <Archive size={12} style={{ verticalAlign: "middle", marginRight: 4 }} />
          {showArchived ? "Hide archived" : "Show archived"}
        </button>
      </div>

      <div
        className="kanban-columns"
        style={
          visibleColumns.length !== COLUMNS.length
            ? { gridTemplateColumns: `repeat(${visibleColumns.length}, minmax(175px, 1fr))` }
            : undefined
        }
      >
        {visibleColumns.map((col) => {
          const colCards = filteredCards.filter((c) => c.status === col.key);
          return (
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
              const cardChildren = cards.filter((ch) => ch.parent_card_id === card.id);
              if (isStatusOptionDisabled(card, col.key, cardChildren)) {
                if (card.parent_card_id !== null && (col.key === "ready_to_merge" || col.key === "finalizing")) {
                  onError?.(`Subtask #${card.id} cannot enter ${col.label} directly. Run Prepare Merge on parent card #${card.parent_card_id} instead.`);
                }
                return;
              }
              const prevStatus = card.status;
              setCards((prev) => prev.map((x) => (x.id === cid ? { ...x, status: col.key } : x)));
              try {
                await api.updateCard(cid, { status: col.key });
                onCardStatusUpdated?.(cid, col.key);
              } catch (err) {
                setCards((prev) => prev.map((x) => (x.id === cid ? { ...x, status: prevStatus } : x)));
                onError?.(extractErrorMessage(err));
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
              <span style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 11, fontWeight: 700, color: col.accent, textTransform: "uppercase", letterSpacing: "0.06em" }}>
                {col.label}
                <span
                  style={{
                    fontSize: 10,
                    fontWeight: 600,
                    color: "var(--muted)",
                    background: "rgba(255, 255, 255, 0.06)",
                    border: "1px solid var(--border)",
                    borderRadius: 999,
                    padding: "1px 6px",
                    lineHeight: 1.3,
                  }}
                >
                  {colCards.length}
                </span>
              </span>
              <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                {col.key === "merged" && colCards.some((c) => !c.archived) && (
                  <button
                    type="button"
                    onClick={async () => {
                      try {
                        const targetProjectId = globalMode
                          ? projectFilterId
                          : (projectId ?? colCards[0]?.project_id ?? null);
                        const res = await api.archiveMergedCards(targetProjectId);
                        const archivedSet = new Set(res.archived_ids);
                        setCards((prev) =>
                          prev.map((x) => (archivedSet.has(x.id) ? { ...x, archived: 1 } : x))
                        );
                      } catch (err) {
                        onError?.(extractErrorMessage(err));
                      }
                    }}
                    title="Archive all merged tasks"
                    style={{ fontSize: 10, padding: "2px 6px" }}
                  >
                    Archive all
                  </button>
                )}
                <span style={{ fontSize: 9, color: "var(--muted)", letterSpacing: "0.05em" }}>{col.badge}</span>
              </span>
            </div>
            {colCards
              .map((c) => {
                const children = cards.filter((ch) => ch.parent_card_id === c.id);
                const doneChildren = children.filter((ch) => COMPLETED_CARD_STATUSES.has(ch.status)).length;
                const onDeckChildren = children.filter((ch) => ch.status === "on_deck");
                const projectName = c.project_name || projectNamesById.get(c.project_id) || `Project #${c.project_id}`;
                const tagColor = projectTagColor(c.project_id);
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
                    onClick={() => onSelectCard(globalMode && selectedCardId === c.id ? null : c.id)}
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
                    {globalMode && (
                      <div style={{ marginBottom: 5 }}>
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            onJumpToCard?.(c.project_id, c.id);
                          }}
                          title={`Open in ${projectName} workspace`}
                          style={{
                            display: "inline-flex",
                            alignItems: "center",
                            gap: 4,
                            fontSize: 10,
                            fontWeight: 600,
                            color: tagColor,
                            background: "var(--panel)",
                            border: `1px solid ${tagColor}`,
                            borderRadius: 999,
                            padding: "1px 7px",
                            maxWidth: "100%",
                            overflow: "hidden",
                            textOverflow: "ellipsis",
                            whiteSpace: "nowrap",
                          }}
                        >
                          <FolderGit2 size={10} />
                          <span>{projectName}</span>
                          <ArrowUpRight size={10} />
                        </button>
                      </div>
                    )}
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
                    {(() => {
                      const unmetBlockers = (c.blocked_by ?? []).filter((b) => !COMPLETED_CARD_STATUSES.has(b.status));
                      return c.is_blocked && unmetBlockers.length > 0 ? (
                        <div
                          style={{
                            fontSize: 10,
                            color: "var(--amber)",
                            marginBottom: 4,
                            fontWeight: 500,
                          }}
                        >
                          Blocked by {unmetBlockers.map((b) => `#${b.id}`).join(", ")}
                        </div>
                      ) : null;
                    })()}
                    <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", gap: 6, marginBottom: 4 }}>
                      <div style={{ fontWeight: 600, minWidth: 0, overflowWrap: "anywhere" }}>{c.title}</div>
                      {(() => {
                        const prio = getPriorityMeta(c.priority);
                        return prio ? (
                          <span className={`px-1.5 py-0.5 rounded border text-[10px] font-medium shrink-0 ${prio.badgeClass}`}>
                            {prio.label}
                          </span>
                        ) : null;
                      })()}
                    </div>
                    <div style={{ marginBottom: 6 }}>
                      <button
                        type="button"
                        aria-expanded={expandedCardId === c.id}
                        onClick={(e) => {
                          e.stopPropagation();
                          setExpandedCardId(expandedCardId === c.id ? null : c.id);
                          if (editingDescriptionId === c.id) setEditingDescriptionId(null);
                        }}
                        style={{ fontSize: 10, padding: "2px 7px" }}
                      >
                        {expandedCardId === c.id ? "Hide details" : c.description ? "View details" : "Add description"}
                      </button>
                      {expandedCardId === c.id && (
                        <div style={{ marginTop: 6 }} onClick={(e) => e.stopPropagation()}>
                          {editingDescriptionId === c.id ? (
                            <textarea
                              aria-label={`Description for ${c.title}`}
                              value={descriptionDraft}
                              onChange={(e) => setDescriptionDraft(e.target.value)}
                              rows={5}
                              style={{ width: "100%", resize: "vertical", fontSize: 11 }}
                            />
                          ) : (
                            <div style={{ fontSize: 11, color: "var(--muted)", whiteSpace: "pre-wrap", overflowWrap: "anywhere", maxHeight: 260, overflow: "auto" }}>
                              {c.description || "No description yet."}
                            </div>
                          )}
                          <div style={{ display: "flex", gap: 4, marginTop: 5 }}>
                            {editingDescriptionId === c.id ? (
                              <button type="button" className="primary" onClick={async () => {
                                try {
                                  const updated = await api.updateCard(c.id, { description: descriptionDraft });
                                  setCards((prev) => prev.map((x) => (x.id === c.id ? updated : x)));
                                  setEditingDescriptionId(null);
                                } catch (err) { onError?.(extractErrorMessage(err)); }
                              }} style={{ fontSize: 10, padding: "2px 7px" }}>
                                <Save size={10} style={{ verticalAlign: "middle", marginRight: 3 }} />Save
                              </button>
                            ) : (
                              <button type="button" onClick={() => { setDescriptionDraft(c.description || ""); setEditingDescriptionId(c.id); }} style={{ fontSize: 10, padding: "2px 7px" }}>
                                <Pencil size={10} style={{ verticalAlign: "middle", marginRight: 3 }} />Edit
                              </button>
                            )}
                            <button type="button" onClick={async () => {
                              try { await navigator.clipboard.writeText(c.description || ""); }
                              catch { onError?.("Could not copy description to clipboard"); }
                            }} style={{ fontSize: 10, padding: "2px 7px" }}>
                              <Copy size={10} style={{ verticalAlign: "middle", marginRight: 3 }} />Copy
                            </button>
                          </div>
                        </div>
                      )}
                    </div>
                    {children.length > 0 && (
                      <div style={{ fontSize: 10, color: "var(--muted)", marginBottom: 6 }}>
                        Subtasks: {doneChildren}/{children.length} complete
                      </div>
                    )}
                    <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
                      <select
                        aria-label="Card priority"
                        value={c.priority ?? 0}
                        onClick={(e) => e.stopPropagation()}
                        onChange={async (e) => {
                          const nextPrio = Number(e.target.value);
                          const updated = await api.updateCard(c.id, { priority: nextPrio });
                          setCards((prev) => prev.map((x) => (x.id === c.id ? updated : x)));
                        }}
                        style={{ fontSize: 11, padding: "2px 4px" }}
                      >
                        {PRIORITY_OPTIONS.map((opt) => (
                          <option key={opt.value} value={opt.value}>
                            {opt.label}
                          </option>
                        ))}
                      </select>
                      <select
                        aria-label="Card status"
                        value={c.status}
                        onClick={(e) => e.stopPropagation()}
                        onChange={async (e) => {
                          const next = e.target.value as CardStatus;
                          const prevStatus = c.status;
                          setCards((prev) => prev.map((x) => (x.id === c.id ? { ...x, status: next } : x)));
                          try {
                            await api.updateCard(c.id, { status: next });
                            onCardStatusUpdated?.(c.id, next);
                          } catch (err) {
                            setCards((prev) => prev.map((x) => (x.id === c.id ? { ...x, status: prevStatus } : x)));
                            onError?.(extractErrorMessage(err));
                          }
                        }}
                        style={{ fontSize: 11, padding: "2px 6px", borderRadius: 999 }}
                      >
                        {COLUMNS.map((opt) => (
                          <option
                            key={opt.key}
                            value={opt.key}
                            disabled={isStatusOptionDisabled(c, opt.key, children)}
                          >
                            {opt.label}
                          </option>
                        ))}
                      </select>
                      {(c.status === "reviewing" || c.status === "done") && (() => {
                        let preReviewPassed: boolean | null = null;
                        if (c.pre_review_report_json) {
                          try {
                            preReviewPassed = Boolean(JSON.parse(c.pre_review_report_json).passed);
                          } catch {
                            preReviewPassed = null;
                          }
                        }
                        return (
                          <>
                            {preReviewPassed !== null && (
                              <span
                                title={preReviewPassed ? "Pre-review checks & LLM review passed" : "Pre-review checks or LLM review had issues"}
                                style={{
                                  fontSize: 10,
                                  fontWeight: 600,
                                  padding: "2px 6px",
                                  borderRadius: 4,
                                  background: preReviewPassed ? "rgba(74, 222, 128, 0.15)" : "rgba(248, 113, 113, 0.15)",
                                  color: preReviewPassed ? "#4ade80" : "#f87171",
                                  border: `1px solid ${preReviewPassed ? "rgba(74, 222, 128, 0.35)" : "rgba(248, 113, 113, 0.35)"}`,
                                }}
                              >
                                {preReviewPassed ? "Checks PASS" : "Checks FAIL"}
                              </span>
                            )}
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
                          </>
                        );
                      })()}
                      {(c.status === "reviewing" || c.status === "on_deck" || c.status === "done") && (
                        <button
                          className="ghost"
                          title="Send back to Triage with feedback"
                          onClick={(e) => {
                            e.stopPropagation();
                            setRetriageTarget(c);
                            setRetriageFeedback(c.retriage_feedback || "");
                          }}
                          style={{ fontSize: 11, padding: "2px 8px" }}
                        >
                          <RotateCcw size={11} style={{ verticalAlign: "middle", marginRight: 3 }} />
                          Send Back
                        </button>
                      )}
                      {c.status === "reviewing" && (
                        <button
                          className="primary"
                          title="Ship task"
                          onClick={async (e) => {
                            e.stopPropagation();
                            const prevStatus = c.status;
                            setCards((prev) => prev.map((x) => (x.id === c.id ? { ...x, status: "shipping" } : x)));
                            try {
                              await api.updateCard(c.id, { status: "shipping" });
                              onCardStatusUpdated?.(c.id, "shipping");
                            } catch (err) {
                              setCards((prev) => prev.map((x) => (x.id === c.id ? { ...x, status: prevStatus } : x)));
                              onError?.(extractErrorMessage(err));
                            }
                          }}
                          style={{ fontSize: 11, padding: "2px 8px" }}
                        >
                          <ArrowUpRight size={11} style={{ verticalAlign: "middle", marginRight: 3 }} />
                          Ship
                        </button>
                      )}
                      {c.status === "done" && c.parent_card_id === null && projects.find((p) => p.id === c.project_id)?.workspace_type !== "general" && (
                        <button
                          className="primary"
                          title="Run final review, sync upstream, resolve conflicts, and push"
                          onClick={async (e) => {
                            e.stopPropagation();
                            const prevStatus = c.status;
                            setCards((prev) => prev.map((x) => (x.id === c.id ? { ...x, status: "ready_to_merge" } : x)));
                            try {
                              await api.updateCard(c.id, { status: "ready_to_merge" });
                              onCardStatusUpdated?.(c.id, "ready_to_merge");
                            } catch (err) {
                              setCards((prev) => prev.map((x) => (x.id === c.id ? { ...x, status: prevStatus } : x)));
                              onError?.(extractErrorMessage(err));
                            }
                          }}
                          style={{ fontSize: 11, padding: "2px 8px" }}
                        >
                          <GitBranch size={11} style={{ verticalAlign: "middle", marginRight: 3 }} />
                          Prepare Merge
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
                      {c.archived ? (
                        <button
                          type="button"
                          title="Unarchive task"
                          onClick={async (e) => {
                            e.stopPropagation();
                            try {
                              const res = await api.unarchiveCard(c.id);
                              const unarchivedSet = new Set(res.unarchived_ids);
                              setCards((prev) =>
                                prev.map((x) => (unarchivedSet.has(x.id) ? { ...x, archived: 0 } : x))
                              );
                            } catch (err) {
                              onError?.(extractErrorMessage(err));
                            }
                          }}
                          style={{ fontSize: 11, padding: "2px 6px" }}
                        >
                          <ArchiveRestore size={11} />
                        </button>
                      ) : (
                        c.status !== "in_progress" &&
                        !children.some((ch) => ch.status === "in_progress") && (
                          <button
                            type="button"
                            title="Archive task"
                            onClick={async (e) => {
                              e.stopPropagation();
                              try {
                                const res = await api.archiveCard(c.id);
                                const archivedSet = new Set(res.archived_ids);
                                setCards((prev) =>
                                  prev.map((x) => (archivedSet.has(x.id) ? { ...x, archived: 1 } : x))
                                );
                              } catch (err) {
                                onError?.(extractErrorMessage(err));
                              }
                            }}
                            style={{ fontSize: 11, padding: "2px 6px" }}
                          >
                            <Archive size={11} />
                          </button>
                        )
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
          );
        })}
      </div>
      {retriageTarget && (
        <div
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(0, 0, 0, 0.6)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            zIndex: 1000,
          }}
          onClick={() => !retriageSubmitting && setRetriageTarget(null)}
        >
          <div
            className="card"
            style={{ width: 460, maxWidth: "92vw", padding: 16 }}
            onClick={(e) => e.stopPropagation()}
          >
            <h3 style={{ margin: "0 0 8px 0", fontSize: 15 }}>
              Send Back for Re-triage: #{retriageTarget.id} {retriageTarget.title}
            </h3>
            <p style={{ margin: "0 0 10px 0", fontSize: 12, color: "var(--muted)" }}>
              Describe what went wrong or what needs to change. The task will move to Triage to revise its plan and stop at On Deck for your approval.
            </p>
            <textarea
              rows={4}
              value={retriageFeedback}
              onChange={(e) => setRetriageFeedback(e.target.value)}
              placeholder="Explain the issue or required changes..."
              style={{ width: "100%", boxSizing: "border-box", marginBottom: 12 }}
              autoFocus
            />
            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
              <button
                className="ghost"
                disabled={retriageSubmitting}
                onClick={() => setRetriageTarget(null)}
              >
                Cancel
              </button>
              <button
                className="primary"
                disabled={retriageSubmitting || !retriageFeedback.trim()}
                onClick={async () => {
                  setRetriageSubmitting(true);
                  try {
                    const updated = await api.retriageCard(retriageTarget.id, retriageFeedback.trim());
                    setCards((prev) => prev.map((x) => (x.id === updated.id ? updated : x)));
                    onCardStatusUpdated?.(updated.id, "triage");
                    setRetriageTarget(null);
                    setRetriageFeedback("");
                  } catch (err) {
                    onError?.(extractErrorMessage(err));
                  } finally {
                    setRetriageSubmitting(false);
                  }
                }}
              >
                {retriageSubmitting ? "Sending..." : "Send Back to Triage"}
              </button>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
