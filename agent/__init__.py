"""agent/ 包（2B/B2-3）：确定性安全编排 + 可替换 LLM 端口。

对外入口：FitnessAgent（orchestrator）+ AgentPort 协议 + AgentEvent
事件流。依赖方向铁律（需求报告 v2.0 §5.3）：agent → 适配 tools/knowledge
（经本包内编排）、storage/memory；tools/knowledge/storage 不得反向依赖。
"""

from agent.events import (
    AgentEvent, CancelledEvent, DoneEvent, ErrorEvent, HeartbeatEvent,
    ReconnectEvent, TokenEvent, ToolResultEvent, ToolStartEvent,
)
from agent.llm import LLMPort, ScriptedLLM
from agent.orchestrator import AgentPort, FitnessAgent

# 采集智能化（2026-12-09 设计定稿）：安全扫描 / LLM 辅助层 / 状态机扩展
from agent import intake, intake_llm, intake_safety  # noqa: F401

__all__ = [
    "AgentEvent", "AgentPort", "FitnessAgent", "LLMPort", "ScriptedLLM",
    "TokenEvent", "ToolStartEvent", "ToolResultEvent", "ErrorEvent",
    "DoneEvent", "CancelledEvent", "HeartbeatEvent", "ReconnectEvent",
    "intake", "intake_llm", "intake_safety",
]
