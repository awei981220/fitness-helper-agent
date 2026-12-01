"""rag/ports.py —— 五个组件端口与过滤条件（知识检索设计文档 §3.3）。

全部为 `typing.Protocol`：上层只依赖协议，测试可注入 Fake 实现。
`EMBEDDING_BATCH` 是单请求文本条数上限（设计文档 §13 的单一事实源）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Mapping, Protocol, Sequence

from rag.models import Chunk, Document, Modality, ScoredChunk

# 单次嵌入请求的文本条数上限（§7 并发与性能表：单请求批量 16 条）。
EMBEDDING_BATCH = 16


@dataclass(frozen=True)
class Filters:
    """检索过滤条件：打分前执行，字段为空表示不限制。"""

    category: str | None = None
    entry_id: str | None = None
    exercise_id: str | None = None
    modality: Modality | None = None
    tags: tuple[str, ...] = ()


class ReaderPort(Protocol):
    name: str
    suffixes: tuple[str, ...]
    modalities: tuple[Modality, ...]

    def read(self, path: Path, *, entry_id: str, meta: dict) -> Document: ...


class ChunkerPort(Protocol):
    name: str

    def supports(self, doc: Document) -> bool: ...

    def chunk(self, doc: Document, *, max_chars: int = 600) -> list[Chunk]: ...


class EnricherPort(Protocol):
    name: str

    def applies(self, doc: Document) -> bool: ...

    def enrich(self, doc: Document) -> Document: ...


class EmbedderPort(Protocol):
    name: str
    model: str
    dim: int
    space: str

    def embed(self, texts: list[str], *,
              kind: Literal["db", "query"]) -> list[list[float]]: ...


class StorePort(Protocol):
    name: str

    def build(self, chunks: Sequence[Chunk],
              vectors: Mapping[str, Sequence[float]]) -> None: ...

    def lexical(self, query: str, *, k: int,
                filters: Filters) -> list[ScoredChunk]: ...

    def vector(self, vec: Sequence[float], *, k: int,
               filters: Filters) -> list[ScoredChunk]: ...
