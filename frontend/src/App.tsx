import { useEffect, useRef, useState } from "react";
import QueueBar from "./components/QueueBar";
import { Bot, Brain, ChevronLeft, ChevronRight, Eye, FolderGit2, GitBranch, Inbox, Kanban, MessageSquare, Network, Plus, Send, Sparkles, Trash2 } from "lucide-react";
import { api } from "./api";
import { GitSettingsModal } from "./components/GitSettingsModal";
import { InboxTab } from "./components/InboxTab";
import { MindMapTab } from "./components/MindMapTab";
import { ReviewModal } from "./components/ReviewModal";
import { Card, CardStatus, InboxItem, Memory, Message, Project, Skill } from "./types";

const COLUMNS: { key: CardStatus; label: string; accent: string; badge: string }[] = [
  { key: "backlog", label: "Backlog", accent: "var(--muted)", badge: "HUMAN" },
  { key: "triage", label: "Triage", accent: "var(--amber)", badge: "AUTO PLAN" },
  { key: "breakdown", label: "Breakdown", accent: "var(--cyan)", badge: "AUTO SPLIT" },
  { key: "on_deck", label: "On Deck", accent: "var(--lavender)", badge: "HUMAN" },
  { key: "ready", label: "Ready", accent: "var(--cyan)", badge: "AUTO RUN" },
  { key: "in_progress", label: "In Progress", accent: "var(--amber)", badge: "AGENT" },
  { key: "reviewing", label: "Reviewing", accent: "var(--lavender)", badge: "HUMAN" },
  { key: "done", label: "Done", accent: "var(--green)", badge: "DONE" },
];

export default function App() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [activeProject, setActiveProject] = useState<Project | null>(null);
  const [chatCollapsed, setChatCollapsed] = useState<boolean>(() => localStorage.getItem("chatCollapsed") === "1");
  const toggleChat = () => setChatCollapsed((c) => { localStorage.setItem("chatCollapsed", c ? "0" : "1"); return !c; });
  const [queueKey, setQueueKey] = useState(0);
  const [cards, setCards] = useState<Card[]>([]);
  const [selectedCardId, setSelectedCardId] = useState<number | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [streamingContent, setStreamingContent] = useState<string>("");
  const [draggingCardId, setDraggingCardId] = useState<number | null>(null);
  const [dragOverCol, setDragOverCol] = useState<CardStatus | null>(null);
  const [memories, setMemories] = useState<Memory[]>([]);
  const [skills, setSkills] = useState<Skill[]>([]);
  const [inboxItems, setInboxItems] = useState<InboxItem[]>([]);
  const [tab, setTab] = useState<"mindmap" | "workspace" | "inbox" | "learning">("mindmap");
  const [mobileTab, setMobileTab] = useState<"projects" | "mindmap" | "kanban" | "chat" | "inbox" | "learning">("mindmap");
  const [llmStatus, setLlmStatus] = useState<{ connected: boolean; model: string }>({
    connected: false,
    model: "qwen3.5-9b-q3_k_m",
  });
  const [busy, setBusy] = useState(false);
  const [chatInput, setChatInput] = useState("");
  const [newCardTitle, setNewCardTitle] = useState("");
  const [newCardDesc, setNewCardDesc] = useState("");
  const [newProjName, setNewProjName] = useState("");
  const [reviewCard, setReviewCard] = useState<Card | null>(null);
  const [showGitSettings, setShowGitSettings] = useState(false);
  const chatEndRef = useRef<HTMLDivElement>(null);

  const refreshInbox = () => {
    api.listInbox().then(setInboxItems).catch(() => {});
  };

  useEffect(() => {
    api.health().then((h) => setLlmStatus({ connected: h.llm_connected, model: h.model })).catch(() => {});
    api.listProjects().then((list) => {
      setProjects(list);
      if (list.length > 0) setActiveProject(list[0]);
    });
    api.listSkills().then(setSkills).catch(() => {});
    refreshInbox();
  }, []);

  useEffect(() => {
    if (!activeProject) return;
    api.listCards(activeProject.id).then(setCards);
    api.listMemories(activeProject.id).then(setMemories);
  }, [activeProject]);

  useEffect(() => {
    if (!activeProject) return;
    setStreamingContent("");
    api.listMessages(activeProject.id, selectedCardId).then(setMessages);
  }, [activeProject, selectedCardId]);

  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, streamingContent]);

  useEffect(() => {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${window.location.host}/ws`);
    ws.onmessage = (ev) => {
      const event = JSON.parse(ev.data);
      if (event.type === "message") {
        const msg: Message = event.data;
        if (activeProject && msg.project_id === activeProject.id && msg.card_id === selectedCardId) {
          setMessages((prev) => [...prev, msg]);
          setStreamingContent("");
        }
      } else if (event.type === "token") {
        const d = event.data;
        if (activeProject && d?.project_id === activeProject.id && (d?.card_id ?? null) === selectedCardId && d?.delta) {
          setStreamingContent((prev) => prev + d.delta);
        }
      } else if (event.type === "card_updated") {
        if (activeProject) api.listCards(activeProject.id).then(setCards);
        refreshInbox();
      } else if (event.type === "inbox_updated") {
        refreshInbox();
      } else if (event.type === "learning_saved" && activeProject) {
        api.listMemories(activeProject.id).then(setMemories);
        api.listSkills().then(setSkills);
      } else if (event.type === "queue_updated") {
        setQueueKey((k) => k + 1);
      } else if (event.type === "agent_status") {
        const b = Boolean(event.data?.busy);
        setBusy(b);
        if (!b) setStreamingContent("");
      }
    };
    return () => ws.close();
  }, [activeProject, selectedCardId]);

  const handleCreateProject = async () => {
    if (!newProjName.trim()) return;
    const p = await api.createProject(newProjName.trim());
    setProjects((prev) => [...prev, p]);
    setActiveProject(p);
    setNewProjName("");
  };

  const handleCreateCard = async () => {
    if (!activeProject || !newCardTitle.trim()) return;
    await api.createCard(activeProject.id, newCardTitle.trim(), newCardDesc.trim(), "backlog");
    setNewCardTitle("");
    setNewCardDesc("");
    api.listCards(activeProject.id).then(setCards);
  };

  const handlePlanTask = async () => {
    if (!activeProject || !newCardTitle.trim()) return;
    await api.planTask(activeProject.id, newCardTitle.trim(), newCardDesc.trim());
    setNewCardTitle("");
    setNewCardDesc("");
    api.listCards(activeProject.id).then(setCards);
  };

  const handleSendChat = async () => {
    if (!activeProject || !chatInput.trim()) return;
    const text = chatInput.trim();
    setChatInput("");
    await api.sendChat(activeProject.id, text, selectedCardId);
  };

  const renderProjectList = () => (
    <>
      <div style={{ display: "flex", alignItems: "center", gap: 8, fontWeight: 700, fontSize: 15, letterSpacing: "0.04em" }}>
        <Bot size={18} color="var(--amber)" /> LOCAL FORGE
      </div>
      <div style={{ fontSize: 11, color: llmStatus.connected ? "var(--green)" : "var(--amber)" }}>
        ● {llmStatus.connected ? `ONLINE: ${llmStatus.model}` : `STANDBY: ${llmStatus.model}`}
      </div>
      <div style={{ fontSize: 11, color: "var(--muted)", textTransform: "uppercase", letterSpacing: "0.08em", marginTop: 6 }}>
        Projects
      </div>
      <div style={{ flex: 1, overflowY: "auto", display: "flex", flexDirection: "column", gap: 4 }}>
        {projects.map((p) => (
          <button
            key={p.id}
            onClick={() => {
              setActiveProject(p);
              setSelectedCardId(null);
              setMobileTab("kanban");
            }}
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              textAlign: "left",
              borderColor: activeProject?.id === p.id ? "var(--cyan)" : "transparent",
              background: activeProject?.id === p.id ? "rgba(84,160,255,0.12)" : "transparent",
            }}
          >
            <FolderGit2 size={14} color={activeProject?.id === p.id ? "var(--cyan)" : "var(--muted)"} /> {p.name}
          </button>
        ))}
      </div>
      <div style={{ display: "flex", gap: 6 }}>
        <input
          placeholder="New project..."
          value={newProjName}
          onChange={(e) => setNewProjName(e.target.value)}
          style={{ flex: 1, minWidth: 0 }}
        />
        <button className="primary" onClick={handleCreateProject}><Plus size={14} /></button>
      </div>
    </>
  );

  const unreadInboxCount = inboxItems.filter((i) => !i.is_read).length;

  const handleJumpToCard = async (projectId: number, cardId: number) => {
    const targetProj = projects.find((p) => p.id === projectId);
    if (targetProj && targetProj.id !== activeProject?.id) {
      setActiveProject(targetProj);
      const projCards = await api.listCards(projectId);
      setCards(projCards);
    }
    setSelectedCardId(cardId);
    setTab("workspace");
    setMobileTab("kanban");
  };

  const handleOpenReviewFromInbox = async (projectId: number, cardId: number) => {
    const targetProj = projects.find((p) => p.id === projectId);
    let projCards = cards;
    if (targetProj && targetProj.id !== activeProject?.id) {
      setActiveProject(targetProj);
      projCards = await api.listCards(projectId);
      setCards(projCards);
    } else if (activeProject) {
      projCards = await api.listCards(activeProject.id);
      setCards(projCards);
    }
    const found = projCards.find((c) => c.id === cardId);
    if (found) setReviewCard(found);
  };

  return (
    <div className="app-shell">
      <aside className="sidebar">{renderProjectList()}</aside>

      <main style={{ flex: 1, display: "flex", flexDirection: "column", minWidth: 0 }}>
        <div className="lcars-bar" />
        <header style={{ display: "flex", alignItems: "center", justifyContent: "space-between", padding: "10px 16px", borderBottom: "1px solid var(--border)", background: "var(--panel)" }}>
          <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
            <span style={{ fontWeight: 700, fontSize: 13, color: "var(--amber)", letterSpacing: "0.06em" }}>
              {activeProject?.name?.toUpperCase() || "SECTOR"}
            </span>
            <div className="desktop-only" style={{ display: "flex", gap: 8 }}>
              <button className={tab === "mindmap" ? "primary" : ""} onClick={() => { setTab("mindmap"); setMobileTab("mindmap"); }}>
                <Network size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
                Mind Map
              </button>
              <button className={tab === "workspace" ? "primary" : ""} onClick={() => { setTab("workspace"); setMobileTab("kanban"); }}>
                <Kanban size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
                Kanban & Comms
              </button>
              <button
                className={tab === "inbox" ? "primary" : unreadInboxCount > 0 ? "accent-cyan" : ""}
                onClick={() => { setTab("inbox"); setMobileTab("inbox"); }}
              >
                <Inbox size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
                Inbox{unreadInboxCount > 0 ? ` (${unreadInboxCount})` : ""}
              </button>
              <button className={tab === "learning" ? "primary" : ""} onClick={() => { setTab("learning"); setMobileTab("learning"); }}>
                <Brain size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
                Memories ({memories.length}) & Skills ({skills.length})
              </button>
            </div>
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            {busy && (
              <span style={{ fontSize: 11, color: "var(--amber)", background: "rgba(255,159,67,0.12)", padding: "4px 10px", borderRadius: 999, border: "1px solid var(--amber)" }}>
                ● AGENT ACTIVE
              </span>
            )}
            <button onClick={() => setShowGitSettings(true)} title="Configure Git Author & HTTPS Push Token">
              <GitBranch size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
              Git Auth
            </button>
          </div>
        </header>

        <QueueBar refreshKey={queueKey} onJumpToCard={(pid, cid) => { const pr = projects.find((x) => x.id === pid); if (pr) setActiveProject(pr); setSelectedCardId(cid); setTab("workspace"); setMobileTab("kanban"); }} />

        {/* Mobile Projects View */}
        {mobileTab === "projects" && (
          <div style={{ flex: 1, padding: 16, display: "flex", flexDirection: "column", gap: 12, overflowY: "auto" }}>
            {renderProjectList()}
          </div>
        )}

        {/* Inbox */}
        {(tab === "inbox" || mobileTab === "inbox") && mobileTab !== "projects" && (
          <InboxTab
            items={inboxItems}
            activeProject={activeProject}
            onRefresh={() => {
              refreshInbox();
              if (activeProject) api.listCards(activeProject.id).then(setCards);
            }}
            onJumpToCard={handleJumpToCard}
            onOpenReview={handleOpenReviewFromInbox}
          />
        )}

        {/* Mind Map */}
        {(tab === "mindmap" || mobileTab === "mindmap") && mobileTab !== "projects" && mobileTab !== "learning" && mobileTab !== "inbox" && activeProject && (
          <MindMapTab
            projectId={activeProject.id}
            onCardCreated={() => {
              api.listCards(activeProject.id).then(setCards);
            }}
          />
        )}

        {/* Workspace (Desktop or Mobile Kanban/Chat) */}
        {(tab === "workspace" && mobileTab !== "projects" && mobileTab !== "learning" && mobileTab !== "mindmap" && mobileTab !== "inbox") && (
          <div className="workspace-split">
            {/* Kanban */}
            <section className="kanban-pane" style={{ display: mobileTab === "chat" ? "none" : undefined }}>
              <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                <input
                  placeholder="New task title..."
                  value={newCardTitle}
                  onChange={(e) => setNewCardTitle(e.target.value)}
                  style={{ flex: 1, minWidth: 140 }}
                />
                <input
                  placeholder="Details (optional)"
                  value={newCardDesc}
                  onChange={(e) => setNewCardDesc(e.target.value)}
                  style={{ flex: 1, minWidth: 140 }}
                />
                <button onClick={handleCreateCard}>Add to Backlog</button>
                <button className="primary" onClick={handlePlanTask}>Add to Triage</button>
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
                            onClick={() => setSelectedCardId(c.id)}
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
                              <div
                                style={{
                                  color: "var(--muted)",
                                  fontSize: 11,
                                  marginBottom: 6,
                                  whiteSpace: "pre-wrap",
                                  maxHeight: selectedCardId === c.id ? 260 : 72,
                                  overflowY: selectedCardId === c.id ? "auto" : "hidden",
                                }}
                              >
                                {c.description}
                              </div>
                            )}
                            {children.length > 0 && (
                              <div style={{ fontSize: 10, color: "var(--amber)", marginBottom: 6 }}>
                                Subtasks: {doneChildren}/{children.length} ready for review/done
                              </div>
                            )}
                            {c.status === "on_deck" && onDeckChildren.length > 0 && (
                              <button
                                className="primary"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  api.promoteSubtasks(c.id).then(() => activeProject && api.listCards(activeProject.id).then(setCards));
                                }}
                                style={{ width: "100%", marginBottom: 6, padding: "4px 8px", fontSize: 11 }}
                              >
                                Promote {onDeckChildren.length} Subtasks to Ready
                              </button>
                            )}
                            <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
                              <select
                                value={c.status}
                                onClick={(e) => e.stopPropagation()}
                                onChange={(e) => api.updateCard(c.id, { status: e.target.value as CardStatus })}
                                style={{ fontSize: 11, padding: "2px 6px", borderRadius: 999 }}
                              >
                                {COLUMNS.map((opt) => (
                                  <option key={opt.key} value={opt.key}>{opt.label}</option>
                                ))}
                              </select>
                              <button
                                className="accent-cyan"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  setReviewCard(c);
                                }}
                                style={{ padding: "2px 8px", display: "flex", alignItems: "center", gap: 3, fontSize: 11 }}
                              >
                                <Eye size={11} /> Review
                              </button>
                              <button
                                onClick={(e) => {
                                  e.stopPropagation();
                                  api.deleteCard(c.id).then(() => activeProject && api.listCards(activeProject.id).then(setCards));
                                }}
                                style={{ padding: "2px 6px" }}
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

            {/* Chat */}
            <section className={`chat-pane${chatCollapsed ? " collapsed" : ""}`}>
              <div className="chat-head" style={{ padding: "8px 12px", borderBottom: "1px solid var(--border)", fontSize: 12, display: "flex", justifyContent: "space-between", alignItems: "center", background: "var(--panel)" }}>
                <button className="chat-toggle" onClick={toggleChat} title={chatCollapsed ? "Expand comms" : "Collapse comms"} style={{ padding: "2px 6px" }}>
                  {chatCollapsed ? <ChevronLeft size={14} /> : <ChevronRight size={14} />}
                </button>
                <span className="chat-title" style={{ color: "var(--cyan)", fontWeight: 600, flex: 1, marginLeft: 8 }}>
                  {selectedCardId ? `TASK #${selectedCardId} COMMS` : `PROJECT COMMS (${activeProject?.name ?? ""})`}
                </span>
                {selectedCardId && !chatCollapsed && (
                  <button onClick={() => setSelectedCardId(null)} style={{ fontSize: 11, padding: "2px 8px" }}>
                    Project Chat
                  </button>
                )}
              </div>

              <div style={{ flex: 1, overflowY: "auto", padding: 12, display: "flex", flexDirection: "column", gap: 8 }}>
                {messages.map((m) => (
                  <div
                    key={m.id}
                    style={{
                      alignSelf: m.role === "user" ? "flex-end" : "flex-start",
                      maxWidth: "88%",
                      padding: "8px 12px",
                      borderRadius: 10,
                      background: m.role === "user" ? "rgba(84,160,255,0.16)" : m.role === "tool" ? "var(--panel)" : "var(--elevated)",
                      border: `1px solid ${m.role === "user" ? "var(--cyan)" : "var(--border)"}`,
                      fontSize: 13,
                      whiteSpace: "pre-wrap",
                      fontFamily: m.role === "tool" ? "monospace" : "inherit",
                    }}
                  >
                    <div style={{ fontSize: 10, color: m.role === "user" ? "var(--cyan)" : "var(--amber)", marginBottom: 4, fontWeight: 700 }}>
                      {m.role.toUpperCase()}
                    </div>
                    {m.content}
                  </div>
                ))}
                {streamingContent && (
                  <div
                    style={{
                      alignSelf: "flex-start",
                      maxWidth: "88%",
                      padding: "8px 10px",
                      borderRadius: 4,
                      fontSize: 12,
                      whiteSpace: "pre-wrap",
                      background: "#131720",
                      border: "1px solid var(--cyan)",
                    }}
                  >
                    <div style={{ fontSize: 10, color: "var(--cyan)", marginBottom: 3 }}>assistant · streaming</div>
                    {streamingContent}
                  </div>
                )}
                <div ref={chatEndRef} />
              </div>

              <div style={{ padding: 10, borderTop: "1px solid var(--border)", display: "flex", gap: 8, background: "var(--panel)" }}>
                <input
                  placeholder="Transmit instructions..."
                  value={chatInput}
                  onChange={(e) => setChatInput(e.target.value)}
                  onKeyDown={(e) => e.key === "Enter" && handleSendChat()}
                  style={{ flex: 1 }}
                />
                <button className="primary" onClick={handleSendChat}><Send size={14} /></button>
              </div>
            </section>
          </div>
        )}

        {/* Memories & Skills */}
        {(tab === "learning" || mobileTab === "learning") && (
          <div style={{ flex: 1, display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(280px, 1fr))", gap: 16, padding: 16, overflowY: "auto" }}>
            <div>
              <h3 style={{ marginTop: 0, display: "flex", alignItems: "center", gap: 8, color: "var(--cyan)" }}>
                <Brain size={16} /> Episodic Memories
              </h3>
              <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                {memories.map((m) => (
                  <div key={m.id} style={{ background: "var(--panel)", border: "1px solid var(--border)", borderRadius: 10, padding: 10, fontSize: 13 }}>
                    <div>{m.content}</div>
                    <div style={{ display: "flex", justifyContent: "space-between", marginTop: 6, fontSize: 11, color: "var(--muted)" }}>
                      <span>{m.tags}</span>
                      <button onClick={() => api.deleteMemory(m.id).then(() => activeProject && api.listMemories(activeProject.id).then(setMemories))}>
                        Delete
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            </div>

            <div>
              <h3 style={{ marginTop: 0, display: "flex", alignItems: "center", gap: 8, color: "var(--amber)" }}>
                <Sparkles size={16} /> Learned Skills
              </h3>
              <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                {skills.map((s) => (
                  <div key={s.id} style={{ background: "var(--panel)", border: "1px solid var(--border)", borderRadius: 10, padding: 10, fontSize: 13 }}>
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                      <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                        <strong>{s.name}</strong>
                        <span style={{ fontSize: 11, color: "var(--muted)" }}>
                          uses: {s.use_count} · fails: {s.fail_count ?? 0}
                        </span>
                      </div>
                      <div style={{ display: "flex", gap: 6 }}>
                        <button className={s.enabled ? "accent-cyan" : ""} onClick={() => api.toggleSkill(s.id, !s.enabled).then(() => api.listSkills().then(setSkills))}>
                          {s.enabled ? "Enabled" : "Disabled"}
                        </button>
                        <button onClick={() => api.deleteSkill(s.id).then(() => api.listSkills().then(setSkills))}>
                          Delete
                        </button>
                      </div>
                    </div>
                    <div style={{ color: "var(--muted)", fontSize: 12, margin: "4px 0" }}>{s.description}</div>
                    <pre style={{ margin: 0, whiteSpace: "pre-wrap", fontSize: 12, background: "var(--bg)", padding: 8, borderRadius: 8 }}>{s.instructions}</pre>
                  </div>
                ))}
              </div>
            </div>
          </div>
        )}

        {/* Mobile Bottom Pill Bar */}
        <nav className="mobile-nav">
          <button className={mobileTab === "mindmap" ? "primary" : ""} onClick={() => { setTab("mindmap"); setMobileTab("mindmap"); }}>
            <Network size={13} /> Map
          </button>
          <button className={mobileTab === "kanban" ? "primary" : ""} onClick={() => { setTab("workspace"); setMobileTab("kanban"); }}>
            <Kanban size={13} /> Kanban
          </button>
          <button
            className={mobileTab === "inbox" ? "primary" : unreadInboxCount > 0 ? "accent-cyan" : ""}
            onClick={() => { setTab("inbox"); setMobileTab("inbox"); }}
          >
            <Inbox size={13} /> Inbox{unreadInboxCount > 0 ? ` (${unreadInboxCount})` : ""}
          </button>
          <button className={mobileTab === "chat" ? "primary" : ""} onClick={() => { setTab("workspace"); setMobileTab("chat"); }}>
            <MessageSquare size={13} /> Comms
          </button>
          <button className={mobileTab === "projects" ? "primary" : ""} onClick={() => setMobileTab("projects")}>
            <FolderGit2 size={13} /> Projects
          </button>
        </nav>
      </main>

      {reviewCard && (
        <ReviewModal
          card={reviewCard}
          onClose={() => setReviewCard(null)}
          onSubmitted={() => {
            if (activeProject) api.listCards(activeProject.id).then(setCards);
            refreshInbox();
          }}
        />
      )}
      {showGitSettings && <GitSettingsModal onClose={() => setShowGitSettings(false)} />}
    </div>
  );
}
