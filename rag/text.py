"""rag/text.py —— 归一化、分词与 token 估算（知识检索设计文档 §7.1）。

确定性口径（不引 tokenizer 依赖）：
- 归一化：Unicode NFKC + 小写；全角字母/数字由此转半角；
- 分词：ASCII 连续字母数字成词；CJK 连续串取 bigram，单字取本身；
  标点、空白、控制字符丢弃（同义词表在 ⑥-2 接入，本期不做）；
- `estimate_tokens`：CJK 每字 1 token；ASCII 连续串 1 token；
  标点/空白不计。该口径同时供 `agent/context.py` 的上下文预算复用。

注意：本模块不读写环境变量、不依赖任何上层包。
"""

from __future__ import annotations

import re
import unicodedata

from rag.synonyms import expand_text

# CJK 统一表意文字（基本区 + 扩展 A + 兼容区）；足够覆盖当前中文语料。
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def normalize(text: str) -> str:
    """NFKC + 小写；输入 None/非字符串时按空串处理。"""
    if not text:
        return ""
    return unicodedata.normalize("NFKC", text).lower()


def _is_ascii_word_char(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def tokenize(text: str) -> list[str]:
    """把文本切成检索词（保留重复，供 BM25 统计词频）。

    例：``"杠铃深蹲 Back Squat"`` → ``["杠铃", "铃深", "深蹲", "back", "squat"]``。
    """
    norm = normalize(text)
    tokens: list[str] = []
    i = 0
    n = len(norm)
    while i < n:
        ch = norm[i]
        if _is_ascii_word_char(ch):
            j = i + 1
            while j < n and _is_ascii_word_char(norm[j]):
                j += 1
            tokens.append(norm[i:j])
            i = j
            continue
        if _CJK_RE.match(ch):
            j = i + 1
            while j < n and _CJK_RE.match(norm[j]):
                j += 1
            run = norm[i:j]
            if len(run) == 1:
                tokens.append(run)
            else:
                for k in range(len(run) - 1):
                    tokens.append(run[k:k + 2])
            i = j
            continue
        i += 1
    return tokens


def tokenize_expanded(text: str) -> list[str]:
    """同义词扩展后的分词（索引与查询两侧共用，见 rag/synonyms.py）。"""
    return tokenize(expand_text(text))


def estimate_tokens(text: str) -> int:
    """估算 token 数：CJK 每字 1，ASCII 连续串 1，标点/空白 0。

    这是上下文预算的确定性口径，不追求与厂商 tokenizer 完全一致；
    同一文本多次调用必须返回同一结果。
    """
    norm = normalize(text)
    count = 0
    i = 0
    n = len(norm)
    while i < n:
        ch = norm[i]
        if _CJK_RE.match(ch):
            count += 1
            i += 1
            continue
        if _is_ascii_word_char(ch):
            count += 1
            i += 1
            while i < n and _is_ascii_word_char(norm[i]):
                i += 1
            continue
        i += 1
    return count
