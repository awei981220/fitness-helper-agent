"""LLM 接入端口（2B/B2-3，决策 Z1：2B 不引入 langchain 真实依赖）。

LLMPort 是可替换的生成接口（G6：LLM 提供方可替换——OpenAI 兼容客户端/
其他厂商只需实现同一协议）。2B 内置 ScriptedLLM 供测试与离线运行：
编排、红线、输出校验、重写一次的验收全部不依赖真实模型服务；
真实 OpenAI 兼容客户端留待联调批（上线门禁前接入，见 §8.2）。
"""

from __future__ import annotations

from typing import Protocol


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
