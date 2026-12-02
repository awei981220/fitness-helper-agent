"""索引构建测试（⑥-2）：index/vectors 文件、meta 版本、BM25-only 分支。

运行方式（项目根目录）：
    python -m unittest tests.test_index_build -v
"""

import json
import os
import shutil
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_index
from knowledge.retriever import KnowledgeRetriever
from rag.embedders.fake import FakeEmbedder


class TestBuildIndex(unittest.TestCase):
    def _tmp(self):
        path = ROOT / "tests" / ("_tmp_index_" + uuid.uuid4().hex)
        path.mkdir()
        self.addCleanup(shutil.rmtree, path, ignore_errors=True)
        return path

    def test_hybrid_build(self):
        out = self._tmp()
        summary = build_index.build_index(
            [ROOT / "tests" / "fixtures" / "rag"], out,
            embedder=FakeEmbedder(dim=8))
        self.assertGreater(summary["chunks"], 0)
        index = json.loads(Path(summary["index"]).read_text(encoding="utf-8"))
        self.assertEqual(len(index["chunks"]), summary["chunks"])
        self.assertEqual(index["space"], "text:fake-emb-01")
        self.assertEqual(index["meta"]["embedder_model"], "fake-emb-01")
        self.assertEqual(index["meta"]["pipeline_version"], "1")
        self.assertEqual(index["meta"]["mode"], "hybrid")
        vectors = json.loads(Path(summary["vectors"]).read_text(encoding="utf-8"))
        self.assertEqual(len(vectors), summary["chunks"])

    def test_bm25_only_build(self):
        out = self._tmp()
        summary = build_index.build_index(
            [ROOT / "tests" / "fixtures" / "rag"], out, embedder=None)
        self.assertEqual(summary["embedding_failed"], 0)
        self.assertFalse(Path(summary["vectors"]).exists())
        index = json.loads(Path(summary["index"]).read_text(encoding="utf-8"))
        self.assertEqual(index["meta"]["mode"], "bm25")
        self.assertIsNone(index["meta"]["embedder"])

    def test_cross_dir_duplicate_chunk_id_fails(self):
        first = self._tmp()
        second = self._tmp()
        body = "---\nid: dup_entry\n---\n# 标题\n\n## 节\n\n内容。\n"
        (first / "a.md").write_text(body, encoding="utf-8")
        (second / "b.md").write_text(body, encoding="utf-8")
        with self.assertRaises(ValueError):
            build_index.build_index([first, second], self._tmp(), embedder=None)


    def test_pdf_source_uses_page_chunker(self):
        source = self._tmp()
        out = self._tmp()
        (source / "pdf_book.md").write_text(
            "---\nid: pdf_book\ntitle: PDF Book\ncategory: exercise\n"
            "tags: [深蹲]\nsource_type: pdf\n---\n"
            "<!-- page: 1 -->\n## 第 1 章 基础\n"
            "正文第一页内容。\n"
            "<!-- page: 2 -->\n正文第二页内容。\n",
            encoding="utf-8")
        summary = build_index.build_index([source], out, embedder=None)
        index = json.loads(Path(summary["index"]).read_text(encoding="utf-8"))
        self.assertIn("page", index["meta"]["chunkers"])
        self.assertTrue(any(chunk["locator"].get("page") == 1
                            for chunk in index["chunks"]))
        self.assertTrue(any("#p1" in chunk["chunk_id"]
                            for chunk in index["chunks"]))
        self.assertTrue(all(chunk["meta"].get("chunker") == "page"
                            for chunk in index["chunks"]))

    def test_retriever_loads_cached_index_and_falls_back(self):
        source = self._tmp()
        out = self._tmp()
        body = ("---\nid: knee_faq\ntitle: 膝盖训练指南\n"
                "category: exercise\ntags: [膝盖]\n---\n"
                "# 膝盖训练指南\n\n## 动作要领\n\n深蹲时膝盖对准脚尖。\n")
        (source / "knee.md").write_text(body, encoding="utf-8")
        build_index.build_index([source], out, embedder=None)
        retriever = KnowledgeRetriever(knowledge_dir=source, index_dir=out,
                                       min_bm25=0.0)
        for path in source.glob("*.md"):
            path.unlink()
        # 源文件删除后仍可检索，证明走的是缓存索引而非重建
        hits = retriever.search("膝盖", k=3)
        self.assertTrue(hits)

        # 索引损坏时回退源文件重建（恢复源文件）
        (source / "knee.md").write_text(body, encoding="utf-8")
        index_path = Path(out) / "index-text_none.json"
        index_path.write_text("not json", encoding="utf-8")
        fallback = KnowledgeRetriever(knowledge_dir=source, index_dir=out,
                                      min_bm25=0.0)
        self.assertTrue(fallback.search("膝盖", k=3))


    def test_retriever_loads_hybrid_vectors(self):
        source = self._tmp()
        out = self._tmp()
        (source / "knee.md").write_text(
            "---\nid: knee_faq\ntitle: 膝盖训练指南\n"
            "category: exercise\ntags: [膝盖]\n---\n"
            "# 膝盖训练指南\n\n## 动作要领\n\n深蹲时膝盖对准脚尖。\n",
            encoding="utf-8")
        build_index.build_index([source], out, embedder=FakeEmbedder(dim=8))
        retriever = KnowledgeRetriever(
            knowledge_dir=source, index_dir=out, min_bm25=0.0,
            embedder=FakeEmbedder(dim=8))
        hits = retriever.search("膝盖", k=3)
        self.assertTrue(hits)
        self.assertEqual(hits[0].components["mode"], "hybrid")

    def test_index_version_mismatch_falls_back(self):
        source = self._tmp()
        out = self._tmp()
        (source / "knee.md").write_text(
            "---\nid: knee_faq\ntitle: 膝盖训练指南\n---\n"
            "# 膝盖训练指南\n\n深蹲时膝盖对准脚尖。\n", encoding="utf-8")
        build_index.build_index([source], out, embedder=None)
        index_path = Path(out) / "index-text_none.json"
        data = json.loads(index_path.read_text(encoding="utf-8"))
        data["meta"]["reader_version"] = "0"
        index_path.write_text(json.dumps(data, ensure_ascii=False),
                              encoding="utf-8")
        retriever = KnowledgeRetriever(knowledge_dir=source, index_dir=out,
                                       min_bm25=0.0)
        with self.assertLogs("knowledge.retriever", level="WARNING") as logs:
            hits = retriever.search("膝盖", k=3)
        self.assertTrue(hits)
        self.assertTrue(any("reader_version" in line
                            for line in logs.output))


if __name__ == "__main__":
    unittest.main()
