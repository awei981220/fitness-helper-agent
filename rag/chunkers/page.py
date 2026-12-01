"""rag/chunkers/page.py —— PDF 页界分块（⑥-6b，知识检索 v1.4 §5.3/§5.7）。

输入是 `MarkdownReader`（PDF 生成稿）或 `PdfReader` 产出的 `Document`：
- 页为硬边界，块绝不跨页；`locator={"page": N}`；
- 页内正文累积到 300–600 字，<80 字与同页相邻块合并；
- 图注并入页块；整页图注（正文 <80 字、图注 ≥30 字）单独成块
  `#p<page>-fig<n>`，不重复进页块；
- chunk_id 首块 `#p<page>`，同页第 2 块起 `-2`、`-3`…（v1.4 R-⑥6D-07）；
- Markdown 往返路径下 caption/table 可能退化为 paragraph，按文本重新识别。
"""

from __future__ import annotations

import hashlib
import re
from collections import OrderedDict
from dataclasses import dataclass, field

from rag.errors import ChunkingError
from rag.models import Block, Chunk, Document
from rag.readers.pdf import detect_caption

DEFAULT_MAX_CHARS = 600
MIN_CHUNK_CHARS = 80
CHUNKER_VERSION = "1"
MAX_PATH_CHARS = 160

_SENTENCE_END = "。！？；!?;"


@dataclass
class _Unit:
    text: str
    kind: str = "paragraph"  # paragraph | table | caption
    figures: list[dict] = field(default_factory=list)


@dataclass
class _Piece:
    text: str
    table_like: bool = False
    figures: list[dict] = field(default_factory=list)


def _normalize_tags(value: object) -> tuple[str, ...]:
    if not value:
        return ()
    if isinstance(value, str):
        parts = re.split(r"[,，]", value)
    else:
        parts = list(value)  # type: ignore[arg-type]
    return tuple(str(part).strip() for part in parts if str(part).strip())


def _looks_like_table_line(line: str) -> bool:
    text = (line or "").strip()
    return bool(text) and (text.count("|") >= 2
                           or len(re.findall(r"\S\s{2,}\S", text)) >= 2)


def _caption_unit(block: Block) -> _Unit | None:
    if block.kind == "caption":
        ref = str(block.meta.get("figure_ref") or "").strip()
        caption = str(block.meta.get("caption") or block.text).strip()
        if not caption:
            return None
        return _Unit(text=block.text.strip(), kind="caption",
                     figures=[{"ref": ref or caption, "caption": caption}])
    if block.kind != "paragraph":
        return None
    caption = detect_caption(block.text)
    if caption is None:
        return None
    return _Unit(text=caption["text"], kind="caption",
                 figures=[{"ref": caption["ref"],
                           "caption": caption["caption"]}])


def _split_text(text: str, max_chars: int) -> list[str]:
    """按句末标点切分；单句超长时硬切，保证 ≤max_chars。

    v1.4 §5.1.4 的切分集合含换行；PDF 页文本已由 join_wrapped_lines 合并，
    这里有意不把 ``\\n`` 当切点（避免在视觉换行处误切），差异在 docstring 留痕。
    """
    if len(text) <= max_chars:
        return [text]
    pieces: list[str] = []
    current = ""
    for sentence in re.split(r"(?<=[" + _SENTENCE_END + r"])", text):
        if not sentence:
            continue
        if len(sentence) > max_chars:
            if current:
                pieces.append(current)
                current = ""
            for start in range(0, len(sentence), max_chars):
                pieces.append(sentence[start:start + max_chars])
            continue
        if current and len(current) + len(sentence) > max_chars:
            pieces.append(current)
            current = sentence
        else:
            current += sentence
    if current:
        pieces.append(current)
    return [piece for piece in pieces if piece]


def _split_table(text: str, max_chars: int) -> list[str]:
    """超长表格按行切分，每块重复表头行。"""
    if len(text) <= max_chars:
        return [text]
    lines = text.splitlines()
    header = lines[0] if lines else ""
    pieces: list[str] = []
    current = header
    for row in lines[1:]:
        candidate = (current + "\n" + row) if current else row
        if current and len(candidate) > max_chars:
            pieces.append(current)
            current = header + "\n" + row if header else row
        else:
            current = candidate
    if current:
        pieces.append(current)
    return pieces


def _merge_small(pieces: list[_Piece], max_chars: int) -> list[_Piece]:
    """<80 字碎块与同段相邻块合并（优先前一块）。"""
    merged: list[_Piece] = []
    for piece in pieces:
        if (merged and len(piece.text) < MIN_CHUNK_CHARS
                and len(merged[-1].text) + 2 + len(piece.text) <= max_chars):
            merged[-1].text += "\n\n" + piece.text
            merged[-1].table_like = (merged[-1].table_like
                                     or piece.table_like)
            merged[-1].figures.extend(piece.figures)
            continue
        merged.append(piece)
    if (len(merged) >= 2 and len(merged[0].text) < MIN_CHUNK_CHARS
            and len(merged[0].text) + 2 + len(merged[1].text) <= max_chars):
        merged[1].text = merged[0].text + "\n\n" + merged[1].text
        merged[1].table_like = merged[1].table_like or merged[0].table_like
        merged[1].figures = merged[0].figures + merged[1].figures
        merged.pop(0)
    return merged


class PageChunker:
    """按页切块的 PDF 分块器（Markdown 往返 / PdfReader 共用）。"""

    name = "page"
    version = CHUNKER_VERSION

    def supports(self, doc: Document) -> bool:
        if doc.provenance.source_type == "pdf":
            return True
        return any("page" in (block.locator or {}) for block in doc.blocks)

    def chunk(self, doc: Document,
              *, max_chars: int = DEFAULT_MAX_CHARS) -> list[Chunk]:
        if max_chars < MIN_CHUNK_CHARS:
            raise ChunkingError(
                f"max_chars 不得小于 {MIN_CHUNK_CHARS}：{max_chars}")
        pages = self._group_pages(doc)
        if not pages:
            return []
        tags = _normalize_tags(doc.meta.get("tags"))
        chunks: list[Chunk] = []
        current_chapter = doc.title or doc.entry_id
        page_breaks = self._page_breaks(pages)
        for page in sorted(pages):
            blocks = pages[page]
            units: list[_Unit] = []
            segment_units: list[tuple[str, list[_Unit]]] = []
            segment: list[_Unit] = []
            segment_chapter = current_chapter

            def flush_segment() -> None:
                if segment:
                    segment_units.append((segment_chapter, list(segment)))
                    segment.clear()

            for block in blocks:
                if block.kind == "heading":
                    flush_segment()
                    current_chapter = block.text.strip() or current_chapter
                    segment_chapter = current_chapter
                    continue
                unit = _caption_unit(block)
                if unit is not None:
                    segment.append(unit)
                    continue
                if block.kind == "table" or _looks_like_table_line(block.text):
                    segment.append(_Unit(text=block.text.strip(),
                                         kind="table"))
                    continue
                segment.append(_Unit(text=block.text.strip()))
            flush_segment()
            if not segment_units:
                continue

            all_units = [unit for _chapter, units_ in segment_units
                         for unit in units_]
            body_chars = sum(len(unit.text) for unit in all_units
                             if unit.kind != "caption")
            figure_units: list[_Unit] = []
            normal_units: list[_Unit] = []
            for unit in all_units:
                if (unit.kind == "caption" and body_chars < MIN_CHUNK_CHARS
                        and len(unit.figures[0]["caption"]) >= 30):
                    figure_units.append(unit)
                else:
                    normal_units.append(unit)

            page_chunks: list[Chunk] = []
            for chapter, units_ in segment_units:
                pieces = self._build_pieces(units_, max_chars,
                                            figure_units=figure_units)
                page_chunks.extend(
                    self._to_chunks(doc, page, chapter, pieces, tags,
                                    page_breaks.get(page, False)))
            for index, unit in enumerate(figure_units, start=1):
                ref = unit.figures[0]["ref"]
                text = unit.text
                embed_text = (f"{doc.title} {current_chapter}\n{text}"
                              if current_chapter else f"{doc.title}\n{text}")
                page_chunks.append(Chunk(
                    chunk_id=f"{doc.entry_id}#p{page}-fig{index}",
                    entry_id=doc.entry_id, modality="text",
                    title=doc.title,
                    heading_path=(current_chapter or doc.title)[:MAX_PATH_CHARS],
                    text=text, embed_text=embed_text,
                    locator={"page": page, "figure": ref},
                    tags=tags, source=doc.provenance.source_path,
                    content_hash=hashlib.sha256(
                        embed_text.encode("utf-8")).hexdigest(),
                    meta={"category": doc.meta.get("category"),
                          "exercise_id": doc.meta.get("exercise_id"),
                          "source_type": doc.provenance.source_type,
                          "chunker": self.name,
                          "chunker_version": CHUNKER_VERSION,
                          "figures": unit.figures,
                          "cross_page_break": page_breaks.get(page, False)},
                ))
            chunks.extend(self._renumber(page_chunks))
        return chunks

    @staticmethod
    def _group_pages(doc: Document) -> "OrderedDict[int, list[Block]]":
        pages: OrderedDict[int, list[Block]] = OrderedDict()
        current_page: int | None = None
        for block in doc.blocks:
            page = (block.locator or {}).get("page")
            if page is None:
                if current_page is None:
                    raise ChunkingError(
                        "PageChunker 需要 page locator：块缺少页码且无当前页")
                page = current_page
            page = int(page)
            current_page = page
            pages.setdefault(page, []).append(block)
        return pages

    @staticmethod
    def _page_breaks(pages: "OrderedDict[int, list[Block]]") -> dict[int, bool]:
        """页末无句末标点且下一页首块不是章节/图注/表格 → 疑似跨页段落。"""
        flags: dict[int, bool] = {}
        ordered = sorted(pages)
        for index, page in enumerate(ordered):
            blocks = pages[page]
            if not blocks or index + 1 >= len(ordered):
                flags[page] = False
                continue
            last = blocks[-1]
            if last.kind in ("heading", "caption", "table"):
                flags[page] = False
                continue
            text = last.text.rstrip()
            next_blocks = pages[ordered[index + 1]]
            next_first = next_blocks[0] if next_blocks else None
            starts_new = (next_first is not None
                          and next_first.kind in ("heading", "caption",
                                                  "table"))
            flags[page] = bool(text and text[-1] not in _SENTENCE_END + "."
                               and not starts_new)
        return flags

    @staticmethod
    def _build_pieces(units: list[_Unit], max_chars: int,
                      *, figure_units: list[_Unit]) -> list[_Piece]:
        figure_ids = {id(unit) for unit in figure_units}
        pieces: list[_Piece] = []
        current = ""
        current_figures: list[dict] = []
        current_table = False

        def flush() -> None:
            nonlocal current, current_figures, current_table
            if current:
                pieces.append(_Piece(text=current, table_like=current_table,
                                     figures=current_figures))
            current = ""
            current_figures = []
            current_table = False

        for unit in units:
            if id(unit) in figure_ids:
                continue
            if unit.kind == "caption":
                parts = _split_text(unit.text, max_chars)
                figure_added = False
                for part in parts:
                    if current and len(current) + 2 + len(part) > max_chars:
                        flush()
                    current = (current + "\n\n" + part
                               if current else part)
                    if not figure_added:
                        current_figures.extend(unit.figures)
                        figure_added = True
                continue
            if unit.kind == "table":
                chunks = _split_table(unit.text, max_chars)
                table_like = True
            else:
                chunks = _split_text(unit.text, max_chars)
                table_like = False
            for chunk in chunks:
                addition = (len(chunk) + 2) if current else len(chunk)
                if current and len(current) + addition > max_chars:
                    flush()
                current = (current + "\n\n" + chunk
                           if current else chunk)
                current_table = current_table or table_like
        flush()
        return _merge_small(pieces, max_chars)

    def _to_chunks(self, doc: Document, page: int, chapter: str,
                   pieces: list[_Piece], tags: tuple[str, ...],
                   cross_page_break: bool) -> list[Chunk]:
        chunks: list[Chunk] = []
        for p_index, piece in enumerate(pieces, start=1):
            text = piece.text.strip()
            if not text:
                continue
            heading_path = (chapter or doc.title or doc.entry_id)[:MAX_PATH_CHARS]
            embed_text = (f"{doc.title} {heading_path}\n{text}"
                          if heading_path and heading_path != doc.title
                          else f"{doc.title}\n{text}")
            meta = {
                "category": doc.meta.get("category"),
                "exercise_id": doc.meta.get("exercise_id"),
                "source_type": doc.provenance.source_type,
                "chunker": self.name,
                "chunker_version": CHUNKER_VERSION,
                "cross_page_break": cross_page_break,
            }
            if piece.table_like:
                meta["table_like"] = True
            if piece.figures:
                meta["figures"] = piece.figures
            chunks.append(Chunk(
                chunk_id=f"{doc.entry_id}#p{page}" if p_index == 1
                else f"{doc.entry_id}#p{page}-{p_index}",
                entry_id=doc.entry_id, modality="text", title=doc.title,
                heading_path=heading_path, text=text, embed_text=embed_text,
                locator={"page": page}, tags=tags,
                source=doc.provenance.source_path,
                content_hash=hashlib.sha256(
                    embed_text.encode("utf-8")).hexdigest(),
                meta=meta,
            ))
        return chunks

    @staticmethod
    def _renumber(chunks: list[Chunk]) -> list[Chunk]:
        """按页内实际顺序重排普通块/图注块 id，保持首块无后缀。"""
        ordinary = [chunk for chunk in chunks
                    if "-fig" not in chunk.chunk_id]
        figures = [chunk for chunk in chunks if "-fig" in chunk.chunk_id]
        page = ordinary[0].locator["page"] if ordinary else (
            figures[0].locator["page"] if figures else None)
        if page is None:
            return chunks
        for index, chunk in enumerate(ordinary, start=1):
            chunk.chunk_id = (f"{chunk.entry_id}#p{page}" if index == 1
                              else f"{chunk.entry_id}#p{page}-{index}")
        for index, chunk in enumerate(figures, start=1):
            chunk.chunk_id = f"{chunk.entry_id}#p{page}-fig{index}"
        return ordinary + figures
