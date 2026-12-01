"""rag/registry.py —— 白名单注册与装配（知识检索 §3.4）。

只允许注册表内的名字；未知名字启动即失败并列出可用项，绝不按用户输入
动态 import。`build_chunker("auto")` 按文档类型选择实现（⑥-1 只有 heading，
选择到未注册实现时按同一错误口径报错）。
"""

from __future__ import annotations

from rag.chunkers.heading import HeadingChunker
from rag.chunkers.page import PageChunker
from rag.embedders.fake import FakeEmbedder
from rag.embedders.minimax import MiniMaxEmbedder
from rag.errors import UnknownComponentError
from rag.models import Document
from rag.ports import ChunkerPort, ReaderPort
from rag.readers.markdown import MarkdownReader
from rag.readers.pdf import PdfReader
from rag.stores.memory import InMemoryStore

READERS: dict[str, type] = {"markdown": MarkdownReader, "pdf": PdfReader}
CHUNKERS: dict[str, type] = {"heading": HeadingChunker, "page": PageChunker}
ENRICHERS: dict[str, type] = {}
EMBEDDERS: dict[str, type] = {"minimax": MiniMaxEmbedder, "fake": FakeEmbedder}
STORES: dict[str, type] = {"memory": InMemoryStore}


def _lookup(kind: str, table: dict[str, type], name: str) -> type:
    try:
        return table[name]
    except KeyError:
        raise UnknownComponentError(kind, name, list(table)) from None


def build_reader(name: str = "markdown") -> ReaderPort:
    return _lookup("reader", READERS, name)()


def build_chunker(spec: str = "auto", doc: Document | None = None
                  ) -> ChunkerPort:
    name = auto_chunker_name(doc) if spec == "auto" else spec
    return _lookup("chunker", CHUNKERS, name)()


def build_enricher(name: str):
    return _lookup("enricher", ENRICHERS, name)()


def build_embedder(name: str, **kwargs) -> object:
    return _lookup("embedder", EMBEDDERS, name)(**kwargs)


def build_store(name: str = "memory") -> InMemoryStore:
    return _lookup("store", STORES, name)()


def auto_chunker_name(doc: Document | None) -> str:
    """按文档类型选择分块器（设计 §3.4 顺序）。"""
    if doc is None:
        return "heading"
    if doc.provenance.source_type == "pdf":
        return "page"
    if doc.modality in ("audio", "video"):
        return "transcript"
    if doc.modality == "image":
        return "figure"
    return "heading"


def available(kind: str) -> list[str]:
    table = {
        "reader": READERS,
        "chunker": CHUNKERS,
        "enricher": ENRICHERS,
        "embedder": EMBEDDERS,
        "store": STORES,
    }.get(kind)
    if table is None:
        return []
    return sorted(table)
