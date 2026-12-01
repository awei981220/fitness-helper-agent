"""rag/cache.py —— 向量缓存（知识检索 §6.3）。

- 文件：`vectors-<space>.json`（content_hash → vector）；
- 原子写：先写同目录临时文件，再 `os.replace`，避免半截文件；
- 缓存只做持久化，不改变 Embedder 语义；缺失/损坏视为空缓存；
- 单批失败不写入，下轮重试（由调用方决定）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterable

from rag.errors import EmbeddingError
from rag.ports import EMBEDDING_BATCH, EmbedderPort


class VectorCache:
    """content_hash → vector 的 JSON 缓存。"""

    def __init__(self, path: str | Path, *, space: str = "") -> None:
        self.path = Path(path)
        self.space = space
        self._vectors: dict[str, list[float]] = {}

    @classmethod
    def for_space(cls, directory: str | Path, space: str) -> "VectorCache":
        safe_space = space.replace("/", "_").replace(":", "_") or "default"
        return cls(Path(directory) / f"vectors-{safe_space}.json", space=space)

    def load(self) -> "VectorCache":
        self._vectors = {}
        if not self.path.exists():
            return self
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self
        if isinstance(data, dict):
            for key, value in data.items():
                if isinstance(value, list) and value:
                    self._vectors[str(key)] = [float(item) for item in value]
        return self

    def get(self, content_hash: str) -> list[float] | None:
        return self._vectors.get(content_hash)

    def put(self, content_hash: str, vector: Iterable[float]) -> None:
        self._vectors[content_hash] = [float(item) for item in vector]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self._vectors, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(tmp, self.path)

    def __len__(self) -> int:
        return len(self._vectors)

    def embed_missing(
        self,
        embedder: EmbedderPort,
        items: Iterable[tuple[str, str]],
        *,
        kind: str = "db",
    ) -> dict[str, list[float]]:
        """对 (content_hash, text) 中未命中的项批量编码并写缓存。"""
        pending = [(h, t) for h, t in items if h and self.get(h) is None]
        for start in range(0, len(pending), EMBEDDING_BATCH):
            batch = pending[start:start + EMBEDDING_BATCH]
            vectors = embedder.embed([text for _, text in batch], kind=kind)
            if len(vectors) != len(batch):
                raise EmbeddingError("缓存回填：向量条数与输入不一致")
            for (content_hash, _), vector in zip(batch, vectors):
                self.put(content_hash, vector)
        return {h: self._vectors[h] for h, _ in items if h in self._vectors}
