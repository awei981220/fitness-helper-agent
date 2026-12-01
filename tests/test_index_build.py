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


if __name__ == "__main__":
    unittest.main()
