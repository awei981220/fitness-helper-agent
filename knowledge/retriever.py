"""knowledge/retriever.py —— 知识库门面（⑥-2/⑥-3/⑥-6d：委托 rag）。

- `get(entry_id)` / `list_exercise_entries()`：既有契约测试导入路径不变；
- `search(query, k=...)`：委托 `rag.query.Retriever`（BM25；嵌入器为 None 时纯 BM25）；
- `chunks_for(filters)`：按 entry_id/exercise_id 精确取块（计划生成用，§8.2）；
- 索引构建：优先加载 `index-<space>.json`（list[dict] → Chunk），版本/space/
  结构不符或损坏时回退从 Markdown 重建并 warning（v1.4 §6.4 / R-⑥3-02）；
- 按文档选择 chunker：`source_type=pdf` → PageChunker，其余 → HeadingChunker；
- `RAG_*` 配置由 create_app 注入（top_k/min_bm25/min_cosine/chunker/store/
  readers/warmup）；门面不读环境变量。
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

from rag.cache import VectorCache
from rag.chunkers.heading import HeadingChunker
from rag.chunkers.page import PageChunker
from rag.errors import SkipSourceError
from rag.ingest import PIPELINE_VERSION, iter_markdown_files
from rag.models import Chunk
from rag.ports import Filters
from rag.query import Retriever
from rag.readers.markdown import MarkdownReader, parse_frontmatter
from rag.registry import build_chunker, build_store
from rag.stores.memory import InMemoryStore

logger = logging.getLogger(__name__)

DEFAULT_KNOWLEDGE_DIR = Path(__file__).resolve().parent
DEFAULT_INDEX_DIR = Path(__file__).resolve().parent.parent / "data" / "knowledge_index"
DEFAULT_SPACE = "text:none"
_SUPPORTED_CHUNKERS = {
    "heading": HeadingChunker.version,
    "page": PageChunker.version,
}


def _safe_space(space: str) -> str:
    return space.replace("/", "_").replace(":", "_") or "default"


class KnowledgeRetriever:
    """知识库薄门面：按 id 取条目 + 在线检索 + 精确取块。"""

    def __init__(self, knowledge_dir: str | os.PathLike | None = None,
                 *, extra_dirs: list[str | os.PathLike] | None = None,
                 index_dir: str | os.PathLike | None = None,
                 space: str = DEFAULT_SPACE,
                 top_k: int = 4, min_bm25: float = 1.0,
                 min_cosine: float = 0.30, warmup: bool = False,
                 readers: tuple[str, ...] = ("markdown",),
                 chunker: str = "auto", store: str = "memory",
                 embedder=None) -> None:
        if "markdown" not in readers:
            raise ValueError("RAG_READERS 必须包含 markdown（在线知识仅读 .md）")
        if top_k < 1 or min_bm25 < 0 or min_cosine < 0:
            raise ValueError("RAG_TOP_K 须正整数，RAG_MIN_* 须非负")
        self.dir = Path(knowledge_dir) if knowledge_dir else DEFAULT_KNOWLEDGE_DIR
        self.extra_dirs = [Path(item) for item in (extra_dirs or [])]
        self.index_dir = (Path(index_dir) if index_dir
                          else DEFAULT_INDEX_DIR)
        if embedder is not None and space == DEFAULT_SPACE:
            space = getattr(embedder, "space", space)
        self.space = space
        self.embedder = embedder
        self.top_k = top_k
        self.min_bm25 = min_bm25
        self.min_cosine = min_cosine
        self.readers = tuple(readers)
        self.chunker_spec = chunker
        self.store_spec = store
        self._store: InMemoryStore | None = None
        self._retriever: Retriever | None = None
        self._lock = threading.Lock()
        if warmup:
            threading.Thread(target=self._warmup, daemon=True).start()

    def _warmup(self) -> None:
        try:
            self._ensure_index()
        except Exception as exc:  # noqa: BLE001——预热失败不拖垮启动
            logger.warning("知识索引预热失败，首个请求将重试：%s", exc)

    # ------------------------------------------------------------------
    # 索引加载 / 构建
    # ------------------------------------------------------------------

    def _index_path(self) -> Path:
        return self.index_dir / f"index-{_safe_space(self.space)}.json"

    def _load_cached(self) -> bool:
        path = self._index_path()
        if not path.exists():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("知识索引读取失败，回退重建：%s", exc)
            return False
        if not isinstance(data, dict) or data.get("space") != self.space:
            logger.warning("知识索引 space 不匹配，回退重建：%s", path)
            return False
        meta = data.get("meta") or {}
        if meta.get("pipeline_version") != PIPELINE_VERSION:
            logger.warning("知识索引 pipeline_version 不匹配，回退重建：%s",
                           path)
            return False
        reader_version = meta.get("reader_version")
        if reader_version and reader_version != MarkdownReader.version:
            logger.warning("知识索引 reader_version 不匹配，回退重建：%s",
                           path)
            return False
        chunkers = meta.get("chunkers")
        if chunkers is None:
            single = meta.get("chunker")
            chunkers = [single] if single else []
        versions = meta.get("chunker_versions")
        if versions is None:
            single_version = meta.get("chunker_version")
            versions = [single_version] if single_version else []
        for name, version in zip(chunkers, versions):
            expected = _SUPPORTED_CHUNKERS.get(str(name))
            if expected is None or (version and version != expected):
                logger.warning(
                    "知识索引 chunker 版本不匹配，回退重建：%s（%s=%s）",
                    path, name, version)
                return False
        if (self.embedder is not None
                and meta.get("embedder_model")
                and meta["embedder_model"] != self.embedder.model):
            logger.warning("知识索引 embedder_model 不匹配，回退重建：%s",
                           path)
            return False
        expected_dirs = sorted(str(Path(item).resolve()) for item in
                               [self.dir, *self.extra_dirs])
        actual_dirs = sorted(str(Path(item).resolve()) for item in
                             (meta.get("knowledge_dirs") or []))
        if actual_dirs and actual_dirs != expected_dirs:
            logger.warning("知识索引来源目录不匹配，回退重建：%s", path)
            return False
        items = data.get("chunks")
        if not isinstance(items, list):
            logger.warning("知识索引 chunks 非 list，回退重建：%s", path)
            return False
        chunks: list[Chunk] = []
        for item in items:
            try:
                chunks.append(_chunk_from_dict(item))
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("知识索引块损坏，回退重建：%s：%s", path, exc)
                return False
        vectors = self._load_vectors(chunks)
        store = build_store(self.store_spec)
        store.build(chunks, vectors)
        self._store = store
        if self.embedder is not None and not vectors:
            logger.warning("知识索引向量缓存缺失，降级纯 BM25：%s", path)
        active_embedder = self.embedder if vectors else None
        self._retriever = self._make_retriever(store, embedder=active_embedder)
        logger.info("知识索引已加载：%d 块（%s，mode=%s）",
                    len(chunks), path, "hybrid" if vectors else "bm25")
        return True

    def _load_vectors(self, chunks: list[Chunk]) -> dict[str, list[float]]:
        if self.embedder is None:
            return {}
        cache = VectorCache.for_space(self.index_dir, self.space)
        cache.load()
        vectors: dict[str, list[float]] = {}
        for chunk in chunks:
            vector = cache.get(chunk.content_hash)
            if vector is None:
                continue
            if len(vector) != self.embedder.dim:
                logger.warning("知识向量维度不符，忽略该块：%s",
                               chunk.chunk_id)
                continue
            vectors[chunk.chunk_id] = list(vector)
        return vectors

    def _build_from_dirs(self) -> None:
        reader = MarkdownReader()
        chunks: list[Chunk] = []
        chunkers: set[str] = set()
        for root in [self.dir, *self.extra_dirs]:
            for path in iter_markdown_files(root):
                try:
                    doc = reader.read(path, entry_id=path.stem,
                                      meta={"root": str(root)})
                except SkipSourceError:
                    continue
                chunker = build_chunker(self.chunker_spec, doc)
                chunkers.add(getattr(chunker, "name", ""))
                chunks.extend(chunker.chunk(doc))
        store = build_store(self.store_spec)
        store.build(chunks, {})
        self._store = store
        self._retriever = self._make_retriever(store, embedder=None)
        logger.info("知识索引已构建：%d 块（chunkers=%s，%s）",
                    len(chunks), sorted(chunkers), self.dir)

    def _make_retriever(self, store: InMemoryStore, *,
                        embedder=None) -> Retriever:
        return Retriever(store, embedder, top_k=self.top_k,
                         min_bm25=self.min_bm25,
                         min_cosine=self.min_cosine)

    def _ensure_index(self) -> Retriever:
        if self._retriever is not None:
            return self._retriever
        with self._lock:
            if self._retriever is not None:
                return self._retriever
            if not self._load_cached():
                self._build_from_dirs()
        if self._retriever is None:
            raise RuntimeError("知识索引未初始化")
        return self._retriever

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def search(self, query: str, *, k: int | None = None,
               filters: Filters | None = None) -> list:
        """在线检索（BM25）；返回 `rag.models.ScoredChunk` 列表。"""
        k = self.top_k if k is None else k
        return self._ensure_index().search(query, k=k, filters=filters)

    def chunks_for(self, filters: Filters) -> list:
        """按过滤条件精确取块（计划生成用，§8.2）。"""
        self._ensure_index()
        if self._store is None:
            raise RuntimeError("知识索引未初始化")
        return self._store.filtered(filters)

    # -- 既有契约（tests/test_contracts.py）--------------------------------

    def get(self, entry_id: str) -> dict | None:
        """按 id 查条目；返回 dict(id, exercise_id, title, content, path)。"""
        for md in sorted(self.dir.rglob("*.md")):
            text = md.read_text(encoding="utf-8")
            meta, body = parse_frontmatter(text)
            if meta.get("id") != entry_id:
                continue
            title = next((ln.lstrip("# ").strip() for ln in body.splitlines()
                          if ln.startswith("#")), md.stem)
            return {"id": entry_id,
                    "exercise_id": meta.get("exercise_id"),
                    "title": title, "content": body.strip(), "path": str(md)}
        return None

    def list_exercise_entries(self) -> list[dict]:
        """全部带 exercise_id 映射的条目（catalog ↔ knowledge 映射核对用）。"""
        entries = []
        for md in sorted((self.dir / "exercises").glob("*.md")):
            text = md.read_text(encoding="utf-8")
            meta, _ = parse_frontmatter(text)
            if meta.get("id"):
                entries.append({"id": meta["id"],
                                "exercise_id": meta.get("exercise_id"),
                                "path": str(md)})
        return entries


def _chunk_from_dict(item: dict) -> Chunk:
    """索引 JSON 的 list[dict] → Chunk；缺字段/类型不符抛错由调用方回退。"""
    if not isinstance(item, dict):
        raise TypeError("chunk 项必须是对象")
    return Chunk(
        chunk_id=str(item["chunk_id"]),
        entry_id=str(item["entry_id"]),
        modality=str(item.get("modality") or "text"),
        title=str(item.get("title") or ""),
        heading_path=str(item.get("heading_path") or ""),
        text=str(item["text"]),
        embed_text=str(item.get("embed_text") or item["text"]),
        locator=dict(item.get("locator") or {}),
        tags=tuple(item.get("tags") or ()),
        source=str(item.get("source") or ""),
        content_hash=str(item.get("content_hash") or ""),
        meta=dict(item.get("meta") or {}),
    )
