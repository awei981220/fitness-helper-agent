"""标题分块测试（⑥-1）：硬边界、长度上限、chunk_id 规则与合并。

运行方式（项目根目录）：
    python -m unittest tests.test_chunking -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rag.chunkers.heading import HeadingChunker
from rag.chunkers.page import PageChunker
from rag.errors import ChunkingError
from rag.models import Block, Document, Provenance
from rag.readers.markdown import MarkdownReader
from rag.registry import build_chunker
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


def _pdf_doc(blocks, *, entry_id="book", title="PDF 书", tags=("深蹲",)):
    return Document(
        entry_id=entry_id, title=title, modality="text", blocks=blocks,
        provenance=Provenance(entry_id, "pdf", f"{entry_id}.pdf",
                              "0" * 64, "self-owned", ""),
        meta={"tags": tags, "category": "exercise"},
    )


def _ph(text, page, level=2):
    return Block("heading", text, level=level, locator={"page": page})


def _pp(text, page):
    return Block("paragraph", text, locator={"page": page})


def _pc(text, page, ref, caption):
    return Block("caption", text, locator={"page": page},
                 meta={"figure_ref": ref, "caption": caption})


def _pt(text, page):
    return Block("table", text, locator={"page": page},
                 meta={"table_like": True})


class TestPageChunker(unittest.TestCase):
    def test_page_boundaries_and_chunk_ids(self):
        doc = _pdf_doc([
            _ph("第 1 章 基础", 1),
            _pp("第一页正文" * 20, 1),
            _ph("第 2 章 进阶", 2),
            _pp("第二页正文" * 20, 2),
        ])
        chunks = PageChunker().chunk(doc)
        self.assertEqual([chunk.chunk_id for chunk in chunks],
                         ["book#p1", "book#p2"])
        self.assertEqual([chunk.locator["page"] for chunk in chunks], [1, 2])
        self.assertEqual(chunks[0].heading_path, "第 1 章 基础")
        self.assertEqual(chunks[1].heading_path, "第 2 章 进阶")
        self.assertNotIn("第一页正文", chunks[1].text)
        self.assertNotIn("第二页正文", chunks[0].text)

    def test_long_page_splits_and_short_merges(self):
        doc = _pdf_doc([
            _ph("第 1 章 基础", 1),
            _pp("短句。" * 15, 1),
            _pp("另一段短句。" * 15, 1),
            _pp("长段落内容。" * 150, 2),
        ])
        chunks = PageChunker().chunk(doc)
        page1 = [chunk for chunk in chunks if chunk.locator["page"] == 1]
        self.assertEqual(len(page1), 1)
        self.assertGreaterEqual(len(page1[0].text), 80)
        page2 = [chunk for chunk in chunks if chunk.locator["page"] == 2]
        self.assertGreater(len(page2), 1)
        self.assertEqual(page2[0].chunk_id, "book#p2")
        self.assertEqual(page2[1].chunk_id, "book#p2-2")
        for chunk in page2:
            self.assertLessEqual(len(chunk.text), 600)

    def test_caption_merges_into_page_chunk(self):
        doc = _pdf_doc([
            _ph("第 1 章 基础", 1),
            _pp("正文" * 100, 1),
            _pc("Figure 1-1 Squat stance", 1, "Figure 1-1",
                "Squat stance and knee direction"),
        ])
        chunks = PageChunker().chunk(doc)
        self.assertEqual(len(chunks), 1)
        self.assertIn("Squat stance", chunks[0].text)
        self.assertEqual(chunks[0].meta["figures"][0]["ref"],
                         "Figure 1-1")

    def test_full_page_caption_becomes_figure_chunk(self):
        caption = ("Figure 1-1 This caption is long enough to describe "
                   "squat stance and knee direction clearly")
        doc = _pdf_doc([
            _ph("第 1 章 基础", 1),
            _pp("短正文", 1),
            _pc(caption, 1, "Figure 1-1",
                "This caption is long enough to describe squat stance"),
        ])
        chunks = PageChunker().chunk(doc)
        figure = [chunk for chunk in chunks if "-fig" in chunk.chunk_id]
        self.assertEqual(len(figure), 1)
        self.assertEqual(figure[0].locator["page"], 1)
        self.assertEqual(figure[0].locator["figure"], "Figure 1-1")
        self.assertNotIn(caption, "".join(
            chunk.text for chunk in chunks if "-fig" not in chunk.chunk_id))

    def test_table_split_repeats_header(self):
        rows = ["| 动作 | 组数 |", "|---|---|"]
        rows += [f"| 深蹲 {index} | {index} |" for index in range(80)]
        doc = _pdf_doc([_ph("第 1 章 基础", 1),
                        _pt("\n".join(rows), 1)])
        chunks = PageChunker().chunk(doc)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(chunk.meta.get("table_like") for chunk in chunks))
        self.assertTrue(all("| 动作 | 组数 |" in chunk.text
                            for chunk in chunks))
        for chunk in chunks:
            self.assertLessEqual(len(chunk.text), 600)

    def test_cross_page_break_flag(self):
        doc = _pdf_doc([
            _pp("这一句故意没有句号", 1),
            _pp("下一页继续。", 2),
        ])
        chunks = PageChunker().chunk(doc)
        page1 = next(chunk for chunk in chunks
                     if chunk.locator["page"] == 1)
        self.assertTrue(page1.meta["cross_page_break"])

    def test_markdown_roundtrip_caption_and_page(self):
        import tempfile
        from pathlib import Path

        text = """---
id: pdf_fixture
title: PDF Fixture
category: exercise
tags: [深蹲]
source_type: pdf
---
<!-- page: 1 -->
## 第 1 章 基础
正文第一页，保持背部中立。

图 1-1 深蹲的下蹲深度与膝盖方向需要保持稳定。
<!-- page: 2 -->
正文第二页。
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pdf_fixture.md"
            path.write_text(text, encoding="utf-8")
            doc = MarkdownReader().read(path, entry_id="pdf_fixture",
                                        meta={"root": tmp})
        self.assertIsInstance(build_chunker("auto", doc), PageChunker)
        chunks = PageChunker().chunk(doc)
        self.assertEqual([chunk.locator["page"] for chunk in chunks], [1, 2])
        self.assertEqual(chunks[0].meta["figures"][0]["ref"], "图 1-1")
        self.assertIn("下蹲深度", chunks[0].text)

    def test_auto_chunker_selection(self):
        pdf_doc = _pdf_doc([_pp("正文", 1)])
        self.assertIsInstance(build_chunker("auto", pdf_doc), PageChunker)
        md_doc = Document(
            entry_id="x", title="X", modality="text",
            blocks=[Block("paragraph", "正文")],
            provenance=Provenance("x", "markdown", "x.md", "0" * 64, "", ""),
            meta={},
        )
        self.assertIsInstance(build_chunker("auto", md_doc), HeadingChunker)

    def test_missing_page_locator_raises(self):
        doc = _pdf_doc([Block("paragraph", "无页码")])
        with self.assertRaises(ChunkingError):
            PageChunker().chunk(doc)

    def test_invalid_max_chars(self):
        doc = _pdf_doc([_pp("正文", 1)])
        with self.assertRaises(ChunkingError):
            PageChunker().chunk(doc, max_chars=10)

    def test_deterministic(self):
        doc = _pdf_doc([_ph("第 1 章", 1), _pp("正文" * 100, 1),
                        _pc("图 1-1 说明文字足够长用于单独成块并验证确定性",
                            1, "图 1-1", "说明文字足够长用于单独成块并验证确定性")])
        page = PageChunker()
        self.assertEqual([c.chunk_id for c in page.chunk(doc)],
                         [c.chunk_id for c in page.chunk(doc)])


if __name__ == "__main__":
    unittest.main()
