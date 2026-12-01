"""⑥-6a：PDF 读取器、清洗与章节/图注启发式测试。

只使用合成 PDF（自有文本），不依赖版权书籍；图片/门禁/CLI 在 ⑥-6c 增补。
运行方式（项目根目录）：
    python -m unittest tests.test_pdf_ingest -v
"""

import io
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))

from pdf_fixtures import build_pdf, write_pdf  # noqa: E402
import ingest_pdf  # noqa: E402
from rag.errors import ReaderError  # noqa: E402
from rag.readers.pdf import (  # noqa: E402
    PdfReader, _multi_column_suspect, clean_page_text, detect_caption,
    detect_chapter, join_wrapped_lines, summarize_metrics,
)


class PdfReaderTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _pdf(self, pages, *, name="book.pdf", title="Synthetic"):
        return write_pdf(Path(self.tmp.name) / name, pages, title=title)

    def _read(self, pages, *, meta=None, **kwargs):
        path = self._pdf(pages)
        return PdfReader(**kwargs).read(
            path, entry_id="fixture_book", meta=meta or {
                "title": "Synthetic Book", "category": "exercise",
                "tags": ["squat"], "license": "self-owned",
                "source_path": "knowledge/pdfs/book.pdf",
            })

    @staticmethod
    def _texts(doc):
        return "\n".join(block.text for block in doc.blocks)


class TestPdfReaderContract(PdfReaderTestBase):
    def test_document_and_provenance(self):
        doc = self._read([["Chapter 1 Basics", "Body text for the page."]])
        self.assertEqual(doc.entry_id, "fixture_book")
        self.assertEqual(doc.title, "Synthetic Book")
        self.assertEqual(doc.modality, "text")
        self.assertEqual(doc.provenance.source_type, "pdf")
        self.assertEqual(doc.provenance.source_path,
                         "knowledge/pdfs/book.pdf")
        self.assertEqual(len(doc.provenance.source_sha256), 64)
        self.assertEqual(doc.provenance.license, "self-owned")
        self.assertNotIn(":\\", doc.provenance.source_path)
        self.assertNotIn(str(self.tmp.name), doc.provenance.source_path)

    def test_page_locators_are_monotonic(self):
        doc = self._read([
            ["Chapter 1 Basics", "", "First page body."],
            ["Second page body."],
            ["Chapter 2 Program", "", "Third page body."],
        ])
        pages = [block.locator["page"] for block in doc.blocks]
        self.assertEqual(pages, sorted(pages))
        self.assertEqual(set(pages), {1, 2, 3})

    def test_title_falls_back_to_path_stem(self):
        path = self._pdf([["Body text"]], name="fallback.pdf")
        doc = PdfReader().read(path, entry_id="fallback", meta={})
        self.assertEqual(doc.title, "fallback")


class TestPdfBlocks(PdfReaderTestBase):
    def test_chapter_caption_running_head_and_page_number(self):
        doc = self._read([
            ["Header", "Synthetic Book", "", "Chapter 1 Basics",
             "This page explains the squat start position.", "1"],
            ["Header", "Chapter 1 Basics",
             "Second page about squat depth.",
             "Figure 1-1 Squat stance and knee direction", "2"],
            ["Header", "Chapter 2 Program", "Third page paragraph.", "3"],
        ])
        texts = self._texts(doc)
        self.assertNotIn("Header", texts)
        # 第 1 页章节保留；第 2 页 running head 的重复章节被剥离
        headings = [(block.text, block.locator["page"])
                    for block in doc.blocks if block.kind == "heading"]
        self.assertEqual(headings, [("Chapter 1 Basics", 1),
                                    ("Chapter 2 Program", 3)])
        captions = [block for block in doc.blocks if block.kind == "caption"]
        self.assertEqual(len(captions), 1)
        self.assertEqual(captions[0].meta["figure_ref"], "Figure 1-1")
        self.assertIn("Squat stance", captions[0].meta["caption"])
        self.assertEqual(captions[0].locator["page"], 2)
        # 页脚页码不进正文
        self.assertNotIn("\n1", texts)

    def test_paragraph_join_and_caption(self):
        doc = self._read([
            ["Chapter 1 Basics", "A paragraph that is wrapped",
             "across two visual lines.", "",
             "Figure 3-2 Squat depth and knee direction"],
        ])
        paragraph = next(block for block in doc.blocks
                         if block.kind == "paragraph")
        self.assertIn("wrapped across two visual lines", paragraph.text)
        caption = next(block for block in doc.blocks
                       if block.kind == "caption")
        self.assertEqual(caption.meta["figure_ref"], "Figure 3-2")
        self.assertEqual(caption.meta["caption"],
                         "Squat depth and knee direction")

    def test_table_block_marked(self):
        doc = self._read([
            ["Chapter 1 Basics", "| Error | Risk |",
             "| Knee valgus | Shear |"],
        ])
        table = next(block for block in doc.blocks if block.kind == "table")
        self.assertTrue(table.meta["table_like"])
        self.assertIn("Knee valgus", table.text)

    def test_blank_pdf_has_no_text_layer(self):
        doc = self._read([["", ""], ["", ""]])
        report = doc.meta["pdf_report"]
        self.assertFalse(report["has_text_layer"])
        self.assertTrue(report["needs_ocr"])
        self.assertEqual(doc.blocks, [])

    def test_security_and_multi_column_report(self):
        doc = self._read([["Chapter 1 Basics", "Body text."]])
        report = doc.meta["pdf_report"]
        self.assertFalse(report["has_javascript"])
        self.assertEqual(report["attachments"], 0)
        self.assertEqual(report["multi_column_suspect_pages"], [])
        self.assertTrue(_multi_column_suspect(
            "左栏文字        中栏文字        右栏文字\n"
            "第二行左        第二行中        第二行右"))


class TestPureHeuristics(unittest.TestCase):
    def test_clean_page_text(self):
        raw = "ＡＢＣ\u00ad \u200b(x)\r\n第二行"
        cleaned = clean_page_text(raw)
        self.assertIn("ABC", cleaned)
        self.assertNotIn("\u00ad", cleaned)
        self.assertNotIn("\u200b", cleaned)
        self.assertIn("第二行", cleaned)

    def test_join_wrapped_lines(self):
        self.assertEqual(join_wrapped_lines(["inter-", "national"]),
                         "international")
        self.assertEqual(join_wrapped_lines(["中文断", "行合并"]),
                         "中文断行合并")
        self.assertEqual(join_wrapped_lines(["hello", "world"]),
                         "hello world")

    def test_detect_chapter_requires_whitespace(self):
        self.assertFalse(detect_chapter(
            "Chapter 1 Basics", prev_blank=False, next_blank=False,
            layout_available=True))
        self.assertTrue(detect_chapter(
            "Chapter 1 Basics", prev_blank=True, next_blank=False,
            layout_available=True))
        self.assertTrue(detect_chapter(
            "Chapter 1 Basics", prev_blank=False, next_blank=False,
            layout_available=False))
        self.assertFalse(detect_chapter(
            "This is a long paragraph that mentions Chapter 1 in passing.",
            prev_blank=True, next_blank=True, layout_available=True))

    def test_detect_caption_variants(self):
        self.assertEqual(detect_caption("图 3-2 深蹲的下蹲深度")["ref"],
                         "图 3-2")
        self.assertEqual(detect_caption("Figure 1-1 Squat stance")["ref"],
                         "Figure 1-1")
        self.assertEqual(detect_caption("Fig. 2-3 Knee direction")["ref"],
                         "Fig. 2-3")
        self.assertIsNone(detect_caption("这不是图注"))

    def test_summarize_metrics(self):
        pages = [
            {"page": 1, "chars": 100, "replacement_ratio": 0.0,
             "cjk_ratio": 0.9, "images": 0},
            {"page": 2, "chars": 10, "replacement_ratio": 0.1,
             "cjk_ratio": 0.5, "images": 1},
            {"page": 3, "chars": 0, "replacement_ratio": 0.0,
             "cjk_ratio": 0.0, "images": 0},
        ]
        summary = summarize_metrics(pages)
        self.assertEqual(summary["median_chars"], 10)
        self.assertGreater(summary["replacement_ratio"], 0)
        self.assertGreater(summary["empty_page_rate"], 0)
        self.assertGreaterEqual(summary["max_adjacent_jump"], 10)
        self.assertTrue(any(item["reason"] == "scan_like"
                            for item in summary["anomalies"]))


class TestPdfFailures(PdfReaderTestBase):
    def test_missing_pypdf_raises_reader_error(self):
        path = self._pdf([["Body text"]])
        with mock.patch.dict(sys.modules, {"pypdf": None}):
            with self.assertRaises(ReaderError) as ctx:
                PdfReader().read(path, entry_id="x", meta={})
        self.assertIn("pypdf", str(ctx.exception))

    def test_max_pages(self):
        path = self._pdf([["a"], ["b"], ["c"]])
        with self.assertRaises(ReaderError):
            PdfReader(max_pages=2).read(path, entry_id="x", meta={})

    def test_file_size_limit(self):
        path = self._pdf([["Body text"]])
        self.assertGreater(path.stat().st_size, 500)
        with self.assertRaises(ReaderError):
            PdfReader(max_file_mb=0.0001).read(path, entry_id="x", meta={})

    def test_encrypted_pdf_rejected(self):
        from pypdf import PdfReader as PypdfReader
        from pypdf import PdfWriter

        reader = PypdfReader(io.BytesIO(build_pdf([["Secret body"]])))
        writer = PdfWriter(clone_from=reader)
        writer.encrypt("secret")
        path = Path(self.tmp.name) / "encrypted.pdf"
        with path.open("wb") as stream:
            writer.write(stream)
        with self.assertRaises(ReaderError):
            PdfReader().read(path, entry_id="x", meta={})

    def test_invalid_pdf_rejected(self):
        path = Path(self.tmp.name) / "broken.pdf"
        path.write_bytes(b"not a pdf")
        with self.assertRaises(ReaderError):
            PdfReader().read(path, entry_id="x", meta={})


class PdfIngestTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.settings = ingest_pdf.PdfIngestSettings(
            manifest=root / "knowledge" / "pdf_manifest.json",
            source_dir=root / "knowledge" / "pdfs",
            pending_dir=root / "knowledge" / "_pending",
            external_dir=root / "data" / "knowledge_sources",
            report_dir=root / "data" / "knowledge_sources" / "reports",
        )
        self.settings.source_dir.mkdir(parents=True)
        self.settings.pending_dir.mkdir(parents=True)
        self.settings.external_dir.mkdir(parents=True)
        self.settings.report_dir.mkdir(parents=True)

    def _pages(self, count=6):
        pages = []
        for index in range(count):
            lines = [f"Chapter {index + 1} Basics",
                     f"page {index + 1} " + ("fitness training " * 30)]
            if index == 1:
                lines.append("Figure 1-1 Squat stance and knee direction "
                             "must stay aligned with the toes")
            pages.append(lines)
        return pages

    def _entry(self, *, storage="repo", status="pending", language="en",
               file_name="book.pdf", pages=6):
        root = (self.settings.source_dir if storage == "repo"
                else self.settings.external_dir)
        path = root / file_name
        write_pdf(path, self._pages(pages))
        return {
            "id": "book", "file": file_name,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "title": "Synthetic Book", "source": "self-owned",
            "category": "exercise", "tags": ["squat"],
            "license": "self-owned", "pages": pages, "status": status,
            "storage": storage, "language": language,
            "has_text_layer": True, "figures": 1,
            "reviewed_pages": [], "review_notes": "",
            "added_at": "2026-12-01",
        }

    def _write_manifest(self, entry):
        ingest_pdf.save_manifest(
            {"schema_version": 1, "sources": [entry]}, self.settings.manifest)

    def _manifest(self):
        return ingest_pdf.load_manifest(settings=self.settings)


class TestPdfIngest(PdfIngestTestBase):
    def test_happy_path_manifest_report_and_render(self):
        entry = self._entry()
        self._write_manifest(entry)
        result = ingest_pdf.ingest_entry(entry, self.settings)
        self.assertEqual(result["status"], "extracted", result)
        out = self.settings.pending_dir / "book.md"
        self.assertTrue(out.is_file())
        text = out.read_text(encoding="utf-8")
        self.assertIn("status: pending", text)
        self.assertIn("<!-- page: 1 -->", text)
        self.assertIn("## Chapter 1 Basics", text)
        self.assertIn("Figure 1-1", text)
        self.assertEqual(text.count("<!-- page:"), 6)
        manifest = self._manifest()
        saved = manifest["sources"][0]
        self.assertEqual(saved["status"], "extracted")
        self.assertEqual(saved["pending_sha256"],
                         ingest_pdf.canonical_pending_hash(text))
        reports = list(self.settings.report_dir.glob("book-*.json"))
        self.assertEqual(len(reports), 1)
        report = json.loads(reports[0].read_text(encoding="utf-8"))
        self.assertEqual(report["decision"], "extracted")
        self.assertIn("settings", report)
        self.assertIn("duration_s", report)
        self.assertIn(1, report["sample_plan"]["required_pages"])
        self.assertEqual(ingest_pdf.validate_command(self.settings), 0)

    def test_quality_gate_rejects_blank_pdf(self):
        entry = self._entry()
        write_pdf(self.settings.source_dir / "book.pdf", [["", ""], ["", ""]])
        entry["sha256"] = hashlib.sha256(
            (self.settings.source_dir / "book.pdf").read_bytes()).hexdigest()
        entry["pages"] = 2
        self._write_manifest(entry)
        result = ingest_pdf.ingest_entry(entry, self.settings)
        self.assertEqual(result["status"], "rejected", result)
        self.assertFalse((self.settings.pending_dir / "book.md").exists())
        saved = self._manifest()["sources"][0]
        self.assertEqual(saved["status"], "rejected")
        reports = list(self.settings.report_dir.glob("book-*.json"))
        report = json.loads(reports[0].read_text(encoding="utf-8"))
        self.assertEqual(report["decision"], "rejected")
        self.assertTrue(report["reasons"])

    def test_dry_run_does_not_write(self):
        entry = self._entry()
        self._write_manifest(entry)
        before = self.settings.manifest.read_text(encoding="utf-8")
        result = ingest_pdf.ingest_entry(entry, self.settings, dry_run=True)
        self.assertEqual(result["status"], "extracted")
        self.assertFalse((self.settings.pending_dir / "book.md").exists())
        self.assertEqual(self.settings.manifest.read_text(encoding="utf-8"),
                         before)
        self.assertFalse(list(self.settings.report_dir.glob("book-*.json")))

    def test_approve_gate_hash_and_move(self):
        entry = self._entry()
        self._write_manifest(entry)
        ingest_pdf.ingest_entry(entry, self.settings)
        with self.assertRaises(ingest_pdf.ManifestError):
            ingest_pdf.approve_entry(entry, self.settings,
                                     reviewed_pages=[1],
                                     reviewed_figures=[])
        result = ingest_pdf.approve_entry(
            entry, self.settings, reviewed_pages=[1, 2, 3, 4, 5, 6],
            reviewed_figures=["2:Figure 1-1"])
        self.assertEqual(result["status"], "approved")
        approved = (self.settings.source_dir.parent / "exercise" / "book.md")
        self.assertTrue(approved.is_file())
        self.assertFalse((self.settings.pending_dir / "book.md").exists())
        self.assertIn("status: approved", approved.read_text(encoding="utf-8"))
        self.assertEqual(self._manifest()["sources"][0]["status"], "approved")

    def test_approve_rejects_hash_mismatch_and_waive(self):
        entry = self._entry()
        self._write_manifest(entry)
        ingest_pdf.ingest_entry(entry, self.settings)
        out = self.settings.pending_dir / "book.md"
        out.write_text(out.read_text(encoding="utf-8") + "\n人工修补\n",
                       encoding="utf-8")
        with self.assertRaises(ingest_pdf.ManifestError):
            ingest_pdf.approve_entry(entry, self.settings,
                                     reviewed_pages=[1, 2, 3, 4, 5, 6],
                                     reviewed_figures=["2:Figure 1-1"])
        result = ingest_pdf.approve_entry(
            entry, self.settings, reviewed_pages=[1, 2, 3, 4, 5, 6],
            reviewed_figures=["2:Figure 1-1"], waive_hash=True)
        self.assertEqual(result["status"], "approved")

    def test_external_output_stays_in_place(self):
        entry = self._entry(storage="external")
        self._write_manifest(entry)
        ingest_pdf.ingest_entry(entry, self.settings)
        out = self.settings.external_dir / "corpus" / "book.md"
        self.assertTrue(out.is_file())
        ingest_pdf.approve_entry(
            entry, self.settings, reviewed_pages=[1, 2, 3, 4, 5, 6],
            reviewed_figures=["2:Figure 1-1"])
        self.assertTrue(out.is_file())
        self.assertIn("status: approved", out.read_text(encoding="utf-8"))

    def test_cli_validate_and_extract_images(self):
        entry = self._entry()
        self._write_manifest(entry)
        base = ["--manifest", str(self.settings.manifest),
                "--source-dir", str(self.settings.source_dir),
                "--pending-dir", str(self.settings.pending_dir),
                "--external-dir", str(self.settings.external_dir),
                "--report-dir", str(self.settings.report_dir)]
        self.assertEqual(ingest_pdf.main(["--validate"] + base), 0)
        self.assertEqual(
            ingest_pdf.main(["--id", "book", "--extract-images"] + base), 1)
        self.assertEqual(ingest_pdf.main(base), 1)

    def test_manifest_validation_errors(self):
        good = self._entry()
        bad = dict(good)
        bad.update({"id": "book2", "status": "bad", "category": "x",
                    "sha256": "short", "storage": "repo",
                    "file": "../escape.pdf"})
        manifest = {"schema_version": 1, "sources": [good, bad]}
        errors = ingest_pdf.validate_manifest(manifest, self.settings)
        self.assertTrue(errors)
        self.assertTrue(any("重复" in item or "category" in item
                            or "sha256" in item or "越出" in item
                            for item in errors))

    def test_cli_exit_2_and_3(self):
        blank = self._entry(file_name="blank.pdf")
        write_pdf(self.settings.source_dir / "blank.pdf", [["", ""], ["", ""]])
        blank.update({"id": "blank", "file": "blank.pdf", "pages": 2,
                      "sha256": hashlib.sha256(
                          (self.settings.source_dir / "blank.pdf")
                          .read_bytes()).hexdigest()})
        broken = self._entry(file_name="broken.pdf")
        (self.settings.source_dir / "broken.pdf").write_bytes(b"not a pdf")
        broken.update({"id": "broken", "file": "broken.pdf",
                       "sha256": hashlib.sha256(b"not a pdf").hexdigest(),
                       "pages": 1})
        ingest_pdf.save_manifest(
            {"schema_version": 1, "sources": [blank, broken]},
            self.settings.manifest)
        base = ["--manifest", str(self.settings.manifest),
                "--source-dir", str(self.settings.source_dir),
                "--pending-dir", str(self.settings.pending_dir),
                "--external-dir", str(self.settings.external_dir),
                "--report-dir", str(self.settings.report_dir)]
        self.assertEqual(ingest_pdf.main(["--id", "blank"] + base), 2)
        self.assertEqual(ingest_pdf.main(["--id", "broken"] + base), 3)
        statuses = {entry["id"]: entry["status"]
                    for entry in self._manifest()["sources"]}
        self.assertEqual(statuses["blank"], "rejected")
        self.assertEqual(statuses["broken"], "pending")

    def test_file_override_debug_path(self):
        entry = self._entry()
        self._write_manifest(entry)
        debug = Path(self.tmp.name) / "debug.pdf"
        write_pdf(debug, self._pages())
        base = ["--manifest", str(self.settings.manifest),
                "--source-dir", str(self.settings.source_dir),
                "--pending-dir", str(self.settings.pending_dir),
                "--external-dir", str(self.settings.external_dir),
                "--report-dir", str(self.settings.report_dir)]
        self.assertEqual(
            ingest_pdf.main(["--id", "book", "--file", str(debug)] + base), 0)
        self.assertTrue((self.settings.pending_dir / "book.md").is_file())

    def test_frontmatter_quotes_roundtrip(self):
        entry = self._entry()
        entry["title"] = "[入门] 深蹲: 指南"
        self._write_manifest(entry)
        ingest_pdf.ingest_entry(entry, self.settings)
        from rag.readers.markdown import parse_frontmatter
        text = (self.settings.pending_dir / "book.md").read_text(
            encoding="utf-8")
        meta, _body = parse_frontmatter(text)
        self.assertEqual(meta["title"], "[入门] 深蹲: 指南")

    def test_sample_pages_keeps_first_mid_last(self):
        pages = ingest_pdf._sample_pages(100, 0.1, "seed")
        self.assertEqual(len(pages), 10)
        for required in (1, 2, 50, 51, 99, 100):
            self.assertIn(required, pages)


if __name__ == "__main__":
    unittest.main()
