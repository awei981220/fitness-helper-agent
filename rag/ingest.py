"""rag/ingest.py —— 离线摄取流水线（知识检索 §3.1）。

``read → chunk → enrich（⑥-1 无）→ embed（批量）→ store.build``

- 单个来源读取/分块失败只记录，不中断其他来源；
- 单批嵌入失败：该批只进 BM25，报告记 `embedding_failed`，不抛到调用方；
- `IngestReport` 记录来源数、块数、跳过数、失败数与降级模式，供摄取报告留痕。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from rag.errors import EmbeddingError, RagError, SkipSourceError
from rag.ports import EMBEDDING_BATCH, ChunkerPort, EmbedderPort, ReaderPort, StorePort
from rag.readers.markdown import is_skipped

PIPELINE_VERSION = "1"


@dataclass
class IngestReport:
    sources: int = 0
    chunks: int = 0
    skipped: int = 0
    embedding_failed: int = 0
    mode: str = "bm25"
    reader: str = ""
    chunker: str = ""
    reader_version: str = ""
    chunker_version: str = ""
    embedder: str | None = None
    embedder_model: str = ""
    pipeline_version: str = PIPELINE_VERSION
    failures: list[str] = field(default_factory=list)


def iter_markdown_files(root: str | Path) -> list[Path]:
    """按路径排序返回可入索引的 `.md` 文件（跳过 `_` 前缀与 `_pending/`）。"""
    root_path = Path(root)
    return [
        path for path in sorted(root_path.rglob("*.md"))
        if path.is_file() and not is_skipped(path)
    ]


def ingest_paths(
    paths: Iterable[str | Path],
    *,
    reader: ReaderPort,
    chunker: ChunkerPort,
    store: StorePort,
    embedder: EmbedderPort | None = None,
    root: str | Path | None = None,
    max_chars: int = 600,
) -> IngestReport:
    root_path = Path(root) if root is not None else None
    reader_meta = {"root": str(root_path) if root_path else ""}
    report = IngestReport(
        reader=getattr(reader, "name", ""),
        chunker=getattr(chunker, "name", ""),
        reader_version=getattr(reader, "version", ""),
        chunker_version=getattr(chunker, "version", ""),
        embedder=getattr(embedder, "name", "") if embedder is not None else None,
        embedder_model=getattr(embedder, "model", "") if embedder is not None else "",
    )
    all_chunks = []
    for raw_path in paths:
        path = Path(raw_path)
        try:
            doc = reader.read(path, entry_id=path.stem, meta=reader_meta)
        except SkipSourceError:
            report.skipped += 1
            continue
        except RagError as exc:
            report.failures.append(f"{path.name}: {exc}")
            continue
        report.sources += 1
        try:
            all_chunks.extend(chunker.chunk(doc, max_chars=max_chars))
        except RagError as exc:
            report.failures.append(f"{path.name}: {exc}")
    report.chunks = len(all_chunks)

    vectors: dict[str, list[float]] = {}
    if embedder is not None and all_chunks:
        report.mode = "hybrid"
        for start in range(0, len(all_chunks), EMBEDDING_BATCH):
            batch = all_chunks[start:start + EMBEDDING_BATCH]
            try:
                embedded = embedder.embed([chunk.embed_text for chunk in batch], kind="db")
            except EmbeddingError as exc:
                report.embedding_failed += len(batch)
                report.failures.append(f"embedding: {exc}")
                continue
            if len(embedded) != len(batch):
                report.embedding_failed += len(batch)
                report.failures.append("embedding: 返回条数与输入不一致")
                continue
            for chunk, vector in zip(batch, embedded):
                vectors[chunk.chunk_id] = list(vector)
        if not vectors:
            report.mode = "bm25"

    store.build(all_chunks, vectors)
    return report
