"""rag/synonyms.py —— 静态同义词表（知识检索 §7.1，人工维护）。

口径：
- 同义词扩展发生在**分词前**：`expand_text` 在原文后追加同组其他词，
  再由 `text.tokenize` 统一切词；因此对中文 bigram 与英文词同时生效；
- 只用静态表，不做词形还原/翻译；未知词原样保留；
- 本模块不依赖 `rag.text`（避免循环），归一化口径与 `text.normalize`
  保持一致（NFKC + 小写）。

维护：新增同组词时保持“组内任意一个出现 → 整组参与检索”的语义。
"""

from __future__ import annotations

import unicodedata

# 组内任意一个词出现时，其余词会被追加到检索文本（顺序稳定）。
SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("卧推", "bench press", "bench", "胸推"),
    ("蛋白粉", "乳清", "乳清蛋白", "whey"),
    ("平台期", "停滞期", "瓶颈期"),
    ("空腹训练", "空腹有氧", "fasted", "fasted training"),
    ("深蹲", "squat", "back squat"),
    ("硬拉", "deadlift", "romanian deadlift", "rdl"),
    ("划船", "row", "bent-over row"),
    ("推举", "overhead press", "ohp", "肩推"),
    ("引体向上", "pull-up", "pullup", "引体"),
    ("俯卧撑", "push-up", "pushup", "俯卧"),
    ("箭步蹲", "lunge", "弓步蹲"),
    ("平板支撑", "plank", "平板"),
    ("蛋白质", "protein"),
    ("碳水", "carb", "carbohydrates", "碳水化合物"),
    ("减脂", "fat loss", "减重"),
    ("补剂", "supplement", "supplements"),
)


def _normalize(text: str) -> str:
    if not text:
        return ""
    return unicodedata.normalize("NFKC", text).lower()


_GROUPS: tuple[tuple[str, ...], ...] = tuple(
    tuple(_normalize(term) for term in group) for group in SYNONYM_GROUPS
)


def expand_text(text: str) -> str:
    """返回“原文 + 命中的同组词”；无命中时原样返回。"""
    if not text:
        return text
    normalized = _normalize(text)
    additions: list[str] = []
    seen: set[str] = set()
    for group in _GROUPS:
        if not any(term in normalized for term in group):
            continue
        for term in group:
            if term in normalized or term in seen:
                continue
            seen.add(term)
            additions.append(term)
    if not additions:
        return text
    return f"{text} {' '.join(additions)}"


def synonyms_for(token: str) -> tuple[str, ...]:
    """返回某个**完整词**的同组词（不含自身）；token 需已归一化。"""
    normalized = _normalize(token)
    for group in _GROUPS:
        if normalized in group:
            return tuple(term for term in group if term != normalized)
    return ()
