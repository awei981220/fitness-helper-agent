"""agent/context.py —— 上下文预算组装（⑥-4，存储文档 §6.6）。

预算口径（token 估算统一用 `rag.text.estimate_tokens`）：
- facts / plan JSON 不占 4000 总预算，也不因知识/记忆超限被裁剪；
- 知识块：800 token 硬上限；单块 ≤600 字（软上限，超限整块丢弃）；
- 记忆块：600 token 硬上限；单条 ≤300 字、最多 5 条（软上限）；
- 历史消息：4000 − 知识实际 − 记忆实际 − 摘要，从最旧裁剪，至少保留最新一条；
- 早前对话摘要（⑥-5）：计入 4000 总预算，挂在 system 末尾（前缀不变）；
- 装载规则：按分数/给定顺序逐条装入，下一条超预算即**停止**（不截断、不跳块）。

本模块不读环境变量、不依赖具体检索实现，便于单测。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Mapping, Sequence

from rag.text import estimate_tokens

logger = logging.getLogger(__name__)

CONTEXT_TOKEN_BUDGET_DEFAULT = 4000
KNOWLEDGE_BLOCK_TOKEN_BUDGET = 800
KNOWLEDGE_ITEM_CHAR_MAX = 600
MEMORY_BLOCK_TOKEN_BUDGET = 600
MEMORY_ITEM_CHAR_MAX = 300
MEMORY_ITEM_MAX = 5


@dataclass
class AssembledContext:
    system: str
    messages: list[dict]
    knowledge_blocks: list[str] = field(default_factory=list)
    memory_blocks: list[str] = field(default_factory=list)
    context: dict = field(default_factory=dict)
    used: dict = field(default_factory=dict)


def _validate_budget(budget: int) -> int:
    if isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0:
        raise ValueError(f"token 预算必须是正整数，实际: {budget!r}")
    return budget


def _load_blocks(blocks: Sequence[str], *, token_budget: int,
                 item_char_max: int, max_items: int | None = None
                 ) -> tuple[list[str], int, list[str]]:
    """按顺序装入；超预算/超单条上限即停止或丢弃（不截断）。"""
    loaded: list[str] = []
    used = 0
    dropped: list[str] = []
    for block in blocks:
        text = (block or "").strip()
        if not text:
            continue
        if len(text) > item_char_max:
            dropped.append(f"单条超过 {item_char_max} 字，整条丢弃")
            # R-⑥4-07：静默降质须留痕；只记长度与原因，不记内容
            logger.warning("上下文块整条丢弃：超过 %d 字（len=%d）",
                           item_char_max, len(text))
            continue
        if max_items is not None and len(loaded) >= max_items:
            break
        cost = estimate_tokens(text)
        if loaded and used + cost > token_budget:
            break
        loaded.append(text)
        used += cost
    return loaded, used, dropped


def _trim_history(messages: Sequence[dict], budget: int) -> list[dict]:
    """从最旧裁剪，保留连续后缀；至少保留最新一条。"""
    if budget <= 0:
        return [dict(messages[-1])] if messages else []
    kept: list[dict] = []
    used = 0
    for message in reversed(messages):
        cost = estimate_tokens(str(message.get("content") or ""))
        if kept and used + cost > budget:
            break
        kept.append(dict(message))
        used += cost
    kept.reverse()
    return kept


def assemble(
    system: str,
    *,
    facts: Mapping | None = None,
    plan: Mapping | None = None,
    knowledge_blocks: Sequence[str] = (),
    memory_blocks: Sequence[str] = (),
    history: Sequence[dict] = (),
    budget: int = CONTEXT_TOKEN_BUDGET_DEFAULT,
    knowledge_note: str = "",
    memory_note: str = "",
    knowledge_item_char_max: int = KNOWLEDGE_ITEM_CHAR_MAX,
    history_summary: str = "",
) -> AssembledContext:
    """组装系统提示与消息窗口；facts/plan 原样进入 context，不占预算。"""
    budget = _validate_budget(budget)
    knowledge, knowledge_used, knowledge_dropped = _load_blocks(
        knowledge_blocks, token_budget=KNOWLEDGE_BLOCK_TOKEN_BUDGET,
        item_char_max=knowledge_item_char_max)
    memory, memory_used, memory_dropped = _load_blocks(
        memory_blocks, token_budget=MEMORY_BLOCK_TOKEN_BUDGET,
        item_char_max=MEMORY_ITEM_CHAR_MAX, max_items=MEMORY_ITEM_MAX)
    # ⑥-5（R-⑥4 观察项 3）：早前对话摘要同样占用 4000 总预算，
    # 不再"系统提示之外不计账"。
    summary_text = (history_summary or "").strip()
    summary_used = estimate_tokens(summary_text)
    remaining = max(0, budget - knowledge_used - memory_used - summary_used)
    kept_history = _trim_history(history, remaining)

    assembled_system = system
    if knowledge:
        assembled_system += ("\n\n" + knowledge_note
                             + "\n<knowledge>\n" + "\n\n".join(knowledge)
                             + "\n</knowledge>")
    if memory:
        assembled_system += ("\n\n" + memory_note
                             + "\n<memory>\n" + "\n\n".join(memory)
                             + "\n</memory>")
    if summary_text:
        assembled_system += "\n\n[早前对话摘要] " + summary_text
    return AssembledContext(
        system=assembled_system,
        messages=kept_history,
        knowledge_blocks=knowledge,
        memory_blocks=memory,
        context={"facts": facts, "plan": plan},
        used={
            "knowledge": knowledge_used,
            "memory": memory_used,
            "summary": summary_used,
            "history": sum(estimate_tokens(str(m.get("content") or ""))
                           for m in kept_history),
            "remaining": remaining,
            "knowledge_dropped": knowledge_dropped,
            "memory_dropped": memory_dropped,
        },
    )
