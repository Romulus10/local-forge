import { useEffect, useState, type MouseEvent } from "react";
import { ChevronDown, ChevronUp, Cpu, GripVertical } from "lucide-react";
import { api } from "../api";
import { LLMState, LLMStatus, WorkQueue } from "../types";
import { getPriorityMeta } from "../priority";

const stageColor: Record<string, string> = {
  triage: "var(--amber)",
  breakdown: "var(--cyan)",
  ready: "var(--lavender)",
  in_progress: "var(--green)",
};

export default function QueueBar({
  refreshKey,
  llmStatus,
  onJumpToCard,
}: {
  refreshKey: number;
  llmStatus?: LLMStatus;
  onJumpToCard: (projectId: number, cardId: number) => void;
}) {
  const [q, setQ] = useState<WorkQueue | null>(null);
  const [loadedAt, setLoadedAt] = useState<number>(() => Date.now());
  const [nowMs, setNowMs] = useState<number>(() => Date.now());
  const [open, setOpen] = useState(true);
  const [draggingId, setDraggingId] = useState<number | null>(null);

  useEffect(() => {
    let alive = true;
    const load = () =>
      Promise.resolve(api.getQueue())
        .then((d) => {
          if (!alive) return;
          const ts = Date.now();
          setQ(d);
          setLoadedAt(ts);
          setNowMs(ts);
        })
        .catch(() => {});
    load();
    const t = setInterval(load, 5000);
    return () => { alive = false; clearInterval(t); };
  }, [refreshKey]);

  const hasCoolingDown = Boolean(q?.pending.some((p) => (p.retry_in_seconds ?? 0) > 0));
  useEffect(() => {
    if (!hasCoolingDown) return;
    const tick = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(tick);
  }, [hasCoolingDown]);

  if (!q) return null;
  const executionEnabled = q.execution_enabled !== false;
  const activeJobs = q.active ?? (q.current ? [q.current] : []);
  const total = q.pending.length + activeJobs.length;
  const elapsedSec = Math.floor(Math.max(0, nowMs - loadedAt) / 1000);
  const effectiveState: LLMState =
    q.llm.state ?? llmStatus?.state ?? (q.llm.connected === false ? "starting" : "ready");
  const llmReady = effectiveState === "ready";
  const waitingLabel = effectiveState === "loading" ? "loading model" : "starting";

  const movePending = async (targetId: number) => {
    if (draggingId === null || draggingId === targetId) return;
    if (q.pending.find((item) => item.card_id === draggingId)?.priority !== q.pending.find((item) => item.card_id === targetId)?.priority) return;
    const ids = q.pending.map((item) => item.card_id);
    const from = ids.indexOf(draggingId);
    const to = ids.indexOf(targetId);
    if (from < 0 || to < 0) return;
    ids.splice(to, 0, ...ids.splice(from, 1));
    const oldQueue = q;
    setQ({ ...q, pending: ids.map((id, index) => ({ ...q.pending.find((p) => p.card_id === id)!, position: index + 1 })) });
    setDraggingId(null);
    try {
      await api.reorderQueue(ids);
    } catch {
      setQ(oldQueue);
    }
  };

  const toggleExecution = async (event: MouseEvent) => {
    event.stopPropagation();
    const previous = q.execution_enabled !== false;
    setQ({ ...q, execution_enabled: !previous });
    try {
      const result = await api.setExecutionEnabled(!previous);
      setQ((current) => current ? { ...current, execution_enabled: result.enabled } : current);
    } catch {
      setQ((current) => current ? { ...current, execution_enabled: previous } : current);
    }
  };

  return (
    <div className="queue-bar" data-testid="queue-bar">
      <div className="queue-head" onClick={() => setOpen(!open)}>
        <Cpu
          size={13}
          className={activeJobs.length > 0 || !llmReady ? "pulse" : ""}
          style={{ color: !llmReady ? "var(--amber)" : activeJobs.length > 0 ? "var(--cyan)" : "var(--muted)" }}
        />
        <span style={{ fontWeight: 600, color: "var(--cyan)" }}>AGENT QUEUE</span>
        <span style={{ color: !llmReady ? "var(--amber)" : "var(--muted)" }} data-testid="queue-status-text">
          {!executionEnabled
            ? "Ready execution paused"
            : !llmReady
            ? activeJobs.length > 0
              ? `waiting for LLM (${waitingLabel}): #${activeJobs[0].card_id} ${activeJobs[0].title}`
              : `waiting for LLM (${waitingLabel})`
            : activeJobs.length === 1
              ? `thinking: #${activeJobs[0].card_id} ${activeJobs[0].title}`
              : activeJobs.length > 1
                ? `thinking (${activeJobs.length} active): ${activeJobs.map((j) => `#${j.card_id}`).join(", ")}`
                : "idle"}
          {" · "}
          {q.pending.length} {llmReady ? "waiting" : "queued"}
          {q.llm.queued > 0 ? ` · ${q.llm.queued} LLM req` : ""}
        </span>
        <button
          type="button"
          onClick={toggleExecution}
          aria-label={executionEnabled ? "Pause Ready execution" : "Resume Ready execution"}
          title={executionEnabled ? "Pause Ready execution" : "Resume Ready execution"}
          style={{ marginLeft: 8, padding: "2px 8px", fontSize: 10, cursor: "pointer" }}
        >
          {executionEnabled ? "Pause execution" : "Resume execution"}
        </button>
        <span style={{ marginLeft: "auto" }}>{open ? <ChevronUp size={13} /> : <ChevronDown size={13} />}</span>
      </div>
      {open && total > 0 && (
        <div className="queue-lane">
          {activeJobs.map((job) => (
            <div key={`active-${job.card_id}`} className="queue-chip active" style={{ borderColor: stageColor[job.stage] }} onClick={() => onJumpToCard(job.project_id, job.card_id)}>
              <div style={{ fontSize: 10, color: stageColor[job.stage] }}>
                NOW · {job.stage_label}{job.provider_name ? ` · ${job.provider_name}` : ""}
              </div>
              <div>#{job.card_id} {job.title}</div>
            </div>
          ))}
          {q.pending.map((p) => {
            const prio = getPriorityMeta(p.priority);
            const retryCount = p.retry_count ?? 0;
            const remainingSec = Math.max(0, (p.retry_in_seconds ?? 0) - elapsedSec);
            return (
              <div
                key={`${p.card_id}-${p.stage}`}
                className={`queue-chip${retryCount > 0 ? " retry" : ""}`}
                title={p.last_error ?? undefined}
                draggable
                onDragStart={(event) => { event.dataTransfer.effectAllowed = "move"; setDraggingId(p.card_id); }}
                onDragOver={(event) => event.preventDefault()}
                onDrop={(event) => { event.preventDefault(); void movePending(p.card_id); }}
                onDragEnd={() => setDraggingId(null)}
                style={{ opacity: draggingId === p.card_id ? 0.5 : 1 }}
                onClick={() => onJumpToCard(p.project_id, p.card_id)}
              >
                <div style={{ fontSize: 10, color: stageColor[p.stage], display: "flex", alignItems: "center", gap: 6 }}>
                  <GripVertical size={11} aria-label="Drag to reorder" />
                  <span>{p.position}. {p.stage_label}</span>
                  {prio && (
                    <span className={`px-1.5 py-0.5 rounded border text-[9px] font-medium ${prio.badgeClass}`}>
                      {prio.label}
                    </span>
                  )}
                  {retryCount > 0 && (
                    <span
                      className="queue-retry-badge"
                      data-testid={`queue-retry-${p.card_id}`}
                    >
                      {remainingSec > 0 ? `retry #${retryCount} · ${remainingSec}s` : `retry #${retryCount}`}
                    </span>
                  )}
                </div>
                <div>#{p.card_id} {p.title}</div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
