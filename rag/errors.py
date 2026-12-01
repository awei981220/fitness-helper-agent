"""rag/errors.py —— 类型化异常。

调用方（摄取脚本/Agent/记忆召回）按异常类型决定降级：
- 嵌入失败 → 纯 BM25；
- 未知组件 → 启动失败并列出可用名字；
- 单个来源读取失败 → 该来源不入索引，继续其他来源。
"""

from __future__ import annotations


class RagError(Exception):
    """rag 包内所有可预期错误的基类。"""


class ReaderError(RagError):
    """读取器无法把文件解析为 Document。"""


class SkipSourceError(RagError):
    """来源按规则跳过（`_` 前缀、`_pending/`、模板等），不是失败。"""


class ChunkingError(RagError):
    """分块参数或输出不满足契约（如 max_chars 非法）。"""


class UnknownComponentError(RagError, ValueError):
    """注册表白名单中没有该名字。"""

    def __init__(self, kind: str, name: str, available: list[str]) -> None:
        self.kind = kind
        self.name = name
        self.available = sorted(available)
        super().__init__(
            f"未知 {kind} 组件：{name!r}；可用：{', '.join(self.available) or '（无）'}"
        )


class EmbeddingError(RagError):
    """嵌入调用失败（网络/超时/协议错误），调用方应降级纯 BM25。"""


class EmbeddingDimensionError(EmbeddingError):
    """返回维度与配置不符；不得落库错维度向量。"""


class IngestError(RagError):
    """摄取流水线级错误。"""


class StoreError(RagError):
    """索引构建或查询参数错误。"""
