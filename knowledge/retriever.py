"""knowledge/retriever.py —— 知识库门面（⑥-2/⑥-3：委托 rag）。

- `get(entry_id)` / `list_exercise_entries()`：既有契约测试导入路径不变；
- `search(query, k=4, filters=...)`：委托 `rag.query.Retriever`（BM25 基线，
  嵌入器由上层注入时可在未来切换混合检索）；
- `chunks_for(filters)`：按 entry_id/exercise_id 精确取块，供计划生成
  按动作取材（§8.2，不做语义检索）。

索引惰性构建（首次查询/取块时）：知识语料仅 15 条，构建成本可忽略；
生产部署仍应使用 `scripts/build_index.py` 的缓存索引（⑥-2 产物）。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from rag.chunkers.heading import HeadingChunker
from rag.errors import SkipSourceError
from rag.ingest import iter_markdown_files
from rag.ports import Filters
from rag.query import Retriever
from rag.readers.markdown import MarkdownReader, parse_frontmatter
from rag.stores.memory import InMemoryStore

logger = logging.getLogger(__name__)

DEFAULT_KNOWLEDGE_DIR = Path(__file__).resolve().parent


class KnowledgeRetriever:
    """知识库薄门面：按 id 取条目 + 在线检索 + 精确取块。"""

    def __init__(self, knowledge_dir: str | os.PathLike | None = None,
                 *, extra_dirs: list[str | os.PathLike] | None = None) -> None:
        self.dir = Path(knowledge_dir) if knowledge_dir else DEFAULT_KNOWLEDGE_DIR
        self.extra_dirs = [Path(item) for item in (extra_dirs or [])]
        self._store: InMemoryStore | None = None
        self._retriever: Retriever | None = None

    def _ensure_index(self) -> Retriever:
        if self._retriever is not None:
            return self._retriever
        reader = MarkdownReader()
        chunker = HeadingChunker()
        chunks = []
        for root in [self.dir, *self.extra_dirs]:
            for path in iter_markdown_files(root):
                try:
                    doc = reader.read(path, entry_id=path.stem,
                                      meta={"root": str(root)})
                except SkipSourceError:
                    continue
                chunks.extend(chunker.chunk(doc))
        store = InMemoryStore()
        store.build(chunks, {})
        self._store = store
        self._retriever = Retriever(store, None)
        logger.info("知识索引已构建：%d 块（%s）", len(chunks), self.dir)
        return self._retriever

    def search(self, query: str, *, k: int = 4,
               filters: Filters | None = None) -> list:
        """在线检索（BM25）；返回 `rag.models.ScoredChunk` 列表。"""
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
