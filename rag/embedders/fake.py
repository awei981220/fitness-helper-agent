"""rag/embedders/fake.py —— 确定性假嵌入（测试/离线，不联网）。

token 的 sha256 前缀决定维度下标与符号，再做单位化；同一文本多次调用
向量完全一致，只用于验证机制，不承载语义质量。
"""

from __future__ import annotations

import hashlib
import math
from typing import Literal

from rag.text import tokenize

DEFAULT_FAKE_DIM = 64


class FakeEmbedder:
    name = "fake"
    model = "fake-emb-01"

    def __init__(self, dim: int = DEFAULT_FAKE_DIM) -> None:
        if dim <= 0:
            raise ValueError("dim 必须为正整数")
        self.dim = dim
        self.space = f"text:{self.model}"

    def embed(self, texts: list[str], *,
              kind: Literal["db", "query"]) -> list[list[float]]:
        if kind not in ("db", "query"):
            raise ValueError(f"kind 只能是 db/query：{kind!r}")
        return [self._vector(text) for text in texts]

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * self.dim
        tokens = tokenize(text) or [text]
        for token in tokens:
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            index = int.from_bytes(digest[:4], "big") % self.dim
            vector[index] += 1.0 if digest[4] & 1 else -1.0
        norm = math.sqrt(sum(value * value for value in vector))
        if norm == 0.0:
            vector[0] = 1.0
            return vector
        return [value / norm for value in vector]
