import { useEffect, useState } from "react";
import { Play, Plus, Shield, Trash2, Wrench, Clock, X } from "lucide-react";
import { api } from "../api";
import type { MCPServer, PermissionSettings, Project, ScheduledJob } from "../types";

interface Props {
  open: boolean;
  projects: Project[];
  activeProjectId: number | null;
  onClose: () => void;
}

type ModalTab = "safety" | "mcp" | "schedules";

export function AutomationModal({ open, projects, activeProjectId, onClose }: Props) {
  const [activeTab, setActiveTab] = useState<ModalTab>("safety");
  const [error, setError] = useState<string | null>(null);

  // Safety & Approvals
  const [policy, setPolicy] = useState<PermissionSettings["approval_policy"]>("off");
  const [savingPolicy, setSavingPolicy] = useState(false);

  // MCP Servers
  const [servers, setServers] = useState<MCPServer[]>([]);
  const [mcpName, setMcpName] = useState("");
  const [mcpCommand, setMcpCommand] = useState("");
  const [mcpArgs, setMcpArgs] = useState("");

  // Schedules
  const [schedules, setSchedules] = useState<ScheduledJob[]>([]);
  const [schedProjectId, setSchedProjectId] = useState<number>(activeProjectId ?? projects[0]?.id ?? 0);
  const [schedName, setSchedName] = useState("");
  const [schedType, setSchedType] = useState<"agent_prompt" | "rag_reindex">("rag_reindex");
  const [schedPrompt, setSchedPrompt] = useState("");
  const [schedInterval, setSchedInterval] = useState("3600");

  useEffect(() => {
    if (!open) return;
    setError(null);
    setSchedProjectId((prev) => prev || activeProjectId || projects[0]?.id || 0);
    Promise.resolve(api.getPermissionSettings?.())
      .then((s) => { if (s) setPolicy(s.approval_policy); })
      .catch((err) => setError(err instanceof Error ? err.message : "Failed to load permissions"));
    Promise.resolve(api.listMCPServers?.())
      .then((list) => { if (list) setServers(list); })
      .catch((err) => setError(err instanceof Error ? err.message : "Failed to load MCP servers"));
    Promise.resolve(api.listSchedules?.())
      .then((list) => { if (list) setSchedules(list); })
      .catch((err) => setError(err instanceof Error ? err.message : "Failed to load schedules"));
  }, [open, activeProjectId, projects]);

  if (!open) return null;

  const handleSavePolicy = async () => {
    setSavingPolicy(true);
    setError(null);
    try {
      const updated = await api.savePermissionSettings(policy);
      setPolicy(updated.approval_policy);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save approval policy");
    } finally {
      setSavingPolicy(false);
    }
  };

  const handleAddServer = async () => {
    if (!mcpName.trim() || !mcpCommand.trim()) return;
    setError(null);
    try {
      const args = mcpArgs.trim() ? mcpArgs.trim().split(/\s+/) : [];
      const created = await api.createMCPServer({ name: mcpName.trim(), command: mcpCommand.trim(), args });
      setServers((prev) => [...prev, created]);
      setMcpName("");
      setMcpCommand("");
      setMcpArgs("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to add MCP server");
    }
  };

  const handleToggleServer = async (id: number) => {
    setError(null);
    try {
      const updated = await api.toggleMCPServer(id);
      setServers((prev) => prev.map((s) => (s.id === id ? updated : s)));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to toggle MCP server");
    }
  };

  const handleDeleteServer = async (id: number) => {
    setError(null);
    try {
      await api.deleteMCPServer(id);
      setServers((prev) => prev.filter((s) => s.id !== id));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete MCP server");
    }
  };

  const handleAddSchedule = async () => {
    if (!schedName.trim() || !schedProjectId) return;
    setError(null);
    try {
      const created = await api.createSchedule({
        project_id: schedProjectId,
        name: schedName.trim(),
        job_type: schedType,
        prompt: schedType === "agent_prompt" ? schedPrompt.trim() : "",
        interval_seconds: Math.max(10, Number(schedInterval) || 3600),
      });
      setSchedules((prev) => [...prev, created]);
      setSchedName("");
      setSchedPrompt("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create schedule");
    }
  };

  const handleToggleSchedule = async (job: ScheduledJob) => {
    setError(null);
    try {
      const updated = await api.updateSchedule(job.id, { enabled: !job.enabled });
      setSchedules((prev) => prev.map((s) => (s.id === job.id ? updated : s)));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to toggle schedule");
    }
  };

  const handleDeleteSchedule = async (id: number) => {
    setError(null);
    try {
      await api.deleteSchedule(id);
      setSchedules((prev) => prev.filter((s) => s.id !== id));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete schedule");
    }
  };

  const handleRunSchedule = async (id: number) => {
    setError(null);
    try {
      const updated = await api.runScheduleNow(id);
      setSchedules((prev) => prev.map((s) => (s.id === id ? updated : s)));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to run scheduled job");
    }
  };

  return (
    <div
      role="presentation"
      onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}
      style={{
        position: "fixed",
        inset: 0,
        zIndex: 90,
        background: "rgba(0, 0, 0, 0.72)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: 16,
      }}
    >
      <section
        role="dialog"
        aria-modal="true"
        aria-label="Tools & Automation Settings"
        style={{
          width: "100%",
          maxWidth: 680,
          maxHeight: "84vh",
          background: "var(--panel)",
          border: "1px solid var(--border)",
          borderRadius: 12,
          padding: 18,
          display: "flex",
          flexDirection: "column",
          gap: 12,
          overflowY: "auto",
        }}
      >
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <h2 style={{ margin: 0, fontSize: 16, color: "var(--amber)" }}>Tools &amp; Automation</h2>
          <button type="button" aria-label="Close tools and automation" onClick={onClose}>
            <X size={14} />
          </button>
        </div>

        <div style={{ display: "flex", gap: 8, borderBottom: "1px solid var(--border)", paddingBottom: 10 }}>
          <button
            type="button"
            className={activeTab === "safety" ? "primary" : ""}
            onClick={() => setActiveTab("safety")}
          >
            <Shield size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
            Safety &amp; Approvals
          </button>
          <button
            type="button"
            className={activeTab === "mcp" ? "primary" : ""}
            onClick={() => setActiveTab("mcp")}
          >
            <Wrench size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
            MCP Servers ({servers.length})
          </button>
          <button
            type="button"
            className={activeTab === "schedules" ? "primary" : ""}
            onClick={() => setActiveTab("schedules")}
          >
            <Clock size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
            Scheduled Jobs ({schedules.length})
          </button>
        </div>

        {error && (
          <div
            role="alert"
            style={{
              padding: "8px 10px",
              borderRadius: 6,
              fontSize: 12,
              color: "var(--red)",
              border: "1px solid var(--red)",
              background: "rgba(255, 107, 107, 0.12)",
            }}
          >
            {error}
          </div>
        )}

        {activeTab === "safety" && (
          <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
            <div style={{ fontSize: 12, color: "var(--muted)" }}>
              Control when Human-in-the-Loop approval is required for <code>run_command</code> and{" "}
              <code>lan_http_fetch</code> tool calls.
            </div>
            <label style={{ display: "flex", flexDirection: "column", gap: 6, fontSize: 12 }}>
              Approval Policy
              <select
                aria-label="Approval Policy"
                value={policy}
                onChange={(e) => setPolicy(e.target.value as PermissionSettings["approval_policy"])}
              >
                <option value="off">Off (autonomous — backward-compatible default)</option>
                <option value="interactive_only">Interactive Chat Only</option>
                <option value="always">Always (interactive &amp; background tasks)</option>
              </select>
            </label>
            <div>
              <button type="button" className="primary" onClick={handleSavePolicy} disabled={savingPolicy}>
                {savingPolicy ? "Saving..." : "Save Policy"}
              </button>
            </div>
          </div>
        )}

        {activeTab === "mcp" && (
          <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 1fr auto", gap: 6 }}>
              <input placeholder="Name (e.g. fs)" value={mcpName} onChange={(e) => setMcpName(e.target.value)} />
              <input placeholder="Command (e.g. npx)" value={mcpCommand} onChange={(e) => setMcpCommand(e.target.value)} />
              <input placeholder="Args (space-sep)" value={mcpArgs} onChange={(e) => setMcpArgs(e.target.value)} />
              <button type="button" className="primary" onClick={handleAddServer}>
                <Plus size={13} /> Add
              </button>
            </div>
            {servers.length === 0 ? (
              <div style={{ fontSize: 12, color: "var(--muted)" }}>No MCP servers configured.</div>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                {servers.map((srv) => (
                  <div
                    key={srv.id}
                    style={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 8,
                      padding: "8px 10px",
                      borderRadius: 6,
                      background: "var(--bg)",
                      border: "1px solid var(--border)",
                      fontSize: 12,
                    }}
                  >
                    <div style={{ minWidth: 0 }}>
                      <strong style={{ color: "var(--cyan)" }}>{srv.name}</strong>{" "}
                      <span style={{ color: "var(--muted)", fontFamily: "monospace", fontSize: 11 }}>
                        {srv.command} {srv.args.join(" ")}
                      </span>
                    </div>
                    <div style={{ display: "flex", gap: 6 }}>
                      <button type="button" onClick={() => handleToggleServer(srv.id)}>
                        {srv.enabled ? "Disable" : "Enable"}
                      </button>
                      <button
                        type="button"
                        aria-label={`Delete MCP server ${srv.name}`}
                        onClick={() => handleDeleteServer(srv.id)}
                        style={{ color: "var(--red)" }}
                      >
                        <Trash2 size={13} />
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        {activeTab === "schedules" && (
          <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 6 }}>
              <input placeholder="Job name" value={schedName} onChange={(e) => setSchedName(e.target.value)} />
              <select
                aria-label="Schedule project"
                value={schedProjectId}
                onChange={(e) => setSchedProjectId(Number(e.target.value))}
              >
                {projects.map((p) => (
                  <option key={p.id} value={p.id}>{p.name}</option>
                ))}
              </select>
              <select
                aria-label="Schedule type"
                value={schedType}
                onChange={(e) => setSchedType(e.target.value as "agent_prompt" | "rag_reindex")}
              >
                <option value="rag_reindex">Re-index Workspace RAG</option>
                <option value="agent_prompt">Agent Prompt Digest</option>
              </select>
              <input
                type="number"
                min={10}
                placeholder="Interval (sec)"
                value={schedInterval}
                onChange={(e) => setSchedInterval(e.target.value)}
              />
            </div>
            {schedType === "agent_prompt" && (
              <input
                placeholder="Prompt to run on schedule..."
                value={schedPrompt}
                onChange={(e) => setSchedPrompt(e.target.value)}
              />
            )}
            <div>
              <button type="button" className="primary" onClick={handleAddSchedule}>
                <Plus size={13} /> Add Schedule
              </button>
            </div>

            {schedules.length === 0 ? (
              <div style={{ fontSize: 12, color: "var(--muted)" }}>No scheduled jobs configured.</div>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                {schedules.map((job) => (
                  <div
                    key={job.id}
                    style={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 8,
                      padding: "8px 10px",
                      borderRadius: 6,
                      background: "var(--bg)",
                      border: "1px solid var(--border)",
                      fontSize: 12,
                    }}
                  >
                    <div style={{ minWidth: 0 }}>
                      <strong style={{ color: "var(--amber)" }}>{job.name}</strong>{" "}
                      <span style={{ color: "var(--muted)", fontSize: 11 }}>
                        ({job.job_type} · every {job.interval_seconds}s)
                      </span>
                      {job.last_result && (
                        <div style={{ fontSize: 11, color: "var(--muted)", marginTop: 2 }}>{job.last_result.slice(0, 140)}</div>
                      )}
                      {job.last_error && (
                        <div style={{ fontSize: 11, color: "var(--red)", marginTop: 2 }}>{job.last_error}</div>
                      )}
                    </div>
                    <div style={{ display: "flex", gap: 6, flexShrink: 0 }}>
                      <button type="button" aria-label={`Run schedule ${job.name}`} onClick={() => handleRunSchedule(job.id)}>
                        <Play size={12} /> Run
                      </button>
                      <button type="button" onClick={() => handleToggleSchedule(job)}>
                        {job.enabled ? "Pause" : "Resume"}
                      </button>
                      <button
                        type="button"
                        aria-label={`Delete schedule ${job.name}`}
                        onClick={() => handleDeleteSchedule(job.id)}
                        style={{ color: "var(--red)" }}
                      >
                        <Trash2 size={13} />
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </section>
    </div>
  );
}
