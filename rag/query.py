"""rag/query.py —— 在线检索流水线（知识检索 §7.4）。

``tokenize → embed(query) → lexical + vector → RRF → 阈值 → top k``

- 两路各取 top 50，RRF 融合；同分按 `chunk_id` 字典序；
- 过滤在打分前由 Store 执行；
- 嵌入未配置/失败/超时：自动降级纯 BM25，`mode="bm25"`，不抛错给用户；
- 准入：BM25 ≥ `min_bm25` 或 余弦 ≥ `min_cosine`；都不满足不返回。
"""

from __future__ import annotations

import logging
import time

from rag.errors import EmbeddingError
from rag.fusion import rrf
from rag.models import ScoredChunk
from rag.ports import EmbedderPort, Filters, StorePort

logger = logging.getLogger(__name__)

DEFAULT_TOP_K = 4
DEFAULT_CANDIDATE_K = 50
DEFAULT_MIN_BM25 = 1.0
DEFAULT_MIN_COSINE = 0.30
# ⑥-5（R-⑥2-02/⑥-3 观察项 3）：多样性——同一 entry 在 top-k 中至多占
# 2 个名额；先按分数装入不超过该上限的块，再用剩余名额回填同条目块
# （候选不足时仍填满 top-k，不牺牲召回）。
DIVERSITY_PER_ENTRY_MAX = 2


class Retriever:
    """在线检索门面；不持有密钥，嵌入器由调用方注入。"""

    def __init__(
        self,
        store: StorePort,
        embedder: EmbedderPort | None = None,
        *,
        top_k: int = DEFAULT_TOP_K,
        candidate_k: int = DEFAULT_CANDIDATE_K,
        min_bm25: float = DEFAULT_MIN_BM25,
        min_cosine: float = DEFAULT_MIN_COSINE,
    ) -> None:
        self.store = store
        self.embedder = embedder
        self.top_k = top_k
        self.candidate_k = candidate_k
        self.min_bm25 = min_bm25
        self.min_cosine = min_cosine
        if embedder is None:
            logger.warning("未配置嵌入器，检索降级为纯 BM25（mode=bm25）")

    def search(
        self,
        query: str,
        *,
        k: int | None = None,
        filters: Filters | None = None,
    ) -> list[ScoredChunk]:
        if not query or not query.strip():
            return []
        started = time.perf_counter()
        filters = filters or Filters()
        lexical = self.store.lexical(query, k=self.candidate_k, filters=filters)
        vector: list[ScoredChunk] = []
        mode = "bm25"
        embedding_error: str | None = None
        if self.embedder is not None:
            try:
                query_vector = self.embedder.embed([query], kind="query")[0]
                vector = self.store.vector(query_vector, k=self.candidate_k,
                                           filters=filters)
                mode = "hybrid" if vector else "bm25"
            except EmbeddingError as exc:
                embedding_error = str(exc)
                logger.warning("嵌入失败，降级纯 BM25（%.1f ms）：%s",
                               (time.perf_counter() - started) * 1000, exc)

        fused = rrf([
            [hit.chunk.chunk_id for hit in lexical],
            [hit.chunk.chunk_id for hit in vector],
        ])
        chunks = {hit.chunk.chunk_id: hit.chunk for hit in list(lexical) + list(vector)}
        bm25 = {hit.chunk.chunk_id: hit.score for hit in lexical}
        cosine = {hit.chunk.chunk_id: hit.score for hit in vector}
        bm25_rank = {hit.chunk.chunk_id: rank for rank, hit in enumerate(lexical, start=1)}
        vector_rank = {hit.chunk.chunk_id: rank for rank, hit in enumerate(vector, start=1)}

        selected = [
            (chunk_id, score) for chunk_id, score in fused.items()
            if bm25.get(chunk_id, 0.0) >= self.min_bm25
            or cosine.get(chunk_id, 0.0) >= self.min_cosine
        ]
        selected.sort(key=lambda item: (-item[1], item[0]))
        limit = self.top_k if k is None else k
        # ⑥-5 多样性：同条目块先按上限（DIVERSITY_PER_ENTRY_MAX）装入，
        # 剩余名额再回填——避免单条目多块占满 top-k。
        diverse: list[tuple[str, float]] = []
        overflow: list[tuple[str, float]] = []
        per_entry: dict[str, int] = {}
        for item in selected:
            if len(diverse) >= limit:
                break
            entry_id = chunks[item[0]].entry_id
            if per_entry.get(entry_id, 0) >= DIVERSITY_PER_ENTRY_MAX:
                overflow.append(item)
                continue
            per_entry[entry_id] = per_entry.get(entry_id, 0) + 1
            diverse.append(item)
        if len(diverse) < limit:
            diverse.extend(overflow[:limit - len(diverse)])
        results: list[ScoredChunk] = []
        for chunk_id, score in diverse:
            components = {
                "rrf": score,
                "bm25": bm25.get(chunk_id, 0.0),
                "cosine": cosine.get(chunk_id, 0.0),
                "bm25_rank": bm25_rank.get(chunk_id),
                "vector_rank": vector_rank.get(chunk_id),
                "mode": mode,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
            }
            if embedding_error is not None:
                components["embedding_error"] = embedding_error
            results.append(ScoredChunk(chunk=chunks[chunk_id], score=score,
                                       components=components))
        return results
