"""
memory/ —— 记忆模块（框架无关，不 import langchain）

记忆分层（docs/存储与记忆模块设计文档.md §6）：
- 短期：对话上下文（经 storage 的会话/消息表持久化）
- 画像：UserSnapshot（档案 + 近期趋势 + 活跃记忆 + 当前计划）
- 情景/语义：长期记忆条目（storage.memory_entries，可作废留痕）

本模块是唯一被 agent/memory_adapter.py 接触的记忆入口。
"""

from memory.manager import MemoryManager  # noqa: F401

__version__ = "0.1.0"
