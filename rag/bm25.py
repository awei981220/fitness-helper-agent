"""rag/bm25.py —— BM25 打分（知识检索 §7.2，记忆召回共用同一底座）。

设计口径：
- 字段权重 `title=3 / tags=2 / heading_path=2 / text=1`，字段词频加权后
  合并为单字段 BM25（不做完整 BM25F）；
- `k1=1.2`、`b=0.75`；`top 50`；分数为 0 的候选丢弃；
- 同分按 key 字典序，保证确定性。

本模块不依赖 Chunk 类型：输入是 ``(key, fields)``，因此记忆层可直接复用。
"""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Iterable, Mapping, Sequence

from rag.text import tokenize_expanded

BM25_K1 = 1.2
BM25_B = 0.75
DEFAULT_TOP_K = 50

# 字段权重：标题/标签/标题路径比正文更能表达主题。
FIELD_WEIGHTS: dict[str, float] = {
    "title": 3.0,
    "tags": 2.0,
    "heading_path": 2.0,
    "text": 1.0,
}


class BM25Index:
    """一次性构建的只读 BM25 索引（内存实现）。"""

    def __init__(
        self,
        docs: Sequence[tuple[str, Mapping[str, str]]],
        *,
        k1: float = BM25_K1,
        b: float = BM25_B,
        field_weights: Mapping[str, float] | None = None,
    ) -> None:
        self.k1 = k1
        self.b = b
        self._weights = dict(field_weights or FIELD_WEIGHTS)
        self._keys: list[str] = []
        self._tf: list[dict[str, float]] = []
        self._length: list[float] = []
        self._postings: dict[str, list[tuple[int, float]]] = defaultdict(list)
        self._avgdl = 0.0

        for key, fields in docs:
            weighted_tf, length = self._analyze(fields)
            idx = len(self._keys)
            self._keys.append(key)
            self._tf.append(weighted_tf)
            self._length.append(length)
            for term, tf in weighted_tf.items():
                self._postings[term].append((idx, tf))
        if self._length:
            self._avgdl = sum(self._length) / len(self._length)
        self._df = {term: len(postings) for term, postings in self._postings.items()}

    def _analyze(self, fields: Mapping[str, str]) -> tuple[dict[str, float], float]:
        weighted_tf: dict[str, float] = {}
        length = 0.0
        for field_name, text in fields.items():
            weight = self._weights.get(field_name, 1.0)
            if not text:
                continue
            terms = tokenize_expanded(text)
            length += weight * len(terms)
            for term in terms:
                weighted_tf[term] = weighted_tf.get(term, 0.0) + weight
        return weighted_tf, length

    @property
    def size(self) -> int:
        return len(self._keys)

    def search(
        self,
        query: str,
        *,
        k: int = DEFAULT_TOP_K,
        allowed: Iterable[str] | None = None,
    ) -> list[tuple[str, float]]:
        """返回 ``[(key, score)]``，按分数降序、同分 key 升序；0 分丢弃。"""
        if k <= 0 or not self._keys:
            return []
        query_terms = dict.fromkeys(tokenize_expanded(query))
        if not query_terms:
            return []
        allowed_set = set(allowed) if allowed is not None else None
        scores: dict[str, float] = defaultdict(float)
        avgdl = self._avgdl or 1.0
        for term in query_terms:
            postings = self._postings.get(term)
            if not postings:
                continue
            df = len(postings)
            idf = math.log(1.0 + (len(self._keys) - df + 0.5) / (df + 0.5))
            for idx, tf in postings:
                key = self._keys[idx]
                if allowed_set is not None and key not in allowed_set:
                    continue
                dl = self._length[idx]
                denom = tf + self.k1 * (1.0 - self.b + self.b * dl / avgdl)
                scores[key] += idf * tf * (self.k1 + 1.0) / denom
        ranked = [(key, score) for key, score in scores.items() if score > 0.0]
        ranked.sort(key=lambda item: (-item[1], item[0]))
        return ranked[:k]
