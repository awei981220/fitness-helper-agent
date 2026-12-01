"""BM25 单元测试（⑥-1）：字段权重、参数、同分稳定与过滤。

运行方式（项目根目录）：
    python -m unittest tests.test_bm25 -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rag.bm25 import BM25_B, BM25_K1, FIELD_WEIGHTS, BM25Index


class TestBM25(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(BM25_K1, 1.2)
        self.assertEqual(BM25_B, 0.75)
        self.assertEqual(FIELD_WEIGHTS["title"], 3.0)
        self.assertEqual(FIELD_WEIGHTS["tags"], 2.0)
        self.assertEqual(FIELD_WEIGHTS["heading_path"], 2.0)
        self.assertEqual(FIELD_WEIGHTS["text"], 1.0)

    def test_title_weight_beats_text(self):
        index = BM25Index([
            ("title_doc", {"title": "深蹲", "text": ""}),
            ("text_doc", {"title": "", "text": "深蹲"}),
        ])
        ranked = index.search("深蹲")
        self.assertEqual([key for key, _ in ranked], ["title_doc", "text_doc"])

    def test_unrelated_query_is_empty(self):
        index = BM25Index([("a", {"text": "深蹲"})])
        self.assertEqual(index.search("完全无关的词汇"), [])

    def test_zero_score_dropped(self):
        index = BM25Index([("a", {"text": "深蹲"}), ("b", {"text": "硬拉"})])
        ranked = index.search("深蹲 卧推")
        self.assertEqual([key for key, _ in ranked], ["a"])

    def test_tie_breaks_by_key(self):
        docs = [("b", {"text": "深蹲"}), ("a", {"text": "深蹲"})]
        ranked = BM25Index(docs).search("深蹲")
        self.assertEqual([key for key, _ in ranked], ["a", "b"])
        self.assertAlmostEqual(ranked[0][1], ranked[1][1])

    def test_k_limit_and_allowed(self):
        index = BM25Index([
            ("a", {"text": "深蹲"}),
            ("b", {"text": "深蹲"}),
        ])
        self.assertEqual(len(index.search("深蹲", k=1)), 1)
        only_b = index.search("深蹲", allowed={"b"})
        self.assertEqual([key for key, _ in only_b], ["b"])

    def test_empty_query_and_empty_index(self):
        self.assertEqual(BM25Index([]).search("深蹲"), [])
        self.assertEqual(BM25Index([("a", {"text": "深蹲"})]).search(""), [])


if __name__ == "__main__":
    unittest.main()
