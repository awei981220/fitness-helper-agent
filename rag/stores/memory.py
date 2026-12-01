"""rag/stores/memory.py —— 进程内索引（BM25 + 向量 + 过滤）。

- `build()` 一次性建立 BM25 统计、向量表与过滤所需的元数据；
- `lexical()` / `vector()` 都先按 `Filters` 收窄候选再打分（过滤先于打分）；
- 同分按 `chunk_id` 升序，保证确定性；
- 不持久化：索引由摄取产物重建，符合「向量不是新存储引擎」的口径。
"""

from __future__ import annotations

from typing import Mapping, Sequence

from rag.bm25 import BM25Index, DEFAULT_TOP_K
from rag.errors import StoreError
from rag.fusion import rank_cosine
from rag.models import Chunk, ScoredChunk
from rag.ports import Filters


class InMemoryStore:
    """只读内存索引；`build` 后供在线查询使用。"""

    name = "memory"

    def __init__(self) -> None:
        self._chunks: dict[str, Chunk] = {}
        self._vectors: dict[str, tuple[float, ...]] = {}
        self._bm25 = BM25Index([])

    def build(self, chunks: Sequence[Chunk],
              vectors: Mapping[str, Sequence[float]]) -> None:
        # R-⑥1-09：先全量校验/构建到局部变量，再整体替换；失败不破坏旧索引。
        new_chunks = {chunk.chunk_id: chunk for chunk in chunks}
        if len(new_chunks) != len(chunks):
            raise StoreError("chunk_id 重复，索引拒绝构建")
        new_vectors = {
            key: tuple(float(value) for value in vec)
            for key, vec in vectors.items()
            if key in new_chunks
        }
        docs = [
            (chunk.chunk_id, {
                "title": chunk.title,
                "tags": " ".join(chunk.tags),
                "heading_path": chunk.heading_path,
                "text": chunk.text,
            })
            for chunk in chunks
        ]
        new_bm25 = BM25Index(docs)
        self._chunks = new_chunks
        self._vectors = new_vectors
        self._bm25 = new_bm25

    def get(self, chunk_id: str) -> Chunk | None:
        return self._chunks.get(chunk_id)

    @property
    def size(self) -> int:
        return len(self._chunks)

    @property
    def chunks(self) -> list[Chunk]:
        """按构建顺序返回全部块（构建索引导出用）。"""
        return list(self._chunks.values())

    def filtered(self, filters: Filters) -> list[Chunk]:
        """按过滤条件返回块（⑥-3 计划按 exercise_id 精确取材）。"""
        return [chunk for chunk in self._chunks.values()
                if self._match(chunk, filters)]

    def lexical(self, query: str, *, k: int = DEFAULT_TOP_K,
                filters: Filters | None = None) -> list[ScoredChunk]:
        filters = filters or Filters()
        allowed = self._allowed(filters)
        ranked = self._bm25.search(query, k=k, allowed=allowed)
        results: list[ScoredChunk] = []
        for rank, (chunk_id, score) in enumerate(ranked, start=1):
            results.append(ScoredChunk(
                chunk=self._chunks[chunk_id],
                score=score,
                components={"bm25": score, "bm25_rank": rank, "mode": "bm25"},
            ))
        return results

    def vector(self, vec: Sequence[float], *, k: int = DEFAULT_TOP_K,
               filters: Filters | None = None) -> list[ScoredChunk]:
        filters = filters or Filters()
        allowed = self._allowed(filters)
        ranked = rank_cosine(vec, self._vectors, k=k, allowed=allowed)
        results: list[ScoredChunk] = []
        for rank, (chunk_id, score) in enumerate(ranked, start=1):
            results.append(ScoredChunk(
                chunk=self._chunks[chunk_id],
                score=score,
                components={"cosine": score, "vector_rank": rank, "mode": "vector"},
            ))
        return results

    def _allowed(self, filters: Filters) -> set[str]:
        return {
            chunk_id for chunk_id, chunk in self._chunks.items()
            if self._match(chunk, filters)
        }

    @staticmethod
    def _match(chunk: Chunk, filters: Filters) -> bool:
        meta = chunk.meta or {}
        if filters.category is not None and meta.get("category") != filters.category:
            return False
        if filters.entry_id is not None and chunk.entry_id != filters.entry_id:
            return False
        if filters.exercise_id is not None and meta.get("exercise_id") != filters.exercise_id:
            return False
        if filters.modality is not None and chunk.modality != filters.modality:
            return False
        if filters.tags and not set(filters.tags).issubset(set(chunk.tags)):
            return False
        return True
