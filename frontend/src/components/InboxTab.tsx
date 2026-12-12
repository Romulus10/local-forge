import { useEffect, useState } from "react";
import { Archive, ArchiveRestore, ArrowUpRight, CheckCheck, Eye, Inbox, Mail, Play, Trash2 } from "lucide-react";
import { api } from "../api";
import { InboxItem } from "../types";

interface Props {
  items: InboxItem[];
  onRefresh: () => void;
  onJumpToCard: (projectId: number, cardId: number) => void;
  onOpenReview: (projectId: number, cardId: number) => void;
}

function categoryAccent(category: string): string {
  switch (category) {
    case "verify_failed":
    case "blocker":
      return "var(--red)";
    case "triage":
    case "question":
      return "var(--amber)";
    case "breakdown":
      return "var(--cyan)";
    case "review":
    case "epic":
      return "var(--lavender)";
    default:
      return "var(--cyan)";
  }
}

export function InboxTab({ items, onRefresh, onJumpToCard, onOpenReview }: Props) {
  const [filter, setFilter] = useState<"all" | "unread" | "archived">("all");
  const [archivedItems, setArchivedItems] = useState<InboxItem[]>([]);
  const [selectedId, setSelectedId] = useState<number | null>(null);

  const loadArchived = async () => {
    const all = await api.listInbox(null, true);
    setArchivedItems(all.filter((it) => Boolean(it.archived)));
  };

  useEffect(() => {
    if (filter === "archived") {
      loadArchived();
    }
  }, [filter, items]);

  const unreadCount = items.filter((it) => !it.is_read).length;
  const visible =
    filter === "unread"
      ? items.filter((it) => !it.is_read)
      : filter === "archived"
        ? archivedItems
        : items;

  useEffect(() => {
    if (visible.length > 0 && !visible.some((v) => v.id === selectedId)) {
      setSelectedId(visible[0].id);
    } else if (visible.length === 0) {
      setSelectedId(null);
    }
  }, [visible, selectedId]);

  const selected = visible.find((v) => v.id === selectedId) || null;

  const handleSelect = async (item: InboxItem) => {
    setSelectedId(item.id);
    if (!item.is_read) {
      await api.updateInboxItem(item.id, { is_read: true });
      onRefresh();
    }
  };

  const handleMarkAllRead = async () => {
    await api.markAllInboxRead();
    onRefresh();
  };

  const handleArchiveAllRead = async () => {
    await api.archiveReadInbox();
    onRefresh();
  };

  const handlePromote = async (cardId: number) => {
    await api.promoteSubtasks(cardId);
    onRefresh();
  };

  const handleToggleRead = async (item: InboxItem) => {
    await api.updateInboxItem(item.id, { is_read: !item.is_read });
    onRefresh();
  };

  const handleArchive = async (item: InboxItem) => {
    await api.updateInboxItem(item.id, { archived: true, is_read: true });
    onRefresh();
  };

  const handleUnarchive = async (item: InboxItem) => {
    await api.updateInboxItem(item.id, { archived: false });
    await loadArchived();
    onRefresh();
  };

  const handleDelete = async (item: InboxItem) => {
    await api.deleteInboxItem(item.id);
    if (filter === "archived") {
      await loadArchived();
    }
    onRefresh();
  };

  return (
    <div className="inbox-split">
      {/* Left Master List */}
      <aside className="inbox-list-pane">
        <div style={{ padding: "10px 12px", borderBottom: "1px solid var(--border)", display: "flex", flexDirection: "column", gap: 8 }}>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
            <span style={{ fontSize: 12, fontWeight: 700, color: "var(--amber)", letterSpacing: "0.06em" }}>
              AGENT DISPATCHES ({visible.length})
            </span>
            <div style={{ display: "flex", gap: 4 }}>
              <button onClick={handleMarkAllRead} style={{ padding: "3px 8px", fontSize: 11 }} title="Mark all read">
                <CheckCheck size={12} style={{ verticalAlign: "middle", marginRight: 4 }} />
                Mark All Read
              </button>
              <button onClick={handleArchiveAllRead} style={{ padding: "3px 8px", fontSize: 11 }} title="Archive all read">
                <Archive size={12} style={{ verticalAlign: "middle", marginRight: 4 }} />
                Archive All Read
              </button>
            </div>
          </div>

          <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
            <button
              className={filter === "all" ? "accent-cyan" : ""}
              onClick={() => setFilter("all")}
              style={{ padding: "3px 10px", fontSize: 11 }}
            >
              All ({items.length})
            </button>
            <button
              className={filter === "unread" ? "primary" : ""}
              onClick={() => setFilter("unread")}
              style={{ padding: "3px 10px", fontSize: 11 }}
            >
              Unread Only ({unreadCount})
            </button>
            <button
              className={filter === "archived" ? "accent-cyan" : ""}
              onClick={() => setFilter("archived")}
              style={{ padding: "3px 10px", fontSize: 11 }}
            >
              Archived
            </button>
          </div>
        </div>

        <div style={{ flex: 1, overflowY: "auto", padding: 8, display: "flex", flexDirection: "column", gap: 6 }}>
          {visible.length === 0 && (
            <div style={{ padding: 20, textAlign: "center", color: "var(--muted)", fontSize: 12 }}>
              <Inbox size={22} style={{ opacity: 0.5, marginBottom: 6 }} />
              <div>No dispatches in this view.</div>
            </div>
          )}

          {visible.map((item) => {
            const isSel = selected?.id === item.id;
            const accent = categoryAccent(item.category);
            return (
              <div
                key={item.id}
                onClick={() => handleSelect(item)}
                style={{
                  padding: "9px 10px",
                  borderRadius: 8,
                  background: isSel ? "rgba(84,160,255,0.12)" : "var(--bg)",
                  border: `1px solid ${isSel ? "var(--cyan)" : "var(--border)"}`,
                  cursor: "pointer",
                }}
              >
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 4, gap: 6 }}>
                  <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                    {!item.is_read && (
                      <span style={{ width: 7, height: 7, borderRadius: "50%", background: "var(--amber)", display: "inline-block" }} />
                    )}
                    <span style={{ fontSize: 10, fontWeight: 700, color: accent, textTransform: "uppercase", letterSpacing: "0.05em" }}>
                      {item.category.replace("_", " ")}
                    </span>
                  </div>
                  <span style={{ fontSize: 10, color: "var(--cyan)", background: "var(--panel)", padding: "1px 7px", borderRadius: 999, border: "1px solid var(--border)" }}>
                    {item.project_name}
                  </span>
                </div>
                <div style={{ fontSize: 12, fontWeight: item.is_read ? 500 : 700, color: "var(--text)" }}>
                  {item.title}
                </div>
                {item.card_id && (
                  <div style={{ fontSize: 10, color: "var(--muted)", marginTop: 4 }}>
                    Card #{item.card_id} · {item.card_status ?? "linked"}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </aside>

      {/* Right Detail Reader */}
      <section style={{ display: "flex", flexDirection: "column", minWidth: 0, minHeight: 0, background: "var(--bg)" }}>
        {selected ? (
          <>
            <div style={{ padding: "12px 16px", borderBottom: "1px solid var(--border)", background: "var(--panel)", display: "flex", flexDirection: "column", gap: 10 }}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 12, flexWrap: "wrap" }}>
                <div>
                  <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 4 }}>
                    <span style={{ fontSize: 10, fontWeight: 700, color: categoryAccent(selected.category), textTransform: "uppercase", letterSpacing: "0.06em" }}>
                      {selected.category.replace("_", " ")}
                    </span>
                    <span style={{ fontSize: 11, color: "var(--muted)" }}>
                      Project: <strong style={{ color: "var(--cyan)" }}>{selected.project_name}</strong>
                    </span>
                    {selected.card_id && (
                      <span style={{ fontSize: 11, color: "var(--muted)" }}>
                        · Ticket #{selected.card_id} ({selected.card_status ?? "unknown"})
                      </span>
                    )}
                  </div>
                  <h3 style={{ margin: 0, fontSize: 16 }}>{selected.title}</h3>
                </div>

                <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                  <button onClick={() => handleToggleRead(selected)}>
                    <Mail size={12} style={{ verticalAlign: "middle", marginRight: 4 }} />
                    {selected.is_read ? "Mark Unread" : "Mark Read"}
                  </button>
                  {selected.archived ? (
                    <button onClick={() => handleUnarchive(selected)}>
                      <ArchiveRestore size={12} style={{ verticalAlign: "middle", marginRight: 4 }} />
                      Unarchive
                    </button>
                  ) : (
                    <button onClick={() => handleArchive(selected)}>
                      <Archive size={12} style={{ verticalAlign: "middle", marginRight: 4 }} />
                      Archive
                    </button>
                  )}
                  <button onClick={() => handleDelete(selected)}>
                    <Trash2 size={12} />
                  </button>
                </div>
              </div>

              {/* Actionable Workflow Controls */}
              {selected.card_id !== null && (
                <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                  {(selected.card_status === "on_deck" || selected.category === "breakdown" || selected.category === "triage") && (
                    <button className="primary" onClick={() => handlePromote(selected.card_id!)}>
                      <Play size={12} style={{ verticalAlign: "middle", marginRight: 4 }} />
                      Promote Subtasks to Ready
                    </button>
                  )}
                  <button className="accent-cyan" onClick={() => onOpenReview(selected.project_id, selected.card_id!)}>
                    <Eye size={12} style={{ verticalAlign: "middle", marginRight: 4 }} />
                    Open Code Review
                  </button>
                  <button onClick={() => onJumpToCard(selected.project_id, selected.card_id!)}>
                    <ArrowUpRight size={12} style={{ verticalAlign: "middle", marginRight: 4 }} />
                    Jump to Card
                  </button>
                </div>
              )}
            </div>

            <div style={{ flex: 1, overflowY: "auto", padding: 18 }}>
              <pre
                style={{
                  margin: 0,
                  whiteSpace: "pre-wrap",
                  fontFamily: "inherit",
                  fontSize: 13,
                  lineHeight: 1.6,
                  background: "var(--panel)",
                  border: "1px solid var(--border)",
                  borderRadius: 10,
                  padding: 16,
                }}
              >
                {selected.body}
              </pre>
            </div>
          </>
        ) : (
          <div style={{ flex: 1, display: "flex", alignItems: "center", justifyContent: "center", color: "var(--muted)", fontSize: 13 }}>
            Select a dispatch from the Inbox to read agent updates and take action.
          </div>
        )}
      </section>
    </div>
  );
}
