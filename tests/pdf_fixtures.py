"""合成 PDF fixture（⑥-6a）：自有文本、无版权内容。

只构造标准库可写的最小 PDF（Helvetica 文本层），供 `PdfReader` 读取测试；
不提交二进制大文件，测试时写到临时目录。图片等变体在 ⑥-6c 再加；
加密变体由测试内的 pypdf PdfWriter 构造，不放进本生成器。
"""

from __future__ import annotations

from pathlib import Path


def _escape(text: str) -> str:
    return (text.replace("\\", "\\\\").replace("(", "\\(")
            .replace(")", "\\)"))


def _content_stream(lines: list[str]) -> bytes:
    parts = ["BT", "/F1 12 Tf", "14 TL", "72 740 Td"]
    for index, line in enumerate(lines):
        if index:
            parts.append("T*")
        if line:
            parts.append(f"({_escape(line)}) Tj")
    parts.append("ET")
    return ("\n".join(parts) + "\n").encode("latin-1")


def build_pdf(pages: list[list[str]], *, title: str = "Synthetic") -> bytes:
    """构造多页 PDF；每页为若干文本行（空串表示空行）。"""
    if not pages:
        raise ValueError("pages 不能为空")
    objects: list[bytes] = []

    def add(payload: bytes) -> int:
        objects.append(payload)
        return len(objects)  # 1-based object id

    # 先占位 1 Catalog / 2 Pages / 3 Font，之后回填引用
    catalog_id = add(b"")
    pages_id = add(b"")
    font_id = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids: list[int] = []
    for lines in pages:
        content = _content_stream(lines)
        content_id = add(
            b"<< /Length " + str(len(content)).encode("ascii")
            + b" >>\nstream\n" + content + b"endstream")
        page_id = add(
            f"<< /Type /Page /Parent {pages_id} 0 R"
            f" /MediaBox [0 0 612 792]"
            f" /Resources << /Font << /F1 {font_id} 0 R >> >>"
            f" /Contents {content_id} 0 R >>".encode("ascii"))
        page_ids.append(page_id)
    kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    objects[catalog_id - 1] = (
        f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii"))
    objects[pages_id - 1] = (
        f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>"
        .encode("ascii"))

    body = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = []
    for object_id, payload in enumerate(objects, start=1):
        offsets.append(len(body))
        body.extend(f"{object_id} 0 obj\n".encode("ascii"))
        body.extend(payload)
        body.extend(b"\nendobj\n")
    xref_offset = len(body)
    body.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    body.extend(b"0000000000 65535 f \n")
    for offset in offsets:
        body.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    body.extend(
        f"trailer\n<< /Size {len(objects) + 1}"
        f" /Root {catalog_id} 0 R /Title ({_escape(title)}) >>\n"
        f"startxref\n{xref_offset}\n%%EOF\n".encode("ascii"))
    return bytes(body)


def write_pdf(path: str | Path, pages: list[list[str]], *,
              title: str = "Synthetic") -> Path:
    target = Path(path)
    target.write_bytes(build_pdf(pages, title=title))
    return target
