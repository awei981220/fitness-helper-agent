"""rag/embedders —— 向量化实现（minimax 生产 / fake 测试）。"""

from __future__ import annotations

from rag.embedders.fake import FakeEmbedder
from rag.embedders.minimax import MiniMaxEmbedder

__all__ = ["FakeEmbedder", "MiniMaxEmbedder"]
