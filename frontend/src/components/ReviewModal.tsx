import { useEffect, useState } from "react";
import { Check, Edit3, FileCode, MessageSquarePlus, Save, Trash2, X } from "lucide-react";
import { api } from "../api";
import { Card, DiffFile, ReviewComment } from "../types";

interface Props {
  card: Card;
  onClose: () => void;
  onSubmitted: () => void;
}

export function ReviewModal({ card, onClose, onSubmitted }: Props) {
  const [files, setFiles] = useState<DiffFile[]>([]);
  const [selectedPath, setSelectedPath] = useState<string | null>(null);
  const [mode, setMode] = useState<"diff" | "edit">("diff");
  const [editContent, setEditContent] = useState("");
  const [saving, setSaving] = useState(false);
  const [comments, setComments] = useState<ReviewComment[]>([]);
  const [lineInput, setLineInput] = useState("");
  const [commentInput, setCommentInput] = useState("");

  useEffect(() => {
    api.getCardDiff(card.id).then((res) => {
      setFiles(res.files);
      if (res.files.length > 0) {
        setSelectedPath(res.files[0].path);
        setEditContent(res.files[0].content);
      }
    });
  }, [card.id]);

  const activeFile = files.find((f) => f.path === selectedPath) || null;

  const handleSelectFile = (f: DiffFile) => {
    setSelectedPath(f.path);
    setEditContent(f.content);
  };

  const handleSaveFile = async () => {
    if (!activeFile) return;
    setSaving(true);
    try {
      await api.saveFile(card.project_id, activeFile.path, editContent);
      const res = await api.getCardDiff(card.id);
      setFiles(res.files);
    } finally {
      setSaving(false);
    }
  };

  const handleAddComment = () => {
    if (!commentInput.trim()) return;
    const filePath = activeFile?.path || "general";
    const lineNum = lineInput.trim() ? parseInt(lineInput.trim(), 10) : null;
    setComments((prev) => [
      ...prev,
      { file_path: filePath, line_number: Number.isNaN(lineNum) ? null : lineNum, comment: commentInput.trim() },
    ]);
    setCommentInput("");
    setLineInput("");
  };

  const handleSubmit = async (approve: boolean) => {
    await api.submitReview(card.id, comments, approve);
    onSubmitted();
    onClose();
  };

  return (
    <div style={{ position: "fixed", inset: 0, background: "rgba(0,0,0,0.75)", display: "flex", alignItems: "center", justifyContent: "center", zIndex: 50, padding: 24 }}>
      <div style={{ width: "92vw", height: "88vh", background: "var(--panel)", border: "1px solid var(--border)", borderRadius: 10, display: "flex", flexDirection: "column", overflow: "hidden" }}>
        {/* Header */}
        <div style={{ padding: "10px 16px", borderBottom: "1px solid var(--border)", display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <div>
            <strong>Code Review:</strong> #{card.id} {card.title}
          </div>
          <div style={{ display: "flex", gap: 8 }}>
            {comments.length === 0 ? (
              <button className="primary" onClick={() => handleSubmit(true)}>
                <Check size={14} style={{ verticalAlign: "middle", marginRight: 4 }} />
                Approve & Mark Done
              </button>
            ) : (
              <button className="primary" onClick={() => handleSubmit(false)}>
                Submit Review ({comments.length} {comments.length === 1 ? "task" : "tasks"})
              </button>
            )}
            <button onClick={onClose}><X size={14} /></button>
          </div>
        </div>

        {/* Body */}
        <div className="review-grid">
          {/* Changed Files */}
          <div style={{ borderRight: "1px solid var(--border)", padding: 10, overflowY: "auto", display: "flex", flexDirection: "column", gap: 4 }}>
            <div style={{ fontSize: 11, color: "var(--muted)", textTransform: "uppercase", marginBottom: 4 }}>Changed Files ({files.length})</div>
            {files.length === 0 && <div style={{ fontSize: 12, color: "var(--muted)" }}>No changed files detected.</div>}
            {files.map((f) => (
              <button
                key={f.path}
                onClick={() => handleSelectFile(f)}
                style={{
                  textAlign: "left",
                  display: "flex",
                  alignItems: "center",
                  gap: 6,
                  fontSize: 12,
                  borderColor: selectedPath === f.path ? "var(--accent)" : "transparent",
                  background: selectedPath === f.path ? "#1f6feb22" : "transparent",
                }}
              >
                <FileCode size={13} />
                <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{f.path}</span>
              </button>
            ))}
          </div>

          {/* Diff / Editor */}
          <div style={{ display: "flex", flexDirection: "column", minWidth: 0, borderRight: "1px solid var(--border)" }}>
            <div style={{ padding: "6px 12px", borderBottom: "1px solid var(--border)", display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <span style={{ fontSize: 12, fontFamily: "monospace" }}>{activeFile?.path ?? "No file selected"}</span>
              <div style={{ display: "flex", gap: 6 }}>
                <button className={mode === "diff" ? "primary" : ""} onClick={() => setMode("diff")}>Diff</button>
                <button className={mode === "edit" ? "primary" : ""} onClick={() => setMode("edit")}>
                  <Edit3 size={12} style={{ verticalAlign: "middle", marginRight: 4 }} /> Edit
                </button>
                {mode === "edit" && activeFile && (
                  <button className="primary" onClick={handleSaveFile} disabled={saving}>
                    <Save size={12} style={{ verticalAlign: "middle", marginRight: 4 }} />
                    {saving ? "Saving..." : "Save"}
                  </button>
                )}
              </div>
            </div>

            {mode === "diff" ? (
              <pre style={{ flex: 1, margin: 0, padding: 12, overflow: "auto", fontSize: 12, background: "var(--bg)", lineHeight: 1.45 }}>
                {activeFile?.diff || "Select a file to inspect its diff."}
              </pre>
            ) : (
              <textarea
                value={editContent}
                onChange={(e) => setEditContent(e.target.value)}
                style={{ flex: 1, border: "none", borderRadius: 0, fontFamily: "monospace", fontSize: 12, resize: "none", padding: 12 }}
              />
            )}
          </div>

          {/* Review Comments */}
          <div style={{ padding: 10, display: "flex", flexDirection: "column", gap: 8, overflowY: "auto" }}>
            <div style={{ fontSize: 11, color: "var(--muted)", textTransform: "uppercase" }}>Review Comments → Child Tasks</div>
            <div style={{ display: "flex", gap: 6 }}>
              <input
                placeholder="Line #"
                value={lineInput}
                onChange={(e) => setLineInput(e.target.value)}
                style={{ width: 65 }}
              />
              <input
                placeholder="Comment..."
                value={commentInput}
                onChange={(e) => setCommentInput(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && handleAddComment()}
                style={{ flex: 1, minWidth: 0 }}
              />
              <button onClick={handleAddComment}><MessageSquarePlus size={14} /></button>
            </div>

            <div style={{ flex: 1, overflowY: "auto", display: "flex", flexDirection: "column", gap: 6 }}>
              {comments.map((c, idx) => (
                <div key={idx} style={{ background: "var(--bg)", border: "1px solid var(--border)", borderRadius: 6, padding: 8, fontSize: 12 }}>
                  <div style={{ display: "flex", justifyContent: "space-between", color: "var(--accent)", fontSize: 11, marginBottom: 4 }}>
                    <span>{c.file_path}{c.line_number ? `:${c.line_number}` : ""}</span>
                    <button onClick={() => setComments((prev) => prev.filter((_, i) => i !== idx))} style={{ padding: "1px 4px" }}>
                      <Trash2 size={11} />
                    </button>
                  </div>
                  <div>{c.comment}</div>
                </div>
              ))}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
