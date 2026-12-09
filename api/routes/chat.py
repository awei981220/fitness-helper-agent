"""对话路由（2B/B2-7 资源集：chat；B2-3 item 5/6 的服务端落地）。

- POST /chat：真流式 SSE（text/event-stream）——async 端点直接迭代
  `FitnessAgent.handle_message`，逐事件下发，不再整段生成后一次性
  返回（R-2B-11）；15 秒无事件发一次心跳（HeartbeatEvent）；
- POST /chat/{session_id}/cancel：取消该会话进行中的编排（R-2B-11，
  在编排步骤间生效）；
- Agent 实例注册在 app.state（每个 (app 进程) 一个：LLM/工厂均
  app 级注入），采集状态机按 (user_id, session_id) 跨请求保留
  （决策 Z6，修复 R-2B-01 每请求重建导致的状态丢失）；
- 新会话（无进行中采集且无有效档案）首轮主动下发第一个采集问题，
  不消费首条用户消息（修复 R-2B-01 首问从不主动下发）。
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse

from agent import FitnessAgent
from agent.events import AgentEvent, HeartbeatEvent
from storage import repository as repo
from storage.engine import EngineFactory
from storage.errors import PermissionDeniedError

from api.deps import get_factory, rate_limit, rls_context
from api.privacy import PRIVACY_POLICY_VERSION
from api.schemas import ChatRequest

router = APIRouter(prefix="/chat", tags=["chat"])

_HEARTBEAT_SECONDS = 15.0


def _get_agent(request: Request) -> FitnessAgent:
    """取 app 级 Agent 实例（create_app 注入；缺省惰性创建）。"""
    agent = getattr(request.app.state, "agent", None)
    if agent is None:
        agent = FitnessAgent(
            request.app.state.llm,
            factory=request.app.state.factory,
            extract_memory_candidates=(
                request.app.state.settings.memory_candidate_extraction),
            retriever=getattr(request.app.state, "retriever", None),
            embedder=getattr(request.app.state, "embedder", None),
            intake_llm=getattr(request.app.state, "intake_llm", None))
        request.app.state.agent = agent
    return agent


def _sse(ev: AgentEvent, event_id: int) -> str:
    return f"id: {event_id}\ndata: {ev.model_dump_json()}\n\n"


async def _stream(agent: FitnessAgent, user_id: int, session_id: int,
                  text: str) -> StreamingResponse:
    """逐事件流式下发 + 空闲心跳（不取消在途的编排任务）。"""
    async def gen():
        event_id = 0
        agen = agent.handle_message(user_id, session_id, text)
        pending = {asyncio.create_task(agen.__anext__())}
        try:
            while True:
                done, pending = await asyncio.wait(
                    pending, timeout=_HEARTBEAT_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED)
                if not done:  # 空闲超时 → 心跳保活
                    event_id += 1
                    yield _sse(HeartbeatEvent(), event_id)
                    continue
                try:
                    ev = done.pop().result()
                except StopAsyncIteration:
                    break
                event_id += 1
                yield _sse(ev, event_id)
                pending = {asyncio.create_task(agen.__anext__())}
            event_id += 1
            yield f"id: {event_id}\ndata: [DONE]\n\n"
        finally:
            for t in pending:
                t.cancel()

    return StreamingResponse(gen(), media_type="text/event-stream")


@router.post("", dependencies=[Depends(rate_limit("api"))])
async def chat(payload: ChatRequest, request: Request,
               user=Depends(rls_context),
               factory: EngineFactory | None = Depends(get_factory)):
    # R-35-01：对话会把健康信息发给外部 AI 供应商——同意必须覆盖
    # 当前政策版本（v1.2 外部 AI 数据流向条款），否则 403 阻断
    if user.consent_version != PRIVACY_POLICY_VERSION:
        raise PermissionDeniedError(
            "隐私同意未覆盖当前版本（含外部 AI 处理条款），"
            "请在数据权利页重新同意后再使用对话功能")
    session_id = payload.session_id
    if session_id is None:
        session_id = repo.create_session(user.id, factory=factory)
    agent = _get_agent(request)
    response = await _stream(agent, user.id, session_id, payload.text)
    # R-2B-26：服务端创建的会话必须可获知——客户端据 X-Session-Id
    # 续传以保留采集状态（否则每请求新会话，采集永远无法继续）
    response.headers["X-Session-Id"] = str(session_id)
    return response


@router.post("/{session_id}/cancel", status_code=204,
             dependencies=[Depends(rate_limit("api"))])  # R-2B-34
async def cancel_session(session_id: int, request: Request,
                         user=Depends(rls_context)):
    _get_agent(request).cancel(user.id, session_id)
    return Response(status_code=204)


@router.post("/{session_id}/close", status_code=204,
             dependencies=[Depends(rate_limit("api"))])
def close_chat_session(session_id: int,
                       user=Depends(rls_context),
                       factory: EngineFactory | None = Depends(get_factory)):
    """显式关闭会话（上线门禁 G-02/G-19）：写 closed_at（真正关闭时间），
    超 MESSAGE_RETENTION_DAYS 后由维护任务按关闭口径归档。归属校验走
    storage 层 _owned_session 同款口径——他人会话/不存在统一 404 不枚举；
    重复关闭幂等（刷新关闭时间）。"""
    repo.close_session(session_id, user.id, factory=factory)
    return Response(status_code=204)


@router.get("/sessions", dependencies=[Depends(rate_limit("api"))])  # R-2B-34
def list_sessions(user=Depends(rls_context),
                  factory: EngineFactory | None = Depends(get_factory)):
    return {"items": repo.list_user_sessions(user.id, factory=factory)}


@router.get("/{session_id}/messages",
            dependencies=[Depends(rate_limit("api"))])  # R-FE-07
def list_session_messages(session_id: int,
                          limit: int = 100,   # R-FE-14：防长会话全量拖取
                          user=Depends(rls_context),
                          factory: EngineFactory | None = Depends(
                              get_factory)):
    """会话历史消息（前端侧栏续传时加载渲染）。归属校验走 storage 层
    _owned_session 同款口径——他人会话/不存在统一 404 不枚举。
    R-FE-14：默认只回最近 limit 条（上限 200），长会话不一次全量返回。"""
    limit = max(1, min(limit, 200))
    items = repo.list_messages(session_id, user.id, factory=factory)
    return {"items": items[-limit:], "truncated": len(items) > limit}
