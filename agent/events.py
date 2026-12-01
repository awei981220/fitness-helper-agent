"""Agent 事件流契约（2B/B2-3 item 6）。

AgentEvent 为 pydantic 判别联合（按 type 判别），SSE 逐事件序列化；
重连/取消/心跳事件支撑流式链路韧性（B2-3 item 6）。所有事件可
JSON 序列化，可重放、可审计。
"""

from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, Field


class TokenEvent(BaseModel):
    """增量文本（流式输出单元）。"""
    type: Literal["token"] = "token"
    token: str


class ToolStartEvent(BaseModel):
    """工具调用开始。args 严禁携带 user_id（B2-3 item 2：
    user_id 只从认证上下文注入，工具参数不出现）。"""
    type: Literal["tool_start"] = "tool_start"
    name: str
    args: dict = Field(default_factory=dict)


class ToolResultEvent(BaseModel):
    type: Literal["tool_result"] = "tool_result"
    name: str
    result: dict = Field(default_factory=dict)


class ErrorEvent(BaseModel):
    type: Literal["error"] = "error"
    code: str
    message: str
    trace_id: str


class DoneEvent(BaseModel):
    """流结束。finish_reason：plan（计划生成）/ chat（问答）/
    intake_question / intake_retry / refused（红线或校验拒绝）/ error。

    usage：本次对话消耗的 token 用量（R-35-14，供应商返回的
    prompt_tokens/completion_tokens），仅真实适配器可提供；
    ScriptedLLM 等离线实现为 None——冒烟报告按此估算费用。"""
    type: Literal["done"] = "done"
    finish_reason: str
    text: str = ""
    trace_id: str = ""
    usage: dict | None = None
    # ⑥-3：本轮知识引用（key/chunk_id/title/source/locator/cited）；
    # 无知识命中时为空列表，旧前端对未知字段透明。
    citations: list[dict] = Field(default_factory=list)


class CancelledEvent(BaseModel):
    type: Literal["cancelled"] = "cancelled"
    trace_id: str = ""


class HeartbeatEvent(BaseModel):
    type: Literal["heartbeat"] = "heartbeat"


class ReconnectEvent(BaseModel):
    """断线重连指引：携带客户端最后收到的事件序号。"""
    type: Literal["reconnect"] = "reconnect"
    last_event_id: int = 0


class MemoryCandidateEvent(BaseModel):
    """④ 记忆写入 B：Agent 从对话中提取的记忆候选（待用户确认）。

    candidates 每项含 candidate_id/kind/content——落库为 pending 后
    随事件下发；前端据此提示用户前往记忆页确认，确认/拒绝经
    POST /memories/candidates/{id}/accept|decline 收口。"""
    type: Literal["memory_candidate"] = "memory_candidate"
    candidates: list[dict] = Field(default_factory=list)


AgentEvent = Annotated[
    Union[TokenEvent, ToolStartEvent, ToolResultEvent, ErrorEvent,
          DoneEvent, CancelledEvent, HeartbeatEvent, ReconnectEvent,
          MemoryCandidateEvent],
    Field(discriminator="type"),
]
