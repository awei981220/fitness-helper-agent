"""余弦与 RRF 融合测试（⑥-1）：同分确定性、单路可用、维度校验。

运行方式（项目根目录）：
    python -m unittest tests.test_fusion -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rag.fusion import RRF_K, cosine, rank_cosine, rrf


class TestCosine(unittest.TestCase):
    def test_identical_and_orthogonal(self):
        self.assertAlmostEqual(cosine([1.0, 0.0], [2.0, 0.0]), 1.0)
        self.assertEqual(cosine([1.0, 0.0], [0.0, 1.0]), 0.0)

    def test_zero_vector(self):
        self.assertEqual(cosine([0.0, 0.0], [1.0, 1.0]), 0.0)

    def test_dimension_mismatch(self):
        with self.assertRaises(ValueError):
            cosine([1.0], [1.0, 2.0])

    def test_rank_cosine_order_and_allowed(self):
        vectors = {"a": [1.0, 0.0], "b": [0.0, 1.0]}
        ranked = rank_cosine([1.0, 0.0], vectors, k=5)
        self.assertEqual([key for key, _ in ranked], ["a", "b"])
        only_b = rank_cosine([1.0, 0.0], vectors, k=5, allowed={"b"})
        self.assertEqual([key for key, _ in only_b], ["b"])


class TestRRF(unittest.TestCase):
    def test_constant(self):
        self.assertEqual(RRF_K, 60)
        self.assertAlmostEqual(rrf([["a"]])["a"], 1.0 / 61.0)

    def test_ranks_accumulate(self):
        scores = rrf([["a", "b"], ["b", "a"]])
        self.assertAlmostEqual(scores["a"], 1.0 / 61.0 + 1.0 / 62.0)
        self.assertAlmostEqual(scores["b"], scores["a"])

    def test_single_route(self):
        scores = rrf([["first", "second"]])
        self.assertGreater(scores["first"], scores["second"])

    def test_empty(self):
        self.assertEqual(rrf([]), {})


if __name__ == "__main__":
    unittest.main()
