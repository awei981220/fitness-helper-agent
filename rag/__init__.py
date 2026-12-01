"""rag —— 检索增强核心（纯 Python，五端口解耦）。

本包只依赖标准库与注入的外部客户端：
- `httpx` 仅允许出现在 `rag/embedders/`；
- 禁止 import `storage/`、`agent/`、`api/`、`knowledge/`、`memory/`；
- 不读取环境变量，配置由调用方解析后注入。

⑥-1 交付：模型/五端口/注册表/摄取/查询 + 分词/BM25/融合、
Markdown 读取与标题分块、MiniMax/Fake 嵌入、内存索引。
PDF/页界分块/向量缓存/同义词表按里程碑留给 ⑥-2、⑥-6。
"""

from __future__ import annotations

__version__ = "0.1.0"

from rag.models import Block, Chunk, Document, Modality, Provenance, ScoredChunk
from rag.ports import (
    EMBEDDING_BATCH,
    ChunkerPort,
    EmbedderPort,
    EnricherPort,
    Filters,
    ReaderPort,
    StorePort,
)

__all__ = [
    "Block",
    "Chunk",
    "Document",
    "Modality",
    "Provenance",
    "ScoredChunk",
    "EMBEDDING_BATCH",
    "ChunkerPort",
    "EmbedderPort",
    "EnricherPort",
    "Filters",
    "ReaderPort",
    "StorePort",
]
