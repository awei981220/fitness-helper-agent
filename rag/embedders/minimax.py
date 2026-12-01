"""rag/embedders/minimax.py —— MiniMax embo-01 适配器（知识检索 §6.1）。

协议（非 OpenAI 信封）：
- ``POST {base}/embeddings``，body ``{"model": ..., "type": "db"|"query", "texts": [...]}``；
- 响应 ``{"vectors": [[...]], "base_resp": {"status_code": 0, ...}}``；
- ``base_resp.status_code != 0`` 视为失败；按 `EMBEDDING_BATCH` 分批；
- 维度不符抛 `EmbeddingDimensionError`，不得落库错维度向量。

本文件是 `rag/` 中唯一允许 import `httpx` 的位置（依赖铁律）。
"""

from __future__ import annotations

from typing import Literal

import httpx

from rag.errors import EmbeddingDimensionError, EmbeddingError
from rag.ports import EMBEDDING_BATCH

DEFAULT_MODEL = "embo-01"
DEFAULT_DIM = 1536
DEFAULT_TIMEOUT_SECONDS = 3.0


class MiniMaxEmbedder:
    """同步嵌入客户端；构造时注入 base_url / api_key（不读环境变量）。"""

    name = "minimax"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = DEFAULT_MODEL,
        dim: int = DEFAULT_DIM,
        group_id: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        client: httpx.Client | None = None,
    ) -> None:
        if not base_url:
            raise ValueError("base_url 不能为空")
        if not api_key:
            raise ValueError("api_key 不能为空")
        if dim <= 0:
            raise ValueError("dim 必须为正整数")
        self.model = model
        self.dim = dim
        self.space = f"text:{model}"
        self._url = base_url.rstrip("/") + "/embeddings"
        self._api_key = api_key
        self._group_id = group_id or None
        self._timeout = timeout
        self._client = client

    def embed(self, texts: list[str], *,
              kind: Literal["db", "query"]) -> list[list[float]]:
        if kind not in ("db", "query"):
            raise ValueError(f"kind 只能是 db/query：{kind!r}")
        if not texts:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(texts), EMBEDDING_BATCH):
            batch = list(texts[start:start + EMBEDDING_BATCH])
            vectors.extend(self._embed_batch(batch, kind))
        return vectors

    def _embed_batch(self, batch: list[str], kind: str) -> list[list[float]]:
        payload = {"model": self.model, "type": kind, "texts": batch}
        params = {"GroupId": self._group_id} if self._group_id else None
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        owns_client = self._client is None
        try:
            client = self._client or httpx.Client(timeout=self._timeout)
        except (httpx.InvalidURL, httpx.HTTPError, ValueError, TypeError) as exc:
            # R-⑥1-03：NO_PROXY 含 "[::1]" 等写法时 httpx.Client 构造即抛
            # InvalidURL（不是 HTTPError），必须映射为可降级的 EmbeddingError。
            raise EmbeddingError(
                f"嵌入客户端初始化失败：{type(exc).__name__}") from exc
        try:
            try:
                response = client.post(self._url, json=payload, params=params,
                                       headers=headers)
            except (httpx.TimeoutException, httpx.InvalidURL) as exc:
                raise EmbeddingError(f"嵌入请求失败：{type(exc).__name__}") from exc
            except httpx.HTTPError as exc:
                raise EmbeddingError(f"嵌入请求失败：{type(exc).__name__}") from exc
            if response.status_code >= 400:
                raise EmbeddingError(f"嵌入服务 HTTP {response.status_code}")
            try:
                data = response.json()
            except ValueError as exc:
                raise EmbeddingError("嵌入响应不是合法 JSON") from exc
            if not isinstance(data, dict):
                raise EmbeddingError("嵌入响应不是 JSON 对象")
        finally:
            if owns_client:
                client.close()

        base_resp = data.get("base_resp")
        if not isinstance(base_resp, dict):
            raise EmbeddingError("嵌入响应缺少 base_resp")
        try:
            status_code = int(base_resp.get("status_code", 0))
        except (TypeError, ValueError):
            status_code = -1
        if status_code != 0:
            message = base_resp.get("status_msg", "")
            raise EmbeddingError(f"嵌入服务错误 {status_code}：{message}")

        vectors = data.get("vectors")
        if not isinstance(vectors, list) or len(vectors) != len(batch):
            raise EmbeddingError("嵌入响应 vectors 数量与输入不一致")
        result: list[list[float]] = []
        for vector in vectors:
            if not isinstance(vector, (list, tuple)) or len(vector) != self.dim:
                actual = len(vector) if isinstance(vector, (list, tuple)) else "?"
                raise EmbeddingDimensionError(
                    f"嵌入维度不符：期望 {self.dim}，实际 {actual}")
            result.append([float(value) for value in vector])
        return result
