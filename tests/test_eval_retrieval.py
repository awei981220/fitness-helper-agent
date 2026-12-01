"""检索评测门槛测试（⑥-2）：BM25 recall@3 ≥ 0.70、负样本误召回 ≤ 0.25。

运行方式（项目根目录）：
    python -m unittest tests.test_eval_retrieval -v
"""

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import eval_retrieval


class TestEvalRetrieval(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.queries = eval_retrieval.load_queries(eval_retrieval.DEFAULT_QUERIES)
        cls.result = eval_retrieval.evaluate([ROOT / "knowledge"], cls.queries, k=3)

    def test_query_set_shape(self):
        self.assertEqual(len(self.queries), 30)
        self.assertEqual(sum(1 for q in self.queries if q["expected"]), 26)
        self.assertEqual(sum(1 for q in self.queries if not q["expected"]), 4)
        self.assertEqual(sum(1 for q in self.queries
                             if len(q["expected"]) > 1), 4)

    def test_thresholds(self):
        self.assertGreaterEqual(self.result["recall"], 0.70)
        self.assertLessEqual(self.result["negative_false_rate"], 0.25)
        self.assertGreaterEqual(self.result["mrr"], 0.65)
        # 跨条目查询单独记录全命中率（不设门槛，避免掩盖单条目召回）
        self.assertEqual(self.result["cross_total"], 4)


if __name__ == "__main__":
    unittest.main()
