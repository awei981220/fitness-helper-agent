import { useCallback, useEffect, useRef, useState } from "react";

import { api, streamChat } from "../api/client";
import type { AgentEvent, ChatSessionInfo } from "../api/types";

interface ChatMessage {
  role: "user" | "assistant";
  text: string;
  /** 工具调用等活动行（tool_start/tool_result 摘要） */
  activity: string[];
  /** 流式进行中标记 */
  streaming?: boolean;
}

const FINISH_LABEL: Record<string, string> = {
  plan: "计划已生成", chat: "回答完成", intake_question: "采集提问",
  intake_retry: "采集重试", refused: "已按安全策略拒绝", error: "出错",
};

/** 错误码 → 固定文案表（trace_id 小字另附，不对用户暴露内部细节） */
const ERROR_TEXT: Record<string, string> = {
  llm_rate_limited: "AI 服务当前较忙，请稍等片刻后重试。",
  llm_unavailable: "AI 服务暂时不可用，请稍后重试。",
  llm_auth_error: "AI 服务配置异常，请联系支持人员。",
  llm_budget_exceeded: "今日 AI 用量已达上限，请明天再试。",
  guard_failed: "这条回复未通过安全校验，已拦截。请换个方式提问。",
  profile_invalid: "档案信息校验未通过，请检查修正后重试。",
  internal_error: "服务暂时开小差了，请稍后重试。",
};

const DEFAULT_ERROR_TEXT = "请求处理失败，请稍后重试。";

function errorText(code: string | undefined): string {
  return (code && ERROR_TEXT[code]) || DEFAULT_ERROR_TEXT;
}

export default function ChatPage() {
  const [sessions, setSessions] = useState<ChatSessionInfo[]>([]);
  const [activeSession, setActiveSession] = useState<number | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [lastHeartbeat, setLastHeartbeat] = useState<Date | null>(null);
  const [finishReason, setFinishReason] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const logRef = useRef<HTMLDivElement | null>(null);

  const loadSessions = useCallback(async () => {
    try {
      const data = await api<{ items: ChatSessionInfo[] }>(
        "/api/v1/chat/sessions");
      setSessions(data.items);
    } catch (e) {
      setError(String(e instanceof Error ? e.message : e));
    }
  }, []);

  useEffect(() => {
    void loadSessions();
  }, [loadSessions]);

  useEffect(() => {
    logRef.current?.scrollTo({ top: logRef.current.scrollHeight });
  }, [messages, streaming]);

  const appendActivity = (line: string) => {
    setMessages((prev) => {
      const next = [...prev];
      const last = next[next.length - 1];
      if (last && last.role === "assistant") {
        next[next.length - 1] = { ...last, activity: [...last.activity,
                                                      line] };
      }
      return next;
    });
  };

  const onEvent = useCallback((raw: unknown) => {
    const ev = raw as AgentEvent;
    switch (ev.type) {
      case "token":
        setMessages((prev) => {
          const next = [...prev];
          const last = next[next.length - 1];
          if (last && last.role === "assistant") {
            next[next.length - 1] = { ...last, text: last.text + ev.token };
          }
          return next;
        });
        break;
      case "tool_start":
        appendActivity(`调用工具 ${ev.name}…`);
        break;
      case "tool_result":
        appendActivity(`工具 ${ev.name} 完成`);
        break;
      case "heartbeat":
        setLastHeartbeat(new Date());
        break;
      case "error":
        // 错误码固定文案落 assistant 气泡（trace_id 小字走 activity），
        // 聊天就此收口不卡死，用户可直接继续输入
        setMessages((prev) => {
          const next = [...prev];
          const last = next[next.length - 1];
          if (last && last.role === "assistant") {
            next[next.length - 1] = {
              ...last, text: errorText(ev.code), streaming: false,
              activity: [...last.activity, `trace_id: ${ev.trace_id}`],
            };
          }
          return next;
        });
        setError(errorText(ev.code));
        break;
      case "done":
        setFinishReason(ev.finish_reason);
        setMessages((prev) => {
          const next = [...prev];
          const last = next[next.length - 1];
          if (last && last.role === "assistant") {
            // done 事件携带最终全文（校验后的文本），覆盖流式拼接
            next[next.length - 1] = { ...last, text: ev.text || last.text,
                                      streaming: false };
          }
          return next;
        });
        break;
      case "cancelled":
        appendActivity("已取消");
        break;
      case "reconnect":
        appendActivity(`断线重连指引：从事件 #${ev.last_event_id} 续传`);
        break;
      case "memory_candidate":
        // R-M2-05：候选不直接写入记忆——提示用户去记忆页确认/拒绝
        appendActivity(`提取到 ${ev.candidates.length} 条记忆候选，`
                       + "请到「记忆」页确认或拒绝");
        break;
    }
  }, []);

  const send = () => {
    const text = input.trim();
    if (!text || streaming) return;
    setError(null);
    setFinishReason(null);
    setInput("");
    setMessages((prev) => [
      ...prev,
      { role: "user", text, activity: [] },
      { role: "assistant", text: "", activity: [], streaming: true },
    ]);
    setStreaming(true);
    const controller = streamChat(text, activeSession, {
      onEvent,
      onSessionId: (sid) => {
        setActiveSession(sid);
        void loadSessions();
      },
      onDone: () => {
        setStreaming(false);
        setLastHeartbeat(new Date());
        void loadSessions();
      },
      onError: (err) => {
        // 传输层失败同样落 assistant 气泡收口（固定文案），避免空转圈
        // 气泡让用户误以为仍在等待；原始错误只进控制台（R-IL-75），
        // 传输层错误无真实 trace_id，trace 位留空（SSE 事件路径带真实
        // trace_id，不受影响）
        console.error("[chat] stream error", err);
        setStreaming(false);
        setError(errorText(undefined));
        setMessages((prev) => {
          const next = [...prev];
          const last = next[next.length - 1];
          if (last?.streaming) {
            next[next.length - 1] = {
              ...last, text: errorText(undefined), streaming: false,
            };
          }
          return next;
        });
      },
    });
    abortRef.current = controller;
  };

  const cancel = () => {
    abortRef.current?.abort();
    if (activeSession !== null) {
      void api(`/api/v1/chat/${activeSession}/cancel`,
               { method: "POST" }).catch(() => undefined);
    }
  };

  const openSession = async (sid: number) => {
    if (streaming) return;
    setActiveSession(sid);
    setFinishReason(null);
    setError(null);
    // R-FE-07：续传时加载历史消息渲染（后端归属校验，他人会话 404）
    try {
      const data = await api<{ items: { role: string; content: string }[] }>(
        `/api/v1/chat/${sid}/messages`);
      setMessages(data.items.map((m) => ({
        role: m.role as "user" | "assistant",
        text: m.content,
        activity: [],
        streaming: false,
      })));
    } catch (e) {
      setMessages([]);
      setError(String(e instanceof Error ? e.message : e));
    }
  };

  const newSession = () => {
    if (streaming) return;
    setActiveSession(null);
    setMessages([]);
    setFinishReason(null);
    setError(null);
  };

  return (
    <div className="chat-layout">
      <div className="chat-sessions">
        <h3>会话</h3>
        <div className="session-item" onClick={newSession}>＋ 新对话</div>
        {sessions.map((s) => (
          <div key={s.session_id}
               className={`session-item${s.session_id === activeSession
                 ? " active" : ""}`}
               onClick={() => void openSession(s.session_id)}>
            #{s.session_id}
            {s.closed_at
              ? <span className="closed">（已关闭）</span>
              : s.summary
                ? ` · ${s.summary.slice(0, 18)}`
                : ""}
          </div>
        ))}
      </div>
      <div className="chat-main">
        <div className="chat-log" ref={logRef}>
          {messages.length === 0 && (
            <div className="muted small" style={{ margin: "auto" }}>
              开始对话：Agent 会先了解你的目标、训练条件与饮食偏好，
              再生成个性化计划。训练与饮食双线均可聊。
            </div>
          )}
          {messages.map((m, i) => (
            <div key={i} className={`msg ${m.role}`}>
              {m.text}
              {m.streaming && <span className="live-dot" />}
              {m.activity.map((a, j) => (
                <span key={j} className="activity">{a}</span>
              ))}
            </div>
          ))}
        </div>
        {error && <div className="error-banner">{error}</div>}
        <div className="chat-input">
          <textarea value={input} placeholder="输入消息，Enter 发送，Shift+Enter 换行"
                    onChange={(e) => setInput(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && !e.shiftKey) {
                        e.preventDefault();
                        send();
                      }
                    }} />
          {streaming
            ? <button className="btn danger" onClick={cancel}>取消</button>
            : <button className="btn primary" onClick={send}>发送</button>}
        </div>
        <div className="statusbar">
          <span>
            {activeSession !== null ? `会话 #${activeSession}` : "新会话（发送后建立）"}
            {finishReason && ` · ${FINISH_LABEL[finishReason] ?? finishReason}`}
          </span>
          <span className={lastHeartbeat ? "live" : ""}>
            {lastHeartbeat
              ? `连接正常 · ${lastHeartbeat.toLocaleTimeString()}`
              : "等待连接"}
          </span>
        </div>
      </div>
    </div>
  );
}
