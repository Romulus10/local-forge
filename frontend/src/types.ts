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

export interface Card {
  id: number;
  project_id: number;
  parent_card_id: number | null;
  title: string;
  description: string;
  status: CardStatus;
  priority: number;
  created_at: string;
  updated_at: string;
}

export interface DiffFile {
  path: string;
  status: string;
  diff: string;
  content: string;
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
