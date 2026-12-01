"""rag 五端口与流水线契约测试（⑥-1，R-⑥0-09 白名单见 test_isolation）。

覆盖：
1. 分词/estimate_tokens 的确定性口径；
2. MarkdownReader：frontmatter、块序、page 定位、相对路径、跳过规则；
3. HeadingChunker：≤600、不跨 H2、chunk_id 稳定、无 H2 的 #p<n>；
4. FakeEmbedder / InMemoryStore / Retriever：构建、过滤、降级；
5. 注册表白名单与 IngestReport。

运行方式（项目根目录）：
    python -m unittest tests.test_rag_contracts -v
"""

import hashlib
import os
import shutil
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rag.cache import VectorCache
from rag.chunkers.heading import HeadingChunker
from rag.chunkers.page import PageChunker
from rag.embedders.fake import FakeEmbedder
from rag.embedders.minimax import MiniMaxEmbedder
from rag.errors import EmbeddingError, SkipSourceError, StoreError, UnknownComponentError
from rag.ingest import ingest_paths, iter_markdown_files
from rag.ports import Filters
from rag.query import Retriever
from rag.readers.markdown import MarkdownReader
from rag.readers.pdf import PdfReader
from rag.registry import available, build_chunker, build_embedder, build_reader, build_store
from rag.stores.memory import InMemoryStore
from rag.text import estimate_tokens, tokenize

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "rag"


class _BrokenEmbedder:
    name = "broken"
    model = "broken"
    dim = 4
    space = "text:broken"

    def embed(self, texts, *, kind):
        raise EmbeddingError("模拟嵌入失败")


def _chunks():
    doc = MarkdownReader().read(FIXTURES / "sample.md", entry_id="sample_squat",
                                meta={"root": str(FIXTURES)})
    return HeadingChunker().chunk(doc)


class TestText(unittest.TestCase):
    def test_tokenize_mixed(self):
        self.assertEqual(tokenize("杠铃深蹲 Back Squat"),
                         ["杠铃", "铃深", "深蹲", "back", "squat"])

    def test_tokenize_single_cjk(self):
        self.assertEqual(tokenize("蹲"), ["蹲"])

    def test_synonyms_expand(self):
        from rag.synonyms import expand_text, synonyms_for
        from rag.text import tokenize_expanded
        expanded = expand_text("蛋白粉")
        self.assertIn("乳清", expanded)
        self.assertIn("whey", expanded)
        self.assertEqual(expand_text("完全无关的词汇"), "完全无关的词汇")
        self.assertIn("卧推", tokenize_expanded("bench press"))
        self.assertIn("squat", synonyms_for("深蹲"))

    def test_estimate_tokens_rule(self):
        # CJK 每字 1，ASCII 连续串 1，标点/空白 0：2 + 2 = 4
        self.assertEqual(estimate_tokens("深蹲。Back Squat"), 2 + 2)
        self.assertEqual(estimate_tokens(""), 0)
        self.assertEqual(estimate_tokens("深蹲"), 2)


class TestMarkdownReader(unittest.TestCase):
    def test_blocks_and_provenance(self):
        reader = MarkdownReader()
        doc = reader.read(FIXTURES / "sample.md", entry_id="ignored",
                          meta={"root": str(FIXTURES)})
        self.assertEqual(doc.entry_id, "sample_squat")
        self.assertEqual(doc.title, "样例深蹲")
        self.assertEqual([b.kind for b in doc.blocks][:3],
                         ["heading", "heading", "paragraph"])
        self.assertEqual(doc.blocks[1].locator["heading"], "动作要领")
        self.assertEqual(doc.blocks[1].locator["page"], 1)
        self.assertEqual(doc.provenance.source_path, "sample.md")
        self.assertEqual(len(doc.provenance.source_sha256), 64)
        self.assertNotIn(":\\", doc.provenance.source_path)

    def test_table_block(self):
        doc = MarkdownReader().read(FIXTURES / "sample.md", entry_id="x",
                                    meta={"root": str(FIXTURES)})
        tables = [b for b in doc.blocks if b.kind == "table"]
        self.assertEqual(len(tables), 1)
        self.assertTrue(tables[0].meta["table_like"])
        self.assertIn("膝盖内扣", tables[0].text)

    def test_skips_underscore_and_pending(self):
        reader = MarkdownReader()
        with self.assertRaises(SkipSourceError):
            reader.read(FIXTURES / "_template.md", entry_id="t", meta={})
        with self.assertRaises(SkipSourceError):
            reader.read(FIXTURES / "_pending" / "pending.md", entry_id="p", meta={})
        with self.assertRaises(SkipSourceError):
            reader.read(FIXTURES / "status_pending.md", entry_id="s", meta={})

    def test_no_h2_entry(self):
        doc = MarkdownReader().read(FIXTURES / "no_h2.md", entry_id="x",
                                    meta={"root": str(FIXTURES)})
        self.assertEqual(doc.entry_id, "sample_faq")
        self.assertFalse(any(b.kind == "heading" and b.level == 2 for b in doc.blocks))


class TestHeadingChunker(unittest.TestCase):
    def test_chunk_ids_and_limits(self):
        chunks = _chunks()
        self.assertEqual([c.chunk_id for c in chunks],
                         ["sample_squat#动作要领", "sample_squat#常见错误",
                          "sample_squat#安全提示"])
        for chunk in chunks:
            self.assertLessEqual(len(chunk.text), 600)
            self.assertTrue(chunk.text.startswith("样例深蹲 › "))
            self.assertEqual(len(chunk.content_hash), 64)
            self.assertEqual(
                chunk.content_hash,
                hashlib.sha256(chunk.embed_text.encode("utf-8")).hexdigest(),
            )
            self.assertTrue(chunk.locator)
            self.assertFalse(os.path.isabs(chunk.source))
            self.assertNotIn("<!-- page", chunk.text)
            self.assertIsInstance(chunk.tags, tuple)

    def test_no_cross_h2(self):
        chunks = {c.chunk_id: c.text for c in _chunks()}
        self.assertNotIn("安全提示", chunks["sample_squat#动作要领"])
        self.assertNotIn("动作要领", chunks["sample_squat#安全提示"])

    def test_chunk_id_is_stable(self):
        first = [c.chunk_id for c in _chunks()]
        second = [c.chunk_id for c in _chunks()]
        self.assertEqual(first, second)

    def test_no_h2_paragraph_ids(self):
        doc = MarkdownReader().read(FIXTURES / "no_h2.md", entry_id="x",
                                    meta={"root": str(FIXTURES)})
        chunks = HeadingChunker().chunk(doc, max_chars=80)
        self.assertTrue(chunks)
        for index, chunk in enumerate(chunks, start=1):
            self.assertEqual(chunk.chunk_id, f"sample_faq#p{index}")
            self.assertLessEqual(len(chunk.text), 80)

    def test_long_section_splits(self):
        doc = MarkdownReader().read(FIXTURES / "long.md", entry_id="x",
                                    meta={"root": str(FIXTURES)})
        chunks = HeadingChunker().chunk(doc, max_chars=200)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk.text), 200)
        self.assertEqual(chunks[0].chunk_id, "sample_long#长段落")
        self.assertEqual(chunks[1].chunk_id, "sample_long#长段落-2")

    def test_invalid_max_chars(self):
        from rag.errors import ChunkingError
        with self.assertRaises(ChunkingError):
            HeadingChunker().chunk(_doc_for_chunking(), max_chars=10)


def _doc_for_chunking():
    return MarkdownReader().read(FIXTURES / "sample.md", entry_id="x",
                                 meta={"root": str(FIXTURES)})


class TestEmbedderAndStore(unittest.TestCase):
    def test_fake_embedder_contract(self):
        embedder = FakeEmbedder(dim=16)
        vectors = embedder.embed(["深蹲", "深蹲", "硬拉"], kind="db")
        self.assertEqual(len(vectors), 3)
        self.assertEqual(vectors[0], vectors[1])
        self.assertNotEqual(vectors[0], vectors[2])
        for vector in vectors:
            self.assertEqual(len(vector), 16)
            norm = sum(value * value for value in vector) ** 0.5
            self.assertAlmostEqual(norm, 1.0, places=6)

    def test_store_and_filters(self):
        chunks = _chunks()
        embedder = FakeEmbedder(dim=16)
        vectors = {c.chunk_id: embedder.embed([c.embed_text], kind="db")[0]
                   for c in chunks}
        store = InMemoryStore()
        store.build(chunks, vectors)
        self.assertEqual(store.size, 3)
        lexical = store.lexical("深蹲", k=10, filters=Filters(category="exercise"))
        self.assertTrue(lexical)
        self.assertIn("bm25", lexical[0].components)
        excluded = store.lexical("深蹲", k=10, filters=Filters(category="nutrition"))
        self.assertEqual(excluded, [])
        vector_hits = store.vector(vectors[chunks[0].chunk_id], k=10,
                                   filters=Filters(tags=("深蹲",)))
        self.assertEqual(len(vector_hits), 3)

    def test_retriever_degradation(self):
        chunks = _chunks()
        store = InMemoryStore()
        store.build(chunks, {})
        with mock.patch("rag.query.logger.warning") as warning:
            hits = Retriever(store, _BrokenEmbedder(), min_bm25=0.0).search("深蹲")
        self.assertTrue(hits)
        self.assertEqual(hits[0].components["mode"], "bm25")
        self.assertIn("embedding_error", hits[0].components)
        warning.assert_called_once()

    def test_invalid_url_degrades(self):
        # R-⑥1-03：代理环境导致 httpx.Client 构造抛 InvalidURL 时，
        # MiniMax 适配器必须映射为 EmbeddingError，检索降级 BM25 且不抛错。
        store = InMemoryStore()
        store.build(_chunks(), {})
        with mock.patch("rag.embedders.minimax.httpx.Client",
                        side_effect=httpx.InvalidURL("Invalid port: ':1]'")), \
                mock.patch("rag.query.logger.warning"):
            embedder = MiniMaxEmbedder(base_url="https://api.test/v1",
                                       api_key="secret", dim=4)
            hits = Retriever(store, embedder, min_bm25=0.0).search("深蹲")
        self.assertTrue(hits)
        self.assertEqual(hits[0].components["mode"], "bm25")
        self.assertIn("embedding_error", hits[0].components)

    def test_without_embedder_warns(self):
        store = InMemoryStore()
        store.build(_chunks(), {})
        with mock.patch("rag.query.logger.warning") as warning:
            retriever = Retriever(store, min_bm25=0.0)
        warning.assert_called_once()
        self.assertEqual(len(retriever.search("深蹲", k=1)), 1)

    def test_store_build_atomic_on_duplicate(self):
        store = InMemoryStore()
        chunks = _chunks()
        store.build(chunks, {})
        with self.assertRaises(StoreError):
            store.build([chunks[0], chunks[0]], {})
        self.assertEqual(store.size, len(chunks))
        self.assertTrue(store.lexical("深蹲", k=10, filters=Filters()))

    def test_tags_filter_is_and(self):
        store = InMemoryStore()
        store.build(_chunks(), {})
        self.assertEqual(
            store.lexical("深蹲", k=10, filters=Filters(tags=("深蹲", "不存在"))),
            [],
        )

    def test_vector_cache_roundtrip_and_fill(self):
        tmp = Path(__file__).resolve().parent / ("_tmp_cache_" + uuid.uuid4().hex)
        tmp.mkdir()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        cache = VectorCache.for_space(tmp, "text:fake-emb-01")
        cache.put("h1", [0.1, 0.2, 0.3, 0.4])
        cache.save()
        loaded = VectorCache.for_space(tmp, "text:fake-emb-01").load()
        self.assertEqual(loaded.get("h1"), [0.1, 0.2, 0.3, 0.4])
        embedder = FakeEmbedder(dim=4)
        vectors = loaded.embed_missing(embedder, [("h1", "x"), ("h2", "y")])
        self.assertEqual(len(vectors["h1"]), 4)
        self.assertEqual(len(vectors["h2"]), 4)
        loaded.save()
        self.assertEqual(len(VectorCache.for_space(tmp, "text:fake-emb-01").load()), 2)


class _FixedStore:
    """固定顺序的假 Store（仅为验证 Retriever 的多样性选择）。"""

    def __init__(self, hits):
        self.hits = list(hits)

    def lexical(self, query, *, k=4, filters=None):
        return self.hits[:k]

    def vector(self, vector, *, k=4, filters=None):
        return []


def _chunk(entry_id: str, chunk_id: str, score: float):
    from rag.models import Chunk, ScoredChunk
    chunk = Chunk(
        chunk_id=chunk_id, entry_id=entry_id, modality="text",
        title=entry_id, heading_path=entry_id, text="深蹲动作要领",
        embed_text="深蹲动作要领", locator={}, tags=(), source="test.md",
        content_hash="0" * 64)
    return ScoredChunk(chunk=chunk, score=score, components={"bm25": score})


class TestRetrieverDiversity(unittest.TestCase):
    """⑥-5（R-⑥2-02/⑥-3 观察项 3）：同条目多块不得占满 top-k。"""

    def test_other_entry_gets_slot_before_third_same_entry(self):
        hits = [_chunk("a", "a#1", 0.9), _chunk("a", "a#2", 0.8),
                _chunk("a", "a#3", 0.7), _chunk("b", "b#1", 0.6)]
        with mock.patch("rag.query.logger.warning"):
            retriever = Retriever(_FixedStore(hits), None, min_bm25=0.0)
            results = retriever.search("深蹲", k=4)
        entries = [hit.chunk.entry_id for hit in results]
        self.assertEqual(entries[:3], ["a", "a", "b"])
        # 其余条目不足时才回填同条目块（仍填满 top-k）
        self.assertEqual(entries, ["a", "a", "b", "a"])

    def test_overflow_fills_top_k_when_no_alternative(self):
        hits = [_chunk("a", f"a#{index}", 1.0 - index / 10)
                for index in range(1, 4)]
        with mock.patch("rag.query.logger.warning"):
            retriever = Retriever(_FixedStore(hits), None, min_bm25=0.0)
            results = retriever.search("深蹲", k=3)
        self.assertEqual([hit.chunk.entry_id for hit in results],
                         ["a", "a", "a"])


class TestRegistryAndIngest(unittest.TestCase):
    def test_registry_whitelist(self):
        self.assertIsInstance(build_reader("markdown"), MarkdownReader)
        self.assertIsInstance(build_reader("pdf"), PdfReader)
        self.assertEqual(available("reader"), ["markdown", "pdf"])
        self.assertIsInstance(build_chunker("heading"), HeadingChunker)
        self.assertIsInstance(build_chunker("page"), PageChunker)
        self.assertIsInstance(build_store("memory"), InMemoryStore)
        self.assertIsInstance(build_embedder("fake", dim=8), FakeEmbedder)
        with self.assertRaises(UnknownComponentError) as ctx:
            build_store("chroma")
        self.assertIn("memory", str(ctx.exception))
        self.assertEqual(available("chunker"), ["heading", "page"])

    def test_ingest_report(self):
        paths = iter_markdown_files(FIXTURES)
        store = InMemoryStore()
        report = ingest_paths(
            paths,
            reader=build_reader("markdown"),
            chunker=build_chunker("heading"),
            store=store,
            embedder=FakeEmbedder(dim=16),
            root=FIXTURES,
        )
        self.assertEqual(report.sources, 3)
        self.assertGreaterEqual(report.chunks, 5)
        self.assertEqual(report.skipped, 1)  # status_pending.md
        self.assertEqual(report.mode, "hybrid")
        self.assertEqual(report.embedder_model, "fake-emb-01")
        self.assertEqual(report.pipeline_version, "1")
        self.assertEqual(store.size, report.chunks)


if __name__ == "__main__":
    unittest.main()
