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
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent.llm import ScriptedLLM
from api.config import ApiSettings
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


if __name__ == "__main__":
    unittest.main()
