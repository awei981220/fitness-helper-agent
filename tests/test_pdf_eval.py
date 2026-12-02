"""⑥-6e：PDF fixture 语料 + 6 条查询的独立评测。

不把 PDF 查询混入主 30 条 golden set；真实书籍部署侧再按 v1.4 §11.1
把 6 条并入主集（总数 36，门槛不变）。

运行方式（项目根目录）：
    python -m unittest tests.test_pdf_eval -v
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import eval_retrieval  # noqa: E402
from rag.query import Retriever  # noqa: E402
from rag.stores.memory import InMemoryStore  # noqa: E402

PDF_CORPUS = ROOT / "tests" / "fixtures" / "pdf_corpus"
PDF_QUERIES = ROOT / "tests" / "fixtures" / "pdf_queries.json"
MAIN_QUERIES = ROOT / "tests" / "fixtures" / "knowledge_queries.json"


class TestPdfEval(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.queries = eval_retrieval.load_queries(PDF_QUERIES)
        cls.result = eval_retrieval.evaluate([PDF_CORPUS], cls.queries, k=3)

    def test_query_set_shape(self):
        self.assertEqual(len(self.queries), 6)
        self.assertEqual(sum(1 for q in self.queries if q["expected"]), 5)
        self.assertEqual(sum(1 for q in self.queries if not q["expected"]), 1)
        self.assertEqual(
            sum(1 for q in self.queries if q["type"] == "图注"), 2)

    def test_thresholds(self):
        self.assertGreaterEqual(self.result["recall"], 0.70)
        self.assertLessEqual(self.result["negative_false_rate"], 0.25)
        self.assertGreaterEqual(self.result["mrr"], 0.65)

    def test_page_locators_survive_eval_chunking(self):
        chunks = eval_retrieval.load_chunks([PDF_CORPUS])
        self.assertTrue(chunks)
        self.assertTrue(all(chunk.meta.get("chunker") == "page"
                            for chunk in chunks))
        self.assertTrue(all(isinstance(chunk.locator.get("page"), int)
                            for chunk in chunks))
        store = InMemoryStore()
        store.build(chunks, {})
        hits = Retriever(store, None, min_bm25=0.0).search("深蹲", k=3)
        self.assertTrue(hits)
        self.assertTrue(any(hit.chunk.locator.get("page") for hit in hits))

    def test_main_golden_set_unchanged(self):
        main = eval_retrieval.load_queries(MAIN_QUERIES)
        self.assertEqual(len(main), 30)
        self.assertFalse(any(str(item.get("id", "")).startswith("pdf_")
                             for item in main))


if __name__ == "__main__":
    unittest.main()
