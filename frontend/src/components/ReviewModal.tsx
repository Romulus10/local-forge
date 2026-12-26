import { useEffect, useState } from "react";
import { Check, Edit3, FileCode, GitBranch, GitCommit, MessageSquarePlus, Save, Trash2, X } from "lucide-react";
import { api } from "../api";
import { Card, CardDiffResponse, DiffFile, ReviewComment } from "../types";

interface Props {
  card: Card;
  onClose: () => void;
  onSubmitted: () => void;
}

export function ReviewModal({ card, onClose, onSubmitted }: Props) {
  const [diffMeta, setDiffMeta] = useState<CardDiffResponse | null>(null);
  const [files, setFiles] = useState<DiffFile[]>([]);
  const [selectedPath, setSelectedPath] = useState<string | null>(null);
  const [mode, setMode] = useState<"diff" | "edit">("diff");
  const [editContent, setEditContent] = useState("");
  const [saving, setSaving] = useState(false);
  const [comments, setComments] = useState<ReviewComment[]>([]);
  const [lineInput, setLineInput] = useState("");
  const [commentInput, setCommentInput] = useState("");

  const loadDiff = async () => {
    const res = await api.getCardDiff(card.id);
    setDiffMeta(res);
    setFiles(res.files);
    if (res.files.length > 0 && !res.files.some((f) => f.path === selectedPath)) {
      setSelectedPath(res.files[0].path);
      setEditContent(res.files[0].content);
    }
  };

  useEffect(() => {
    loadDiff();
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
      await api.saveFile(card.project_id, activeFile.path, editContent, card.id);
      await loadDiff();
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

  const branchName = diffMeta?.branch_name ?? card.branch_name;
  const baseBranch = diffMeta?.base_branch ?? card.base_branch ?? "main";

  return (
    <div style={{ position: "fixed", inset: 0, background: "rgba(0,0,0,0.75)", display: "flex", alignItems: "center", justifyContent: "center", zIndex: 50, padding: 20 }}>
      <div style={{ width: "94vw", height: "90vh", background: "var(--panel)", border: "1px solid var(--border)", borderRadius: 10, display: "flex", flexDirection: "column", overflow: "hidden" }}>
        {/* Header */}
        <div style={{ padding: "10px 16px", borderBottom: "1px solid var(--border)", display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
          <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
            <div>
              <strong>Code Review:</strong> #{card.id} {card.title}
            </div>
            {branchName && (
              <span style={{ fontSize: 11, color: "var(--cyan)", background: "rgba(84,160,255,0.14)", border: "1px solid var(--cyan)", borderRadius: 999, padding: "2px 9px", display: "inline-flex", alignItems: "center", gap: 4 }}>
                <GitBranch size={11} /> {branchName} → {baseBranch}
              </span>
            )}
            {diffMeta?.commit_sha && (
              <span style={{ fontSize: 11, color: "var(--amber)", fontFamily: "monospace" }}>
                commit {diffMeta.commit_sha}
              </span>
            )}
          </div>

          <div style={{ display: "flex", gap: 8 }}>
            {comments.length === 0 ? (
              <button className="primary" onClick={() => handleSubmit(true)}>
                <Check size={14} style={{ verticalAlign: "middle", marginRight: 4 }} />
                Approve & Ship
              </button>
            ) : (
              <button className="primary" onClick={() => handleSubmit(false)}>
                Submit Review ({comments.length} {comments.length === 1 ? "task" : "tasks"})
              </button>
            )}
            <button onClick={onClose}><X size={14} /></button>
          </div>
        </div>

        {/* Pre-Review Gate Report */}
        {(() => {
          if (!card.pre_review_report_json) return null;
          let report: import("../types").PreReviewReport | null = null;
          try {
            report = JSON.parse(card.pre_review_report_json);
          } catch {
            return null;
          }
          if (!report) return null;
          return (
            <div style={{ padding: "10px 14px", borderBottom: "1px solid var(--border)", background: "var(--surface)", fontSize: 12 }}>
              <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 6 }}>
                <span
                  style={{
                    fontWeight: 600,
                    fontSize: 11,
                    padding: "2px 7px",
                    borderRadius: 4,
                    background: report.passed ? "rgba(74, 222, 128, 0.15)" : "rgba(248, 113, 113, 0.15)",
                    color: report.passed ? "#4ade80" : "#f87171",
                  }}
                >
                  Pre-Review Gate: {report.passed ? "PASS" : "FAIL"}
                </span>
                <span style={{ color: "var(--muted)", fontSize: 11 }}>
                  Attempts: {report.attempts}
                </span>
                {report.llm_review?.summary && (
                  <span style={{ color: "var(--text)" }}>{report.llm_review.summary}</span>
                )}
              </div>
              {report.llm_review?.issues && report.llm_review.issues.length > 0 && (
                <ul style={{ margin: "4px 0 6px 18px", padding: 0, color: "#f87171" }}>
                  {report.llm_review.issues.map((issue, idx) => (
                    <li key={idx}>{issue}</li>
                  ))}
                </ul>
              )}
              {report.checks && report.checks.length > 0 && (
                <div style={{ display: "flex", flexWrap: "wrap", gap: 8, marginTop: 4 }}>
                  {report.checks.map((chk, idx) => (
                    <details key={idx} style={{ background: "var(--bg)", border: "1px solid var(--border)", borderRadius: 4, padding: "4px 8px" }}>
                      <summary style={{ cursor: "pointer", fontSize: 11, color: chk.passed ? "#4ade80" : "#f87171" }}>
                        {chk.passed ? "✓" : "✗"} {chk.name} ({chk.command})
                      </summary>
                      <pre style={{ margin: "6px 0 0", fontSize: 11, maxHeight: 160, overflow: "auto", whiteSpace: "pre-wrap" }}>
                        {chk.output || "(no output)"}
                      </pre>
                    </details>
                  ))}
                </div>
              )}
            </div>
          );
        })()}

        {/* Body */}
        <div className="review-grid">
          {/* Changed Files & Subtask Commits */}
          <div style={{ borderRight: "1px solid var(--border)", padding: 10, overflowY: "auto", display: "flex", flexDirection: "column", gap: 6 }}>
            <div style={{ fontSize: 11, color: "var(--muted)", textTransform: "uppercase" }}>Changed Files ({files.length})</div>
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
                  borderColor: selectedPath === f.path ? "var(--cyan)" : "transparent",
                  background: selectedPath === f.path ? "rgba(84,160,255,0.14)" : "transparent",
                }}
              >
                <FileCode size={13} />
                <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{f.path}</span>
              </button>
            ))}

            {diffMeta?.commits && diffMeta.commits.length > 0 && (
              <div style={{ marginTop: 10, borderTop: "1px solid var(--border)", paddingTop: 8 }}>
                <div style={{ fontSize: 11, color: "var(--muted)", textTransform: "uppercase", marginBottom: 6 }}>
                  Worktree Commits ({diffMeta.commits.length})
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                  {diffMeta.commits.map((line, i) => (
                    <div key={i} style={{ fontSize: 11, color: "var(--muted)", fontFamily: "monospace", display: "flex", gap: 4, alignItems: "flex-start" }}>
                      <GitCommit size={12} color="var(--amber)" style={{ flexShrink: 0, marginTop: 1 }} />
                      <span>{line}</span>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>

          {/* Diff / Editor */}
          <div className="review-diff-pane" style={{ display: "flex", flexDirection: "column", minWidth: 0, borderRight: "1px solid var(--border)" }}>
            <div style={{ padding: "6px 12px", borderBottom: "1px solid var(--border)", display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <span style={{ fontSize: 12, fontFamily: "monospace" }}>{activeFile?.path ?? "No file selected"}</span>
              <div style={{ display: "flex", gap: 6 }}>
                <button className={mode === "diff" ? "primary" : ""} onClick={() => setMode("diff")}>Diff</button>
                {diffMeta?.editable !== false && (
                  <button className={mode === "edit" ? "primary" : ""} onClick={() => setMode("edit")}>
                    <Edit3 size={12} style={{ verticalAlign: "middle", marginRight: 4 }} /> Edit
                  </button>
                )}
                {mode === "edit" && activeFile && (
                  <button className="primary" onClick={handleSaveFile} disabled={saving}>
                    <Save size={12} style={{ verticalAlign: "middle", marginRight: 4 }} />
                    {saving ? "Saving..." : "Save"}
                  </button>
                )}
              </div>
            </div>

            {mode === "diff" ? (
              <pre className="review-diff-content" style={{ margin: 0, padding: 12, fontSize: 12, background: "var(--bg)", lineHeight: 1.45 }}>
                {activeFile?.diff || "Select a file to inspect its diff."}
              </pre>
            ) : (
              <textarea
                className="review-diff-content"
                value={editContent}
                onChange={(e) => setEditContent(e.target.value)}
                style={{ flex: 1, border: "none", borderRadius: 0, fontFamily: "monospace", fontSize: 12, resize: "none", padding: 12 }}
              />
            )}
          </div>

          {/* Right Pane: Review Comments + Parent Worktree Ship Controls */}
          <div style={{ padding: 10, display: "flex", flexDirection: "column", gap: 10, overflowY: "auto" }}>
            <div style={{ fontSize: 11, color: "var(--muted)", textTransform: "uppercase" }}>Review Comments → On Deck Tasks</div>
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
                  <div style={{ display: "flex", justifyContent: "space-between", color: "var(--cyan)", fontSize: 11, marginBottom: 4 }}>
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
