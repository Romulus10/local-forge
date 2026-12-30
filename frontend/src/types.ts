export interface Project {
  id: number;
  name: string;
  path: string;
  relative_path?: string;
  description: string;
  workspace_type?: "git" | "general";
  created_at: string;
}

export interface ProjectDirectory {
  name: string;
  path: string;
}

export interface ProjectDirectoryListing {
  current_path: string;
  parent_path: string | null;
  directories: ProjectDirectory[];
}

export type CardStatus =
  | "backlog"
  | "triage"
  | "breakdown"
  | "on_deck"
  | "ready"
  | "in_progress"
  | "reviewing"
  | "shipping"
  | "done"
  | "ready_to_merge"
  | "finalizing"
  | "safe_to_merge"
  | "merged";

export interface CardDependencyRef {
  id: number;
  title: string;
  status: CardStatus;
}

export interface PreReviewCheck {
  name: string;
  command: string;
  passed: boolean;
  output: string;
}

export interface PreReviewLlmResult {
  passed: boolean;
  summary: string;
  issues: string[];
}

export interface PreReviewReport {
  passed: boolean;
  attempts: number;
  checks: PreReviewCheck[];
  llm_review: PreReviewLlmResult | null;
  updated_at: string;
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
  branch_name?: string | null;
  base_branch?: string | null;
  commit_sha?: string | null;
  archived?: number;
  blocked_by?: CardDependencyRef[];
  blocking?: CardDependencyRef[];
  is_blocked?: boolean;
  retriage_feedback?: string;
  pre_review_report_json?: string | null;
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
  editable?: boolean;
  is_root_card?: boolean;
  root_card_id?: number;
  branch_name?: string | null;
  base_branch?: string | null;
  commit_sha?: string | null;
  has_origin?: boolean;
  commits?: string[];
  files: DiffFile[];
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
  attachments_json?: string | null;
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
  provider_id?: number | null;
  provider_name?: string | null;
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
  active?: QueueJob[];
  execution_enabled?: boolean;
  pending: (QueueJob & {
    position: number;
    priority: number;
    retry_count?: number;
    retry_after?: string | null;
    retry_in_seconds?: number;
    last_error?: string | null;
  })[];
  llm: { queued: number; in_flight: boolean; in_flight_count?: number; state?: LLMState; connected?: boolean };
}

export interface LLMProvider {
  id: number;
  name: string;
  base_url: string;
  api_key_masked: string;
  has_api_key: boolean;
  default_model: string;
  ctx_size: number;
  max_concurrency?: number;
  is_default: boolean;
  created_at: string;
  updated_at: string;
}

export interface LLMRoute {
  route_key: string;
  provider_id: number;
  provider_name: string;
  model_name: string;
  ctx_size: number | null;
  updated_at: string;
}

export interface LLMRoutesResponse {
  routes: LLMRoute[];
  known_route_keys: string[];
}

export interface PendingApproval {
  approval_id: string;
  tool_name: string;
  arguments: Record<string, unknown>;
  tier: string;
  project_id?: number | null;
  card_id?: number | null;
}

export interface ChatAttachment {
  name: string;
  mime_type: string;
  text_content?: string;
  data_url?: string;
}

export interface PermissionSettings {
  approval_policy: "off" | "interactive_only" | "always";
  valid_policies: string[];
}

export interface MCPServer {
  id: number;
  name: string;
  command: string;
  args: string[];
  env: Record<string, string>;
  enabled: boolean;
  created_at: string;
  updated_at: string;
}

export interface ScheduledJob {
  id: number;
  project_id: number;
  project_name?: string;
  name: string;
  prompt: string;
  job_type: "agent_prompt" | "rag_reindex";
  interval_seconds: number;
  enabled: boolean;
  last_run_at: string | null;
  last_result: string;
  last_error: string;
  created_at: string;
  updated_at: string;
}

export interface RagSearchHit {
  id: string;
  score: number;
  text: string;
  source_path: string;
  chunk_index: number;
  source_type: "document" | "memory";
}

export interface RagDocument {
  id: number;
  project_id: number;
  source_path: string;
  chunk_count: number;
  updated_at: string;
}
