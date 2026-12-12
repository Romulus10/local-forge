import { RefObject } from "react";
import { ChevronLeft, ChevronRight, Send } from "lucide-react";
import { LLMStatus, Message, Project } from "../types";

interface Props {
  activeProject: Project | null;
  selectedCardId: number | null;
  onSelectCard: (id: number | null) => void;
  messages: Message[];
  streamingContent: string;
  chatInput: string;
  onChatInputChange: (v: string) => void;
  onSendChat: () => void;
  busy: boolean;
  llmStatus?: LLMStatus;
  chatCollapsed: boolean;
  onToggleCollapse: () => void;
  chatEndRef: RefObject<HTMLDivElement>;
}

export default function CommsPanel({
  activeProject,
  selectedCardId,
  onSelectCard,
  messages,
  streamingContent,
  chatInput,
  onChatInputChange,
  onSendChat,
  busy,
  llmStatus,
  chatCollapsed,
  onToggleCollapse,
  chatEndRef,
}: Props) {
  const waitingForLlm = Boolean(llmStatus && !llmStatus.connected);

  return (
    <section className={`chat-pane${chatCollapsed ? " collapsed" : ""}`}>
      <div className="chat-head" style={{ padding: "8px 12px", borderBottom: "1px solid var(--border)", fontSize: 12, display: "flex", justifyContent: "space-between", alignItems: "center", background: "var(--panel)" }}>
        <button className="chat-toggle" onClick={onToggleCollapse} title={chatCollapsed ? "Expand comms" : "Collapse comms"} style={{ padding: "2px 6px" }}>
          {chatCollapsed ? <ChevronLeft size={14} /> : <ChevronRight size={14} />}
        </button>
        <span className="chat-title" style={{ color: "var(--cyan)", fontWeight: 600, flex: 1, marginLeft: 8 }}>
          {selectedCardId ? `TASK #${selectedCardId} COMMS` : `PROJECT COMMS (${activeProject?.name ?? ""})`}
        </span>
        {selectedCardId && !chatCollapsed && (
          <button onClick={() => onSelectCard(null)} style={{ fontSize: 11, padding: "2px 8px" }}>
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
              padding: "8px 10px",
              borderRadius: 4,
              fontSize: 12,
              whiteSpace: "pre-wrap",
              background: m.role === "user" ? "#1d283a" : m.role === "tool" ? "#161922" : "#131720",
              border: `1px solid ${m.role === "user" ? "var(--cyan)" : "var(--border)"}`,
              color: m.role === "tool" ? "var(--muted)" : "var(--text)",
            }}
          >
            <div style={{ fontSize: 10, color: m.role === "user" ? "var(--cyan)" : "var(--amber)", marginBottom: 3 }}>{m.role}</div>
            {m.content}
          </div>
        ))}
        {busy && !streamingContent && waitingForLlm && (
          <div
            data-testid="comms-waiting-llm"
            style={{
              alignSelf: "flex-start",
              maxWidth: "88%",
              padding: "8px 10px",
              borderRadius: 4,
              fontSize: 12,
              whiteSpace: "pre-wrap",
              background: "#131720",
              border: "1px solid var(--amber)",
              color: "var(--amber)",
            }}
          >
            <div style={{ fontSize: 10, marginBottom: 3 }}>assistant · waiting for LLM</div>
            {llmStatus?.state === "loading"
              ? "Model is still loading — your message is queued and will run automatically once ready."
              : "LLM container is starting — your message is queued and will run automatically once ready."}
          </div>
        )}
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

      <div style={{ padding: 10, borderTop: "1px solid var(--border)", display: "flex", gap: 6, background: "var(--panel)" }}>
        <input
          value={chatInput}
          onChange={(e) => onChatInputChange(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && onSendChat()}
          placeholder={waitingForLlm ? "Message the agent (queues until LLM is ready)..." : "Message the agent (HIGH priority)..."}
          style={{ flex: 1 }}
        />
        <button className="primary" onClick={onSendChat} disabled={busy}>
          <Send size={13} />
        </button>
      </div>
    </section>
  );
}
