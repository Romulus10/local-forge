import { Card, CardStatus, DiffFile, InboxItem, Memory, Message, MindMapNode, Project, ReviewComment, Skill } from "./types";

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  if (!res.ok) throw new Error(await res.text());
  return res.json();
}

export const api = {
  health: () => req<{ status: string; llm_connected: boolean; model: string }>("/api/health"),
  listProjects: () => req<Project[]>("/api/projects"),
  createProject: (name: string, description = "") =>
    req<Project>("/api/projects", { method: "POST", body: JSON.stringify({ name, description }) }),

  listCards: (projectId: number) => req<Card[]>(`/api/projects/${projectId}/cards`),
  createCard: (projectId: number, title: string, description: string, status: CardStatus = "backlog") =>
    req<Card>(`/api/projects/${projectId}/cards`, {
      method: "POST",
      body: JSON.stringify({ title, description, status }),
    }),
  planTask: (projectId: number, title: string, description: string) =>
    req<Card>(`/api/projects/${projectId}/plan`, {
      method: "POST",
      body: JSON.stringify({ title, description, status: "triage" }),
    }),
  promoteSubtasks: (cardId: number) =>
    req<{ ok: boolean; promoted: number }>(`/api/cards/${cardId}/promote-subtasks`, {
      method: "POST",
    }),
  updateCard: (cardId: number, patch: Partial<Card>) =>
    req<Card>(`/api/cards/${cardId}`, { method: "PATCH", body: JSON.stringify(patch) }),
  deleteCard: (cardId: number) => req<{ ok: boolean }>(`/api/cards/${cardId}`, { method: "DELETE" }),

  listMessages: (projectId: number, cardId: number | null) => {
    const q = cardId === null ? "" : `?card_id=${cardId}`;
    return req<Message[]>(`/api/projects/${projectId}/messages${q}`);
  },
  sendChat: (projectId: number, message: string, cardId: number | null) =>
    req<{ status: string }>(`/api/projects/${projectId}/chat`, {
      method: "POST",
      body: JSON.stringify({ message, card_id: cardId }),
    }),

  listMemories: (projectId: number) => req<Memory[]>(`/api/projects/${projectId}/memories`),
  deleteMemory: (id: number) => req<{ ok: boolean }>(`/api/memories/${id}`, { method: "DELETE" }),

  listSkills: () => req<Skill[]>("/api/skills"),
  toggleSkill: (id: number, enabled: boolean) =>
    req<Skill>(`/api/skills/${id}`, { method: "PATCH", body: JSON.stringify({ enabled }) }),
  deleteSkill: (id: number) => req<{ ok: boolean }>(`/api/skills/${id}`, { method: "DELETE" }),

  getCardDiff: (cardId: number) => req<{ is_git: boolean; files: DiffFile[] }>(`/api/cards/${cardId}/diff`),
  saveFile: (projectId: number, path: string, content: string) =>
    req<{ ok: boolean }>(`/api/projects/${projectId}/file`, {
      method: "PUT",
      body: JSON.stringify({ path, content }),
    }),
  submitReview: (cardId: number, comments: ReviewComment[], approve: boolean) =>
    req<{ ok: boolean; created_children: Card[] }>(`/api/cards/${cardId}/review`, {
      method: "POST",
      body: JSON.stringify({ comments, approve }),
    }),

  getMindMap: (projectId: number) => req<{ root: MindMapNode }>(`/api/projects/${projectId}/mindmap`),
  annotateMindMapNode: (projectId: number, path: string, symbols: string[]) =>
    req<{ summary: string }>(`/api/projects/${projectId}/mindmap/annotate`, {
      method: "POST",
      body: JSON.stringify({ path, symbols }),
    }),

  listInbox: (projectId?: number | null) => {
    const q = projectId ? `?project_id=${projectId}` : "";
    return req<InboxItem[]>(`/api/inbox${q}`);
  },
  updateInboxItem: (itemId: number, patch: { is_read?: boolean; archived?: boolean }) =>
    req<InboxItem>(`/api/inbox/${itemId}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  markAllInboxRead: (projectId?: number | null) => {
    const q = projectId ? `?project_id=${projectId}` : "";
    return req<{ ok: boolean; marked_read: number }>(`/api/inbox/mark-all-read${q}`, {
      method: "POST",
    });
  },
  deleteInboxItem: (itemId: number) => req<{ ok: boolean }>(`/api/inbox/${itemId}`, { method: "DELETE" }),
};
