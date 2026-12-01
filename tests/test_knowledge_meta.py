"""知识条目 frontmatter 规范测试（⑥-2，知识检索 §2.2）。

校验全部条目（不含 `_模板.md`/`_pending/`）：
- 必填字段、枚举、id 唯一；
- exercise 条目 exercise_id 与 id 对齐；
- source 能在 `knowledge/SOURCES.md` 找到登记；
- nutrition/FAQ 使用设计文档 §2.3 指定的 id。
"""

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from rag.chunkers.heading import HeadingChunker
from rag.errors import SkipSourceError
from rag.ingest import ingest_paths, iter_markdown_files
from rag.readers.markdown import MarkdownReader, is_skipped, parse_frontmatter
from rag.stores.memory import InMemoryStore

KNOWLEDGE = ROOT / "knowledge"
SOURCES = (KNOWLEDGE / "SOURCES.md").read_text(encoding="utf-8")
REQUIRED = ("id", "title", "category", "tags", "aliases", "source",
            "confidence", "updated_at")
CATEGORIES = {"exercise", "nutrition", "faq"}
CONFIDENCE = {"high", "medium", "low"}
DESIGNED_IDS = {
    "protein_intake", "meal_timing", "fat_loss_plateau", "supplement_evidence",
    "fasting_training", "post_workout_protein",
}


def _entries():
    entries = []
    for path in sorted(KNOWLEDGE.rglob("*.md")):
        if path.name == "SOURCES.md" or is_skipped(path):
            continue
        meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
        entries.append((path, meta))
    return entries


class TestKnowledgeMeta(unittest.TestCase):
    def setUp(self):
        self.entries = _entries()

    def test_required_fields(self):
        self.assertEqual(len(self.entries), 15)
        for path, meta in self.entries:
            for key in REQUIRED:
                self.assertIn(key, meta, f"{path.name} 缺 {key}")
            self.assertTrue(meta["tags"], f"{path.name} tags 为空")
            self.assertIsInstance(meta["tags"], tuple, f"{path.name} tags 非列表")

    def test_enums_and_dates(self):
        for path, meta in self.entries:
            self.assertIn(meta["category"], CATEGORIES, path.name)
            self.assertIn(meta["confidence"], CONFIDENCE, path.name)
            self.assertRegex(meta["updated_at"], r"^\d{4}-\d{2}-\d{2}$")

    def test_ids_unique(self):
        ids = [meta["id"] for _, meta in self.entries]
        self.assertEqual(len(ids), len(set(ids)))

    def test_exercise_mapping(self):
        for path, meta in self.entries:
            if meta["category"] != "exercise":
                continue
            self.assertEqual(meta["exercise_id"], meta["id"], path.name)

    def test_designed_nutrition_faq_ids(self):
        ids = {meta["id"] for _, meta in self.entries}
        self.assertTrue(DESIGNED_IDS.issubset(ids),
                        f"缺设计 id：{DESIGNED_IDS - ids}")

    def test_sources_registered(self):
        for path, meta in self.entries:
            if meta["category"] == "exercise":
                self.assertIn("NSCA", SOURCES, path.name)
            else:
                self.assertIn(meta["title"], SOURCES, path.name)

    def test_sources_md_not_indexed(self):
        # R-⑥2-01：来源总账不是知识条目，无 frontmatter id，必须跳过。
        with self.assertRaises(SkipSourceError):
            MarkdownReader().read(KNOWLEDGE / "SOURCES.md",
                                  entry_id="SOURCES", meta={})
        store = InMemoryStore()
        ingest_paths(iter_markdown_files(KNOWLEDGE), reader=MarkdownReader(),
                     chunker=HeadingChunker(), store=store, root=KNOWLEDGE)
        self.assertNotIn("SOURCES", {chunk.entry_id for chunk in store.chunks})


if __name__ == "__main__":
    unittest.main()
