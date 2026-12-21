import { useEffect, useState } from "react";
import { RefreshCw, Save, BookOpen } from "lucide-react";
import {
  getProjectKnowledge,
  scanProjectKnowledge,
  updateProjectKnowledge,
  type ProjectKnowledge,
} from "../api";
import type { Project } from "../types";

interface KnowledgeTabProps {
  activeProject: Project | null;
}

export default function KnowledgeTab({ activeProject }: KnowledgeTabProps) {
  const [knowledge, setKnowledge] = useState<ProjectKnowledge | null>(null);
  const [draft, setDraft] = useState("");
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [scanning, setScanning] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = async (projectId: number) => {
    setLoading(true);
    setError(null);
    try {
      const data = await getProjectKnowledge(projectId);
      setKnowledge(data);
      setDraft(data.brief_markdown || "");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load project knowledge");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (activeProject) {
      void load(activeProject.id);
    } else {
      setKnowledge(null);
      setDraft("");
    }
  }, [activeProject?.id]);

  const handleSave = async () => {
    if (!activeProject) return;
    setSaving(true);
    setError(null);
    try {
      const updated = await updateProjectKnowledge(activeProject.id, draft);
      setKnowledge(updated);
      setDraft(updated.brief_markdown || "");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save brief");
    } finally {
      setSaving(false);
    }
  };

  const handleScan = async () => {
    if (!activeProject) return;
    setScanning(true);
    setError(null);
    try {
      const updated = await scanProjectKnowledge(activeProject.id);
      setKnowledge(updated);
      setDraft(updated.brief_markdown || "");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to trigger scan");
    } finally {
      setScanning(false);
    }
  };

  if (!activeProject) {
    return (
      <div className="panel" style={{ padding: 24 }}>
        <p className="muted">Select a project to view or edit its running knowledge.</p>
      </div>
    );
  }

  return (
    <div className="panel" style={{ padding: 16, display: "flex", flexDirection: "column", gap: 12, overflowY: "auto", flex: 1 }}>
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <BookOpen size={16} />
          <h3 style={{ margin: 0 }}>Project Knowledge — {activeProject.name}</h3>
          {knowledge && (
            <span className="badge" data-testid="knowledge-status">
              {knowledge.status}
            </span>
          )}
        </div>
        <div style={{ display: "flex", gap: 8 }}>
          <button onClick={handleScan} disabled={scanning || loading}>
            <RefreshCw size={13} /> {scanning ? "Scanning..." : "Re-scan Project"}
          </button>
          <button className="primary" onClick={handleSave} disabled={saving || loading || !knowledge}>
            <Save size={13} /> {saving ? "Saving..." : "Save Brief"}
          </button>
        </div>
      </div>

      {error && (
        <div className="error-banner" role="alert">
          {error}
        </div>
      )}

      {loading && !knowledge ? (
        <p className="muted">Loading project knowledge...</p>
      ) : (
        <>
          <label style={{ display: "flex", flexDirection: "column", gap: 6 }}>
            <span className="muted" style={{ fontSize: 12 }}>
              Living Project Brief (injected into Chat, Planner, and Worker prompts)
            </span>
            <textarea
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              rows={14}
              style={{ width: "100%", fontFamily: "monospace", fontSize: 13 }}
              placeholder="Project brief will appear here after scanning..."
            />
          </label>

          {knowledge?.module_memories && knowledge.module_memories.length > 0 && (
            <div>
              <h4 style={{ margin: "8px 0" }}>Discovered Module & Topic Knowledge</h4>
              <ul style={{ margin: 0, paddingLeft: 18, display: "flex", flexDirection: "column", gap: 6 }}>
                {knowledge.module_memories.map((m) => (
                  <li key={m.id} style={{ fontSize: 13 }}>
                    <span>{m.content}</span>
                    {m.file_paths && (
                      <span className="muted" style={{ marginLeft: 8, fontSize: 11 }}>
                        [{m.file_paths}]
                      </span>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </>
      )}
    </div>
  );
}
