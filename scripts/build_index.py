"""scripts/build_index.py —— 构建知识索引与向量缓存（⑥-2）。

摄取 → 分块 → （可选）批量嵌入 → 写 `index-<space>.json` 与
`vectors-<space>.json`（原子写）。运行时不加载本脚本；索引由部署/维护
阶段构建，在线查询只读缓存（设计 §6.4）。

用法（项目根目录）：
    python scripts/build_index.py --out data/knowledge_index --embedder fake
    python scripts/build_index.py --embedder minimax   # 需 EMBEDDING_* 配置

默认 BM25-only（--embedder none），不联网。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from rag.cache import VectorCache
from rag.embedders.fake import FakeEmbedder
from rag.embedders.minimax import MiniMaxEmbedder
from rag.ingest import (PIPELINE_VERSION, IngestReport, ingest_paths,
                        iter_markdown_files)
from rag.readers.markdown import MarkdownReader
from rag.registry import build_chunker
from rag.stores.memory import InMemoryStore

DEFAULT_OUT = "data/knowledge_index"


def _space_name(embedder) -> str:
    return getattr(embedder, "space", "text:none") if embedder is not None else "text:none"


def _safe(space: str) -> str:
    return space.replace("/", "_").replace(":", "_") or "default"


def _build_embedder(name: str):
    if name == "none":
        return None
    if name == "fake":
        return FakeEmbedder()
    if name == "minimax":
        base = os.getenv("EMBEDDING_BASE_URL") or os.getenv("AGENT_BASE_URL")
        key = os.getenv("EMBEDDING_API_KEY") or os.getenv("AGENT_API_KEY")
        if not base or not key:
            raise SystemExit("minimax 嵌入需要 EMBEDDING_BASE_URL/EMBEDDING_API_KEY")
        return MiniMaxEmbedder(
            base_url=base,
            api_key=key,
            model=os.getenv("EMBEDDING_MODEL", "embo-01"),
            dim=int(os.getenv("EMBEDDING_DIM", "1536")),
            group_id=os.getenv("EMBEDDING_GROUP_ID") or None,
        )
    raise SystemExit(f"未知 embedder：{name}（可选 none/fake/minimax）")


def _atomic_write(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)


def build_index(
    knowledge_dirs: list[str | Path],
    out_dir: str | Path,
    *,
    embedder=None,
    max_chars: int = 600,
) -> dict:
    out_path = Path(out_dir)
    reader = MarkdownReader()
    store = InMemoryStore()
    chunks = []
    total = IngestReport()
    for directory in knowledge_dirs:
        paths = iter_markdown_files(directory)
        report = ingest_paths(
            paths, reader=reader,
            chunker_for_doc=lambda doc: build_chunker("auto", doc),
            store=store, embedder=None, root=directory, max_chars=max_chars)
        total.sources += report.sources
        total.skipped += report.skipped
        total.failures.extend(report.failures)
        total.chunkers.extend(report.chunkers)
        total.chunker_versions.extend(report.chunker_versions)
        chunks.extend(store.chunks)
        store = InMemoryStore()
    total.chunkers = sorted(set(total.chunkers))
    total.chunker_versions = sorted(set(total.chunker_versions))

    # §3.3：chunk_id 全局唯一——跨目录（KNOWLEDGE_EXTRA_DIRS）重复必须在
    # 写清单前响亮失败，不能把冲突留给运行时加载。
    seen: dict[str, str] = {}
    for chunk in chunks:
        if chunk.chunk_id in seen:
            raise ValueError(
                f"chunk_id 冲突：{chunk.chunk_id}"
                f"（entry_id={chunk.entry_id}，重复来源={seen[chunk.chunk_id]}）")
        seen[chunk.chunk_id] = str(chunk.entry_id)

    space = _space_name(embedder)
    vectors: dict[str, list[float]] = {}
    embedding_failed = 0
    if embedder is not None and chunks:
        cache = VectorCache.for_space(out_path, space)
        cache.load()
        try:
            vectors = cache.embed_missing(
                embedder,
                [(chunk.content_hash, chunk.embed_text) for chunk in chunks],
            )
            cache.save()
        except Exception as exc:  # noqa: BLE001 - 索引构建失败要报告，不落半截
            embedding_failed = len(chunks)
            total.failures.append(f"embedding: {exc}")
            vectors = {}

    index = {
        "space": space,
        "chunks": [asdict(chunk) for chunk in chunks],
        "meta": {
            "built_at": datetime.now(timezone.utc).isoformat(),
            "knowledge_dirs": [str(Path(item).resolve())
                               for item in knowledge_dirs],
            "reader": reader.name,
            "reader_version": getattr(reader, "version", ""),
            "chunker": ",".join(total.chunkers) or "auto",
            "chunker_version": ",".join(total.chunker_versions),
            "chunkers": total.chunkers,
            "chunker_versions": total.chunker_versions,
            "embedder": getattr(embedder, "name", None) if embedder is not None else None,
            "embedder_model": getattr(embedder, "model", "") if embedder is not None else "",
            "pipeline_version": PIPELINE_VERSION,
            "mode": "hybrid" if vectors else "bm25",
            "sources": total.sources,
            "chunks": len(chunks),
            "skipped": total.skipped,
            "embedding_failed": embedding_failed,
            "failures": total.failures,
        },
    }
    index_path = out_path / f"index-{_safe(space)}.json"
    _atomic_write(index_path, json.dumps(index, ensure_ascii=False, indent=2))
    return {
        "index": str(index_path),
        "vectors": str(out_path / f"vectors-{_safe(space)}.json"),
        "space": space,
        "chunks": len(chunks),
        "sources": total.sources,
        "chunkers": total.chunkers,
        "skipped": total.skipped,
        "embedding_failed": embedding_failed,
        "failures": total.failures,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建知识索引与向量缓存")
    parser.add_argument("--knowledge-dir", action="append", default=None,
                        help="知识目录，可重复；默认 knowledge")
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument("--embedder", choices=("none", "fake", "minimax"),
                        default="none")
    parser.add_argument("--max-chars", type=int, default=600)
    args = parser.parse_args(argv)
    dirs = args.knowledge_dir or ["knowledge"]
    summary = build_index(dirs, args.out,
                          embedder=_build_embedder(args.embedder),
                          max_chars=args.max_chars)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
