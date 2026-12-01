"""⑥-4 记忆混合召回与向量生命周期测试。

覆盖：
- 懒回填：首次 recall 为 active 条目写 memory_embeddings；
- 向量路：BM25 无词面命中时仍可由余弦召回（RRF 融合）；
- 降级：嵌入失败回退纯 BM25，不抛错；
- 作废/墓碑与向量同事务清理；
- confidence <0.5 在打分前过滤。

运行方式（项目根目录）：
    python -m unittest tests.test_memory_hybrid -v
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from memory.embeddings import encode_vector
from memory.manager import MemoryManager
from storage import repository as repo
from storage.engine import init_db
from rag.errors import EmbeddingError
from _support import reset_engine


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self._old_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = f"sqlite:///{self.tmp.name}"
        reset_engine()
        init_db()
        self.uid = repo.create_user("alice", "h")

    def tearDown(self):
        reset_engine()
        if self._old_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = self._old_url
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.tmp.name + suffix)
            except OSError:
                pass


class _KeywordEmbedder:
    """膝关节类文本 → [1,0]；燕麦 → [0,1]；其余零向量。"""

    name = "keyword"
    model = "keyword-1"
    dim = 2
    space = "text:keyword-1"

    def embed(self, texts, *, kind):
        return [self._vector(text) for text in texts]

    @staticmethod
    def _vector(text: str) -> list[float]:
        if "膝" in text or "伤" in text:
            return [1.0, 0.0]
        if "燕麦" in text:
            return [0.0, 1.0]
        return [0.0, 0.0]


class _BrokenEmbedder(_KeywordEmbedder):
    def embed(self, texts, *, kind):
        raise EmbeddingError("模拟失败")


class TestHybridRecall(_Base):
    def test_lazy_backfill_and_vector_recall(self):
        entry_id = repo.add_memory_entry(
            self.uid, kind="fact", content="左膝有旧伤，深蹲要退阶")
        manager = MemoryManager(embedder=_KeywordEmbedder())
        hits = manager.recall(self.uid, "膝关节", allow_embeddings=True)
        self.assertTrue(hits)
        self.assertEqual(hits[0].entry_id, entry_id)
        self.assertEqual(hits[0].components["mode"], "hybrid")
        self.assertEqual(hits[0].components["bm25"], 0.0)
        self.assertGreaterEqual(hits[0].components["cosine"], 0.30)
        rows = repo.get_memory_embeddings(
            self.uid, [entry_id], model="keyword-1", dim=2)
        self.assertIn(entry_id, rows)

    def test_embedding_failure_degrades_to_bm25(self):
        repo.add_memory_entry(self.uid, kind="fact", content="左膝有旧伤")
        manager = MemoryManager(embedder=_BrokenEmbedder())
        hits = manager.recall(self.uid, "旧伤", allow_embeddings=True)
        self.assertTrue(hits)
        self.assertEqual(hits[0].components["mode"], "bm25")

    def test_supersede_deletes_vector(self):
        old_id = repo.add_memory_entry(self.uid, kind="fact", content="旧结论")
        repo.save_memory_embedding(old_id, "keyword-1", 2,
                                   encode_vector([1.0, 0.0]))
        repo.supersede_memory(self.uid, old_id, "新结论")
        self.assertEqual(
            repo.get_memory_embeddings(self.uid, [old_id]), {})

    def test_delete_deletes_vector(self):
        entry_id = repo.add_memory_entry(self.uid, kind="fact", content="待删除")
        repo.save_memory_embedding(entry_id, "keyword-1", 2,
                                   encode_vector([1.0, 0.0]))
        repo.delete_memory(self.uid, entry_id)
        self.assertEqual(
            repo.get_memory_embeddings(self.uid, [entry_id]), {})

    def test_confidence_filter_before_scoring(self):
        repo.add_memory_entry(self.uid, kind="fact", content="左膝旧伤",
                              confidence=0.4)
        manager = MemoryManager(embedder=_KeywordEmbedder())
        self.assertEqual(
            manager.recall(self.uid, "膝", allow_embeddings=True), [])

    def test_backfill_consent_gate(self):
        from api.privacy import PRIVACY_POLICY_VERSION
        from maintenance.embeddings import backfill_memory_embeddings
        repo.record_consent(self.uid, PRIVACY_POLICY_VERSION)
        repo.add_memory_entry(self.uid, kind="fact", content="左膝旧伤")
        bob = repo.create_user("bob", "h")
        repo.record_consent(bob, "1.1")
        bob_entry = repo.add_memory_entry(bob, kind="fact", content="右肩旧伤")
        result = backfill_memory_embeddings(
            embedder=_KeywordEmbedder(), factory=None)
        self.assertEqual(result["embedded"], 1)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(
            repo.get_memory_embeddings(bob, [bob_entry]), {})

    def test_backfill_single_user_failure_isolated(self):
        """⑥-5（R-⑥4 观察项 2）：单用户异常不中断整轮回填。"""
        from unittest import mock

        from api.privacy import PRIVACY_POLICY_VERSION
        from maintenance.embeddings import backfill_memory_embeddings
        repo.record_consent(self.uid, PRIVACY_POLICY_VERSION)
        alice_entry = repo.add_memory_entry(
            self.uid, kind="fact", content="左膝旧伤")
        bob = repo.create_user("bob", "h")
        repo.record_consent(bob, PRIVACY_POLICY_VERSION)
        bob_entry = repo.add_memory_entry(bob, kind="fact", content="右肩旧伤")

        real_list = repo.list_memory_entries

        def flaky(user_id, *args, **kwargs):
            if user_id == self.uid:
                raise RuntimeError("模拟单用户仓储故障")
            return real_list(user_id, *args, **kwargs)

        with mock.patch.object(repo, "list_memory_entries",
                               side_effect=flaky):
            result = backfill_memory_embeddings(
                embedder=_KeywordEmbedder(), factory=None)
        self.assertEqual(result["errors"], 1)
        self.assertEqual(result["embedded"], 1)
        self.assertEqual(
            repo.get_memory_embeddings(self.uid, [alice_entry]), {})
        self.assertIn(bob_entry, repo.get_memory_embeddings(
            bob, [bob_entry], model="keyword-1", dim=2))


if __name__ == "__main__":
    unittest.main()
