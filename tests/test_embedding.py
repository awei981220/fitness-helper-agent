"""嵌入适配器测试（⑥-1）：Fake 确定性、MiniMax wire shape、错误与维度。

全部用 `httpx.MockTransport`，不联网；不依赖真实密钥。

运行方式（项目根目录）：
    python -m unittest tests.test_embedding -v
"""

import json
import os
import sys
import unittest
from unittest import mock

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rag.embedders.fake import FakeEmbedder
from rag.embedders.minimax import MiniMaxEmbedder
from rag.errors import EmbeddingDimensionError, EmbeddingError
from rag.ports import EMBEDDING_BATCH


def _embedder(handler, **kwargs):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return MiniMaxEmbedder(base_url="https://api.test/v1", api_key="secret-key",
                           dim=4, client=client, **kwargs)


class TestFakeEmbedder(unittest.TestCase):
    def test_deterministic_and_unit(self):
        embedder = FakeEmbedder(dim=16)
        first = embedder.embed(["深蹲"], kind="db")[0]
        second = embedder.embed(["深蹲"], kind="query")[0]
        self.assertEqual(first, second)
        self.assertEqual(len(first), 16)
        self.assertAlmostEqual(sum(value * value for value in first), 1.0, places=6)

    def test_empty_and_invalid_kind(self):
        embedder = FakeEmbedder(dim=8)
        self.assertEqual(embedder.embed([], kind="db"), [])
        with self.assertRaises(ValueError):
            embedder.embed(["x"], kind="bad")


class TestMiniMaxEmbedder(unittest.TestCase):
    def test_wire_shape(self):
        captured = {}

        def handler(request):
            captured["url"] = str(request.url)
            captured["headers"] = dict(request.headers)
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={
                "vectors": [[0.5, 0.5, 0.0, 0.0]],
                "base_resp": {"status_code": 0},
            })

        embedder = _embedder(handler, group_id="group-1")
        vectors = embedder.embed(["深蹲"], kind="query")
        self.assertEqual(vectors, [[0.5, 0.5, 0.0, 0.0]])
        self.assertEqual(captured["url"], "https://api.test/v1/embeddings?GroupId=group-1")
        self.assertEqual(captured["body"]["model"], "embo-01")
        self.assertEqual(captured["body"]["type"], "query")
        self.assertEqual(captured["body"]["texts"], ["深蹲"])
        self.assertEqual(captured["headers"]["authorization"], "Bearer secret-key")

    def test_batching(self):
        sizes = []

        def handler(request):
            body = json.loads(request.content)
            sizes.append(len(body["texts"]))
            return httpx.Response(200, json={
                "vectors": [[0.1, 0.1, 0.1, 0.1] for _ in body["texts"]],
                "base_resp": {"status_code": 0},
            })

        texts = [f"文本{i}" for i in range(EMBEDDING_BATCH + 1)]
        vectors = _embedder(handler).embed(texts, kind="db")
        self.assertEqual(len(vectors), EMBEDDING_BATCH + 1)
        self.assertEqual(sizes, [EMBEDDING_BATCH, 1])

    def test_base_resp_error(self):
        def handler(request):
            return httpx.Response(200, json={
                "vectors": [],
                "base_resp": {"status_code": 1004, "status_msg": "invalid api key"},
            })

        with self.assertRaises(EmbeddingError) as ctx:
            _embedder(handler).embed(["x"], kind="db")
        self.assertIn("1004", str(ctx.exception))
        self.assertNotIn("secret-key", str(ctx.exception))

    def test_dimension_mismatch(self):
        def handler(request):
            return httpx.Response(200, json={
                "vectors": [[0.1, 0.2]],
                "base_resp": {"status_code": 0},
            })

        with self.assertRaises(EmbeddingDimensionError):
            _embedder(handler).embed(["x"], kind="db")

    def test_missing_base_resp(self):
        def handler(request):
            return httpx.Response(200, json={"vectors": [[0.1, 0.1, 0.1, 0.1]]})

        with self.assertRaises(EmbeddingError):
            _embedder(handler).embed(["x"], kind="db")

    def test_defaults(self):
        embedder = MiniMaxEmbedder(base_url="https://api.test/v1", api_key="k")
        self.assertEqual(embedder.model, "embo-01")
        self.assertEqual(embedder.dim, 1536)
        self.assertEqual(embedder.space, "text:embo-01")
        self.assertEqual(embedder._timeout, 3.0)

    def test_client_construction_error_maps(self):
        # R-⑥1-03：NO_PROXY 含 "[::1]" 时 httpx.Client 构造抛 InvalidURL，
        # 必须映射为 EmbeddingError，供调用方降级。
        with mock.patch("rag.embedders.minimax.httpx.Client",
                        side_effect=httpx.InvalidURL("Invalid port: ':1]'")):
            embedder = MiniMaxEmbedder(base_url="https://api.test/v1",
                                       api_key="secret", dim=4)
            with self.assertRaises(EmbeddingError) as ctx:
                embedder.embed(["x"], kind="db")
        self.assertNotIn("secret", str(ctx.exception))

    def test_timeout(self):
        def handler(request):
            raise httpx.ReadTimeout("timeout", request=request)

        with self.assertRaises(EmbeddingError):
            _embedder(handler).embed(["x"], kind="db")

    def test_http_error(self):
        def handler(request):
            return httpx.Response(500, text="boom")

        with self.assertRaises(EmbeddingError) as ctx:
            _embedder(handler).embed(["x"], kind="db")
        self.assertIn("500", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
