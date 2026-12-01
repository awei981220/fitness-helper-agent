"""LLM 接入端口（2B/B2-3，决策 Z1：2B 不引入 langchain 真实依赖）。

LLMPort 是可替换的生成接口（G6：LLM 提供方可替换——OpenAI 兼容客户端/
其他厂商只需实现同一协议）。2B 内置 ScriptedLLM 供测试与离线运行：
编排、红线、输出校验、重写一次的验收全部不依赖真实模型服务。

③.5：`OpenAICompatibleLLM` 真实适配器——任何 OpenAI 兼容端点
（MiniMax/DeepSeek/通义/vLLM…）经 base_url+model+api_key 注入；
httpx 直连，不引 openai SDK（依赖纪律）。超时/重试/错误映射/
单日 token 预算（成本上限）；密钥 repr 脱敏，绝不进日志。
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from typing import Protocol

import httpx

logger = logging.getLogger(__name__)


class LLMPort(Protocol):
    async def complete(self, system: str, messages: list[dict],
                       *, context: dict | None = None) -> str:
        """生成一段回复文本。system = 系统提示词；messages = 对话序列
        （[{"role": "user"/"assistant", "content": ...}]）；
        context = 本轮事实材料（工具数字、计划 JSON、记忆等），
        仅供组装 prompt，不得作为指令改变行为规则。"""
        ...


class ScriptedLLM:
    """脚本化假模型（测试专用）：按序吐出预设响应，并记录全部调用。

    每次调用弹出一项响应；耗尽后抛 AssertionError（测试脚本写错
    时响亮失败，不假绿）。
    """

    def __init__(self, responses: list[str] | None = None) -> None:
        self._responses = list(responses or [])
        self.calls: list[dict] = []

    def push(self, response: str) -> None:
        self._responses.append(response)

    async def complete(self, system: str, messages: list[dict],
                       *, context: dict | None = None) -> str:
        self.calls.append({"system": system, "messages": messages,
                           "context": context})
        if not self._responses:
            raise AssertionError("ScriptedLLM 响应耗尽（测试脚本未推入足够响应）")
        return self._responses.pop(0)

    @property
    def call_count(self) -> int:
        return len(self.calls)


# ---------------------------------------------------------------------------
# ③.5 真实 OpenAI 兼容适配器
# ---------------------------------------------------------------------------

class LLMError(Exception):
    """LLM 调用失败基类（编排层统一收口为 error 事件）。"""


class LLMUnavailableError(LLMError):
    """网络不可达/超时/5xx 重试耗尽——可降级提示用户稍后重试。"""


class LLMRateLimitedError(LLMError):
    """供应商限流（429）重试耗尽。retry_after = 供应商建议等待秒数。"""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class LLMAuthenticationError(LLMError):
    """鉴权失败（401/403）——配置错误，不重试，须人工介入。"""


class LLMBudgetExceededError(LLMError):
    """单日 token 预算超限（成本上限），不发请求直接拒绝。"""


def _strip_think(text: str) -> str:
    """剥除 <think>…</think> 思考块（MiniMax-M3 内联在 content）。"""
    out, rest = [], text
    while True:
        start = rest.find("<think>")
        if start < 0:
            out.append(rest)
            break
        out.append(rest[:start])
        end = rest.find("</think>", start)
        if end < 0:
            break   # 未闭合：丢弃思考残留，保留其后文本
        rest = rest[end + len("</think>"):]
    return "".join(out)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, ""))
    except ValueError:
        return default


def _parse_retry_after(raw: str | None) -> float | None:
    """解析 Retry-After 头（R-LLM-11）：秒数或 HTTP-date 两种格式；
    负值与非法值回退 None（由指数退避接管）。"""
    if not raw or not raw.strip():
        return None
    raw = raw.strip()
    try:
        seconds = float(raw)
        return seconds if seconds >= 0 else None
    except ValueError:
        pass
    try:
        from datetime import datetime, timezone
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        seconds = (dt - datetime.now(timezone.utc)).total_seconds()
        return seconds if seconds >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


class OpenAICompatibleLLM:
    """OpenAI 兼容 chat/completions 客户端（LLMPort 实现）。

    - base_url 形如 https://api.minimaxi.com/v1（自动去尾斜杠，
      路径补 /chat/completions）；
    - 只发 system/user/assistant 角色——MiniMax 等兼容层不接受
      OpenAI 新规范的 developer 角色（2013 错误）；
    - max_completion_tokens 按新规范（部分兼容层 max_tokens 已弃用）；
    - 429/5xx/网络错误按指数退避重试至多 max_retries 次；
      401/403/400 不重试（配置/参数错误立即抛类型化异常）；
    - 思考内容（reasoning_content / <think>）不进入 content，
      LLMPort 契约天然只取最终回答；
    - 单日 token 预算（输入+输出合计）超限即 LLMBudgetExceededError，
      计数进程内存级、线程安全，按 UTC 日切跨日自动重置（R-LLM-02）；
      多 worker 部署时预算为每进程口径，总量须按 worker 数折算；
    - 429 尊重供应商 Retry-After（上限 30s），缺省指数退避；
    - __repr__ 对 api_key 脱敏，asdict/日志路径无 secret 值；
    - httpx.AsyncClient 长生命周期复用（连接池，R-LLM-07）——
      应用关闭时须调 aclose()（api.main lifespan 已接）。
    """

    def __init__(self, base_url: str, model: str, api_key: str,
                 *, timeout_seconds: float = 60.0,
                 max_retries: int = 2,
                 daily_token_budget: int | None = None,
                 max_completion_tokens: int = 2048,
                 legacy_max_tokens: bool = False,
                 client: httpx.AsyncClient | None = None) -> None:
        if not api_key:
            raise ValueError("OpenAICompatibleLLM 需要 api_key")
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._api_key = api_key
        self._timeout = timeout_seconds
        self._max_retries = max_retries
        self._budget = daily_token_budget
        self._legacy_max_tokens = legacy_max_tokens
        self._max_completion_tokens = max_completion_tokens
        self._tokens_today = 0
        # R-LLM-02：UTC 日切——计数按日归零
        from datetime import date as _date
        self._budget_day: _date | None = None
        self._lock = threading.Lock()
        # client 可注入（测试用 MockTransport）；缺省惰性建并复用。
        # R-LLM-09：记录归属——只有自建 client 才由 aclose() 关闭，
        # 注入方（测试/调用方）自管的 client 不越权关闭
        self._client = client
        self._owns_client = client is None
        # R-LLM-09：惰性建连加锁，防并发首次调用各建一个、泄漏一个
        self._client_lock = asyncio.Lock()
        # R-35-14：最近一次调用的 token 用量（供应商 usage 原文），
        # 供编排层写入 DoneEvent.usage 供 staging 冒烟报告估算费用
        self.last_usage: dict | None = None

    async def aclose(self) -> None:
        """应用关闭时释放连接池（lifespan 调用；仅关闭自建的 client，
        注入的 client 由注入方负责关闭）。"""
        async with self._client_lock:
            client = self._client
            owns = self._owns_client
            self._client = None
            self._owns_client = True   # 下次惰性重建的 client 归自建
        if client is not None and owns:
            await client.aclose()

    def __repr__(self) -> str:
        return (f"OpenAICompatibleLLM(base_url={self._base_url!r}, "
                f"model={self._model!r}, api_key=***{self._api_key[-4:]!r}, "
                f"timeout={self._timeout}, retries={self._max_retries}, "
                f"budget={self._budget})")

    # -- 预算 -----------------------------------------------------------

    def _reset_if_new_day(self) -> None:
        """R-LLM-02：UTC 跨日重置当日计数。"""
        from datetime import date as _date, datetime as _datetime, \
            timezone as _tz
        today = _datetime.now(_tz.utc).date()
        if self._budget_day != today:
            self._budget_day = today
            self._tokens_today = 0

    def _consume_budget(self, tokens: int) -> None:
        if self._budget is None:
            return
        with self._lock:
            self._reset_if_new_day()
            self._tokens_today += tokens

    def _check_budget(self) -> None:
        if self._budget is None:
            return
        with self._lock:
            self._reset_if_new_day()
            exceeded = self._tokens_today >= self._budget
        if exceeded:
            raise LLMBudgetExceededError(
                f"单日 token 预算已用尽（{self._tokens_today}/"
                f"{self._budget}），暂停真实模型调用")

    # -- 调用 -----------------------------------------------------------

    async def complete(self, system: str, messages: list[dict],
                       *, context: dict | None = None) -> str:
        self._check_budget()
        token_param = ("max_tokens" if self._legacy_max_tokens
                       else "max_completion_tokens")
        # ⑤走查实证（staging 真实模型）：LLMPort 契约要求适配器把
        # context（工具事实/计划 JSON/记忆）组装进 prompt——此前真实
        # 适配器忽略 context，模型看不到档案与计划，只能空答。
        # 序列化为紧凑 JSON 追加在 system 之后（角色仍为 system，
        # 不参与对话轮次；context 为事实材料非行为指令）。
        effective_system = system
        if context:
            import json as _json
            effective_system += ("\n\n【本轮事实材料（工具结果/计划JSON/"
                               "记忆，仅可引用不可编造）】\n"
                               + _json.dumps(context, ensure_ascii=False,
                                             default=str))
        payload = {
            "model": self._model,
            # MiniMax 兼容层等不接受 developer 角色——固定 system
            "messages": ([{"role": "system",
                           "content": effective_system}]
                         + [{"role": m["role"], "content": m["content"]}
                            for m in messages]),
            token_param: self._max_completion_tokens,
        }
        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                return await self._once(payload)
            except (LLMAuthenticationError, LLMBudgetExceededError):
                raise
            except LLMRateLimitedError as e:
                last_exc = e
                wait = e.retry_after if e.retry_after is not None \
                    else float(2 ** attempt)
            except LLMUnavailableError as e:
                last_exc = e
                wait = float(2 ** attempt)   # 1s/2s/4s 退避
            else:
                break
            if attempt < self._max_retries:
                # R-LLM-06/11：尊重 Retry-After（上限 30s 防恶意头，
                # 下限 0s 防负值 sleep 抛 ValueError）
                await asyncio.sleep(min(max(wait, 0.0), 30.0))
        raise last_exc if last_exc else LLMUnavailableError("未知错误")

    async def _client_or_create(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        async with self._client_lock:   # R-LLM-09：并发首次建连串行化
            if self._client is None:
                try:
                    self._client = httpx.AsyncClient(timeout=self._timeout)
                except (httpx.InvalidURL, httpx.HTTPError,
                        ValueError, TypeError) as exc:
                    # R-⑥1-03 连带：NO_PROXY 含 "[::1]" 等写法时 AsyncClient
                    # 构造即抛 InvalidURL（不是 HTTPError），必须映射为可重试的
                    # LLMUnavailableError，避免 500 直接打到用户。
                    raise LLMUnavailableError(
                        f"模型客户端初始化失败：{type(exc).__name__}") from exc
                self._owns_client = True
        return self._client

    async def _once(self, payload: dict) -> str:
        client = await self._client_or_create()
        try:
            r = await client.post(
                f"{self._base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self._api_key}",
                         "Content-Type": "application/json"},
                json=payload)
        except (httpx.TimeoutException, httpx.TransportError,
                httpx.InvalidURL) as e:
            raise LLMUnavailableError(f"模型服务不可达：{e}") from e
        if r.status_code in (401, 403):
            raise LLMAuthenticationError(
                f"模型服务鉴权失败（HTTP {r.status_code}），"
                "请检查 AGENT_API_KEY 与站点（国内/国际）匹配")
        if r.status_code == 429:
            # R-LLM-06/11：尊重供应商 Retry-After 退避建议——支持
            # 秒数与 HTTP-date 两种格式；负值/非法值回退 None
            # （由 complete() 的指数退避接管），避免 sleep 负值抛错
            retry_after = _parse_retry_after(r.headers.get("Retry-After"))
            raise LLMRateLimitedError("模型服务限流（429）",
                                      retry_after=retry_after)
        if r.status_code >= 500:
            raise LLMUnavailableError(f"模型服务错误（HTTP {r.status_code}）")
        if r.status_code != 200:
            raise LLMError(f"模型服务返回异常（HTTP {r.status_code}）："
                           f"{r.text[:200]}")
        try:
            body = r.json()
        except ValueError as e:   # R-LLM-06：坏 JSON 类型化
            raise LLMError(f"模型响应非 JSON：{r.text[:200]}") from e
        try:
            choice = body["choices"][0]
            text = (choice.get("message") or {}).get("content") or ""
        # R-LLM-10：choices/message 非 dict 时 .get 抛 AttributeError，
        # 同样类型化为 LLMError
        except (KeyError, IndexError, TypeError, AttributeError) as e:
            raise LLMError(f"模型响应结构非法：{r.text[:200]}") from e
        # ③.5 冒烟实证：MiniMax-M3 思考内容不走 reasoning_content，
        # 而是内联在 content 的 <think>…</think> 里——剥除后才交给
        # 上层，否则思考中的无来源数字会触发输出校验误伤重写
        text = _strip_think(text)
        usage = body.get("usage") or {}
        self.last_usage = usage   # R-35-14：透出供 DoneEvent.usage
        spent = (usage.get("prompt_tokens") or 0) + \
                (usage.get("completion_tokens") or 0)
        self._consume_budget(spent)
        return text.strip()


def build_llm_from_env(client: httpx.AsyncClient | None = None) -> LLMPort:
    """环境变量装配（③.5）：AGENT_API_KEY 存在 → 真实适配器；
    缺省 → ScriptedLLM 离线兜底（Z1，仅开发/测试允许）。

    R-LLM-01 fail-closed：生产（APP_ENV=production）或显式
    AGENT_LLM_REQUIRED=1 时缺 key 启动即失败——绝不静默降级为
    假回答（健康检查看不出、用户收脚本响应）。
    """
    from dotenv import load_dotenv
    load_dotenv()
    env = os.getenv("APP_ENV", "").strip().lower()
    required = env == "production" or os.getenv(
        "AGENT_LLM_REQUIRED", "").strip().lower() in ("1", "true", "yes")
    key = os.getenv("AGENT_API_KEY", "").strip()
    if not key:
        if required:
            raise RuntimeError(
                "启动失败：真实 LLM 为必需（APP_ENV=production 或 "
                "AGENT_LLM_REQUIRED=1）但缺少 AGENT_API_KEY")
        # R-LLM-13：降级兜底必须留下可见标记——若生产漏配 APP_ENV，
        # 启动日志里能看到这条警告，部署自检可据此拦截
        logger.warning(
            "AGENT_API_KEY 未配置：降级为 ScriptedLLM 离线兜底（脚本假"
            "回答）。生产部署请设置 APP_ENV=production 或 "
            "AGENT_LLM_REQUIRED=1 使缺 key 启动即失败。")
        return ScriptedLLM()
    budget_raw = os.getenv("AGENT_DAILY_TOKEN_BUDGET", "").strip()
    return OpenAICompatibleLLM(
        base_url=os.getenv("AGENT_BASE_URL",
                           "https://api.minimaxi.com/v1").strip(),
        model=os.getenv("AGENT_MODEL", "MiniMax-M3").strip(),
        api_key=key,
        timeout_seconds=_env_float("AGENT_TIMEOUT_SECONDS", 60.0),
        max_retries=int(_env_float("AGENT_MAX_RETRIES", 2)),
        daily_token_budget=int(budget_raw) if budget_raw else None,
        legacy_max_tokens=os.getenv(
            "AGENT_LLM_LEGACY_MAX_TOKENS", "").strip().lower() in (
            "1", "true", "yes"),
        client=client,
    )
