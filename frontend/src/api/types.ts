/** API 载荷类型（与后端 api/schemas.py + 路由响应对齐）。 */

export interface ApiErrorShape {
  error: { code: string; detail: string };
}

export interface AccountInfo {
  username: string;
  created_at: string;
  consent_version: string | null;
  privacy_policy_version: string;
  consent_up_to_date: boolean;
  /** v1.2 政策增量条款全文（后端单一事实源下发，前端只渲染） */
  privacy_clauses?: {
    message_retention: string;
    ai_data_flow: string;
    embedding: string;
  };
}

export interface TokenResponse {
  access_token: string;
  expires_in: number;
}

export interface MemoryItem {
  id: number;
  kind: string;
  content: string;
  source: string;
  confidence: number;
  superseded_by: number | null;
  deleted_at: string | null;
  deleted_by: string | null;
  updated_at: string;
}

export interface RecallHit {
  entry_id: number;
  kind: string;
  content: string;
  source: string;
  score: number;
  confidence: number;
}

export interface MemoryCandidate {
  candidate_id: number;
  session_id: number;
  kind: string;
  content: string;
  confidence: number;
  created_at: string;
}

export interface ChatSessionInfo {
  session_id: number;
  started_at: string;
  ended_at: string | null;
  closed_at: string | null;
  archived_at: string | null;
  summary: string | null;
}

/** Agent 事件（agent/events.py 判别联合的前端镜像）。 */
export type AgentEvent =
  | { type: "token"; token: string }
  | { type: "tool_start"; name: string; args: Record<string, unknown> }
  | { type: "tool_result"; name: string; result: Record<string, unknown> }
  | { type: "error"; code: string; message: string; trace_id: string }
  | { type: "done"; finish_reason: string; text: string; trace_id: string }
  | { type: "cancelled"; trace_id: string }
  | { type: "heartbeat" }
  | { type: "reconnect"; last_event_id: number }
  // ④ 记忆写入 B：编排器提取的记忆候选（R-M2-05：前端提示去确认）
  | { type: "memory_candidate";
      candidates: { candidate_id: number; kind: string;
                    content: string }[] };
