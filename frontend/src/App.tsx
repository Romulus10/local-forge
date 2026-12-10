import { useEffect, useRef, useState } from "react";
import CommsPanel from "./components/CommsPanel";
import KanbanBoard from "./components/KanbanBoard";
import LearningTab from "./components/LearningTab";
import QueueBar from "./components/QueueBar";
import { Bot, Brain, ChevronLeft, ChevronRight, Eye, FolderGit2, GitBranch, Inbox, Kanban, MessageSquare, Network, Plus, Send, Sparkles, Trash2 } from "lucide-react";
import { api } from "./api";
import { GitSettingsModal } from "./components/GitSettingsModal";
import { InboxTab } from "./components/InboxTab";
import { MindMapTab } from "./components/MindMapTab";
import { ReviewModal } from "./components/ReviewModal";
import { Card, CardStatus, InboxItem, Memory, Message, Project, Skill } from "./types";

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
  const [memories, setMemories] = useState<Memory[]>([]);
  const [skills, setSkills] = useState<Skill[]>([]);
  const [inboxItems, setInboxItems] = useState<InboxItem[]>([]);
  const [tab, setTab] = useState<"mindmap" | "workspace" | "inbox" | "learning">("mindmap");
  const [lastProjectTab, setLastProjectTab] = useState<"mindmap" | "workspace" | "learning">("mindmap");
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

  const unreadInboxCount = inboxItems.filter((i) => !i.is_read).length;

  const selectProjectTab = (nextTab: "mindmap" | "workspace" | "learning", nextMobile?: "mindmap" | "kanban" | "chat" | "learning") => {
    setLastProjectTab(nextTab);
    setTab(nextTab);
    setMobileTab(nextMobile ?? (nextTab === "workspace" ? "kanban" : nextTab));
  };

  const handleCreateProject = async () => {
    if (!newProjName.trim()) return;
    const p = await api.createProject(newProjName.trim());
    setProjects((prev) => [...prev, p]);
    setActiveProject(p);
    setSelectedCardId(null);
    if (tab === "inbox") {
      selectProjectTab(lastProjectTab);
    }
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
      <button
        onClick={() => {
          setTab("inbox");
          setMobileTab("inbox");
        }}
        aria-current={tab === "inbox" ? "page" : undefined}
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 8,
          textAlign: "left",
          marginTop: 4,
          borderColor: tab === "inbox" ? "var(--amber)" : unreadInboxCount > 0 ? "var(--cyan)" : "var(--border)",
          background:
            tab === "inbox"
              ? "rgba(255,159,67,0.14)"
              : unreadInboxCount > 0
                ? "rgba(84,160,255,0.12)"
                : "transparent",
          color: tab === "inbox" ? "var(--amber)" : "var(--text)",
        }}
      >
        <span style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <Inbox size={14} color={tab === "inbox" ? "var(--amber)" : unreadInboxCount > 0 ? "var(--cyan)" : "var(--muted)"} />
          Inbox
        </span>
        {unreadInboxCount > 0 && (
          <span
            style={{
              fontSize: 10,
              fontWeight: 700,
              padding: "1px 7px",
              borderRadius: 999,
              background: tab === "inbox" ? "var(--amber)" : "var(--cyan)",
              color: "#0b0d13",
            }}
          >
            {unreadInboxCount}
          </span>
        )}
      </button>
      <div style={{ fontSize: 11, color: "var(--muted)", textTransform: "uppercase", letterSpacing: "0.08em", marginTop: 6 }}>
        Projects
      </div>
      <div style={{ flex: 1, overflowY: "auto", display: "flex", flexDirection: "column", gap: 4 }}>
        {projects.map((p) => {
          const isProjectActive = tab !== "inbox" && activeProject?.id === p.id;
          return (
            <button
              key={p.id}
              onClick={() => {
                setActiveProject(p);
                setSelectedCardId(null);
                const targetTab = tab === "inbox" ? lastProjectTab : tab;
                selectProjectTab(targetTab);
              }}
              style={{
                display: "flex",
                alignItems: "center",
                gap: 8,
                textAlign: "left",
                borderColor: isProjectActive ? "var(--cyan)" : "transparent",
                background: isProjectActive ? "rgba(84,160,255,0.12)" : "transparent",
              }}
            >
              <FolderGit2 size={14} color={isProjectActive ? "var(--cyan)" : "var(--muted)"} /> {p.name}
            </button>
          );
        })}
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

  const handleJumpToCard = async (projectId: number, cardId: number) => {
    const targetProj = projects.find((p) => p.id === projectId);
    if (targetProj && targetProj.id !== activeProject?.id) {
      setActiveProject(targetProj);
      const projCards = await api.listCards(projectId);
      setCards(projCards);
    }
    setSelectedCardId(cardId);
    selectProjectTab("workspace", "kanban");
  };

  const handleOpenReviewFromInbox = async (projectId: number, cardId: number) => {
    const targetProj = projects.find((p) => p.id === projectId);
    if (targetProj && targetProj.id !== activeProject?.id) {
      setActiveProject(targetProj);
    }
    const projCards = await api.listCards(projectId);
    setCards(projCards);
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
            {tab === "inbox" ? (
              <>
                <span style={{ display: "flex", alignItems: "center", gap: 6, fontWeight: 700, fontSize: 13, color: "var(--amber)", letterSpacing: "0.06em" }}>
                  <Inbox size={14} /> INBOX
                </span>
                <span style={{ fontSize: 11, color: "var(--muted)" }}>All Projects</span>
              </>
            ) : (
              <>
                <span style={{ fontWeight: 700, fontSize: 13, color: "var(--amber)", letterSpacing: "0.06em" }}>
                  {activeProject?.name?.toUpperCase() || "SECTOR"}
                </span>
                <div className="desktop-only" style={{ display: "flex", gap: 8 }}>
                  <button className={tab === "mindmap" ? "primary" : ""} onClick={() => selectProjectTab("mindmap", "mindmap")}>
                    <Network size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
                    Mind Map
                  </button>
                  <button className={tab === "workspace" ? "primary" : ""} onClick={() => selectProjectTab("workspace", "kanban")}>
                    <Kanban size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
                    Kanban & Comms
                  </button>
                  <button className={tab === "learning" ? "primary" : ""} onClick={() => selectProjectTab("learning", "learning")}>
                    <Brain size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
                    Memories ({memories.length}) & Skills ({skills.length})
                  </button>
                </div>
              </>
            )}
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

        <QueueBar refreshKey={queueKey} onJumpToCard={(pid, cid) => { const pr = projects.find((x) => x.id === pid); if (pr) setActiveProject(pr); setSelectedCardId(cid); selectProjectTab("workspace", "kanban"); }} />

        {/* Mobile Projects View */}
        {mobileTab === "projects" && (
          <div style={{ flex: 1, padding: 16, display: "flex", flexDirection: "column", gap: 12, overflowY: "auto" }}>
            {renderProjectList()}
          </div>
        )}

        {/* Global Inbox (All Projects) */}
        {tab === "inbox" && mobileTab !== "projects" && (
          <InboxTab
            items={inboxItems}
            onRefresh={() => {
              refreshInbox();
              if (activeProject) api.listCards(activeProject.id).then(setCards);
            }}
            onJumpToCard={handleJumpToCard}
            onOpenReview={handleOpenReviewFromInbox}
          />
        )}

        {/* Mind Map */}
        {tab === "mindmap" && mobileTab !== "projects" && activeProject && (
          <MindMapTab
            projectId={activeProject.id}
            onCardCreated={() => {
              api.listCards(activeProject.id).then(setCards);
            }}
          />
        )}

        {/* Workspace (Desktop or Mobile Kanban/Chat) */}
        {tab === "workspace" && mobileTab !== "projects" && (
          <div className="workspace-split">
            <KanbanBoard
              cards={cards}
              setCards={setCards}
              selectedCardId={selectedCardId}
              onSelectCard={setSelectedCardId}
              newCardTitle={newCardTitle}
              onNewCardTitleChange={setNewCardTitle}
              onCreateCard={handleCreateCard}
              onPlanTask={handlePlanTask}
              onOpenReview={(c) => setReviewCard(c)}
              onPromoteSubtasks={(cid) => api.promoteSubtasks(cid).then(() => activeProject && api.listCards(activeProject.id).then(setCards))}
              onDeleteCard={(cid) => api.deleteCard(cid).then(() => setCards((prev) => prev.filter((x) => x.id !== cid)))}
              mobileHidden={mobileTab === "chat"}
            />
            <CommsPanel
              activeProject={activeProject}
              selectedCardId={selectedCardId}
              onSelectCard={setSelectedCardId}
              messages={messages}
              streamingContent={streamingContent}
              chatInput={chatInput}
              onChatInputChange={setChatInput}
              onSendChat={handleSendChat}
              busy={busy}
              chatCollapsed={chatCollapsed}
              onToggleCollapse={toggleChat}
              chatEndRef={chatEndRef}
            />
          </div>
        )}

        {/* Memories & Skills */}
        {tab === "learning" && mobileTab !== "projects" && (
          <LearningTab
            activeProject={activeProject}
            memories={memories}
            skills={skills}
            onMemoryDeleted={(id) => setMemories((prev) => prev.filter((x) => x.id !== id))}
            onSkillUpdated={(updated) => setSkills((prev) => prev.map((x) => (x.id === updated.id ? updated : x)))}
          />
        )}

        {/* Mobile Bottom Pill Bar */}
        <nav className="mobile-nav">
          <button className={mobileTab === "mindmap" ? "primary" : ""} onClick={() => selectProjectTab("mindmap", "mindmap")}>
            <Network size={13} /> Map
          </button>
          <button className={mobileTab === "kanban" ? "primary" : ""} onClick={() => selectProjectTab("workspace", "kanban")}>
            <Kanban size={13} /> Kanban
          </button>
          <button
            className={mobileTab === "inbox" ? "primary" : unreadInboxCount > 0 ? "accent-cyan" : ""}
            onClick={() => { setTab("inbox"); setMobileTab("inbox"); }}
          >
            <Inbox size={13} /> Inbox{unreadInboxCount > 0 ? ` (${unreadInboxCount})` : ""}
          </button>
          <button className={mobileTab === "chat" ? "primary" : ""} onClick={() => selectProjectTab("workspace", "chat")}>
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
