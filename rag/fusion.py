"""rag/fusion.py —— 余弦相似度与 RRF 融合（知识检索 §7.3/§7.4）。

- 余弦在进程内计算，向量维度必须一致；
- RRF 公式 ``Σ 1 / (60 + rank)``，rank 从 1 开始；同分由调用方按
  ``chunk_id`` 字典序裁决（本模块返回 dict，排序责任在 Store/Retriever）；
- 单路（只有 BM25 或只有向量）同样可用，降级不改变接口。
"""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable, Mapping, Sequence

RRF_K = 60


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """余弦相似度；任一向量为零向量时返回 0.0，维度不一致抛 ValueError。"""
    if len(a) != len(b):
        raise ValueError(f"向量维度不一致：{len(a)} != {len(b)}")
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b):
        dot += x * y
        norm_a += x * x
        norm_b += y * y
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (norm_a ** 0.5 * norm_b ** 0.5)


def rrf(rankings: Iterable[Sequence[str]], *, k: int = RRF_K) -> dict[str, float]:
    """倒数排名融合：``score(d) = Σ_r 1/(k + rank_r(d))``。"""
    scores: dict[str, float] = defaultdict(float)
    for ranking in rankings:
        for rank, key in enumerate(ranking, start=1):
            scores[key] += 1.0 / (k + rank)
    return dict(scores)


def rank_cosine(
    query_vec: Sequence[float],
    vectors: Mapping[str, Sequence[float]],
    *,
    k: int = 50,
    allowed: Iterable[str] | None = None,
) -> list[tuple[str, float]]:
    """按余弦排序，返回 ``[(key, cosine)]``；同分按 key 升序。"""
    if k <= 0:
        return []
    allowed_set = set(allowed) if allowed is not None else None
    scored: list[tuple[str, float]] = []
    for key, vec in vectors.items():
        if allowed_set is not None and key not in allowed_set:
            continue
        scored.append((key, cosine(query_vec, vec)))
    scored.sort(key=lambda item: (-item[1], item[0]))
    return scored[:k]
