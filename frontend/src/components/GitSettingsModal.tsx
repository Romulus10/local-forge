import { useEffect, useState } from "react";
import { GitBranch, KeyRound, Save, X } from "lucide-react";
import { api } from "../api";
import { GitSettings } from "../types";

interface Props {
  onClose: () => void;
}

export function GitSettingsModal({ onClose }: Props) {
  const [settings, setSettings] = useState<GitSettings | null>(null);
  const [authorName, setAuthorName] = useState("");
  const [authorEmail, setAuthorEmail] = useState("");
  const [tokenInput, setTokenInput] = useState("");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    api.getGitSettings().then((s) => {
      setSettings(s);
      setAuthorName(s.author_name);
      setAuthorEmail(s.author_email);
    });
  }, []);

  const handleSave = async () => {
    setSaving(true);
    try {
      const payload: { author_name: string; author_email: string; https_token?: string } = {
        author_name: authorName,
        author_email: authorEmail,
      };
      if (tokenInput.trim()) {
        payload.https_token = tokenInput.trim();
      }
      const updated = await api.saveGitSettings(payload);
      setSettings(updated);
      setTokenInput("");
      onClose();
    } finally {
      setSaving(false);
    }
  };

  const handleClearToken = async () => {
    const updated = await api.saveGitSettings({ https_token: "" });
    setSettings(updated);
  };

  return (
    <div style={{ position: "fixed", inset: 0, background: "rgba(0,0,0,0.75)", display: "flex", alignItems: "center", justifyContent: "center", zIndex: 60, padding: 16 }}>
      <div style={{ width: "100%", maxWidth: 460, background: "var(--panel)", border: "1px solid var(--border)", borderRadius: 12, padding: 18, display: "flex", flexDirection: "column", gap: 14 }}>
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <div style={{ display: "flex", alignItems: "center", gap: 8, fontWeight: 700, color: "var(--amber)" }}>
            <GitBranch size={16} /> GIT WORKTREE & PUSH SETTINGS
          </div>
          <button onClick={onClose}><X size={14} /></button>
        </div>

        <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
          <label style={{ fontSize: 11, color: "var(--muted)", textTransform: "uppercase" }}>Commit Author Name</label>
          <input value={authorName} onChange={(e) => setAuthorName(e.target.value)} placeholder="Local Forge" />
        </div>

        <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
          <label style={{ fontSize: 11, color: "var(--muted)", textTransform: "uppercase" }}>Commit Author Email</label>
          <input value={authorEmail} onChange={(e) => setAuthorEmail(e.target.value)} placeholder="dev@example.com" />
        </div>

        <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
          <label style={{ fontSize: 11, color: "var(--muted)", textTransform: "uppercase", display: "flex", justifyContent: "space-between" }}>
            <span>HTTPS Personal Access Token (GitHub / GitLab / Gitea)</span>
            {settings?.has_token && (
              <span style={{ color: "var(--green)" }}>Saved ({settings.token_preview})</span>
            )}
          </label>
          <div style={{ display: "flex", gap: 6 }}>
            <input
              type="password"
              value={tokenInput}
              onChange={(e) => setTokenInput(e.target.value)}
              placeholder={settings?.has_token ? "Enter new token to replace..." : "ghp_... or github_pat_..."}
              style={{ flex: 1 }}
            />
            {settings?.has_token && (
              <button onClick={handleClearToken} title="Clear saved token">
                <KeyRound size={12} /> Clear
              </button>
            )}
          </div>
          <span style={{ fontSize: 11, color: "var(--muted)" }}>
            Passed via transient <code>GIT_ASKPASS</code> during push so tokens are never written to <code>.git/config</code>.
          </span>
        </div>

        <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 4 }}>
          <button onClick={onClose}>Cancel</button>
          <button className="primary" onClick={handleSave} disabled={saving}>
            <Save size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
            {saving ? "Saving..." : "Save Git Settings"}
          </button>
        </div>
      </div>
    </div>
  );
}
