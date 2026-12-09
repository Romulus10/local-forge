import { useEffect, useState } from "react";
import { Check, Edit3, FileCode, GitBranch, GitCommit, MessageSquarePlus, Rocket, Save, Trash2, X } from "lucide-react";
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

  // Flexible Git Worktree Ship controls
  const [commitMsg, setCommitMsg] = useState(`feat: ${card.title} (#${card.id})`);
  const [mergeToBase, setMergeToBase] = useState(true);
  const [squash, setSquash] = useState(false);
  const [pushToOrigin, setPushToOrigin] = useState(false);
  const [cleanupWorktree, setCleanupWorktree] = useState(true);
  const [shipping, setShipping] = useState(false);
  const [shipError, setShipError] = useState("");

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

  const handleShip = async () => {
    setShipping(true);
    setShipError("");
    try {
      await api.shipCard(card.id, {
        commit_message: commitMsg,
        merge_to_base: mergeToBase,
        squash: mergeToBase && squash,
        push_to_origin: pushToOrigin,
        cleanup_worktree: cleanupWorktree,
      });
      onSubmitted();
      onClose();
    } catch (err) {
      setShipError(err instanceof Error ? err.message : String(err));
    } finally {
      setShipping(false);
    }
  };

  const isRootCard = diffMeta?.is_root_card ?? card.parent_card_id === null;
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
              <button className={isRootCard && diffMeta?.worktree_active ? "" : "primary"} onClick={() => handleSubmit(true)}>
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

            {/* Flexible Parent Worktree Commit / Merge / Push Panel */}
            {isRootCard && comments.length === 0 && diffMeta?.is_git && (
              <div style={{ borderTop: "1px solid var(--border)", paddingTop: 10, display: "flex", flexDirection: "column", gap: 8 }}>
                <div style={{ fontSize: 11, fontWeight: 700, color: "var(--amber)", textTransform: "uppercase", letterSpacing: "0.05em" }}>
                  Commit & Ship Worktree
                </div>
                <input
                  value={commitMsg}
                  onChange={(e) => setCommitMsg(e.target.value)}
                  placeholder="Commit / merge message..."
                />

                {diffMeta.worktree_active && (
                  <>
                    <label style={{ fontSize: 12, display: "flex", alignItems: "center", gap: 6 }}>
                      <input type="checkbox" checked={mergeToBase} onChange={(e) => setMergeToBase(e.target.checked)} />
                      Merge into <code>{baseBranch}</code>
                    </label>
                    {mergeToBase && (
                      <label style={{ fontSize: 12, display: "flex", alignItems: "center", gap: 6, paddingLeft: 16 }}>
                        <input type="checkbox" checked={squash} onChange={(e) => setSquash(e.target.checked)} />
                        Squash subtask commits
                      </label>
                    )}
                  </>
                )}

                <label style={{ fontSize: 12, display: "flex", alignItems: "center", gap: 6 }}>
                  <input type="checkbox" checked={pushToOrigin} onChange={(e) => setPushToOrigin(e.target.checked)} />
                  Push to <code>origin</code> {!diffMeta.has_origin && <span style={{ fontSize: 10, color: "var(--muted)" }}>(no origin remote)</span>}
                </label>

                {diffMeta.worktree_active && (
                  <label style={{ fontSize: 12, display: "flex", alignItems: "center", gap: 6 }}>
                    <input type="checkbox" checked={cleanupWorktree} onChange={(e) => setCleanupWorktree(e.target.checked)} />
                    Remove worktree & mark Done
                  </label>
                )}

                {shipError && (
                  <div style={{ fontSize: 11, color: "var(--red)", background: "rgba(255,107,107,0.12)", border: "1px solid var(--red)", borderRadius: 6, padding: 8 }}>
                    {shipError}
                  </div>
                )}

                <button className="primary" onClick={handleShip} disabled={shipping}>
                  <Rocket size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
                  {shipping ? "Shipping..." : "Commit & Ship"}
                </button>
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
