import { useEffect, useMemo, useState } from "react";
import { FileCode, Folder, Kanban, RefreshCw, Sparkles, ZoomIn, ZoomOut } from "lucide-react";
import { api } from "../api";
import { LLMStatus, MindMapNode } from "../types";

interface Props {
  projectId: number;
  llmStatus?: LLMStatus;
  onCardCreated: () => void;
}

interface PositionedNode {
  node: MindMapNode;
  x: number;
  y: number;
  parentX?: number;
  parentY?: number;
}

function layoutTree(root: MindMapNode): PositionedNode[] {
  const result: PositionedNode[] = [];
  let leafY = 0;

  function walk(n: MindMapNode, depth: number, px?: number, py?: number): number {
    const x = 120 + depth * 220;
    if (n.children.length === 0) {
      const y = 70 + leafY * 54;
      leafY += 1;
      result.push({ node: n, x, y, parentX: px, parentY: py });
      return y;
    }
    const childYs: number[] = [];
    const idx = result.length;
    result.push({ node: n, x, y: 0, parentX: px, parentY: py });
    for (const c of n.children) {
      childYs.push(walk(c, depth + 1, x, 0));
    }
    const avgY = (childYs[0] + childYs[childYs.length - 1]) / 2;
    result[idx].y = avgY;
    for (const item of result) {
      if (item.parentX === x && item.parentY === 0) item.parentY = avgY;
    }
    return avgY;
  }

  walk(root, 0);
  return result;
}

export function MindMapTab({ projectId, llmStatus, onCardCreated }: Props) {
  const [root, setRoot] = useState<MindMapNode | null>(null);
  const [selected, setSelected] = useState<MindMapNode | null>(null);
  const [zoom, setZoom] = useState(1);
  const [annotations, setAnnotations] = useState<Record<string, string>>({});
  const [annotating, setAnnotating] = useState(false);
  const [annotateNotice, setAnnotateNotice] = useState<string | null>(null);

  const load = () => {
    api.getMindMap(projectId).then((res) => {
      setRoot(res.root);
      setSelected(res.root);
      setAnnotateNotice(null);
    });
  };

  useEffect(() => {
    load();
  }, [projectId]);

  const positioned = useMemo(() => (root ? layoutTree(root) : []), [root]);
  const maxX = Math.max(800, ...positioned.map((p) => p.x + 200));
  const maxY = Math.max(500, ...positioned.map((p) => p.y + 80));

  const handleAnnotate = async () => {
    if (!selected) return;
    setAnnotating(true);
    setAnnotateNotice(null);
    try {
      const res = await api.annotateMindMapNode(projectId, selected.id, selected.symbols);
      setAnnotations((prev) => ({ ...prev, [selected.id]: res.summary }));
    } catch (err) {
      let msg = "LLM is still warming up; please try again shortly.";
      if (err instanceof Error && err.message) {
        try {
          const parsed = JSON.parse(err.message);
          if (typeof parsed?.detail === "string" && parsed.detail.trim()) {
            msg = parsed.detail.trim();
          } else {
            msg = err.message;
          }
        } catch {
          msg = err.message;
        }
      }
      setAnnotateNotice(msg);
    } finally {
      setAnnotating(false);
    }
  };

  const handleCreateTask = async () => {
    if (!selected) return;
    const note = annotations[selected.id] ? `\n\nArchitecture Note:\n${annotations[selected.id]}` : "";
    await api.createCard(
      projectId,
      `Plan: ${selected.name}`,
      `Target: ${selected.id}\nSymbols: ${selected.symbols.join(", ") || "none"}${note}`,
      "backlog"
    );
    onCardCreated();
  };

  return (
    <div style={{ flex: 1, display: "flex", minHeight: 0 }}>
      {/* Canvas */}
      <div style={{ flex: 1, display: "flex", flexDirection: "column", minWidth: 0, borderRight: "1px solid var(--border)" }}>
        <div style={{ padding: "8px 12px", borderBottom: "1px solid var(--border)", display: "flex", justifyContent: "space-between", alignItems: "center", background: "var(--panel)" }}>
          <span style={{ fontSize: 12, color: "var(--cyan)", fontWeight: 600 }}>CODEBASE MIND MAP</span>
          <div style={{ display: "flex", gap: 6 }}>
            <button onClick={() => setZoom((z) => Math.max(0.5, z - 0.15))}><ZoomOut size={13} /></button>
            <button onClick={() => setZoom((z) => Math.min(1.8, z + 0.15))}><ZoomIn size={13} /></button>
            <button onClick={load}><RefreshCw size={13} /></button>
          </div>
        </div>

        <div style={{ flex: 1, overflow: "auto", background: "var(--bg)" }}>
          <svg width={maxX * zoom} height={maxY * zoom} style={{ display: "block" }}>
            <g transform={`scale(${zoom})`}>
              {positioned.map((p) =>
                p.parentX !== undefined && p.parentY !== undefined ? (
                  <path
                    key={`edge-${p.node.id}`}
                    d={`M ${p.parentX + 75} ${p.parentY} C ${p.parentX + 130} ${p.parentY}, ${p.x - 130} ${p.y}, ${p.x - 75} ${p.y}`}
                    fill="none"
                    stroke="var(--border)"
                    strokeWidth={1.5}
                  />
                ) : null
              )}
              {positioned.map((p) => {
                const isSel = selected?.id === p.node.id;
                const stroke = isSel ? "var(--amber)" : p.node.kind === "dir" ? "var(--cyan)" : "var(--lavender)";
                return (
                  <g
                    key={p.node.id}
                    transform={`translate(${p.x}, ${p.y})`}
                    onClick={() => {
                      setSelected(p.node);
                      setAnnotateNotice(null);
                    }}
                    style={{ cursor: "pointer" }}
                  >
                    <rect x={-75} y={-18} width={150} height={36} rx={18} fill="var(--panel)" stroke={stroke} strokeWidth={isSel ? 2 : 1.2} />
                    <text x={0} y={4} textAnchor="middle" fill="var(--text)" fontSize={11} fontWeight={600}>
                      {p.node.name.length > 18 ? `${p.node.name.slice(0, 16)}…` : p.node.name}
                    </text>
                  </g>
                );
              })}
            </g>
          </svg>
        </div>
      </div>

      {/* Inspector */}
      <aside style={{ width: 300, padding: 14, background: "var(--panel)", display: "flex", flexDirection: "column", gap: 10, overflowY: "auto" }}>
        <div style={{ fontSize: 11, color: "var(--muted)", textTransform: "uppercase" }}>Node Inspector</div>
        {selected ? (
          <>
            <div style={{ display: "flex", alignItems: "center", gap: 8, fontWeight: 700 }}>
              {selected.kind === "dir" ? <Folder size={16} color="var(--cyan)" /> : <FileCode size={16} color="var(--lavender)" />}
              {selected.name}
            </div>
            <div style={{ fontSize: 11, color: "var(--muted)", fontFamily: "monospace" }}>{selected.id}</div>

            {selected.symbols.length > 0 && (
              <div>
                <div style={{ fontSize: 11, color: "var(--muted)", marginBottom: 4 }}>Symbols</div>
                <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>
                  {selected.symbols.map((s) => (
                    <span key={s} style={{ fontSize: 11, padding: "2px 8px", borderRadius: 999, background: "var(--bg)", border: "1px solid var(--border)" }}>
                      {s}
                    </span>
                  ))}
                </div>
              </div>
            )}

            <div style={{ display: "flex", gap: 6, flexWrap: "wrap", marginTop: 4 }}>
              <button className="accent-cyan" onClick={handleAnnotate} disabled={annotating}>
                <Sparkles size={12} style={{ verticalAlign: "middle", marginRight: 4 }} />
                {annotating
                  ? llmStatus && !llmStatus.connected
                    ? "Waiting for LLM..."
                    : "Annotating..."
                  : "AI Annotate"}
              </button>
              <button className="primary" onClick={handleCreateTask}>
                <Kanban size={12} style={{ verticalAlign: "middle", marginRight: 4 }} />
                Add to Backlog
              </button>
            </div>

            {annotateNotice && (
              <div
                data-testid="mindmap-annotate-notice"
                style={{
                  background: "rgba(255, 159, 67, 0.1)",
                  border: "1px solid rgba(255, 159, 67, 0.45)",
                  color: "var(--amber)",
                  borderRadius: 8,
                  padding: 10,
                  fontSize: 12,
                  lineHeight: 1.45,
                }}
              >
                {annotateNotice}
              </div>
            )}

            {annotations[selected.id] && (
              <div style={{ background: "var(--bg)", border: "1px solid var(--cyan)", borderRadius: 8, padding: 10, fontSize: 12, lineHeight: 1.45 }}>
                {annotations[selected.id]}
              </div>
            )}
          </>
        ) : (
          <div style={{ fontSize: 12, color: "var(--muted)" }}>Select a node in the mind map to inspect or plan tasks.</div>
        )}
      </aside>
    </div>
  );
}
