export interface Project {
  id: number;
  name: string;
  path: string;
  description: string;
  created_at: string;
}

export type CardStatus =
  | "backlog"
  | "triage"
  | "breakdown"
  | "on_deck"
  | "ready"
  | "in_progress"
  | "reviewing"
  | "done";

export interface CardDependencyRef {
  id: number;
  title: string;
  status: CardStatus;
}

export interface Card {
  id: number;
  project_id: number;
  project_name?: string;
  parent_card_id: number | null;
  title: string;
  description: string;
  status: CardStatus;
  priority: number;
  worktree_path?: string | null;
  branch_name?: string | null;
  base_branch?: string | null;
  commit_sha?: string | null;
  archived?: number;
  blocked_by?: CardDependencyRef[];
  blocking?: CardDependencyRef[];
  is_blocked?: boolean;
  created_at: string;
  updated_at: string;
}

export interface DiffFile {
  path: string;
  status: string;
  diff: string;
  content: string;
}

export interface CardDiffResponse {
  is_git: boolean;
  is_root_card?: boolean;
  root_card_id?: number;
  worktree_active?: boolean;
  worktree_path?: string | null;
  branch_name?: string | null;
  base_branch?: string | null;
  commit_sha?: string | null;
  has_origin?: boolean;
  commits?: string[];
  files: DiffFile[];
}

export interface ShipOptions {
  commit_message: string;
  merge_to_base: boolean;
  squash: boolean;
  push_to_origin: boolean;
  cleanup_worktree: boolean;
}

export interface GitSettings {
  author_name: string;
  author_email: string;
  has_token: boolean;
  token_preview: string;
}

export interface ReviewComment {
  file_path: string;
  line_number: number | null;
  comment: string;
}

export interface MindMapNode {
  id: string;
  name: string;
  kind: "dir" | "file";
  children: MindMapNode[];
  symbols: string[];
}

export interface Message {
  id: number;
  project_id: number;
  card_id: number | null;
  role: "user" | "assistant" | "tool" | "system";
  content: string;
  tool_calls_json?: string | null;
  created_at: string;
}

export interface Memory {
  id: number;
  project_id: number | null;
  content: string;
  tags: string;
  created_at: string;
}

export interface Skill {
  id: number;
  name: string;
  description: string;
  triggers: string;
  instructions: string;
  enabled: number;
  use_count: number;
  fail_count?: number;
  updated_at: string;
}

export interface InboxItem {
  id: number;
  project_id: number;
  project_name: string;
  card_id: number | null;
  card_title: string | null;
  card_status: CardStatus | null;
  category: string;
  title: string;
  body: string;
  is_read: number;
  archived: number;
  created_at: string;
}

export interface QueueJob {
  card_id: number;
  project_id: number;
  title: string;
  stage: string;
  stage_label: string;
  started_at?: string;
}

export type LLMState = "starting" | "loading" | "ready";

export interface LLMStatus {
  state: LLMState;
  connected: boolean;
  model: string;
}

export interface WorkQueue {
  current: QueueJob | null;
  pending: (QueueJob & {
    position: number;
    priority: number;
    retry_count?: number;
    retry_after?: string | null;
    retry_in_seconds?: number;
    last_error?: string | null;
  })[];
  llm: { queued: number; in_flight: boolean; state?: LLMState; connected?: boolean };
}
