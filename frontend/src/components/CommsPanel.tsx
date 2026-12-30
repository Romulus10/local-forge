import { RefObject, useRef } from "react";
import { ChevronLeft, ChevronRight, Paperclip, Send, Square, X } from "lucide-react";
import { ChatAttachment, LLMStatus, Message, Project } from "../types";
import { ArtifactBlock } from "./ArtifactBlock";

interface Props {
  activeProject: Project | null;
  selectedCardId: number | null;
  onSelectCard: (id: number | null) => void;
  messages: Message[];
  streamingContent: string;
  chatInput: string;
  onChatInputChange: (v: string) => void;
  onSendChat: () => void;
  onCancelChat?: () => void;
  attachments?: ChatAttachment[];
  onAttachmentsChange?: (next: ChatAttachment[]) => void;
  busy: boolean;
  llmStatus?: LLMStatus;
  chatCollapsed: boolean;
  onToggleCollapse: () => void;
  chatEndRef: RefObject<HTMLDivElement>;
}

function parseAttachments(raw?: string | null): Array<{ name: string; mime_type?: string }> {
  if (!raw) return [];
  try {
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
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
  onCancelChat,
  attachments = [],
  onAttachmentsChange,
  busy,
  llmStatus,
  chatCollapsed,
  onToggleCollapse,
  chatEndRef,
}: Props) {
  const waitingForLlm = Boolean(llmStatus && !llmStatus.connected);
  const fileInputRef = useRef<HTMLInputElement>(null);

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(e.target.files ?? []);
    if (files.length === 0 || !onAttachmentsChange) return;
    files.forEach((file) => {
      const reader = new FileReader();
      if (file.type.startsWith("image/")) {
        reader.onload = () => {
          onAttachmentsChange([
            ...attachments,
            { name: file.name, mime_type: file.type, data_url: String(reader.result || "") },
          ]);
        };
        reader.readAsDataURL(file);
      } else {
        reader.onload = () => {
          onAttachmentsChange([
            ...attachments,
            {
              name: file.name,
              mime_type: file.type || "text/plain",
              text_content: String(reader.result || "").slice(0, 12000),
            },
          ]);
        };
        reader.readAsText(file);
      }
    });
    e.target.value = "";
  };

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
        {messages.map((m) => {
          const msgAtts = parseAttachments(m.attachments_json);
          return (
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
              {m.role === "assistant" ? <ArtifactBlock content={m.content} /> : m.content}
              {msgAtts.length > 0 && (
                <div style={{ marginTop: 6, display: "flex", flexWrap: "wrap", gap: 4 }}>
                  {msgAtts.map((a, idx) => (
                    <span
                      key={idx}
                      style={{
                        fontSize: 10,
                        padding: "1px 6px",
                        borderRadius: 4,
                        background: "var(--elevated)",
                        border: "1px solid var(--border)",
                        color: "var(--muted)",
                      }}
                    >
                      📎 {a.name}
                    </span>
                  ))}
                </div>
              )}
            </div>
          );
        })}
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

      <div style={{ padding: 10, borderTop: "1px solid var(--border)", display: "flex", flexDirection: "column", gap: 6, background: "var(--panel)" }}>
        {attachments.length > 0 && (
          <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
            {attachments.map((att, idx) => (
              <span
                key={`${att.name}-${idx}`}
                style={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 4,
                  fontSize: 11,
                  padding: "2px 8px",
                  borderRadius: 999,
                  background: "var(--elevated)",
                  border: "1px solid var(--border)",
                  color: "var(--text)",
                }}
              >
                {att.name}
                {onAttachmentsChange && (
                  <button
                    type="button"
                    aria-label={`Remove ${att.name}`}
                    onClick={() => onAttachmentsChange(attachments.filter((_, i) => i !== idx))}
                    style={{ padding: 0, border: "none", background: "transparent", color: "var(--muted)", display: "inline-flex" }}
                  >
                    <X size={11} />
                  </button>
                )}
              </span>
            ))}
          </div>
        )}
        <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
          {onAttachmentsChange && (
            <>
              <input
                ref={fileInputRef}
                type="file"
                aria-label="Attach file"
                multiple
                onChange={handleFileChange}
                style={{ display: "none" }}
              />
              <button
                type="button"
                aria-label="Add attachment"
                title="Attach text file or image"
                onClick={() => fileInputRef.current?.click()}
                style={{ padding: "6px 8px" }}
              >
                <Paperclip size={13} />
              </button>
            </>
          )}
          <input
            value={chatInput}
            onChange={(e) => onChatInputChange(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && !busy && onSendChat()}
            placeholder={waitingForLlm ? "Message the agent (queues until LLM is ready)..." : "Message the agent (HIGH priority)..."}
            style={{ flex: 1 }}
          />
          {busy && onCancelChat && (
            <button
              type="button"
              aria-label="Stop generation"
              title="Stop active generation"
              onClick={onCancelChat}
              style={{
                borderColor: "var(--red)",
                color: "var(--red)",
                background: "rgba(255, 107, 107, 0.14)",
                padding: "6px 10px",
                display: "inline-flex",
                alignItems: "center",
                gap: 4,
              }}
            >
              <Square size={12} /> Stop
            </button>
          )}
          <button className="primary" onClick={onSendChat} disabled={busy}>
            <Send size={13} />
          </button>
        </div>
      </div>
    </section>
  );
}
