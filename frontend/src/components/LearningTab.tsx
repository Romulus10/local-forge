import { Trash2 } from "lucide-react";
import { api } from "../api";
import { Memory, Project, Skill } from "../types";

interface Props {
  activeProject: Project | null;
  memories: Memory[];
  skills: Skill[];
  onMemoryDeleted: (id: number) => void;
  onSkillUpdated: (skill: Skill) => void;
}

export default function LearningTab({ activeProject, memories, skills, onMemoryDeleted, onSkillUpdated }: Props) {
  return (
    <div style={{ flex: 1, overflowY: "auto", padding: 16, display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(280px, 1fr))", gap: 16 }}>
      <div>
        <h3 style={{ marginTop: 0, fontSize: 14, color: "var(--cyan)" }}>Project Memories ({activeProject?.name ?? ""})</h3>
        {memories.map((m) => (
          <div key={m.id} style={{ padding: 10, border: "1px solid var(--border)", borderRadius: 8, marginBottom: 8, background: "var(--panel)", fontSize: 12 }}>
            <div style={{ display: "flex", justifyContent: "space-between", gap: 8 }}>
              <span>{m.content}</span>
              <button onClick={() => api.deleteMemory(m.id).then(() => onMemoryDeleted(m.id))}>
                <Trash2 size={12} />
              </button>
            </div>
            {m.tags && <div style={{ fontSize: 10, color: "var(--muted)", marginTop: 4 }}>tags: {m.tags}</div>}
          </div>
        ))}
        {memories.length === 0 && <div style={{ color: "var(--muted)", fontSize: 12 }}>No memories yet. Complete verified tasks to build episodic memory.</div>}
      </div>

      <div>
        <h3 style={{ marginTop: 0, fontSize: 14, color: "var(--amber)" }}>Reusable Skills</h3>
        {skills.map((s) => (
          <div key={s.id} style={{ padding: 10, border: "1px solid var(--border)", borderRadius: 8, marginBottom: 8, background: "var(--panel)", fontSize: 12 }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <strong>{s.name}</strong>
              <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                <span style={{ fontSize: 10, color: "var(--muted)" }}>used {s.use_count}× · fail {s.fail_count ?? 0}</span>
                <button
                  onClick={async () => {
                    const updated = await api.toggleSkill(s.id, !s.enabled);
                    onSkillUpdated(updated);
                  }}
                  style={{ fontSize: 10, padding: "2px 7px" }}
                >
                  {s.enabled ? "Enabled" : "Disabled"}
                </button>
              </div>
            </div>
            <div style={{ color: "var(--muted)", marginTop: 4 }}>{s.description}</div>
            <pre style={{ marginTop: 6, fontSize: 11, whiteSpace: "pre-wrap", background: "var(--bg)", padding: 6, borderRadius: 6 }}>{s.instructions}</pre>
          </div>
        ))}
        {skills.length === 0 && <div style={{ color: "var(--muted)", fontSize: 12 }}>No skills learned yet.</div>}
      </div>
    </div>
  );
}
