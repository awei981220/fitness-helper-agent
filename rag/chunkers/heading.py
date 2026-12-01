"""rag/chunkers/heading.py —— Markdown 标题分块（知识检索 §5.1/§5.2/§5.7）。

契约：
- H1 为条目标题，H2 为硬边界（块不跨 H2）；H3+ 作为正文的一部分；
- 块文本 = 标题路径 + 正文；单块 ≤ `max_chars`（默认 600）；
- 超长段落按句末标点（。！？；!?;）切分，不重叠；<80 字的碎块在同一边界内合并；
- 约束冲突例外：正文总长 < 2×80，或块上限过小导致合法分配不存在时，
  允许单块/尾块 <80（不编造内容，也不抛错）；
- `chunk_id`：有 H2 用 ``<entry_id>#<anchor>[-n]``，无 H2 用 ``<entry_id>#p<n>``；
  anchor = 标题去空白与标点后的前 24 字符，重复追加 ``-2``。
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field

from rag.errors import ChunkingError
from rag.models import Chunk, Document

DEFAULT_MAX_CHARS = 600
MIN_CHUNK_CHARS = 80
CHUNKER_VERSION = "1"
MAX_PATH_CHARS = 160

_ANCHOR_CLEAN_RE = re.compile(r"[\W_]+", re.UNICODE)


@dataclass
class _Section:
    heading: str
    path: str
    blocks: list[str] = field(default_factory=list)
    has_h2: bool = False


def _slug(text: str) -> str:
    return _ANCHOR_CLEAN_RE.sub("", text or "")[:24]


def _normalize_tags(value: object) -> tuple[str, ...]:
    if not value:
        return ()
    if isinstance(value, str):
        parts = re.split(r"[,，]", value)
    else:
        parts = list(value)  # type: ignore[arg-type]
    return tuple(str(part).strip() for part in parts if str(part).strip())


def _sentence_cut(text: str, lower: int, upper: int) -> int:
    """在 [lower, upper] 内找最靠后的句末切点；找不到返回 upper。"""
    for index in range(upper, lower, -1):
        if text[index - 1] in "。！？；!?;\n":
            return index
    return upper


def _split_section(blocks: list[str], budget: int, small: int) -> list[str]:
    """把一个 H2 边界内的正文切成 n 块（n*small ≤ 总长 ≤ n*budget）。

    优先在句末切分；若约束无法同时满足（总长 < 2*small，或块上限过小导致
    合法分配不存在），保留单块/允许小块作为显式例外，不抛错。
    """
    text = "\n".join(blocks).strip()
    if not text:
        return []
    if len(text) <= budget:
        return [text]
    n = math.ceil(len(text) / budget)
    if n <= 1:
        return [text]
    pieces: list[str] = []
    start = 0
    for index in range(n - 1):
        remaining_parts = n - index
        min_cut = max(start + small, len(text) - (remaining_parts - 1) * budget)
        max_cut = min(start + budget, len(text) - (remaining_parts - 1) * small)
        if max_cut <= start:
            break
        if max_cut < min_cut:
            # 约束冲突：优先硬上限，允许尾块 <small（显式例外）。
            cut = min(start + budget, len(text) - 1)
        else:
            target = start + (len(text) - start) // remaining_parts
            cut = max(min_cut, min(target, max_cut))
            cut = _sentence_cut(text, min_cut, cut)
        if cut <= start:
            cut = min(start + budget, len(text) - 1)
        pieces.append(text[start:cut])
        start = cut
    pieces.append(text[start:])
    return [piece for piece in pieces if piece]


class HeadingChunker:
    """按 H2 切块的 Markdown 分块器。"""

    name = "heading"
    version = CHUNKER_VERSION

    def supports(self, doc: Document) -> bool:
        return doc.modality == "text"

    def chunk(self, doc: Document, *, max_chars: int = DEFAULT_MAX_CHARS) -> list[Chunk]:
        if max_chars < MIN_CHUNK_CHARS:
            raise ChunkingError(f"max_chars 不得小于 {MIN_CHUNK_CHARS}：{max_chars}")
        sections = self._sections(doc)
        if not sections:
            return []
        has_h2 = any(section.has_h2 for section in sections)
        tags = _normalize_tags(doc.meta.get("tags"))
        used_ids: set[str] = set()
        chunks: list[Chunk] = []
        paragraph_index = 0
        for section in sections:
            path = (section.path or doc.title or doc.entry_id)[:MAX_PATH_CHARS]
            prefix = f"{path}\n" if path else ""
            budget = max_chars - len(prefix)
            if budget < MIN_CHUNK_CHARS:
                path = path[:max(1, max_chars // 4)]
                prefix = f"{path}\n" if path else ""
                budget = max_chars - len(prefix)
            if budget <= 0:
                raise ChunkingError("标题路径超过块上限，无法分块")
            base = ""
            if has_h2:
                anchor = _slug(section.heading) or ("intro" if not section.has_h2 else "sec")
                base = f"{doc.entry_id}#{anchor}"
                suffix = 2
                while base in used_ids:
                    base = f"{doc.entry_id}#{anchor}-{suffix}"
                    suffix += 1
            for index, body in enumerate(
                    _split_section(section.blocks, budget, min(MIN_CHUNK_CHARS, budget)),
                    start=1):
                if has_h2:
                    chunk_id = base if index == 1 else f"{base}-{index}"
                    while chunk_id in used_ids:
                        chunk_id = f"{chunk_id}-2"
                else:
                    paragraph_index += 1
                    chunk_id = f"{doc.entry_id}#p{paragraph_index}"
                used_ids.add(chunk_id)
                text = prefix + body
                embed_text = (f"{doc.title} {path}\n{body}" if path and path != doc.title
                              else f"{doc.title}\n{body}")
                chunks.append(Chunk(
                    chunk_id=chunk_id,
                    entry_id=doc.entry_id,
                    modality="text",
                    title=doc.title,
                    heading_path=path,
                    text=text,
                    embed_text=embed_text,
                    locator={"heading": section.heading or doc.title},
                    tags=tags,
                    source=doc.provenance.source_path,
                    content_hash=hashlib.sha256(embed_text.encode("utf-8")).hexdigest(),
                    meta={
                        "category": doc.meta.get("category"),
                        "exercise_id": doc.meta.get("exercise_id"),
                        "source_type": doc.provenance.source_type,
                        "chunker": self.name,
                        "chunker_version": CHUNKER_VERSION,
                    },
                ))
        return chunks

    def _sections(self, doc: Document) -> list[_Section]:
        title = doc.title or doc.entry_id
        h1 = ""
        sections: list[_Section] = []
        current = _Section(heading=title, path=title, blocks=[], has_h2=False)
        for block in doc.blocks:
            if block.kind == "heading" and block.level == 1:
                if current.blocks:
                    sections.append(current)
                h1 = block.text
                current = _Section(heading=h1, path=h1, blocks=[], has_h2=False)
                continue
            if block.kind == "heading" and block.level == 2:
                if current.blocks:
                    sections.append(current)
                path = f"{h1} › {block.text}" if h1 else block.text
                current = _Section(heading=block.text, path=path, blocks=[], has_h2=True)
                continue
            text = block.text.strip()
            if not text:
                continue
            if block.kind == "heading" and text == current.heading:
                continue
            current.blocks.append(text)
        if current.blocks:
            sections.append(current)
        return sections
