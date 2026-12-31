import { useEffect, useRef, useState } from "react";
import CommsPanel from "./components/CommsPanel";
import KanbanBoard, { IN_FLIGHT_STATUSES } from "./components/KanbanBoard";
import LearningTab from "./components/LearningTab";
import KnowledgeTab from "./components/KnowledgeTab";
import QueueBar from "./components/QueueBar";
import { AlertTriangle, Bot, Brain, ChevronLeft, ChevronRight, Eye, FolderGit2, FolderOpen, GitBranch, Inbox, Kanban, MessageSquare, Network, Pencil, Plus, Send, Sparkles, Trash2, Wrench, X } from "lucide-react";
import { api } from "./api";
import { ApprovalBanner } from "./components/ApprovalBanner";
import { AutomationModal } from "./components/AutomationModal";
import { GitSettingsModal } from "./components/GitSettingsModal";
import { LLMSettingsModal } from "./components/LLMSettingsModal";
import { InboxTab } from "./components/InboxTab";
import { MindMapTab } from "./components/MindMapTab";
import { ReviewModal } from "./components/ReviewModal";
import { Card, CardStatus, ChatAttachment, InboxItem, LLMState, LLMStatus, Memory, Message, PendingApproval, Project, ProjectDirectoryListing, Skill } from "./types";

export default function App() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [activeProject, setActiveProject] = useState<Project | null>(null);
  const [chatCollapsed, setChatCollapsed] = useState<boolean>(() => localStorage.getItem("chatCollapsed") === "1");
  const toggleChat = () => setChatCollapsed((c) => { localStorage.setItem("chatCollapsed", c ? "0" : "1"); return !c; });
  const [queueKey, setQueueKey] = useState(0);
  const [cards, setCards] = useState<Card[]>([]);
  const [allCards, setAllCards] = useState<Card[]>([]);
  const [selectedCardId, setSelectedCardId] = useState<number | null>(null);
  const [globalSelectedCardId, setGlobalSelectedCardId] = useState<number | null>(null);
  const [globalProjectFilter, setGlobalProjectFilter] = useState<number | null>(null);
  const [globalCreateProjectId, setGlobalCreateProjectId] = useState<number | null>(null);
  const [globalInFlightOnly, setGlobalInFlightOnly] = useState<boolean>(() => localStorage.getItem("globalKanbanInFlightOnly") === "1");
  const toggleGlobalInFlightOnly = () =>
    setGlobalInFlightOnly((prev) => {
      const next = !prev;
      localStorage.setItem("globalKanbanInFlightOnly", next ? "1" : "0");
      return next;
    });
  const [messages, setMessages] = useState<Message[]>([]);
  const [streamingContent, setStreamingContent] = useState<string>("");
  const [memories, setMemories] = useState<Memory[]>([]);
  const [skills, setSkills] = useState<Skill[]>([]);
  const [inboxItems, setInboxItems] = useState<InboxItem[]>([]);
  const [tab, setTab] = useState<"mindmap" | "workspace" | "inbox" | "global_kanban" | "learning" | "knowledge">("mindmap");
  const [lastProjectTab, setLastProjectTab] = useState<"mindmap" | "workspace" | "learning" | "knowledge">("mindmap");
  const [mobileTab, setMobileTab] = useState<"projects" | "mindmap" | "kanban" | "chat" | "inbox" | "global_kanban" | "learning" | "knowledge">("mindmap");
  const [llmStatus, setLlmStatus] = useState<LLMStatus>({
    state: "starting",
    connected: false,
    model: "qwen3.5-9b-q3_k_m",
  });
  const [busy, setBusy] = useState(false);
  const [workerError, setWorkerError] = useState<string | null>(null);
  const [chatInput, setChatInput] = useState("");
  const [newCardTitle, setNewCardTitle] = useState("");
  const [newCardDesc, setNewCardDesc] = useState("");
  const [newCardPriority, setNewCardPriority] = useState(0);
  const [globalNewCardTitle, setGlobalNewCardTitle] = useState("");
  const [globalNewCardPriority, setGlobalNewCardPriority] = useState(0);
  const [newProjName, setNewProjName] = useState("");
  const [newProjPath, setNewProjPath] = useState("");
  const [newProjWorkspaceType, setNewProjWorkspaceType] = useState<"git" | "general">("git");
  const [chatAttachments, setChatAttachments] = useState<ChatAttachment[]>([]);
  const [pendingApprovals, setPendingApprovals] = useState<PendingApproval[]>([]);
  const [reviewCard, setReviewCard] = useState<Card | null>(null);
  const [showGitSettings, setShowGitSettings] = useState(false);
  const [showLLMSettings, setShowLLMSettings] = useState(false);
  const [showAutomationModal, setShowAutomationModal] = useState(false);
  const [showProjectPicker, setShowProjectPicker] = useState(false);
  const [projectDirectoryListing, setProjectDirectoryListing] = useState<ProjectDirectoryListing | null>(null);
  const [projectDirectoriesLoading, setProjectDirectoriesLoading] = useState(false);
  const [projectDirectoriesError, setProjectDirectoriesError] = useState<string | null>(null);
  const chatEndRef = useRef<HTMLDivElement>(null);

  const refreshInbox = () => {
    api.listInbox().then(setInboxItems).catch(() => {});
  };

  const refreshAllCards = () => {
    api.listAllCards().then(setAllCards).catch(() => {});
  };

  useEffect(() => {
    api.health().then((h) =>
      setLlmStatus({
        state: h.llm_state ?? (h.llm_connected ? "ready" : "starting"),
        connected: h.llm_connected,
        model: h.model,
      })
    ).catch(() => {});
    api.listProjects().then((list) => {
      setProjects(list);
      if (list.length > 0) {
        setActiveProject(list[0]);
        setGlobalCreateProjectId((prev) => prev ?? list[0].id);
      }
    });
    api.listSkills().then(setSkills).catch(() => {});
    Promise.resolve(api.listApprovals?.()).then((list) => { if (Array.isArray(list)) setPendingApprovals(list); }).catch(() => {});
    refreshInbox();
    refreshAllCards();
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
    let cancelled = false;
    let ws: WebSocket | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let attempt = 0;

    const connect = () => {
      if (cancelled) return;
      ws = new WebSocket(`${proto}//${window.location.host}/ws`);
      ws.onopen = () => {
        attempt = 0;
      };
      ws.onmessage = (ev) => {
        let event: { type: string; data?: any };
        try {
          event = JSON.parse(ev.data);
        } catch {
          return;
        }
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
          refreshAllCards();
          refreshInbox();
        } else if (event.type === "inbox_updated") {
          refreshInbox();
        } else if (event.type === "learning_saved" && activeProject) {
          api.listMemories(activeProject.id).then(setMemories);
          api.listSkills().then(setSkills);
        } else if (event.type === "queue_updated") {
          setQueueKey((k) => k + 1);
        } else if (event.type === "llm_status" && event.data) {
          const state: LLMState = event.data.state ?? (event.data.connected ? "ready" : "starting");
          setLlmStatus((prev) => ({
            state,
            connected: Boolean(event.data.connected ?? state === "ready"),
            model: event.data.model ?? prev.model,
          }));
        } else if (event.type === "agent_status") {
          const b = Boolean(event.data?.busy);
          setBusy(b);
          if (!b) setStreamingContent("");
        } else if (event.type === "approvals_sync" && Array.isArray(event.data)) {
          setPendingApprovals(event.data);
        } else if (event.type === "approval_requested" && event.data?.approval_id) {
          setPendingApprovals((prev) =>
            prev.some((a) => a.approval_id === event.data.approval_id) ? prev : [...prev, event.data]
          );
        } else if (event.type === "approval_resolved" && event.data?.approval_id) {
          setPendingApprovals((prev) => prev.filter((a) => a.approval_id !== event.data.approval_id));
        } else if (event.type === "error") {
          const msg = typeof event.data === "string" ? event.data : JSON.stringify(event.data ?? "Unknown worker error");
          setWorkerError(msg);
        }
      };
      ws.onerror = () => {
        ws?.close();
      };
      ws.onclose = () => {
        if (cancelled) return;
        const delay = Math.min(1000 * 2 ** attempt, 30000);
        attempt += 1;
        reconnectTimer = setTimeout(connect, delay);
      };
    };

    connect();

    return () => {
      cancelled = true;
      if (reconnectTimer !== null) clearTimeout(reconnectTimer);
      ws?.close();
    };
  }, [activeProject, selectedCardId]);

  const unreadInboxCount = inboxItems.filter((i) => !i.is_read).length;
  const inFlightCount = allCards.filter((c) => IN_FLIGHT_STATUSES.includes(c.status)).length;
  const isGlobalTab = tab === "inbox" || tab === "global_kanban";

  const selectProjectTab = (nextTab: "mindmap" | "workspace" | "learning" | "knowledge", nextMobile?: "mindmap" | "kanban" | "chat" | "learning" | "knowledge") => {
    setLastProjectTab(nextTab);
    setTab(nextTab);
    setMobileTab(nextMobile ?? (nextTab === "workspace" ? "kanban" : nextTab));
  };

  const handleCreateProject = async () => {
    if (!newProjName.trim() && !newProjPath.trim()) return;
    const p =
      newProjWorkspaceType === "general"
        ? await api.createProject(newProjName.trim(), "", newProjPath.trim() || undefined, "general")
        : await api.createProject(newProjName.trim(), "", newProjPath.trim() || undefined);
    setProjects((prev) => [...prev, p]);
    setActiveProject(p);
    setGlobalCreateProjectId((prev) => prev ?? p.id);
    setSelectedCardId(null);
    if (isGlobalTab) {
      selectProjectTab(lastProjectTab);
    }
    setNewProjName("");
    setNewProjPath("");
    setNewProjWorkspaceType("git");
  };

  const browseProjectDirectories = async (path = "") => {
    setProjectDirectoriesLoading(true);
    setProjectDirectoriesError(null);
    try {
      setProjectDirectoryListing(await api.listProjectDirectories(path));
    } catch (error) {
      setProjectDirectoriesError(error instanceof Error ? error.message : "Could not load mounted directories");
    } finally {
      setProjectDirectoriesLoading(false);
    }
  };

  const openProjectDirectoryPicker = () => {
    setShowProjectPicker(true);
    void browseProjectDirectories("");
  };

  const chooseProjectDirectory = (path: string) => {
    const existingProject = projects.find((project) => project.relative_path === path);
    if (existingProject) {
      setActiveProject(existingProject);
      setSelectedCardId(null);
      if (isGlobalTab) selectProjectTab(lastProjectTab);
    } else {
      setNewProjPath(path);
      setNewProjName(path.split("/").filter(Boolean).pop() ?? "");
    }
    setShowProjectPicker(false);
  };

  const handleDeleteProject = async (project: Project) => {
    if (!window.confirm(`Delete project “${project.name}” and all of its Forge data? The project folder on disk will be kept.`)) return;
    await api.deleteProject(project.id);
    const remaining = projects.filter((p) => p.id !== project.id);
    setProjects(remaining);
    if (activeProject?.id === project.id) {
      setActiveProject(remaining[0] ?? null);
      setCards([]);
      setMessages([]);
      setMemories([]);
      setSelectedCardId(null);
    }
    if (globalProjectFilter === project.id) setGlobalProjectFilter(null);
    if (globalCreateProjectId === project.id) setGlobalCreateProjectId(remaining[0]?.id ?? null);
    setAllCards((prev) => prev.filter((card) => card.project_id !== project.id));
    setInboxItems((prev) => prev.filter((item) => item.project_id !== project.id));
  };

  const handleCreateCard = async () => {
    if (!activeProject || !newCardTitle.trim()) return;
    await api.createCard(activeProject.id, newCardTitle.trim(), newCardDesc.trim(), "backlog", newCardPriority);
    setNewCardTitle("");
    setNewCardDesc("");
    setNewCardPriority(0);
    api.listCards(activeProject.id).then(setCards);
    refreshAllCards();
  };

  const handlePlanTask = async () => {
    if (!activeProject || !newCardTitle.trim()) return;
    await api.planTask(activeProject.id, newCardTitle.trim(), newCardDesc.trim(), newCardPriority);
    setNewCardTitle("");
    setNewCardDesc("");
    setNewCardPriority(0);
    api.listCards(activeProject.id).then(setCards);
    refreshAllCards();
  };

  const handleCreateGlobalCard = async () => {
    if (!globalCreateProjectId || !globalNewCardTitle.trim()) return;
    await api.createCard(globalCreateProjectId, globalNewCardTitle.trim(), "", "backlog", globalNewCardPriority);
    setGlobalNewCardTitle("");
    setGlobalNewCardPriority(0);
    refreshAllCards();
    if (activeProject && activeProject.id === globalCreateProjectId) {
      api.listCards(activeProject.id).then(setCards);
    }
  };

  const handlePlanGlobalTask = async () => {
    if (!globalCreateProjectId || !globalNewCardTitle.trim()) return;
    await api.planTask(globalCreateProjectId, globalNewCardTitle.trim(), "", globalNewCardPriority);
    setGlobalNewCardTitle("");
    setGlobalNewCardPriority(0);
    refreshAllCards();
    if (activeProject && activeProject.id === globalCreateProjectId) {
      api.listCards(activeProject.id).then(setCards);
    }
  };

  const handleGlobalProjectFilterChange = (projectId: number | null) => {
    setGlobalProjectFilter(projectId);
    if (projectId !== null) {
      setGlobalCreateProjectId(projectId);
    }
  };

  const handleCardStatusUpdated = (cardId: number, status: CardStatus) => {
    setCards((prev) => prev.map((x) => (x.id === cardId ? { ...x, status } : x)));
    setAllCards((prev) => prev.map((x) => (x.id === cardId ? { ...x, status } : x)));
  };

  const handleDeleteCard = (cid: number) => {
    api.deleteCard(cid).then(() => {
      setCards((prev) => prev.filter((x) => x.id !== cid));
      setAllCards((prev) => prev.filter((x) => x.id !== cid));
      if (selectedCardId === cid) setSelectedCardId(null);
      if (globalSelectedCardId === cid) setGlobalSelectedCardId(null);
    });
  };

  const handlePromoteSubtasks = (cid: number) => {
    api.promoteSubtasks(cid).then(() => {
      if (activeProject) api.listCards(activeProject.id).then(setCards);
      refreshAllCards();
    });
  };

  const handleSendChat = async () => {
    if (!activeProject || !chatInput.trim()) return;
    const text = chatInput.trim();
    try {
      if (chatAttachments.length > 0) {
        await api.sendChat(activeProject.id, text, selectedCardId, chatAttachments);
      } else {
        await api.sendChat(activeProject.id, text, selectedCardId);
      }
      setChatInput("");
      setChatAttachments([]);
    } catch {
      // Preserve chatInput on failure
    }
  };

  const handleCancelChat = async () => {
    if (!activeProject) return;
    const taskKey = selectedCardId !== null ? `card:${selectedCardId}` : `chat:${activeProject.id}`;
    try {
      await api.cancelActiveTask(taskKey);
    } catch {
      // Task may already have completed
    }
  };

  const handleResolveApproval = async (approvalId: string, approved: boolean) => {
    try {
      await api.resolveApproval(approvalId, approved);
      setPendingApprovals((prev) => prev.filter((a) => a.approval_id !== approvalId));
    } catch (err) {
      setWorkerError(err instanceof Error ? err.message : "Failed to submit approval");
    }
  };

  const llmBadgeText =
    llmStatus.state === "ready"
      ? `ONLINE: ${llmStatus.model}`
      : llmStatus.state === "loading"
        ? `LOADING MODEL: ${llmStatus.model}`
        : `STARTING LLM: ${llmStatus.model}`;

  const renderProjectList = () => (
    <>
      <div style={{ display: "flex", alignItems: "center", gap: 8, fontWeight: 700, fontSize: 15, letterSpacing: "0.04em" }}>
        <Bot size={18} color="var(--amber)" /> LOCAL FORGE
      </div>
      <div
        data-testid="llm-status-badge"
        style={{ fontSize: 11, color: llmStatus.connected ? "var(--green)" : "var(--amber)" }}
      >
        <span className={llmStatus.connected ? "" : "pulse"}>●</span> {llmBadgeText}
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
      <button
        onClick={() => {
          setTab("global_kanban");
          setMobileTab("global_kanban");
          refreshAllCards();
        }}
        aria-current={tab === "global_kanban" ? "page" : undefined}
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 8,
          textAlign: "left",
          borderColor: tab === "global_kanban" ? "var(--amber)" : inFlightCount > 0 ? "var(--cyan)" : "var(--border)",
          background:
            tab === "global_kanban"
              ? "rgba(255,159,67,0.14)"
              : inFlightCount > 0
                ? "rgba(84,160,255,0.12)"
                : "transparent",
          color: tab === "global_kanban" ? "var(--amber)" : "var(--text)",
        }}
      >
        <span style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <Kanban size={14} color={tab === "global_kanban" ? "var(--amber)" : inFlightCount > 0 ? "var(--cyan)" : "var(--muted)"} />
          Global Kanban
        </span>
        {inFlightCount > 0 && (
          <span
            style={{
              fontSize: 10,
              fontWeight: 700,
              padding: "1px 7px",
              borderRadius: 999,
              background: tab === "global_kanban" ? "var(--amber)" : "var(--cyan)",
              color: "#0b0d13",
            }}
          >
            {inFlightCount}
          </span>
        )}
      </button>
      <div style={{ fontSize: 11, color: "var(--muted)", textTransform: "uppercase", letterSpacing: "0.08em", marginTop: 6 }}>
        Projects
        <button
          aria-label="Browse mounted project directories"
          title="Browse mounted project directories"
          onClick={openProjectDirectoryPicker}
          style={{ float: "right", padding: "2px 5px", lineHeight: 1, color: "var(--cyan)" }}
        ><FolderOpen size={13} /></button>
      </div>
      <div style={{ flex: 1, overflowY: "auto", display: "flex", flexDirection: "column", gap: 4 }}>
        {projects.map((p) => {
          const isProjectActive = !isGlobalTab && activeProject?.id === p.id;
          return (
            <div key={p.id} style={{ display: "flex", gap: 4 }}>
              <button
                onClick={() => {
                  if (activeProject?.id === p.id) {
                    api.listCards(p.id).then(setCards);
                  } else {
                    setActiveProject(p);
                  }
                  setSelectedCardId(null);
                  const targetTab = isGlobalTab ? lastProjectTab : tab;
                  selectProjectTab(targetTab);
                }}
                style={{
                  flex: 1,
                  display: "flex",
                  alignItems: "center",
                  gap: 8,
                  textAlign: "left",
                  borderColor: isProjectActive ? "var(--cyan)" : "transparent",
                  background: isProjectActive ? "rgba(84,160,255,0.12)" : "transparent",
                  minWidth: 0,
                }}
              >
                <FolderGit2 size={14} color={isProjectActive ? "var(--cyan)" : "var(--muted)"} style={{ flexShrink: 0 }} />
                <span style={{ minWidth: 0, display: "flex", flexDirection: "column", gap: 2, overflow: "hidden" }}>
                  <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", display: "flex", alignItems: "center", gap: 4 }}>
                    <span style={{ overflow: "hidden", textOverflow: "ellipsis" }}>{p.name}</span>
                    {p.workspace_type === "general" && (
                      <span
                        style={{
                          fontSize: 9,
                          fontWeight: 700,
                          padding: "1px 5px",
                          borderRadius: 4,
                          background: "rgba(162, 155, 254, 0.2)",
                          color: "var(--lavender)",
                          flexShrink: 0,
                        }}
                      >
                        DOCS
                      </span>
                    )}
                  </span>
                  <span style={{ color: "var(--muted)", fontSize: 10, fontFamily: "monospace", fontWeight: 400, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{p.relative_path ?? p.path}</span>
                </span>
              </button>
              <button
                title={`Change directory for ${p.name}`}
                aria-label={`Change directory for ${p.name}`}
                onClick={async (event) => {
                  event.stopPropagation();
                  const nextPath = window.prompt("Project directory relative to mounted repository", p.relative_path ?? "");
                  if (nextPath === null || !nextPath.trim()) return;
                  try {
                    const updated = await api.updateProjectPath(p.id, nextPath.trim());
                    setProjects((prev) => prev.map((item) => item.id === p.id ? updated : item));
                    setActiveProject((current) => current?.id === p.id ? updated : current);
                  } catch (error) {
                    window.alert(error instanceof Error ? error.message : "Could not update project directory");
                  }
                }}
              ><Pencil size={13} /></button>
              <button
                aria-label={`Delete project ${p.name}`}
                title={`Delete project ${p.name}`}
                onClick={() => void handleDeleteProject(p)}
                style={{ padding: "5px 7px", color: "var(--muted)", borderColor: "transparent", background: "transparent" }}
              ><Trash2 size={14} /></button>
            </div>
          );
        })}
      </div>
      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        <input
          placeholder="New project..."
          value={newProjName}
          onChange={(e) => setNewProjName(e.target.value)}
          style={{ flex: 1, minWidth: 0 }}
        />
        <select
          aria-label="Workspace type"
          value={newProjWorkspaceType}
          onChange={(e) => setNewProjWorkspaceType(e.target.value as "git" | "general")}
          style={{ width: "100%", fontSize: 12, padding: "5px 8px" }}
        >
          <option value="git">Git Repo</option>
          <option value="general">General / Docs</option>
        </select>
        <div style={{ display: "flex", gap: 5 }}>
          <input aria-label="Project directory" placeholder="Choose a mounted directory" value={newProjPath} readOnly style={{ flex: 1, minWidth: 0 }} />
          <button aria-label="Browse mounted directories" title="Browse mounted directories" onClick={openProjectDirectoryPicker}><FolderOpen size={14} /></button>
        </div>
        <button className="primary" onClick={handleCreateProject}><Plus size={14} /> Add project</button>
      </div>
    </>
  );

  const renderProjectDirectoryPicker = () => showProjectPicker && (
    <div
      role="presentation"
      onMouseDown={(event) => { if (event.target === event.currentTarget) setShowProjectPicker(false); }}
      style={{ position: "fixed", inset: 0, zIndex: 80, background: "rgba(0,0,0,0.72)", display: "flex", alignItems: "center", justifyContent: "center", padding: 16 }}
    >
      <section role="dialog" aria-modal="true" aria-labelledby="project-picker-title" style={{ width: "100%", maxWidth: 560, maxHeight: "80vh", background: "var(--panel)", border: "1px solid var(--border)", borderRadius: 12, padding: 18, display: "flex", flexDirection: "column", gap: 12 }}>
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
          <div>
            <h2 id="project-picker-title" style={{ margin: 0, fontSize: 16 }}>Browse mounted directories</h2>
            <div style={{ fontSize: 11, color: "var(--muted)", marginTop: 4 }}>Choose a folder inside Local Forge’s mounted projects directory.</div>
          </div>
          <button aria-label="Close directory picker" onClick={() => setShowProjectPicker(false)}><X size={14} /></button>
        </div>
        <div style={{ fontFamily: "monospace", fontSize: 11, color: "var(--muted)", padding: "7px 9px", background: "var(--bg)", borderRadius: 6 }}>
          /projects{projectDirectoryListing?.current_path ? `/${projectDirectoryListing.current_path}` : ""}
        </div>
        {projectDirectoryListing?.parent_path !== null && projectDirectoryListing && (
          <button onClick={() => void browseProjectDirectories(projectDirectoryListing.parent_path ?? "")} style={{ alignSelf: "flex-start" }}>
            <ChevronLeft size={13} style={{ verticalAlign: "middle", marginRight: 4 }} /> Parent folder
          </button>
        )}
        {projectDirectoriesLoading ? <div style={{ color: "var(--muted)", fontSize: 12 }}>Loading folders…</div> : projectDirectoriesError ? (
          <div role="alert" style={{ color: "var(--red)", fontSize: 12 }}>{projectDirectoriesError}</div>
        ) : (
          <div style={{ overflowY: "auto", display: "flex", flexDirection: "column", gap: 6 }}>
            {projectDirectoryListing?.directories.length ? projectDirectoryListing.directories.map((directory) => {
              const existingProject = projects.find((project) => project.relative_path === directory.path);
              return (
                <div key={directory.path} style={{ display: "flex", alignItems: "center", gap: 6 }}>
                  <button onClick={() => void browseProjectDirectories(directory.path)} style={{ flex: 1, display: "flex", alignItems: "center", gap: 9, textAlign: "left", padding: 10, minWidth: 0 }}>
                    <FolderGit2 size={15} color="var(--cyan)" style={{ flexShrink: 0 }} />
                    <span style={{ minWidth: 0, display: "flex", flexDirection: "column", gap: 3 }}>
                      <strong>{directory.name}</strong>
                      <span style={{ color: "var(--muted)", font: "11px monospace", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{directory.path}</span>
                    </span>
                    <ChevronRight size={14} style={{ marginLeft: "auto", flexShrink: 0 }} />
                  </button>
                  <button onClick={() => chooseProjectDirectory(directory.path)} style={{ flexShrink: 0 }}>
                    {existingProject ? "Open project" : "Choose folder"}
                  </button>
                </div>
              );
            }) : <div style={{ color: "var(--muted)", fontSize: 12, padding: 12 }}>No folders in this directory.</div>}
          </div>
        )}
      </section>
    </div>
  );

  const handleJumpToCard = async (projectId: number, cardId: number) => {
    const targetProj = projects.find((p) => p.id === projectId);
    if (targetProj && targetProj.id !== activeProject?.id) {
      setActiveProject(targetProj);
    }
    const projCards = await api.listCards(projectId);
    setCards(projCards);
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
            ) : tab === "global_kanban" ? (
              <>
                <span style={{ display: "flex", alignItems: "center", gap: 6, fontWeight: 700, fontSize: 13, color: "var(--amber)", letterSpacing: "0.06em" }}>
                  <Kanban size={14} /> GLOBAL KANBAN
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
                  <button className={tab === "knowledge" ? "primary" : ""} onClick={() => selectProjectTab("knowledge", "knowledge")}>
                    Knowledge
                  </button>
                </div>
              </>
            )}
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            {busy && (
              <span style={{ fontSize: 11, color: "var(--amber)", background: "rgba(255,159,67,0.12)", padding: "4px 10px", borderRadius: 999, border: "1px solid var(--amber)" }}>
                ● {llmStatus.connected ? "AGENT ACTIVE" : "WAITING FOR LLM"}
              </span>
            )}
            <button onClick={() => setShowAutomationModal(true)} title="Configure Approvals, MCP Servers & Scheduled Jobs">
              <Wrench size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
              Tools &amp; Auto
            </button>
            <button onClick={() => setShowLLMSettings(true)} title="Configure LLM Providers & Column Routing">
              LLM Settings
            </button>
            <button onClick={() => setShowGitSettings(true)} title="Configure Git Author & HTTPS Push Token">
              <GitBranch size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
              Git Auth
            </button>
          </div>
        </header>

        <QueueBar refreshKey={queueKey} llmStatus={llmStatus} onJumpToCard={(pid, cid) => { const pr = projects.find((x) => x.id === pid); if (pr) setActiveProject(pr); setSelectedCardId(cid); selectProjectTab("workspace", "kanban"); }} />
        <ApprovalBanner approvals={pendingApprovals} onResolve={handleResolveApproval} />

        {workerError && (
          <div
            role="alert"
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              padding: "8px 14px",
              fontSize: 12,
              color: "var(--red)",
              background: "rgba(255, 107, 107, 0.12)",
              borderBottom: "1px solid rgba(255, 107, 107, 0.35)",
            }}
          >
            <AlertTriangle size={14} style={{ flexShrink: 0 }} />
            <span style={{ flex: 1, wordBreak: "break-word" }}>{workerError}</span>
            <button
              type="button"
              aria-label="Dismiss error"
              onClick={() => setWorkerError(null)}
              style={{ padding: "2px 6px", display: "inline-flex", alignItems: "center", color: "var(--red)", borderColor: "rgba(255, 107, 107, 0.4)" }}
            >
              <X size={13} />
            </button>
          </div>
        )}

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
              refreshAllCards();
              if (activeProject) api.listCards(activeProject.id).then(setCards);
            }}
            onJumpToCard={handleJumpToCard}
            onOpenReview={handleOpenReviewFromInbox}
          />
        )}

        {/* Global Kanban (All Projects) */}
        {tab === "global_kanban" && mobileTab !== "projects" && (
          <div className="workspace-split">
            <KanbanBoard
              globalMode
              cards={allCards}
              setCards={setAllCards}
              selectedCardId={globalSelectedCardId}
              onSelectCard={setGlobalSelectedCardId}
              newCardTitle={globalNewCardTitle}
              onNewCardTitleChange={setGlobalNewCardTitle}
              newCardPriority={globalNewCardPriority}
              onNewCardPriorityChange={setGlobalNewCardPriority}
              onCreateCard={handleCreateGlobalCard}
              onPlanTask={handlePlanGlobalTask}
              onOpenReview={(c) => setReviewCard(c)}
              onPromoteSubtasks={handlePromoteSubtasks}
              onDeleteCard={handleDeleteCard}
              mobileHidden={false}
              projects={projects}
              projectFilterId={globalProjectFilter}
              onProjectFilterChange={handleGlobalProjectFilterChange}
              createProjectId={globalCreateProjectId}
              onCreateProjectChange={setGlobalCreateProjectId}
              inFlightOnly={globalInFlightOnly}
              onToggleInFlightOnly={toggleGlobalInFlightOnly}
              onJumpToCard={handleJumpToCard}
              onCardStatusUpdated={handleCardStatusUpdated}
              onError={setWorkerError}
            />
          </div>
        )}

        {/* Mind Map */}
        {tab === "mindmap" && mobileTab !== "projects" && activeProject && (
          <MindMapTab
            projectId={activeProject.id}
            llmStatus={llmStatus}
            onCardCreated={() => {
              api.listCards(activeProject.id).then(setCards);
              refreshAllCards();
            }}
          />
        )}

        {/* Workspace (Desktop or Mobile Kanban/Chat) */}
        {tab === "workspace" && mobileTab !== "projects" && (
          <div className="workspace-split">
            <KanbanBoard
              projectId={activeProject?.id ?? null}
              projects={projects}
              cards={cards}
              setCards={setCards}
              selectedCardId={selectedCardId}
              onSelectCard={setSelectedCardId}
              newCardTitle={newCardTitle}
              onNewCardTitleChange={setNewCardTitle}
              newCardPriority={newCardPriority}
              onNewCardPriorityChange={setNewCardPriority}
              onCreateCard={handleCreateCard}
              onPlanTask={handlePlanTask}
              onOpenReview={(c) => setReviewCard(c)}
              onPromoteSubtasks={handlePromoteSubtasks}
              onDeleteCard={handleDeleteCard}
              onCardStatusUpdated={handleCardStatusUpdated}
              onError={setWorkerError}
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
              onCancelChat={handleCancelChat}
              attachments={chatAttachments}
              onAttachmentsChange={setChatAttachments}
              busy={busy}
              llmStatus={llmStatus}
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

        {/* Project Knowledge */}
        {tab === "knowledge" && mobileTab !== "projects" && (
          <KnowledgeTab activeProject={activeProject} />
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
            refreshAllCards();
            refreshInbox();
          }}
        />
      )}
      {showGitSettings && <GitSettingsModal onClose={() => setShowGitSettings(false)} />}
      <LLMSettingsModal open={showLLMSettings} onClose={() => setShowLLMSettings(false)} />
      <AutomationModal
        open={showAutomationModal}
        projects={projects}
        activeProjectId={activeProject?.id ?? null}
        onClose={() => setShowAutomationModal(false)}
      />
      {renderProjectDirectoryPicker()}
    </div>
  );
}
