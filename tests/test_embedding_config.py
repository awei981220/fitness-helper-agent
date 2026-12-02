"""⑥-4/R-⑥4-01：嵌入总开关语义测试。

- EMBEDDING_ENABLED 默认 0：即使存在 AGENT_API_KEY 也不构造嵌入器；
- 显式开启 + 配置齐全：构造嵌入器；
- 开启但缺 key：关闭向量路（不阻塞）；
- EMBEDDING_REQUIRED=1 且不可用：启动失败（生产 fail-closed）。

运行方式（项目根目录）：
    python -m unittest tests.test_embedding_config -v
"""

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent.llm import ScriptedLLM
from api.config import ApiSettings, load_settings
from api.main import create_app
from api.secrets import SecretStore


def _settings(**overrides) -> ApiSettings:
    base = dict(secrets=SecretStore.single("x" * 32),
                embedding_base_url="https://api.example.test/v1",
                embedding_dim=8)
    base.update(overrides)
    return ApiSettings(**base)


class TestEmbeddingConfig(unittest.TestCase):
    def test_disabled_by_default_even_with_agent_key(self):
        with patch.dict(os.environ, {"AGENT_API_KEY": "k"}, clear=False):
            app = create_app(settings=_settings(), llm=ScriptedLLM())
        self.assertIsNone(app.state.embedder)

    def test_enabled_builds_embedder(self):
        with patch.dict(os.environ, {"EMBEDDING_API_KEY": "k"}, clear=False):
            app = create_app(settings=_settings(embedding_enabled=True),
                             llm=ScriptedLLM())
        self.assertIsNotNone(app.state.embedder)

    def test_enabled_wires_retriever_hybrid_space(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"EMBEDDING_API_KEY": "k"},
                           clear=False):
            app = create_app(settings=_settings(
                embedding_enabled=True, rag_index_dir=tmp),
                llm=ScriptedLLM())
        self.assertIs(app.state.retriever.embedder, app.state.embedder)
        self.assertEqual(app.state.retriever.space,
                         f"text:{app.state.embedder.model}")

    def test_injected_fake_embedder_uses_its_space(self):
        from rag.embedders.fake import FakeEmbedder
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {}, clear=True):
            app = create_app(settings=_settings(rag_index_dir=tmp),
                             llm=ScriptedLLM(),
                             embedder=FakeEmbedder(dim=8))
        self.assertEqual(app.state.retriever.space, "text:fake-emb-01")
        self.assertIs(app.state.retriever.embedder, app.state.embedder)

    def test_enabled_without_key_disables_vector_path(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch("api.main.logger") as logger_mock:
            app = create_app(settings=_settings(embedding_enabled=True),
                             llm=ScriptedLLM())
        self.assertIsNone(app.state.embedder)
        self.assertTrue(logger_mock.error.called)

    def test_required_without_embedder_fails_closed(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                create_app(settings=_settings(embedding_enabled=True,
                                              embedding_required=True),
                           llm=ScriptedLLM())

    def test_missing_extra_dir_warns(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch("api.main.logger") as logger_mock:
            app = create_app(
                settings=_settings(knowledge_extra_dirs=("/no/such/dir",)),
                llm=ScriptedLLM())
        self.assertIsNotNone(app.state.retriever)
        self.assertTrue(logger_mock.warning.called)

    def test_rag_defaults_are_wired(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {}, clear=True):
            app = create_app(settings=_settings(rag_index_dir=tmp),
                             llm=ScriptedLLM())
        retriever = app.state.retriever
        self.assertEqual(retriever.top_k, 4)
        self.assertEqual(retriever.min_bm25, 1.0)
        self.assertEqual(retriever.min_cosine, 0.30)
        self.assertEqual(retriever.chunker_spec, "auto")
        self.assertEqual(retriever.store_spec, "memory")

    def test_rag_overrides_are_wired(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {}, clear=True):
            app = create_app(settings=_settings(
                rag_top_k=2, rag_min_bm25=0.0, rag_min_cosine=0.1,
                rag_chunker="heading", rag_index_dir=tmp), llm=ScriptedLLM())
        retriever = app.state.retriever
        self.assertEqual(retriever.top_k, 2)
        self.assertEqual(retriever.min_bm25, 0.0)
        self.assertEqual(retriever.min_cosine, 0.1)
        self.assertEqual(retriever.chunker_spec, "heading")

    def test_load_settings_reads_rag_env(self):
        env = {
            "APP_ENV": "development", "JWT_SECRET": "x" * 32,
            "RAG_TOP_K": "3", "RAG_MIN_BM25": "0.5",
            "RAG_MIN_COSINE": "0.2", "RAG_WARMUP": "1",
            "RAG_READERS": "markdown", "RAG_CHUNKER": "auto",
            "RAG_STORE": "memory", "KNOWLEDGE_INDEX_DIR": "/tmp/index",
        }
        with patch("api.config.load_dotenv"), \
                patch.dict(os.environ, env, clear=True):
            settings = load_settings()
        self.assertEqual(settings.rag_top_k, 3)
        self.assertEqual(settings.rag_min_bm25, 0.5)
        self.assertEqual(settings.rag_min_cosine, 0.2)
        self.assertTrue(settings.rag_warmup)
        self.assertEqual(settings.rag_readers, ("markdown",))
        self.assertEqual(settings.rag_index_dir, "/tmp/index")


if __name__ == "__main__":
    unittest.main()
