"""rag/readers/markdown.py —— Markdown 读取器（知识检索 §4.1）。

职责：
- 解析最小 frontmatter（逐行 `key: value`，只扩展方括号列表，不引入 YAML）；
- 产出 heading / paragraph / table 块，`locator={"heading": ...}`；
- 识别 ``<!-- page: N -->``：只作分页边界与定位，不进入正文/embed_text；
- 跳过 ``_`` 前缀文件与 ``_pending/`` 目录（模板、待校对稿不入索引）；
- `provenance.source_path` 使用 `meta["root"]` 相对化，绝不暴露绝对路径。

不做分块：块级结构交给 Chunker，保证「读取/分块」可独立替换。
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from rag.errors import ReaderError, SkipSourceError
from rag.models import Block, Document, Provenance

READER_VERSION = "1"

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")
_PAGE_RE = re.compile(r"^<!--\s*page:\s*(\d+)\s*-->$")
_TABLE_LINE_RE = re.compile(r"^\s*\|")


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """返回 (frontmatter, 正文)。无 frontmatter 时返回 ({}, 原文)。"""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    meta: dict = {}
    for line in match.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        elif value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            value = tuple(part.strip() for part in inner.split(",") if part.strip())
        meta[key] = value
    return meta, text[match.end():]


def is_skipped(path: Path) -> bool:
    """`_` 前缀文件与 `_pending/` 目录不入索引。"""
    return path.name.startswith("_") or any(part == "_pending" for part in path.parts)


def _relative_path(path: Path, root: Path | None) -> str:
    resolved = path.resolve()
    if root is not None:
        try:
            return resolved.relative_to(root.resolve()).as_posix()
        except ValueError:
            pass
    return path.name


class MarkdownReader:
    """把 `.md` 文件读成 `Document`（有序 blocks + 来源）。"""

    name = "markdown"
    suffixes = (".md",)
    modalities = ("text",)
    version = READER_VERSION

    def read(self, path: Path, *, entry_id: str, meta: dict) -> Document:
        path = Path(path)
        if is_skipped(path):
            raise SkipSourceError(f"跳过不入索引的文件：{path.name}")
        try:
            raw = path.read_bytes()
            text = raw.decode("utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise ReaderError(f"读取失败：{path.name}：{exc}") from exc

        frontmatter, body = parse_frontmatter(text)
        status = str(frontmatter.get("status", "approved") or "approved")
        if status != "approved":
            raise SkipSourceError(f"status={status}，仅 approved 入索引：{path.name}")
        # §2.2：`id` 是条目的全局唯一稳定标识；无 id 的 .md（如来源总账
        # SOURCES.md）不是知识条目，不得进入索引。
        resolved_entry_id = str(frontmatter.get("id") or "").strip()
        if not resolved_entry_id:
            raise SkipSourceError(f"缺少 frontmatter id，不入索引：{path.name}")

        root = meta.get("root")
        root_path = Path(root) if root else None
        blocks = self._parse_blocks(body)
        title = self._pick_title(blocks, frontmatter, path)

        provenance = Provenance(
            entry_id=resolved_entry_id,
            source_type=str(frontmatter.get("source_type") or "markdown"),
            source_path=_relative_path(path, root_path),
            source_sha256=hashlib.sha256(raw).hexdigest(),
            license=str(frontmatter.get("license") or ""),
            updated_at=str(frontmatter.get("updated_at") or ""),
        )
        doc_meta = dict(frontmatter)
        doc_meta.update({
            "root": str(root_path) if root_path else "",
            "frontmatter": dict(frontmatter),
        })
        return Document(
            entry_id=resolved_entry_id,
            title=title,
            modality="text",
            blocks=blocks,
            provenance=provenance,
            meta=doc_meta,
        )

    @staticmethod
    def _pick_title(blocks: list[Block], frontmatter: dict, path: Path) -> str:
        for block in blocks:
            if block.kind == "heading" and block.level == 1:
                return block.text
        if frontmatter.get("title"):
            return str(frontmatter["title"])
        return path.stem

    def _parse_blocks(self, body: str) -> list[Block]:
        blocks: list[Block] = []
        heading_stack: list[tuple[int, str]] = []
        page: int | None = None
        paragraph: list[str] = []

        def current_heading() -> str:
            return heading_stack[-1][1] if heading_stack else ""

        def locator() -> dict:
            value = {"heading": current_heading()}
            if page is not None:
                value["page"] = page
            return value

        def flush_paragraph() -> None:
            if not paragraph:
                return
            text = "\n".join(paragraph).strip()
            paragraph.clear()
            if text:
                blocks.append(Block(kind="paragraph", text=text, locator=locator()))

        lines = body.splitlines()
        index = 0
        while index < len(lines):
            line = lines[index]
            page_match = _PAGE_RE.match(line.strip())
            if page_match:
                flush_paragraph()
                page = int(page_match.group(1))
                index += 1
                continue
            heading_match = _HEADING_RE.match(line)
            if heading_match:
                flush_paragraph()
                level = len(heading_match.group(1))
                text = heading_match.group(2).strip()
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                heading_stack.append((level, text))
                blocks.append(Block(kind="heading", text=text, level=level,
                                    locator=locator()))
                index += 1
                continue
            if _TABLE_LINE_RE.match(line):
                flush_paragraph()
                table_lines: list[str] = []
                while index < len(lines) and _TABLE_LINE_RE.match(lines[index]):
                    table_lines.append(lines[index].strip())
                    index += 1
                blocks.append(Block(kind="table", text="\n".join(table_lines),
                                    locator=locator(), meta={"table_like": True}))
                continue
            if not line.strip():
                flush_paragraph()
                index += 1
                continue
            paragraph.append(line.rstrip())
            index += 1
        flush_paragraph()
        return blocks
