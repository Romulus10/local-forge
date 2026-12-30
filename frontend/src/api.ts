import { WorkQueue,
  Card,
  CardDiffResponse,
  CardStatus,
  GitSettings,
  InboxItem,
  LLMState,
  Memory,
  Message,
  MindMapNode,
  Project,
  ProjectDirectoryListing,
  ReviewComment,
  Skill,
} from "./types";

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  if (!res.ok) {
    const raw = await res.text();
    let message = raw || `Request failed (${res.status})`;
    try {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed.detail === "string") {
        message = parsed.detail;
      }
    } catch {
      // Keep raw text when response body is not JSON
    }
    throw new Error(message);
  }
  return res.json();
}

export const api = {
  health: () => req<{ status: string; llm_connected: boolean; llm_state?: LLMState; model: string }>("/api/health"),
  listProjects: () => req<Project[]>("/api/projects"),
  listProjectDirectories: (path = "") => {
    const query = path ? `?path=${encodeURIComponent(path)}` : "";
    return req<ProjectDirectoryListing>(`/api/project-directories${query}`);
  },
  createProject: (name: string, description = "", path?: string) =>
    req<Project>("/api/projects", { method: "POST", body: JSON.stringify({ name, description, path }) }),
  deleteProject: (projectId: number) =>
    req<{ ok: boolean }>(`/api/projects/${projectId}`, { method: "DELETE" }),
  updateProjectPath: (projectId: number, path: string) =>
    req<Project>(`/api/projects/${projectId}/path`, { method: "PUT", body: JSON.stringify({ name: "", path }) }),

  listAllCards: (projectId?: number | null, includeArchived: boolean = false) => {
    const params = new URLSearchParams();
    if (projectId) params.set("project_id", String(projectId));
    if (includeArchived) params.set("include_archived", "true");
    const q = params.toString() ? `?${params.toString()}` : "";
    return req<Card[]>(`/api/cards${q}`);
  },
  listCards: (projectId: number, includeArchived: boolean = false) => {
    const q = includeArchived ? "?include_archived=true" : "";
    return req<Card[]>(`/api/projects/${projectId}/cards${q}`);
  },
  createCard: (projectId: number, title: string, description: string, status: CardStatus = "backlog", priority: number = 0) =>
    req<Card>(`/api/projects/${projectId}/cards`, {
      method: "POST",
      body: JSON.stringify({ title, description, status, priority }),
    }),
  planTask: (projectId: number, title: string, description: string, priority: number = 0) =>
    req<Card>(`/api/projects/${projectId}/plan`, {
      method: "POST",
      body: JSON.stringify({ title, description, status: "triage", priority }),
    }),
  promoteSubtasks: (cardId: number) =>
    req<{ ok: boolean; promoted: number }>(`/api/cards/${cardId}/promote-subtasks`, {
      method: "POST",
    }),
  updateCard: (cardId: number, patch: Partial<Card>) =>
    req<Card>(`/api/cards/${cardId}`, { method: "PATCH", body: JSON.stringify(patch) }),
  retriageCard: (cardId: number, feedback: string) =>
    req<Card>(`/api/cards/${cardId}/retriage`, { method: "POST", body: JSON.stringify({ feedback }) }),
  deleteCard: (cardId: number) => req<{ ok: boolean }>(`/api/cards/${cardId}`, { method: "DELETE" }),
  archiveCard: (cardId: number) =>
    req<{ ok: boolean; archived_ids: number[] }>(`/api/cards/${cardId}/archive`, { method: "POST" }),
  unarchiveCard: (cardId: number) =>
    req<{ ok: boolean; unarchived_ids: number[] }>(`/api/cards/${cardId}/unarchive`, { method: "POST" }),
  archiveDoneCards: (projectId?: number | null) => {
    const q = projectId ? `?project_id=${projectId}` : "";
    return req<{ ok: boolean; archived_ids: number[] }>(`/api/cards/archive-done${q}`, { method: "POST" });
  },
  addCardDependency: (cardId: number, blockerCardId: number) =>
    req<Card>(`/api/cards/${cardId}/dependencies`, {
      method: "POST",
      body: JSON.stringify({ blocker_card_id: blockerCardId }),
    }),
  removeCardDependency: (cardId: number, blockerCardId: number) =>
    req<Card>(`/api/cards/${cardId}/dependencies/${blockerCardId}`, {
      method: "DELETE",
    }),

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

  getCardDiff: (cardId: number) => req<CardDiffResponse>(`/api/cards/${cardId}/diff`),
  saveFile: (projectId: number, path: string, content: string, cardId?: number | null) =>
    req<{ ok: boolean }>(`/api/projects/${projectId}/file`, {
      method: "PUT",
      body: JSON.stringify({ path, content, card_id: cardId ?? null }),
    }),
  submitReview: (cardId: number, comments: ReviewComment[], approve: boolean) =>
    req<{ ok: boolean; created_children: Card[] }>(`/api/cards/${cardId}/review`, {
      method: "POST",
      body: JSON.stringify({ comments, approve }),
    }),

  getGitSettings: () => req<GitSettings>("/api/git/settings"),
  saveGitSettings: (body: { author_name?: string; author_email?: string; https_token?: string }) =>
    req<GitSettings>("/api/git/settings", {
      method: "PUT",
      body: JSON.stringify(body),
    }),

  getMindMap: (projectId: number) => req<{ root: MindMapNode }>(`/api/projects/${projectId}/mindmap`),
  annotateMindMapNode: (projectId: number, path: string, symbols: string[]) =>
    req<{ summary: string }>(`/api/projects/${projectId}/mindmap/annotate`, {
      method: "POST",
      body: JSON.stringify({ path, symbols }),
    }),

  listInbox: (projectId?: number | null, includeArchived = false) => {
    const params = new URLSearchParams();
    if (projectId) params.set("project_id", String(projectId));
    if (includeArchived) params.set("include_archived", "true");
    const q = params.toString() ? `?${params.toString()}` : "";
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
  archiveReadInbox: (projectId?: number | null) => {
    const q = projectId ? `?project_id=${projectId}` : "";
    return req<{ ok: boolean; archived_read: number }>(`/api/inbox/archive-read${q}`, {
      method: "POST",
    });
  },
  getQueue: () => req<WorkQueue>("/api/queue"),
  setExecutionEnabled: (enabled: boolean) => req<{ enabled: boolean }>("/api/queue/execution", {
    method: "PUT",
    body: JSON.stringify({ enabled }),
  }),
  reorderQueue: (cardIds: number[]) => req<{ ok: boolean }>("/api/queue/order", {
    method: "PUT",
    body: JSON.stringify({ card_ids: cardIds }),
  }),
  deleteInboxItem: (itemId: number) => req<{ ok: boolean }>(`/api/inbox/${itemId}`, { method: "DELETE" }),
};

export const listLLMProviders = () => req<import("./types").LLMProvider[]>("/api/llm/providers");

export const createLLMProvider = (body: {
  name: string;
  base_url: string;
  api_key?: string;
  default_model?: string;
  ctx_size?: number;
  max_concurrency?: number;
  is_default?: boolean;
}) =>
  req<import("./types").LLMProvider>("/api/llm/providers", {
    method: "POST",
    body: JSON.stringify(body),
  });

export const updateLLMProvider = (
  id: number,
  body: {
    name?: string;
    base_url?: string;
    api_key?: string;
    default_model?: string;
    ctx_size?: number;
    max_concurrency?: number;
    is_default?: boolean;
  }
) =>
  req<import("./types").LLMProvider>(`/api/llm/providers/${id}`, {
    method: "PATCH",
    body: JSON.stringify(body),
  });

export const deleteLLMProvider = (id: number) =>
  req<{ ok: boolean }>(`/api/llm/providers/${id}`, { method: "DELETE" });

export const testLLMProvider = (id: number) =>
  req<{ ok: boolean; models: string[]; error: string | null }>(`/api/llm/providers/${id}/test`, {
    method: "POST",
  });

export const listProviderModels = (id: number) =>
  req<{ models: string[]; error: string | null }>(`/api/llm/providers/${id}/models`);

export const listLLMRoutes = () => req<import("./types").LLMRoutesResponse>("/api/llm/routes");

export const upsertLLMRoute = (
  routeKey: string,
  body: { provider_id: number; model_name: string; ctx_size?: number | null }
) =>
  req<import("./types").LLMRoute>(`/api/llm/routes/${encodeURIComponent(routeKey)}`, {
    method: "PUT",
    body: JSON.stringify(body),
  });

export const deleteLLMRoute = (routeKey: string) =>
  req<{ ok: boolean }>(`/api/llm/routes/${encodeURIComponent(routeKey)}`, {
    method: "DELETE",
  });

export interface ProjectKnowledge {
  project_id: number;
  brief_markdown: string;
  static_summary: {
    file_count?: number;
    languages?: Record<string, number>;
    top_dirs?: string[];
    entrypoints?: string[];
    manifests?: string[];
    commands?: string[];
  };
  repo_sig: string;
  status: "pending" | "static_only" | "fresh" | "stale" | "scanning";
  last_scanned_at: string | null;
  updated_at: string;
  module_memories: Array<{
    id: number;
    content: string;
    tags: string;
    file_paths: string;
    created_at: string;
  }>;
}

export const getProjectKnowledge = (projectId: number) =>
  req<ProjectKnowledge>(`/api/projects/${projectId}/knowledge`);

export const updateProjectKnowledge = (projectId: number, briefMarkdown: string) =>
  req<ProjectKnowledge>(`/api/projects/${projectId}/knowledge`, {
    method: "PUT",
    body: JSON.stringify({ brief_markdown: briefMarkdown }),
  });

export const scanProjectKnowledge = (projectId: number) =>
  req<ProjectKnowledge>(`/api/projects/${projectId}/knowledge/scan`, {
    method: "POST",
  });

