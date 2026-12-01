"""rag/models.py —— 检索数据模型（知识检索设计文档 §3.2）。

所有类型均为纯数据结构，不依赖存储/编排层。`Chunk` 是摄取与在线查询的
唯一交换格式：读取器/分块器产出它，索引/融合/Agent 只消费它。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

# 文本投影统一的模态枚举；⑥-1 只产生 text。
Modality = Literal["text", "image", "audio", "video", "table"]

BlockKind = Literal["heading", "paragraph", "table", "figure", "caption", "transcript"]


@dataclass(frozen=True)
class Provenance:
    """来源与可追溯信息（仓库相对路径，不暴露绝对路径）。"""

    entry_id: str
    source_type: str        # markdown | pdf | image | audio | video
    source_path: str        # 仓库相对路径
    source_sha256: str
    license: str
    updated_at: str


@dataclass
class Block:
    """文档块：heading/paragraph/table/...，locator 供引用定位。"""

    kind: BlockKind
    text: str
    level: int = 0
    locator: dict = field(default_factory=dict)
    meta: dict = field(default_factory=dict)


@dataclass
class Document:
    """读取器输出：有序 blocks + 来源。"""

    entry_id: str
    title: str
    modality: Modality
    blocks: list[Block]
    provenance: Provenance
    meta: dict = field(default_factory=dict)


@dataclass
class Chunk:
    """检索最小单元：text 供展示/引用，embed_text 供向量化。"""

    chunk_id: str
    entry_id: str
    modality: Modality
    title: str
    heading_path: str
    text: str
    embed_text: str
    locator: dict
    tags: tuple[str, ...]
    source: str
    content_hash: str
    meta: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.chunk_id:
            raise ValueError("chunk_id 不能为空")
        if not self.text or not self.text.strip():
            raise ValueError("chunk.text 不能为空")
        if isinstance(self.tags, list):
            self.tags = tuple(self.tags)


@dataclass
class ScoredChunk:
    """带分与可解释分项的命中。"""

    chunk: Chunk
    score: float
    components: dict = field(default_factory=dict)
