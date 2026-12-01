"""memory/embeddings.py —— 记忆向量读写、懒回填与 LRU（⑥-4）。

设计约束（存储文档 v1.1 §6.7/§6.8）：
- 写入不阻塞：remember/accept 只写库；向量由 recall 前懒回填或 maintenance 补齐；
- 只回填 active 条目（未作废、未删除）；作废/墓碑在仓储同事务删向量；
- 单条编码失败不写库、该条本轮只走 BM25；
- 进程内 LRU（默认 4096），DB 为准；模型/维度不匹配视为缺失；
- 同意门禁由调用方判定（本模块不 import api/，保持依赖铁律）。

向量格式：float32 小端字节串（`struct` 标准库），与 `repository` 一致。
"""

from __future__ import annotations

import struct
from collections import OrderedDict

from rag.errors import EmbeddingError
from rag.ports import EMBEDDING_BATCH
from storage import repository as repo

DEFAULT_CACHE_SIZE = 4096
DEFAULT_LAZY_LIMIT = 50


def encode_vector(vector: list[float]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *[float(value) for value in vector])


def decode_vector(blob: bytes) -> list[float]:
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", blob[:count * 4]))


class MemoryEmbeddings:
    """记忆向量服务：懒回填 + 读取 + LRU。"""

    def __init__(self, embedder, *, batch: int = EMBEDDING_BATCH,
                 cache_size: int = DEFAULT_CACHE_SIZE) -> None:
        self.embedder = embedder
        self.batch = max(1, batch)
        self.cache_size = max(1, cache_size)
        self._cache: OrderedDict[tuple[int, int], list[float]] = OrderedDict()

    @property
    def model(self) -> str:
        return getattr(self.embedder, "model", "")

    @property
    def dim(self) -> int:
        return int(getattr(self.embedder, "dim", 0))

    def cached(self, user_id: int, entry_id: int) -> list[float] | None:
        key = (user_id, entry_id)
        vector = self._cache.get(key)
        if vector is None:
            return None
        self._cache.move_to_end(key)
        return vector

    def _remember(self, user_id: int, entry_id: int, vector: list[float]) -> None:
        key = (user_id, entry_id)
        self._cache[key] = vector
        self._cache.move_to_end(key)
        while len(self._cache) > self.cache_size:
            self._cache.popitem(last=False)

    def vectors(self, user_id: int, entry_ids: list[int],
                factory=None) -> dict[int, list[float]]:
        """取向量；DB 缺失/维度不符的条目返回空（调用方按缺失处理）。"""
        wanted = [int(item) for item in entry_ids]
        result: dict[int, list[float]] = {}
        for entry_id in wanted:
            vector = self.cached(user_id, entry_id)
            if vector is not None:
                result[entry_id] = vector
        missing = [entry_id for entry_id in wanted if entry_id not in result]
        if missing:
            rows = repo.get_memory_embeddings(
                user_id, missing, model=self.model, dim=self.dim,
                factory=factory)
            for entry_id, blob in rows.items():
                vector = decode_vector(blob)
                if len(vector) != self.dim:
                    continue
                self._remember(user_id, entry_id, vector)
                result[entry_id] = vector
        return result

    def ensure(self, user_id: int, entries: list[dict], *,
               factory=None, limit: int = DEFAULT_LAZY_LIMIT) -> int:
        """为缺失向量的 active 条目批量编码（≤limit 条/次），返回补齐条数。

        单条编码失败不写库、不抛出；本轮回退 BM25。
        """
        if not entries or limit <= 0:
            return 0
        ids = [int(entry["id"]) for entry in entries]
        have = set(self.vectors(user_id, ids, factory=factory))
        missing = [entry for entry in entries
                   if int(entry["id"]) not in have][:limit]
        if not missing:
            return 0
        saved = 0
        for start in range(0, len(missing), self.batch):
            batch = missing[start:start + self.batch]
            try:
                vectors = self.embedder.embed(
                    [str(entry["content"]) for entry in batch], kind="db")
            except EmbeddingError:
                continue
            if len(vectors) != len(batch):
                continue
            for entry, vector in zip(batch, vectors):
                if len(vector) != self.dim:
                    continue
                try:
                    repo.save_memory_embedding(
                        int(entry["id"]), self.model, self.dim,
                        encode_vector(vector), factory=factory)
                except Exception:  # noqa: BLE001——单条失败下轮重试
                    continue
                self._remember(user_id, int(entry["id"]), list(vector))
                saved += 1
        return saved
