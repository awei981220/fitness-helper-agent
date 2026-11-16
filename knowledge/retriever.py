"""knowledge/retriever.py —— 知识库最小检索器（2A/B2-1 item 6）

- Markdown 保持全文，仅加最小 frontmatter（id / exercise_id 映射）；
- KnowledgeRetriever.get(entry_id) 返回条目 dict（含 exercise_id），
  供 catalog ↔ knowledge 映射校验与后续 agent 知识适配器使用；
- 纯 Python、框架无关；不依赖 storage（knowledge 是独立知识层）。

frontmatter 解析刻意最小化（逐行 key: value），不引入 YAML 依赖。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

DEFAULT_KNOWLEDGE_DIR = Path(__file__).resolve().parent

_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)


def _parse_frontmatter(text: str) -> tuple[dict, str]:
    """返回 (frontmatter dict, 正文)。无 frontmatter 时返回 ({}, 原文)。"""
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}, text
    meta = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            meta[key.strip()] = value.strip()
    return meta, text[m.end():]


class KnowledgeRetriever:
    """按 entry id 检索知识条目（MVP：文件名/id 精确匹配）。"""

    def __init__(self, knowledge_dir: str | os.PathLike | None = None) -> None:
        self.dir = Path(knowledge_dir) if knowledge_dir else DEFAULT_KNOWLEDGE_DIR

    def get(self, entry_id: str) -> dict | None:
        """按 id 查条目；返回 dict(id, exercise_id, title, content, path)。

        2A/B2-1：exercise 类条目带 exercise_id，与 exercises 目录 slug 对应。
        """
        for md in sorted(self.dir.rglob("*.md")):
            text = md.read_text(encoding="utf-8")
            meta, body = _parse_frontmatter(text)
            if meta.get("id") != entry_id:
                continue
            title = next((ln.lstrip("# ").strip() for ln in body.splitlines()
                          if ln.startswith("#")), md.stem)
            return {"id": entry_id,
                    "exercise_id": meta.get("exercise_id"),
                    "title": title, "content": body.strip(), "path": str(md)}
        return None

    def list_exercise_entries(self) -> list[dict]:
        """全部带 exercise_id 映射的条目（catalog ↔ knowledge 映射核对用）。"""
        entries = []
        for md in sorted((self.dir / "exercises").glob("*.md")):
            text = md.read_text(encoding="utf-8")
            meta, _ = _parse_frontmatter(text)
            if meta.get("id"):
                entries.append({"id": meta["id"],
                                "exercise_id": meta.get("exercise_id"),
                                "path": str(md)})
        return entries
