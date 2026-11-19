/**
 * API 客户端（融合验收清单落地）：
 * - access token 只存内存（Module 级变量），JS 不可读 refresh（httpOnly）；
 * - refresh/logout 走 CSRF 双提交（X-CSRF-Token 头 ← csrf Cookie）；
 * - 401 自动续期一次并重放原请求；
 * - 错误统一抛 ApiError（code 供前端按码分支，不解析文案）；
 * - 429 透传 Retry-After。
 */

const API_BASE: string = import.meta.env.VITE_API_BASE ?? "http://localhost:8000";

export class ApiError extends Error {
  code: string;
  status: number;
  retryAfter: number | null;
  detail: string;

  constructor(code: string, detail: string, status: number,
              retryAfter: number | null = null) {
    super(detail);
    this.code = code;
    this.detail = detail;
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

let accessToken: string | null = null;

export function setAccessToken(token: string | null): void {
  accessToken = token;
}

export function hasAccessToken(): boolean {
  return accessToken !== null;
}

function readCookie(name: string): string {
  const m = document.cookie.match(new RegExp(`(?:^|; )${name}=([^;]*)`));
  return m ? decodeURIComponent(m[1]) : "";
}

function csrfHeaders(): Record<string, string> {
  // csrf_token Cookie 非 httpOnly（后端双提交设计），JS 读取后回传请求头
  return { "X-CSRF-Token": readCookie("csrf_token") };
}

async function parseError(res: Response): Promise<ApiError> {
  let code = "internal_error";
  let detail = `请求失败（HTTP ${res.status}）`;
  try {
    const body = await res.json();
    code = body?.error?.code ?? code;
    detail = body?.error?.detail ?? detail;
  } catch {
    /* 非 JSON 错误体按默认文案 */
  }
  const retryHeader = res.headers.get("Retry-After");
  return new ApiError(code, detail, res.status,
                      retryHeader ? Number(retryHeader) : null);
}

async function rawFetch(path: string, init: RequestInit): Promise<Response> {
  const headers: Record<string, string> = {
    ...(init.headers as Record<string, string> ?? {}),
  };
  if (accessToken) headers["Authorization"] = `Bearer ${accessToken}`;
  // R-FE-01：前端与 API 跨源（不同端口即跨源），默认 same-origin 会丢弃
  // refresh/csrf Cookie，refresh/logout 全链失败；必须显式 include。
  return fetch(`${API_BASE}${path}`,
               { ...init, headers, credentials: "include" });
}

let refreshPromise: Promise<string> | null = null;

/** refresh 轮换（CSRF 双提交）；并发 401 共享同一刷新，避免旧令牌重用检测误伤。 */
async function doRefresh(): Promise<string> {
  const res = await rawFetch("/api/v1/auth/refresh", {
    method: "POST",
    headers: { ...csrfHeaders() },
  });
  if (!res.ok) throw await parseError(res);
  const body = await res.json();
  setAccessToken(body.access_token);
  return body.access_token as string;
}

export async function refreshTokens(): Promise<string> {
  refreshPromise ??= doRefresh().finally(() => {
    refreshPromise = null;
  });
  return refreshPromise;
}

interface RequestOptions {
  method?: string;
  body?: unknown;
  headers?: Record<string, string>;
  /** 401 时不自动续期（auth 端点自身，防死循环）。 */
  noAuthRetry?: boolean;
  /** 表单/文件等特殊 Content-Type（默认 JSON）。 */
  rawBody?: BodyInit;
  /** 响应按原始文本返回（CSV 导出等），默认 JSON。 */
  rawText?: boolean;
}

export async function api<T>(path: string,
                             options: RequestOptions = {}): Promise<T> {
  const { method = "GET", body, headers = {}, noAuthRetry = false,
          rawBody, rawText } = options;
  const init: RequestInit = { method };
  if (rawBody !== undefined) {
    init.body = rawBody;
  } else if (body !== undefined) {
    init.body = JSON.stringify(body);
    headers["Content-Type"] = "application/json";
  }
  let res = await rawFetch(path, { ...init, headers });
  if (res.status === 401 && !noAuthRetry && !path.startsWith("/api/v1/auth")) {
    try {
      await refreshTokens();
    } catch (e) {
      setAccessToken(null);
      throw e instanceof ApiError
        ? e
        : new ApiError("unauthorized", "会话已过期，请重新登录", 401);
    }
    res = await rawFetch(path, { ...init, headers });
  }
  if (!res.ok) throw await parseError(res);
  if (res.status === 204) return undefined as T;
  if (rawText) return (await res.text()) as T;
  return (await res.json()) as T;
}

/** 登录/注册（成功后写入 access token；refresh 经 httpOnly Cookie 自动携带）。 */
export async function authLogin(mode: "login" | "register",
                                username: string, password: string,
                                consentVersion?: string): Promise<void> {
  const payload: Record<string, unknown> = { username, password };
  if (mode === "register" && consentVersion) {
    payload["consent_version"] = consentVersion;
  }
  const res = await rawFetch(`/api/v1/auth/${mode}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw await parseError(res);
  const body = await res.json();
  setAccessToken(body.access_token);
}

export async function authLogout(): Promise<void> {
  try {
    await rawFetch("/api/v1/auth/logout", {
      method: "POST",
      headers: { ...csrfHeaders() },
    });
  } finally {
    setAccessToken(null);
  }
}

export { API_BASE };

/** R-FE-08：政策版本单一事实源——由后端 /healthz 下发
 * （api.privacy.PRIVACY_POLICY_VERSION），前端不再硬编码，
 * 后端升版后注册/同意自动跟随。模块级缓存，启动取一次。 */
let policyVersionCache: string | null = null;
let policyClausesCache: {
  message_retention: string; ai_data_flow: string;
} | null = null;

/** 返回 [版本, 条款]；条款为公开信息（healthz 下发），注册页同意
 * 前即可阅读外部 AI 处理条款（R-35-01）。 */
export async function getPolicyVersion(): Promise<string> {
  if (policyVersionCache) return policyVersionCache;
  const res = await fetch(`${API_BASE}/healthz`, { credentials: "include" });
  if (!res.ok) {
    throw new ApiError("internal_error", `healthz 不可用（${res.status}）`,
                       res.status);
  }
  const body = await res.json();
  policyVersionCache = String(body.privacy_policy_version ?? "");
  policyClausesCache = body.privacy_clauses ?? null;
  return policyVersionCache;
}

export function getPolicyClauses(): {
  message_retention: string; ai_data_flow: string;
} | null {
  return policyClausesCache;
}

/**
 * SSE 流式对话（POST /chat）：
 * fetch + ReadableStream 手动解析（EventSource 无法带 Authorization，
 * 融合验收清单）；逐事件回调；返回中止函数。X-Session-Id 经
 * response.headers 读取（后端 expose_headers 白名单）。
 */
export interface ChatStreamCallbacks {
  onEvent: (ev: unknown) => void;
  onSessionId: (sessionId: number) => void;
  onDone: () => void;
  onError: (err: Error) => void;
}

export function streamChat(text: string, sessionId: number | null,
                           callbacks: ChatStreamCallbacks,
): AbortController {
  const controller = new AbortController();
  (async () => {
    try {
      // R-FE-06：access 过期/标签页休眠后发送消息先续期再重试一次
      //（仅限一次，refresh 自身失败直接抛出走 onError）。
      let res = await rawFetch("/api/v1/chat", {
        method: "POST",
        signal: controller.signal,
        headers: { "Content-Type": "application/json",
                   "Accept": "text/event-stream" },
        body: JSON.stringify({ text, session_id: sessionId }),
      });
      if (res.status === 401) {
        await refreshTokens();
        res = await rawFetch("/api/v1/chat", {
          method: "POST",
          signal: controller.signal,
          headers: { "Content-Type": "application/json",
                     "Accept": "text/event-stream" },
          body: JSON.stringify({ text, session_id: sessionId }),
        });
      }
      if (!res.ok) throw await parseError(res);
      const sid = res.headers.get("X-Session-Id");
      if (sid) callbacks.onSessionId(Number(sid));
      const reader = res.body!.getReader();
      const decoder = new TextDecoder();
      let buf = "";
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        // SSE 事件以空行分隔
        const chunks = buf.split("\n\n");
        buf = chunks.pop() ?? "";
        for (const chunk of chunks) {
          const dataLine = chunk.split("\n")
            .find((l) => l.startsWith("data: "));
          if (!dataLine) continue;
          const payload = dataLine.slice(6).trim();
          if (payload === "[DONE]") {
            callbacks.onDone();
            return;
          }
          try {
            callbacks.onEvent(JSON.parse(payload));
          } catch {
            /* 非 JSON 行忽略（与后端契约不符时保护渲染） */
          }
        }
      }
      callbacks.onDone(); // 流意外结束（无 [DONE]）也收尾
    } catch (e) {
      if ((e as Error).name === "AbortError") return;
      callbacks.onError(e instanceof Error ? e : new Error(String(e)));
    }
  })();
  return controller;
}
