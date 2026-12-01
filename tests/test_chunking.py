"""标题分块测试（⑥-1）：硬边界、长度上限、chunk_id 规则与合并。

运行方式（项目根目录）：
    python -m unittest tests.test_chunking -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rag.chunkers.heading import HeadingChunker
from rag.errors import ChunkingError
from rag.models import Block, Document, Provenance
from rag.stores.memory import InMemoryStore


def _doc(blocks, *, title="测试标题", entry_id="entry", tags=("深蹲",)):
    return Document(
        entry_id=entry_id,
        title=title,
        modality="text",
        blocks=blocks,
        provenance=Provenance(entry_id, "markdown", f"{entry_id}.md", "0" * 64, "", ""),
        meta={"tags": tags, "category": "exercise", "exercise_id": "barbell_squat"},
    )


def _h(text, level):
    return Block("heading", text, level=level, locator={"heading": text})


def _p(text):
    return Block("paragraph", text, locator={"heading": ""})


class TestHeadingChunker(unittest.TestCase):
    def test_h2_boundaries(self):
        doc = _doc([
            _h("测试标题", 1),
            _h("动作要领", 2), _p("下蹲时膝盖对准脚尖，背部保持中立。"),
            _h("安全提示", 2), _p("有伤病者先确认无痛范围。"),
        ])
        chunks = HeadingChunker().chunk(doc)
        self.assertEqual([c.chunk_id for c in chunks], ["entry#动作要领", "entry#安全提示"])
        self.assertNotIn("安全提示", chunks[0].text)
        self.assertNotIn("动作要领", chunks[1].text)
        self.assertEqual(chunks[0].locator["heading"], "动作要领")
        self.assertEqual(chunks[0].tags, ("深蹲",))
        self.assertEqual(chunks[0].meta["exercise_id"], "barbell_squat")

    def test_h3_stays_in_section(self):
        doc = _doc([
            _h("测试标题", 1),
            _h("动作要领", 2), _h("站位", 3), _p("双脚与肩同宽。"),
        ])
        text = HeadingChunker().chunk(doc)[0].text
        self.assertIn("站位", text)
        self.assertIn("双脚与肩同宽", text)

    def test_max_chars_and_suffix(self):
        long_text = "。".join(["这是用于测试分块的句子" * 3] * 20)
        doc = _doc([_h("测试标题", 1), _h("长文", 2), _p(long_text)])
        chunks = HeadingChunker().chunk(doc, max_chars=200)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk.text), 200)
        self.assertEqual(chunks[0].chunk_id, "entry#长文")
        self.assertEqual(chunks[1].chunk_id, "entry#长文-2")

    def test_no_h2_paragraph_ids(self):
        paragraphs = [_p("甲" * 100), _p("乙" * 100), _p("丙" * 100)]
        doc = _doc([_h("测试标题", 1)] + paragraphs)
        chunks = HeadingChunker().chunk(doc, max_chars=120)
        self.assertEqual([c.chunk_id for c in chunks],
                         ["entry#p1", "entry#p2", "entry#p3"])

    def test_small_paragraphs_merge(self):
        doc = _doc([_h("测试标题", 1), _p("甲" * 30), _p("乙" * 30)])
        chunks = HeadingChunker().chunk(doc, max_chars=120)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].chunk_id, "entry#p1")

    def test_table_text_kept(self):
        doc = _doc([
            _h("测试标题", 1),
            _h("常见错误", 2),
            Block("table", "| 错误 | 风险 |\n|---|---|\n| 膝盖内扣 | 剪切力 |", locator={}),
        ])
        self.assertIn("膝盖内扣", HeadingChunker().chunk(doc)[0].text)

    def test_stable_ids(self):
        doc = _doc([_h("测试标题", 1), _h("动作要领", 2), _p("保持背部中立。")])
        first = [c.chunk_id for c in HeadingChunker().chunk(doc)]
        second = [c.chunk_id for c in HeadingChunker().chunk(doc)]
        self.assertEqual(first, second)

    def test_empty_document(self):
        doc = _doc([_h("测试标题", 1)])
        self.assertEqual(HeadingChunker().chunk(doc), [])

    def test_tail_rebalanced_above_min(self):
        # 620 字正文 @ max_chars=600：尾部不能留 <80 的碎块
        doc = _doc([_h("测试标题", 1), _h("长文", 2), _p("甲" * 620)])
        chunks = HeadingChunker().chunk(doc, max_chars=600)
        self.assertEqual(len(chunks), 2)
        for chunk in chunks:
            self.assertGreaterEqual(len(chunk.text), 80)
            self.assertLessEqual(len(chunk.text), 600)

    def test_low_budget_all_pieces_above_min(self):
        # 低 max_chars（有效预算 <160）也要跨块再分配，不能留 <80 的首块
        doc = _doc([_h("测试标题", 1), _h("长文", 2), _p("甲\n" + "乙" * 593)])
        for max_chars in (120, 160):
            chunks = HeadingChunker().chunk(doc, max_chars=max_chars)
            self.assertGreater(len(chunks), 2)
            for chunk in chunks:
                self.assertGreaterEqual(len(chunk.text), 80)
                self.assertLessEqual(len(chunk.text), max_chars)

    def test_leading_small_piece_rebalanced(self):
        # 首段极短、后续很长：首块必须与后块再均衡，不能留 <80 的块
        doc = _doc([_h("测试标题", 1), _h("长文", 2), _p("甲\n" + "乙" * 593)])
        chunks = HeadingChunker().chunk(doc, max_chars=600)
        self.assertEqual(len(chunks), 2)
        for chunk in chunks:
            self.assertGreaterEqual(len(chunk.text), 80)
            self.assertLessEqual(len(chunk.text), 600)

    def test_duplicate_h2_ids_unique(self):
        doc = _doc([
            _h("测试标题", 1),
            _h("重复", 2), _p("甲" * 700),
            _h("重复", 2), _p("乙" * 20),
        ])
        chunks = HeadingChunker().chunk(doc, max_chars=300)
        ids = [chunk.chunk_id for chunk in chunks]
        self.assertEqual(len(ids), len(set(ids)))
        InMemoryStore().build(chunks, {})  # 重复 ID 会抛 StoreError

    def test_invalid_max_chars(self):
        doc = _doc([_h("测试标题", 1), _p("内容")])
        with self.assertRaises(ChunkingError):
            HeadingChunker().chunk(doc, max_chars=10)


if __name__ == "__main__":
    unittest.main()
