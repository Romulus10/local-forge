import { useEffect, useState } from "react";
import { RefreshCw, Save, BookOpen, Search, Database } from "lucide-react";
import {
  api,
  getProjectKnowledge,
  scanProjectKnowledge,
  updateProjectKnowledge,
  type ProjectKnowledge,
} from "../api";
import type { Project, RagDocument, RagSearchHit } from "../types";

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

  const [ragDocs, setRagDocs] = useState<RagDocument[]>([]);
  const [ragQuery, setRagQuery] = useState("");
  const [ragHits, setRagHits] = useState<RagSearchHit[]>([]);
  const [ragIndexing, setRagIndexing] = useState(false);
  const [ragStatus, setRagStatus] = useState<string | null>(null);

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
    Promise.resolve(api.listProjectRagDocuments?.(projectId))
      .then((docs) => { if (docs) setRagDocs(docs); })
      .catch(() => {});
  };

  useEffect(() => {
    if (activeProject) {
      void load(activeProject.id);
    } else {
      setKnowledge(null);
      setDraft("");
      setRagDocs([]);
      setRagHits([]);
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

  const handleIndexRag = async () => {
    if (!activeProject) return;
    setRagIndexing(true);
    setRagStatus(null);
    setError(null);
    try {
      const res = await api.indexProjectRag(activeProject.id);
      setRagStatus(`Indexed ${res.indexed_files} file(s), skipped ${res.skipped_files}, total ${res.total_chunks} chunk(s).`);
      const docs = await api.listProjectRagDocuments(activeProject.id);
      setRagDocs(docs);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to index workspace documents");
    } finally {
      setRagIndexing(false);
    }
  };

  const handleSearchRag = async () => {
    if (!activeProject || !ragQuery.trim()) return;
    setError(null);
    try {
      const hits = await api.searchProjectRag(activeProject.id, ragQuery.trim(), 6);
      setRagHits(hits);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to search knowledge base");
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
              rows={10}
              style={{ width: "100%", fontFamily: "monospace", fontSize: 13 }}
              placeholder="Project brief will appear here after scanning..."
            />
          </label>

          <div
            style={{
              padding: 12,
              borderRadius: 8,
              border: "1px solid var(--border)",
              background: "var(--bg)",
              display: "flex",
              flexDirection: "column",
              gap: 10,
            }}
          >
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
              <div style={{ display: "flex", alignItems: "center", gap: 6, fontWeight: 600, fontSize: 13 }}>
                <Database size={14} color="var(--cyan)" />
                Offline RAG Document Index ({ragDocs.length} file{ragDocs.length === 1 ? "" : "s"})
              </div>
              <button type="button" onClick={handleIndexRag} disabled={ragIndexing}>
                <RefreshCw size={12} /> {ragIndexing ? "Indexing..." : "Index Workspace Docs"}
              </button>
            </div>
            {ragStatus && <div style={{ fontSize: 11, color: "var(--green)" }}>{ragStatus}</div>}
            <div style={{ display: "flex", gap: 6 }}>
              <input
                value={ragQuery}
                onChange={(e) => setRagQuery(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && handleSearchRag()}
                placeholder="Search indexed documents & memories..."
                style={{ flex: 1 }}
              />
              <button type="button" onClick={handleSearchRag}>
                <Search size={13} /> Search
              </button>
            </div>
            {ragHits.length > 0 && (
              <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                {ragHits.map((hit) => (
                  <div
                    key={hit.id}
                    style={{
                      padding: 8,
                      borderRadius: 6,
                      border: "1px solid var(--border)",
                      background: "var(--panel)",
                      fontSize: 12,
                    }}
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", fontSize: 11, color: "var(--cyan)", marginBottom: 3 }}>
                      <span>[{hit.source_type}] {hit.source_path}</span>
                      <span style={{ color: "var(--muted)" }}>score {hit.score.toFixed(3)}</span>
                    </div>
                    <div style={{ color: "var(--text)", whiteSpace: "pre-wrap" }}>{hit.text.slice(0, 320)}</div>
                  </div>
                ))}
              </div>
            )}
          </div>

          {knowledge?.module_memories && knowledge.module_memories.length > 0 && (
            <div>
              <h4 style={{ margin: "8px 0" }}>Discovered Module &amp; Topic Knowledge</h4>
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
