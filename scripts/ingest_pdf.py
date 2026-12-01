"""scripts/ingest_pdf.py —— PDF 书籍离线摄取 CLI（⑥-6c）。

流程（知识检索 v1.4 §2.4/§4.2/§4.3/§4.6/§6.5、PDF 设计 v1.0 §4/§6/§8/§9）：
manifest 校验 → PdfReader → 质量门禁 → 渲染 Markdown（页标记/章节/图注）
→ 写待审稿 → 摄取报告 → manifest 更新；`--approve` 按 sample_plan 校验后
移库/改 status。不联网、不调用 LLM、不执行 PDF JS/附件。

用法：
    python scripts/ingest_pdf.py --id <id> [--dry-run] [--force]
    python scripts/ingest_pdf.py --all
    python scripts/ingest_pdf.py --approve <id> --reviewed-pages 1,2,88 \
        --reviewed-figures 88:图3-2
    python scripts/ingest_pdf.py --validate
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import math
import os
import random
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from rag.errors import ReaderError  # noqa: E402
from rag.readers.pdf import PdfReader  # noqa: E402

MANIFEST_SCHEMA_VERSION = 1
CATEGORIES = ("exercise", "nutrition", "faq")
STATUSES = ("pending", "extracted", "approved", "rejected")
STORAGES = ("repo", "external")
LANGUAGES = ("zh", "en")

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_REJECTED = 2
EXIT_EXTRACT = 3
EXIT_CONFLICT = 4

REPLACEMENT_MAX = 0.01
CJK_MIN = 0.30
EMPTY_PAGE_MAX = 0.10
JUMP_MAX = 5.0


class ManifestError(ValueError):
    """manifest 结构/路径/状态非法。"""


@dataclass(frozen=True)
class PdfIngestSettings:
    manifest: Path = ROOT / "knowledge" / "pdf_manifest.json"
    source_dir: Path = ROOT / "knowledge" / "pdfs"
    pending_dir: Path = ROOT / "knowledge" / "_pending"
    external_dir: Path = ROOT / "data" / "knowledge_sources"
    report_dir: Path = ROOT / "data" / "knowledge_sources" / "reports"
    max_file_mb: float = 20.0
    max_pages: int = 300
    min_chars_per_page: int = 200
    header_footer_ratio: float = 0.6
    extractor: str = "pypdf"
    extract_images: bool = False
    review_sample_ratio: float = 0.1


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def _env_path(name: str, default: Path) -> Path:
    raw = os.getenv(name)
    if not raw:
        return default
    path = Path(raw)
    return path if path.is_absolute() else ROOT / path


def load_settings() -> PdfIngestSettings:
    return PdfIngestSettings(
        manifest=_env_path("PDF_MANIFEST", PdfIngestSettings.manifest),
        source_dir=_env_path("PDF_SOURCE_DIR", PdfIngestSettings.source_dir),
        pending_dir=_env_path("PDF_PENDING_DIR", PdfIngestSettings.pending_dir),
        external_dir=_env_path("PDF_EXTERNAL_DIR",
                               PdfIngestSettings.external_dir),
        report_dir=_env_path("PDF_REPORT_DIR", PdfIngestSettings.report_dir),
        max_file_mb=float(os.getenv("PDF_MAX_FILE_MB", "20")),
        max_pages=int(os.getenv("PDF_MAX_PAGES", "300")),
        min_chars_per_page=int(os.getenv("PDF_MIN_CHARS_PER_PAGE", "200")),
        header_footer_ratio=float(os.getenv("PDF_HEADER_FOOTER_RATIO", "0.6")),
        extractor=os.getenv("PDF_EXTRACTOR", "pypdf").strip() or "pypdf",
        extract_images=_env_flag("PDF_EXTRACT_IMAGES"),
        review_sample_ratio=float(os.getenv("PDF_REVIEW_SAMPLE_RATIO", "0.1")),
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def _extractor_version() -> str:
    try:
        return f"pypdf=={importlib.metadata.version('pypdf')}"
    except Exception:  # noqa: BLE001
        return "pypdf"


def resolve_entry_path(entry: dict, settings: PdfIngestSettings) -> Path:
    """按 storage 解析来源文件；禁止绝对路径与越界。"""
    raw = str(entry.get("file") or "").strip()
    if not raw:
        raise ManifestError(f"{entry.get('id')}: file 不能为空")
    file = Path(raw)
    if file.is_absolute() or ".." in file.parts:
        raise ManifestError(f"{entry.get('id')}: file 必须为允许目录内相对路径")
    root = (settings.source_dir if entry.get("storage") == "repo"
            else settings.external_dir)
    candidate = (root / file).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError as exc:
        raise ManifestError(f"{entry.get('id')}: file 越出允许目录") from exc
    return candidate


def output_path(entry: dict, settings: PdfIngestSettings) -> Path:
    if entry.get("storage") == "repo":
        return settings.pending_dir / f"{entry['id']}.md"
    return settings.external_dir / "corpus" / f"{entry['id']}.md"


def approved_path(entry: dict, settings: PdfIngestSettings) -> Path:
    category = str(entry.get("category") or "exercise")
    return settings.source_dir.parent / category / f"{entry['id']}.md"


def load_manifest(path: Path | None = None,
                  settings: PdfIngestSettings | None = None) -> dict:
    target = path or (settings.manifest if settings else
                      PdfIngestSettings.manifest)
    if not target.exists():
        raise ManifestError(f"manifest 不存在：{target}")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ManifestError(f"manifest 读取/解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise ManifestError("manifest 顶层必须是对象")
    return data


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def save_manifest(manifest: dict, path: Path) -> None:
    atomic_write(path, json.dumps(manifest, ensure_ascii=False, indent=2)
                 + "\n")


def validate_manifest(manifest: dict,
                      settings: PdfIngestSettings) -> list[str]:
    errors: list[str] = []
    if manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        errors.append("schema_version 必须为 1")
    sources = manifest.get("sources")
    if not isinstance(sources, list):
        return errors + ["sources 必须是数组"]
    seen: set[str] = set()
    for index, entry in enumerate(sources):
        prefix = f"sources[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{prefix}: 必须是对象")
            continue
        entry_id = str(entry.get("id") or "").strip()
        if not entry_id:
            errors.append(f"{prefix}: id 不能为空")
        elif entry_id in seen:
            errors.append(f"{prefix}: id 重复：{entry_id}")
        seen.add(entry_id)
        if entry.get("category") not in CATEGORIES:
            errors.append(f"{prefix}: category 非法")
        if entry.get("status") not in STATUSES:
            errors.append(f"{prefix}: status 非法")
        if entry.get("storage") not in STORAGES:
            errors.append(f"{prefix}: storage 非法")
        if entry.get("language", "zh") not in LANGUAGES:
            errors.append(f"{prefix}: language 非法")
        if not re.fullmatch(r"[0-9a-f]{64}", str(entry.get("sha256") or "")):
            errors.append(f"{prefix}: sha256 必须是 64 位小写十六进制")
        if not isinstance(entry.get("pages"), int) or entry["pages"] <= 0:
            errors.append(f"{prefix}: pages 必须是正整数")
        if not str(entry.get("license") or "").strip():
            errors.append(f"{prefix}: license 不能为空")
        if not str(entry.get("title") or "").strip():
            errors.append(f"{prefix}: title 不能为空")
        tags = entry.get("tags")
        if not isinstance(tags, list):
            errors.append(f"{prefix}: tags 必须是数组")
        try:
            resolve_entry_path(entry, settings)
        except ManifestError as exc:
            errors.append(str(exc))
    return errors


def find_entry(manifest: dict, entry_id: str) -> dict:
    for entry in manifest.get("sources", []):
        if entry.get("id") == entry_id:
            return entry
    raise ManifestError(f"manifest 中不存在 id：{entry_id}")


def _yaml_value(value: object) -> str:
    text = " ".join(str(value or "").splitlines()).strip()
    if not text:
        return ""
    special_start = set("[]{}#&*!|>'\"%@`-?,")
    if (text[0] in special_start or "]" in text or "[" in text
            or ": " in text):
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return text


def _render_frontmatter(entry: dict, *, pending_sha256: str | None,
                        status: str, pages: int, figures: int,
                        reviewed_pages: list[int], extractor: str) -> str:
    tags = entry.get("tags") or []
    tag_text = "[" + ", ".join(_yaml_value(tag) for tag in tags) + "]"
    lines = [
        "---",
        f"id: {_yaml_value(entry['id'])}",
        f"title: {_yaml_value(entry.get('title'))}",
        f"category: {_yaml_value(entry.get('category'))}",
        f"tags: {tag_text}",
        "aliases: []",
        f"source: {_yaml_value(entry.get('source') or entry.get('title'))}",
        "confidence: high",
        f"updated_at: {date.today().isoformat()}",
        f"status: {status}",
        "source_type: pdf",
        f"storage: {_yaml_value(entry.get('storage'))}",
        f"source_pdf: {_yaml_value(entry.get('file'))}",
        f"pdf_sha256: {_yaml_value(entry.get('sha256'))}",
    ]
    if pending_sha256 is not None:
        lines.append(f"pending_sha256: {pending_sha256}")
    lines.extend([
        f"pages: {pages}",
        f"figures: {figures}",
        f"reviewed_pages: [{', '.join(str(page) for page in reviewed_pages)}]",
        f"review_notes: {_yaml_value(entry.get('review_notes') or '')}",
        f"extractor: {extractor}",
        "---",
        "",
    ])
    return "\n".join(lines)


def render_markdown(doc, entry: dict, *, pending_sha256: str | None,
                    status: str = "pending", pages: int = 0,
                    figures: int = 0, reviewed_pages: list[int] | None = None,
                    extractor: str = "pypdf") -> str:
    report = doc.meta.get("pdf_report") or {}
    pages = pages or int(report.get("pages") or 0)
    figures = figures or int((report.get("captions") or {}).get("count") or 0)
    reviewed = list(reviewed_pages or entry.get("reviewed_pages") or [])
    lines = [_render_frontmatter(
        entry, pending_sha256=pending_sha256, status=status, pages=pages,
        figures=figures, reviewed_pages=reviewed, extractor=extractor)]
    current_page: int | None = None
    for block in doc.blocks:
        page = (block.locator or {}).get("page")
        if page is not None and page != current_page:
            lines.append(f"<!-- page: {page} -->")
            current_page = page
        text = (block.text or "").strip()
        if not text:
            continue
        if block.kind == "heading":
            lines.append(f"## {text}")
        else:
            lines.append(text)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def canonical_pending_hash(text: str) -> str:
    """生成稿 hash：剔除 pending_sha256 行后计算（批准时可复算）。"""
    lines = [line for line in text.splitlines()
             if not line.startswith("pending_sha256:")]
    return sha256_text("\n".join(lines))


def render_extracted(doc, entry: dict, *, extractor: str) -> tuple[str, str]:
    base = render_markdown(doc, entry, pending_sha256=None,
                           status="pending", extractor=extractor)
    digest = canonical_pending_hash(base)
    text = render_markdown(doc, entry, pending_sha256=digest,
                           status="pending", extractor=extractor)
    return text, digest


def _sample_pages(pages: int, ratio: float, seed: str) -> list[int]:
    count = max(1, math.ceil(pages * ratio))
    count = min(count, pages)
    required: list[int] = []
    for page in (1, 2, pages - 1, pages, (pages + 1) // 2,
                 (pages + 2) // 2):
        if 1 <= page <= pages and page not in required:
            required.append(page)
    # 首/中/末为必审页，不因 10% 取整被截掉。
    count = max(count, len(required))
    if count <= len(required):
        return sorted(required)
    candidates = [page for page in range(1, pages + 1)
                  if page not in required]
    random.Random(seed).shuffle(candidates)
    required.extend(candidates[:count - len(required)])
    return sorted(required)


def build_sample_plan(doc, entry: dict, ratio: float) -> dict:
    report = doc.meta.get("pdf_report") or {}
    pages = int(report.get("pages") or entry.get("pages") or 0)
    required = _sample_pages(pages, ratio, str(entry.get("id") or ""))
    figures = []
    for block in doc.blocks:
        if block.kind != "caption":
            continue
        ref = str((block.meta or {}).get("figure_ref") or "").strip()
        figures.append({"page": int((block.locator or {}).get("page") or 0),
                        "ref": ref})
    random.Random(str(entry.get("id") or "")).shuffle(figures)
    figures = figures[:10]
    return {"required_pages": required, "required_count": len(required),
            "figure_samples": figures}


def evaluate_quality(report: dict, entry: dict,
                     settings: PdfIngestSettings) -> dict:
    metrics = report.get("metrics") or {}
    reasons: list[dict] = []
    warnings: list[str] = []

    def reject(metric: str, actual: float, threshold: float,
               advice: str) -> None:
        reasons.append({"metric": metric, "actual": actual,
                        "threshold": threshold, "advice": advice})

    if not report.get("has_text_layer"):
        reject("has_text_layer", 0, 1, "扫描件需外部 OCR 后再摄取")
    if metrics.get("median_chars", 0) < settings.min_chars_per_page:
        reject("median_chars", metrics.get("median_chars", 0),
               settings.min_chars_per_page,
               "重新导出带文本层的 PDF 或 OCR")
    if metrics.get("replacement_ratio", 0) > REPLACEMENT_MAX:
        reject("replacement_ratio", metrics.get("replacement_ratio", 0),
               REPLACEMENT_MAX, "重新导出带 ToUnicode 的 PDF")
    language = entry.get("language") or "zh"
    if language == "zh" and metrics.get("cjk_ratio", 0) < CJK_MIN:
        reject("cjk_ratio", metrics.get("cjk_ratio", 0), CJK_MIN,
               "检查中文字体/编码映射，必要时外部 OCR")
    if metrics.get("empty_page_rate", 0) > EMPTY_PAGE_MAX:
        reject("empty_page_rate", metrics.get("empty_page_rate", 0),
               EMPTY_PAGE_MAX, "检查扫描页/空白页来源")
    if metrics.get("max_adjacent_jump", 0) > JUMP_MAX:
        warnings.append("相邻页字符数突变 >5×，需人工判断")
    if report.get("multi_column_suspect_pages"):
        warnings.append("疑似多栏页：" + ",".join(
            str(page) for page in report["multi_column_suspect_pages"]))
    if report.get("has_javascript"):
        warnings.append("PDF 含 JavaScript/OpenAction，已不执行，仅报告")
    if report.get("attachments"):
        warnings.append(f"PDF 含 {report['attachments']} 个附件，已忽略")
    decision = "rejected" if reasons else (
        "anomaly" if warnings else "extracted")
    return {"decision": decision, "reasons": reasons, "warnings": warnings}


def report_path(entry: dict, settings: PdfIngestSettings,
                source_sha: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return settings.report_dir / (
        f"{entry['id']}-{source_sha[:8]}-{stamp}.json")


def _write_report(entry: dict, report: dict, settings: PdfIngestSettings,
                  source_sha: str) -> Path:
    path = report_path(entry, settings, source_sha)
    atomic_write(path, json.dumps(report, ensure_ascii=False, indent=2)
                 + "\n")
    return path


def _entry_summary(entry: dict, decision: str, output: str | None,
                   report: str | None, reasons: list[dict]) -> dict:
    return {"id": entry.get("id"), "status": decision,
            "output": output, "report": report, "reasons": reasons}


def ingest_entry(entry: dict, settings: PdfIngestSettings, *,
                 force: bool = False, dry_run: bool = False,
                 file_override: str | Path | None = None) -> dict:
    if settings.extract_images:
        raise ManifestError("⑥-6 不做内嵌图导出；--extract-images 延 ⑥-7")
    if settings.extractor != "pypdf":
        raise ManifestError(
            f"PDF_EXTRACTOR 仅支持 pypdf，实际：{settings.extractor}")
    path = (Path(file_override).resolve() if file_override
            else resolve_entry_path(entry, settings))
    if not path.is_file():
        raise ManifestError(f"{entry['id']}: PDF 不存在：{path}")
    started = time.perf_counter()
    source_sha = sha256_bytes(path.read_bytes())
    if entry.get("status") == "approved" and source_sha == entry.get("sha256") \
            and not force:
        return _entry_summary(entry, "skipped", None, None, [])
    if entry.get("status") == "approved" and source_sha != entry.get("sha256") \
            and not force:
        raise FileExistsError(
            f"{entry['id']}: 已批准源文件 hash 变化，需 --force 重摄取")

    reader = PdfReader(max_file_mb=settings.max_file_mb,
                       max_pages=settings.max_pages,
                       header_footer_ratio=settings.header_footer_ratio,
                       language=entry.get("language") or "zh")
    meta = {"title": entry.get("title"), "category": entry.get("category"),
            "tags": entry.get("tags") or [], "license": entry.get("license"),
            "source": entry.get("source"), "updated_at": date.today().isoformat(),
            "source_path": (f"knowledge/pdfs/{entry['file']}"
                            if entry.get("storage") == "repo"
                            else f"{entry['id']}.pdf")}
    try:
        doc = reader.read(path, entry_id=str(entry["id"]), meta=meta)
    except ReaderError as exc:
        # 提取失败 ≠ 门禁拒绝：不改 manifest 状态，报告留痕后由 CLI 映射 exit 3。
        if not dry_run:
            _write_report(entry, {
                "id": entry["id"], "sha256": source_sha,
                "file": entry.get("file"), "decision": "error",
                "errors": [str(exc)], "duration_s": round(
                    time.perf_counter() - started, 3),
            }, settings, source_sha)
        raise
    report = doc.meta.get("pdf_report") or {}
    quality = evaluate_quality(report, entry, settings)
    sample_plan = build_sample_plan(doc, entry,
                                    settings.review_sample_ratio)
    extractor = _extractor_version()
    report_payload = {
        "id": entry["id"], "sha256": source_sha, "file": entry.get("file"),
        "extractor": extractor,
        "extraction_mode": ",".join(report.get("extraction_modes") or []),
        "pages": report.get("pages"), "decision": quality["decision"],
        "metrics": report.get("metrics"),
        "page_anomalies": (report.get("metrics") or {}).get("anomalies", []),
        "chapters": report.get("chapters"), "captions": report.get("captions"),
        "has_javascript": report.get("has_javascript", False),
        "attachments": report.get("attachments", 0),
        "multi_column_suspect_pages": report.get(
            "multi_column_suspect_pages", []),
        "sample_plan": sample_plan, "warnings": quality["warnings"],
        "reasons": quality["reasons"], "dry_run": dry_run,
        "settings": {
            "max_file_mb": settings.max_file_mb,
            "max_pages": settings.max_pages,
            "min_chars_per_page": settings.min_chars_per_page,
            "header_footer_ratio": settings.header_footer_ratio,
            "review_sample_ratio": settings.review_sample_ratio,
            "extractor": settings.extractor,
            "language": entry.get("language") or "zh",
        },
        "duration_s": round(time.perf_counter() - started, 3),
        "pending_sha256": None, "output": None,
    }
    if quality["decision"] == "rejected":
        entry.update({"status": "rejected",
                      "has_text_layer": report.get("has_text_layer", False),
                      "pages": report.get("pages"),
                      "figures": (report.get("captions") or {}).get("count", 0)})
        report_file = None if dry_run else str(_write_report(
            entry, report_payload, settings, source_sha))
        if not dry_run:
            save_manifest({"schema_version": MANIFEST_SCHEMA_VERSION,
                           "sources": _manifest_sources(entry, settings)},
                          settings.manifest)
        return _entry_summary(entry, "rejected", None, report_file,
                              quality["reasons"])

    text, digest = render_extracted(doc, entry, extractor=extractor)
    report_payload["pending_sha256"] = digest
    out = output_path(entry, settings)
    report_payload["output"] = str(out)
    report_file = None if dry_run else str(_write_report(
        entry, report_payload, settings, source_sha))
    if not dry_run:
        atomic_write(out, text)
        entry.update({"status": "extracted", "sha256": source_sha,
                      "pending_sha256": digest,
                      "pages": report.get("pages"),
                      "has_text_layer": report.get("has_text_layer", True),
                      "figures": (report.get("captions") or {}).get("count", 0),
                      "extractor": extractor})
        save_manifest({"schema_version": MANIFEST_SCHEMA_VERSION,
                       "sources": _manifest_sources(entry, settings)},
                      settings.manifest)
    return _entry_summary(entry, quality["decision"], str(out), report_file,
                          quality["reasons"])


def _manifest_sources(current: dict, settings: PdfIngestSettings) -> list:
    """读取当前 manifest 并替换同 id 条目（保留其他条目/未知字段）。"""
    try:
        manifest = load_manifest(settings=settings)
    except ManifestError as exc:
        raise ManifestError(
            "manifest 读取失败，拒绝用单条覆盖整表；请先修复 manifest") from exc
    sources = manifest.get("sources", [])
    for index, entry in enumerate(sources):
        if entry.get("id") == current.get("id"):
            sources[index] = current
            break
    else:
        sources.append(current)
    return sources


def _latest_report(entry_id: str,
                   settings: PdfIngestSettings) -> dict | None:
    if not settings.report_dir.exists():
        return None
    files = sorted(settings.report_dir.glob(f"{entry_id}-*.json"),
                   reverse=True)
    for path in files:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return None


def approve_entry(entry: dict, settings: PdfIngestSettings, *,
                  reviewed_pages: list[int], reviewed_figures: list[str],
                  notes: str = "", waive_hash: bool = False,
                  waiver: str = "", dry_run: bool = False) -> dict:
    if entry.get("status") != "extracted":
        raise ManifestError(f"{entry['id']}: 仅 extracted 可批准")
    out = output_path(entry, settings)
    if not out.is_file():
        raise ManifestError(f"{entry['id']}: 待审稿不存在：{out}")
    text = out.read_text(encoding="utf-8")
    current_hash = canonical_pending_hash(text)
    if not waive_hash and current_hash != entry.get("pending_sha256"):
        raise ManifestError(
            f"{entry['id']}: 稿 hash 与 pending_sha256 不一致（人工修补需 --waive-hash）")
    report = _latest_report(str(entry["id"]), settings) or {}
    plan = report.get("sample_plan") or {}
    required = plan.get("required_pages") or []
    pages = int(entry.get("pages") or report.get("pages") or 0)
    required_count = int(plan.get("required_count") or max(
        1, math.ceil(pages * settings.review_sample_ratio)))
    missing = [page for page in required if page not in reviewed_pages]
    figure_refs = {str(item.get("ref") or "").replace(" ", "")
                   for item in plan.get("figure_samples", [])}
    reviewed_figure_refs = {item.split(":", 1)[-1].replace(" ", "")
                            for item in reviewed_figures}
    missing_figures = [ref for ref in figure_refs
                       if ref not in reviewed_figure_refs]
    if (len(reviewed_pages) < required_count or missing
            or missing_figures) and not waiver:
        raise ManifestError(
            "批准门槛未满足：抽样页不足/缺首中末页/图注样本不足"
            f"（需 {required_count} 页，缺页 {missing}，缺图注 {missing_figures}）")
    entry["reviewed_pages"] = sorted(set(reviewed_pages))
    entry["review_notes"] = notes or entry.get("review_notes") or ""
    if waiver:
        entry["review_notes"] += f" [waiver] {waiver}"
    entry["status"] = "approved"
    if not dry_run:
        updated = _replace_frontmatter_status(
            text, status="approved", reviewed_pages=entry["reviewed_pages"],
            review_notes=entry["review_notes"])
        if entry.get("storage") == "repo":
            target = approved_path(entry, settings)
            atomic_write(target, updated)
            out.unlink(missing_ok=True)
        else:
            atomic_write(out, updated)
        save_manifest({"schema_version": MANIFEST_SCHEMA_VERSION,
                       "sources": _manifest_sources(entry, settings)},
                      settings.manifest)
    return {"id": entry["id"], "status": "approved",
            "output": str(approved_path(entry, settings)
                          if entry.get("storage") == "repo" else out),
            "reviewed_pages": entry["reviewed_pages"]}


def _replace_frontmatter_status(text: str, *, status: str,
                                reviewed_pages: list[int],
                                review_notes: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    in_front = False
    for index, line in enumerate(lines):
        if index == 0 and line.strip() == "---":
            in_front = True
            out.append(line)
            continue
        if in_front and line.strip() == "---":
            out.append(line)
            in_front = False
            continue
        if in_front and line.startswith("status:"):
            out.append(f"status: {status}")
        elif in_front and line.startswith("reviewed_pages:"):
            out.append("reviewed_pages: ["
                       + ", ".join(str(page) for page in reviewed_pages) + "]")
        elif in_front and line.startswith("review_notes:"):
            out.append(f"review_notes: {_yaml_value(review_notes)}")
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def validate_sources(manifest: dict,
                     settings: PdfIngestSettings) -> list[str]:
    """--validate 额外检查：PDF 存在且 sha256 与登记一致。"""
    errors: list[str] = []
    for entry in manifest.get("sources", []):
        try:
            path = resolve_entry_path(entry, settings)
        except ManifestError as exc:
            errors.append(str(exc))
            continue
        if not path.is_file():
            errors.append(f"{entry.get('id')}: PDF 不存在：{path}")
            continue
        actual = sha256_bytes(path.read_bytes())
        if actual != entry.get("sha256"):
            errors.append(
                f"{entry.get('id')}: sha256 不匹配（登记 {entry.get('sha256')}，"
                f"实际 {actual}）")
    return errors


def validate_command(settings: PdfIngestSettings) -> int:
    try:
        manifest = load_manifest(settings=settings)
        errors = validate_manifest(manifest, settings)
        if not errors:
            errors = validate_sources(manifest, settings)
    except ManifestError as exc:
        print(json.dumps({"ok": False, "errors": [str(exc)]},
                         ensure_ascii=False, indent=2))
        return EXIT_USAGE
    print(json.dumps({"ok": not errors, "sources": len(
        manifest.get("sources", [])), "errors": errors},
        ensure_ascii=False, indent=2))
    return EXIT_OK if not errors else EXIT_USAGE


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PDF 书籍离线摄取")
    parser.add_argument("--id", default=None)
    parser.add_argument("--file", default=None,
                        help="显式调试 PDF 路径（仍要求 manifest 在册）")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--approve", default=None)
    parser.add_argument("--validate", action="store_true")
    parser.add_argument("--manifest", default=None)
    parser.add_argument("--source-dir", default=None)
    parser.add_argument("--pending-dir", default=None)
    parser.add_argument("--external-dir", default=None)
    parser.add_argument("--report-dir", default=None)
    parser.add_argument("--reviewed-pages", default="")
    parser.add_argument("--reviewed-figures", default="")
    parser.add_argument("--notes", default="")
    parser.add_argument("--waive-hash", action="store_true")
    parser.add_argument("--waiver", default="")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--extract-images", action="store_true")
    args = parser.parse_args([] if argv is None else argv)

    settings = load_settings()
    overrides = {
        "manifest": args.manifest, "source_dir": args.source_dir,
        "pending_dir": args.pending_dir, "external_dir": args.external_dir,
        "report_dir": args.report_dir,
    }
    if any(overrides.values()):
        values = {**settings.__dict__}
        for key, value in overrides.items():
            if value:
                values[key] = Path(value)
        if args.extract_images:
            values["extract_images"] = True
        settings = PdfIngestSettings(**values)
    if args.extract_images:
        settings = PdfIngestSettings(
            **{**settings.__dict__, "extract_images": True})
    if settings.extract_images:
        print(json.dumps({"ok": False,
                          "error": "⑥-6 不做内嵌图导出；延 ⑥-7"},
                         ensure_ascii=False, indent=2))
        return EXIT_USAGE
    if settings.extractor != "pypdf":
        print(json.dumps({"ok": False,
                          "error": f"PDF_EXTRACTOR 仅支持 pypdf：{settings.extractor}"},
                         ensure_ascii=False, indent=2))
        return EXIT_USAGE
    if args.validate:
        return validate_command(settings)
    try:
        manifest = load_manifest(settings=settings)
        errors = validate_manifest(manifest, settings)
        if errors:
            print(json.dumps({"ok": False, "errors": errors},
                             ensure_ascii=False, indent=2))
            return EXIT_USAGE
    except ManifestError as exc:
        print(json.dumps({"ok": False, "error": str(exc)},
                         ensure_ascii=False, indent=2))
        return EXIT_USAGE

    if args.approve:
        try:
            entry = find_entry(manifest, args.approve)
            pages = [int(item) for item in args.reviewed_pages.split(",")
                     if item.strip()]
            figures = [item.strip() for item in
                       args.reviewed_figures.split(",") if item.strip()]
            result = approve_entry(entry, settings, reviewed_pages=pages,
                                   reviewed_figures=figures,
                                   notes=args.notes,
                                   waive_hash=args.waive_hash,
                                   waiver=args.waiver,
                                   dry_run=args.dry_run)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return EXIT_OK
        except ManifestError as exc:
            print(json.dumps({"ok": False, "error": str(exc)},
                             ensure_ascii=False, indent=2))
            return EXIT_CONFLICT

    targets = ([args.id] if args.id else
               [entry["id"] for entry in manifest["sources"]]
               if args.all else [])
    if not targets:
        print(json.dumps({"ok": False,
                          "error": "需要 --id / --all / --approve / --validate 之一"},
                         ensure_ascii=False, indent=2))
        return EXIT_USAGE
    exit_code = EXIT_OK
    results = []
    for entry_id in targets:
        try:
            entry = find_entry(manifest, entry_id)
            result = ingest_entry(entry, settings, force=args.force,
                                  dry_run=args.dry_run,
                                  file_override=args.file)
            results.append(result)
            if result["status"] == "rejected":
                exit_code = max(exit_code, EXIT_REJECTED)
        except FileExistsError as exc:
            results.append({"id": entry_id, "error": str(exc)})
            exit_code = max(exit_code, EXIT_CONFLICT)
        except ReaderError as exc:
            results.append({"id": entry_id, "error": str(exc)})
            exit_code = max(exit_code, EXIT_EXTRACT)
        except ManifestError as exc:
            results.append({"id": entry_id, "error": str(exc)})
            exit_code = max(exit_code, EXIT_USAGE)
    print(json.dumps({"ok": exit_code == EXIT_OK, "results": results},
                     ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
