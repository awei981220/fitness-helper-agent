"""rag/readers/pdf.py —— PDF 书籍读取器（⑥-6a，知识检索 v1.4 §4.2）。

只供 `scripts/ingest_pdf.py` 离线调用：
- pypdf 在 `read()` 内函数级导入，模块导入不加载 pypdf；
- 逐页提取文本 → 清洗 → 页眉页脚/页码剥离 → 章节/图注/表格/段落块；
- 输出 `Document`，`locator={"page": N}`；页级/全书质量指标放
  `Document.meta["pdf_report"]`，由摄取脚本做门禁与报告；
- 不做 OCR、不导出图片资产（⑥-7）、不执行 PDF JS/附件。
"""

from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from pathlib import Path

from rag.errors import ReaderError
from rag.models import Block, Document, Provenance

logger = logging.getLogger(__name__)

READER_VERSION = "1"
DEFAULT_MAX_FILE_MB = 20
DEFAULT_MAX_PAGES = 300
DEFAULT_HEADER_FOOTER_RATIO = 0.6
MIN_PAGE_CHARS = 20

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_CHAPTER_RE = re.compile(
    r"^\s*(第[一二三四五六七八九十百零〇两\d]+[章节篇部]"
    r"|chapter\s+\d+|part\s+\d+)", re.IGNORECASE)
_CAPTION_RE = re.compile(
    r"^\s*(图|figure|fig\.?)\s*([0-9]+(?:[-—–.][0-9]+)*)"
    r"\s*[:：]?\s*(.*)$", re.IGNORECASE)
# 独立页码行：阿拉伯/罗马数字，可带装饰横线。
# 已知限制（观察项 2）：短英文单词恰好由 ivxlcdm 组成时可能误剥（如 "mid"），
# 健身书籍语料风险极低，报告/复核可发现；v1.4 §14 已登记。
_PAGE_NUMBER_RE = re.compile(
    r"^\s*[-—–]?\s*(?:\d{1,4}|[ivxlcdm]{1,8})\s*[-—–]?\s*$",
    re.IGNORECASE)
_TABLE_GAP_RE = re.compile(r"\S\s{2,}\S")


def _is_cjk(ch: str) -> bool:
    return bool(ch and _CJK_RE.match(ch))


def normalize_line(line: str) -> str:
    """用于页眉页脚/重复行匹配的归一化（数字归一、空白折叠）。"""
    value = unicodedata.normalize("NFKC", line or "").strip().lower()
    value = re.sub(r"\s+", " ", value)
    return re.sub(r"\d+", "#", value)


def clean_page_text(raw: str) -> str:
    """NFKC + 去软连字符/零宽/控制符；保留布局空白与换行。"""
    text = unicodedata.normalize("NFKC", raw or "")
    text = (text.replace("\u00ad", "").replace("\u200b", "")
            .replace("\ufeff", ""))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(
        ch for ch in text
        if ch in "\n\t" or unicodedata.category(ch)[0] != "C")
    return "\n".join(line.rstrip() for line in text.split("\n"))


def join_wrapped_lines(lines: list[str]) -> str:
    """合并 pypdf 的视觉换行：英文断词去连字符、中文断行直接拼接。"""
    out = ""
    for raw in lines:
        line = (raw or "").strip()
        if not line:
            continue
        if not out:
            out = line
            continue
        prev, nxt = out[-1], line[0]
        if prev == "-" and nxt.islower():
            out = out[:-1] + line
        elif _is_cjk(prev) and _is_cjk(nxt):
            out += line
        elif prev in "，。！？；：、）】》”’" or nxt in "，。！？；：、）】》”’":
            out += line
        else:
            out += " " + line
    return out


def _chapter_like(line: str) -> bool:
    text = (line or "").strip()
    return bool(text and len(text) <= 20 and _CHAPTER_RE.match(text))


def detect_chapter(line: str, *, prev_blank: bool, next_blank: bool,
                   layout_available: bool) -> bool:
    """章节行启发式：正则 + 短行 + 上下文留白（layout 不可用时退化为短行）。"""
    text = (line or "").strip()
    if not _chapter_like(text):
        return False
    if layout_available:
        return bool(prev_blank or next_blank)
    return True


def detect_caption(line: str) -> dict | None:
    """识别图注行；返回 ref/caption/text，非图注返回 None。"""
    text = (line or "").strip()
    match = _CAPTION_RE.match(text)
    if not match:
        return None
    prefix = match.group(1).strip()
    number = match.group(2)
    caption = match.group(3).strip()
    ref = f"{prefix} {number}"
    if not caption:
        return None
    return {"ref": ref, "caption": caption, "text": text}


def _looks_like_table_line(line: str) -> bool:
    text = (line or "").strip()
    if not text:
        return False
    if text.count("|") >= 2:
        return True
    return len(_TABLE_GAP_RE.findall(text)) >= 2


def page_metrics(text: str, *, page: int, images: int = 0,
                 mode: str = "layout") -> dict:
    """单页指标（供全书汇总与报告）。"""
    chars = sum(1 for ch in text if not ch.isspace())
    cjk = sum(1 for ch in text if _is_cjk(ch))
    return {
        "page": page,
        "chars": chars,
        "replacement_ratio": (
            round(text.count("\ufffd") / chars, 6) if chars else 0.0),
        "cjk_ratio": round(cjk / chars, 6) if chars else 0.0,
        "images": images,
        "extraction_mode": mode,
    }


def _median(values: list[int]) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return (ordered[middle - 1] + ordered[middle]) / 2


def summarize_metrics(pages: list[dict], *, language: str = "zh") -> dict:
    """全书质量指标汇总（门禁阈值由摄取脚本 §4.3 判定）。"""
    if not pages:
        return {"median_chars": 0.0, "replacement_ratio": 0.0,
                "cjk_ratio": 0.0, "empty_page_rate": 0.0,
                "max_adjacent_jump": 0.0, "anomalies": []}
    total_chars = sum(page["chars"] for page in pages)
    total_replacement = sum(
        page["replacement_ratio"] * page["chars"] for page in pages)
    total_cjk = sum(page["cjk_ratio"] * page["chars"] for page in pages)
    empty = sum(1 for page in pages if page["chars"] < MIN_PAGE_CHARS)
    jumps = 0.0
    for previous, current in zip(pages, pages[1:]):
        low = max(1, min(previous["chars"], current["chars"]))
        jumps = max(jumps, max(previous["chars"], current["chars"]) / low)
    anomalies: list[dict] = []
    for page in pages:
        if page["chars"] < MIN_PAGE_CHARS and page["images"] > 0:
            anomalies.append({"page": page["page"], "reason": "scan_like",
                              "chars": page["chars"],
                              "images": page["images"]})
        elif page["chars"] < MIN_PAGE_CHARS:
            anomalies.append({"page": page["page"], "reason": "low_chars",
                              "chars": page["chars"],
                              "images": page["images"]})
    return {
        "median_chars": _median([page["chars"] for page in pages]),
        "replacement_ratio": (
            round(total_replacement / total_chars, 6) if total_chars else 0.0),
        # 始终记录真实 CJK 占比；是否作为门禁依据由 ⑥-6c 按 language 决定。
        "cjk_ratio": (
            round(total_cjk / total_chars, 6) if total_chars else 0.0),
        "empty_page_rate": round(empty / len(pages), 6),
        "max_adjacent_jump": round(jumps, 3),
        "anomalies": anomalies,
    }


def detect_header_footer(raw_pages: list[str], *,
                         ratio: float = DEFAULT_HEADER_FOOTER_RATIO
                         ) -> tuple[set[str], dict[str, int]]:
    """跨页重复的首/尾行 → 页眉页脚集合；返回 (keys, 命中页数)。"""
    if len(raw_pages) < 3:
        return set(), {}
    counts: dict[str, int] = {}
    for raw in raw_pages:
        lines = [line.strip() for line in (raw or "").splitlines()
                 if line.strip()]
        candidates = lines[:3] + lines[-3:]
        keys = {normalize_line(line) for line in candidates}
        for key in keys:
            if key and len(key) <= 80:
                counts[key] = counts.get(key, 0) + 1
    threshold = max(2, int(round(len(raw_pages) * ratio)))
    keys = {key for key, count in counts.items() if count >= threshold}
    return keys, counts


def _extract_page_text(page) -> tuple[str, str]:
    """优先 layout 模式；失败回退默认提取；返回 (raw_text, mode)。"""
    try:
        text = page.extract_text(extraction_mode="layout")
        if text and text.strip():
            return text, "layout"
    except TypeError:
        pass
    except Exception as exc:  # noqa: BLE001——单页失败不阻断整本
        logger.warning("PDF 页文本 layout 提取失败，回退默认模式：%s", exc)
    try:
        text = page.extract_text() or ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("PDF 页文本提取失败：%s", exc)
        text = ""
    return text, "plain"


def _count_images(page) -> int:
    """图片 XObject 计数；回退分支统计全部 XObject（含 Form），
    属 scan_like 的近似口径，⑥-6c 报告消费方知悉（观察项 3）。"""
    try:
        return len(page.images)
    except Exception:  # noqa: BLE001——图片解码依赖可选库，失败按 0 处理
        pass
    try:
        resources = page.get("/Resources") or {}
        xobjects = resources.get("/XObject")
        return len(xobjects) if xobjects is not None else 0
    except Exception:  # noqa: BLE001
        return 0


def _is_removable(line: str, header_footer: set[str]) -> bool:
    text = line.strip()
    if not text:
        return False
    if _PAGE_NUMBER_RE.match(text):
        return True
    return normalize_line(text) in header_footer


def build_page_blocks(page: int, text: str, *,
                      header_footer: set[str] | None = None,
                      layout_available: bool = True) -> tuple[list[Block], dict]:
    """把一页清洗文本转成 blocks；返回 (blocks, 页级报告)。"""
    header_footer = header_footer or set()
    lines = text.splitlines()
    blocks: list[Block] = []
    paragraph: list[str] = []
    chapters = 0
    captions = 0
    weak_chapter = False

    def flush() -> None:
        if not paragraph:
            return
        joined = join_wrapped_lines(paragraph)
        paragraph.clear()
        if joined:
            blocks.append(Block(kind="paragraph", text=joined,
                                locator={"page": page}))

    def neighbor_blank(start: int, step: int) -> bool:
        """跳过页眉/页脚/页码行后看相邻内容行是否为空；页边界视为留白。"""
        index = start + step
        while 0 <= index < len(lines):
            candidate = lines[index].strip()
            if not candidate:
                return True
            if _is_removable(candidate, header_footer):
                index += step
                continue
            return False
        return True

    index = 0
    while index < len(lines):
        line = lines[index]
        text_line = line.strip()
        if not text_line or _is_removable(text_line, header_footer):
            flush()
            index += 1
            continue
        prev_blank = neighbor_blank(index, -1)
        next_blank = neighbor_blank(index, 1)
        if detect_chapter(text_line, prev_blank=prev_blank,
                          next_blank=next_blank,
                          layout_available=layout_available):
            flush()
            blocks.append(Block(kind="heading", text=text_line, level=2,
                                locator={"page": page}))
            chapters += 1
            if not layout_available:
                weak_chapter = True
            index += 1
            continue
        caption = detect_caption(text_line)
        if caption is not None:
            flush()
            blocks.append(Block(
                kind="caption", text=caption["text"],
                locator={"page": page},
                meta={"figure_ref": caption["ref"],
                      "caption": caption["caption"]}))
            captions += 1
            index += 1
            continue
        if _looks_like_table_line(text_line):
            flush()
            table_lines = [text_line]
            index += 1
            while index < len(lines):
                candidate = lines[index].strip()
                if (not candidate
                        or not _looks_like_table_line(candidate)):
                    break
                table_lines.append(candidate)
                index += 1
            blocks.append(Block(
                kind="table", text="\n".join(table_lines),
                locator={"page": page}, meta={"table_like": True}))
            continue
        paragraph.append(text_line)
        index += 1
    flush()
    return blocks, {"page": page, "chapters": chapters,
                    "captions": captions, "weak_chapter": weak_chapter}


def _security_flags(reader) -> tuple[bool, int]:
    """只读检测 PDF JS/附件；不执行任何内容（仅报告）。"""
    has_javascript = False
    attachments = 0
    try:
        root = reader.trailer.get("/Root") or {}
        names = root.get("/Names") or {}
        has_javascript = names.get("/JavaScript") is not None
        action = root.get("/OpenAction")
        if isinstance(action, dict):
            has_javascript = (has_javascript
                              or str(action.get("/S")) == "/JavaScript")
        attachments = len(getattr(reader, "attachments", {}) or {})
    except Exception:  # noqa: BLE001——安全检测失败不阻断读取
        pass
    return has_javascript, attachments


def _multi_column_suspect(text: str) -> bool:
    """layout 文本出现多列宽空白 → 疑似多栏（只报告，不重排）。"""
    pattern = re.compile(r"\S+(?: {8,}\S+){2,}")
    return sum(1 for line in (text or "").splitlines()
               if pattern.search(line)) >= 2


class PdfReader:
    """PDF → Document（仅离线摄取调用）。"""

    name = "pdf"
    suffixes = (".pdf",)
    modalities = ("text",)
    version = READER_VERSION

    def __init__(self, *, max_file_mb: int = DEFAULT_MAX_FILE_MB,
                 max_pages: int = DEFAULT_MAX_PAGES,
                 header_footer_ratio: float = DEFAULT_HEADER_FOOTER_RATIO,
                 language: str = "zh") -> None:
        if max_file_mb <= 0 or max_pages <= 0:
            raise ReaderError("PDF 大小/页数上限必须为正整数")
        self.max_file_mb = max_file_mb
        self.max_pages = max_pages
        self.header_footer_ratio = header_footer_ratio
        self.language = language or "zh"

    def _open(self, path: Path):
        try:
            from pypdf import PdfReader as _PypdfReader
        except ImportError as exc:  # pragma: no cover - 依赖缺失路径
            raise ReaderError(
                "缺少 pypdf，无法摄取 PDF；请安装 pypdf>=7,<8") from exc
        try:
            reader = _PypdfReader(str(path), strict=False)
        except Exception as exc:  # noqa: BLE001
            raise ReaderError(f"PDF 打开失败：{path.name}：{exc}") from exc
        if getattr(reader, "is_encrypted", False):
            try:
                unlocked = reader.decrypt("")
            except Exception as exc:  # noqa: BLE001
                raise ReaderError(
                    f"PDF 已加密且无法用空口令打开：{path.name}") from exc
            if not unlocked:
                raise ReaderError(f"PDF 已加密：{path.name}")
        return reader

    def read(self, path: Path, *, entry_id: str, meta: dict) -> Document:
        path = Path(path)
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise ReaderError(f"PDF 读取失败：{path.name}：{exc}") from exc
        if size > self.max_file_mb * 1024 * 1024:
            raise ReaderError(
                f"PDF 超过大小上限 {self.max_file_mb}MB：{path.name}")
        try:
            raw_bytes = path.read_bytes()
        except OSError as exc:
            raise ReaderError(f"PDF 读取失败：{path.name}：{exc}") from exc

        reader = self._open(path)
        has_javascript, attachments = _security_flags(reader)
        try:
            pages = list(reader.pages)
        except Exception as exc:  # noqa: BLE001
            raise ReaderError(f"PDF 页读取失败：{path.name}：{exc}") from exc
        if len(pages) > self.max_pages:
            raise ReaderError(
                f"PDF 超过页数上限 {self.max_pages}：{path.name}")
        if not pages:
            raise ReaderError(f"PDF 无页面：{path.name}")

        raw_texts: list[str] = []
        modes: list[str] = []
        image_counts: list[int] = []
        for page in pages:
            raw, mode = _extract_page_text(page)
            raw_texts.append(clean_page_text(raw))
            modes.append(mode)
            image_counts.append(_count_images(page))

        header_footer, _counts = detect_header_footer(
            raw_texts, ratio=self.header_footer_ratio)
        # 重复的章节标题行可能是 running head：保留全书首次出现，后续页剥离。
        first_seen_chapter: dict[str, int] = {}
        for page_index, text in enumerate(raw_texts):
            for line in text.splitlines():
                if not _chapter_like(line):
                    continue
                key = normalize_line(line)
                if key in header_footer and key not in first_seen_chapter:
                    first_seen_chapter[key] = page_index
        blocks: list[Block] = []
        page_reports: list[dict] = []
        for page_no, text in enumerate(raw_texts, start=1):
            page_key = page_no - 1
            page_header_footer = {
                key for key in header_footer
                if first_seen_chapter.get(key) != page_key}
            page_blocks, page_report = build_page_blocks(
                page_no, text, header_footer=page_header_footer,
                layout_available=modes[page_no - 1] == "layout")
            blocks.extend(page_blocks)
            report = page_metrics(
                text, page=page_no, images=image_counts[page_no - 1],
                mode=modes[page_no - 1])
            report.update({"chapters": page_report["chapters"],
                           "captions": page_report["captions"],
                           "weak_chapter": page_report["weak_chapter"],
                           "multi_column_suspect": _multi_column_suspect(
                               text)})
            page_reports.append(report)

        has_text_layer = any(text.strip() for text in raw_texts)
        metrics = summarize_metrics(page_reports, language=self.language)
        weak = any(report["weak_chapter"] for report in page_reports)
        chapter_count = sum(report["chapters"] for report in page_reports)
        caption_count = sum(report["captions"] for report in page_reports)
        pdf_report = {
            "pages": len(pages),
            "has_text_layer": has_text_layer,
            "needs_ocr": not has_text_layer,
            "extraction_modes": sorted(set(modes)),
            "header_footer_lines": sorted(header_footer),
            "chapters": {"count": chapter_count,
                         "weak_heuristic": bool(weak)},
            "captions": {"count": caption_count},
            "has_javascript": bool(has_javascript),
            "attachments": attachments,
            "multi_column_suspect_pages": [
                report["page"] for report in page_reports
                if report["multi_column_suspect"]],
            "page_metrics": page_reports,
            "metrics": metrics,
        }

        title = str(meta.get("title") or path.stem)
        source_path = str(meta.get("source_path") or path.name)
        if Path(source_path).is_absolute():
            source_path = path.name
        doc_meta = dict(meta)
        doc_meta.update({
            "source_path": source_path,
            "pdf_report": pdf_report,
            "category": meta.get("category"),
            "tags": meta.get("tags") or (),
        })
        provenance = Provenance(
            entry_id=entry_id or path.stem,
            source_type="pdf",
            source_path=source_path,
            source_sha256=hashlib.sha256(raw_bytes).hexdigest(),
            license=str(meta.get("license") or ""),
            updated_at=str(meta.get("updated_at") or ""),
        )
        return Document(
            entry_id=entry_id or path.stem,
            title=title,
            modality="text",
            blocks=blocks,
            provenance=provenance,
            meta=doc_meta,
        )
