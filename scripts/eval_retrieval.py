"""scripts/eval_retrieval.py —— BM25 检索评测（⑥-2，确定性、可进 CI）。

读取知识库 → 分块 → 内存索引 → 对 golden query 计算 recall@k / MRR /
负样本误召回；低于门槛退出码 1，并输出报告到 `docs/检索评测/`。

用法（项目根目录）：
    python scripts/eval_retrieval.py --mode bm25 --k 3
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from rag.errors import SkipSourceError
from rag.ingest import iter_markdown_files
from rag.query import Retriever
from rag.readers.markdown import MarkdownReader
from rag.registry import build_chunker
from rag.stores.memory import InMemoryStore

DEFAULT_QUERIES = ROOT / "tests" / "fixtures" / "knowledge_queries.json"
DEFAULT_OUT_DIR = ROOT / "docs" / "检索评测"
MIN_RECALL = 0.70
MAX_NEGATIVE_RATE = 0.25


def load_queries(path: str | Path) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("queries 文件必须是 JSON 数组")
    return data


def load_chunks(knowledge_dirs: list[str | Path], *, max_chars: int = 600):
    reader = MarkdownReader()
    chunks = []
    for directory in knowledge_dirs:
        for path in iter_markdown_files(directory):
            try:
                doc = reader.read(path, entry_id=path.stem,
                                  meta={"root": str(directory)})
            except SkipSourceError:
                continue
            chunker = build_chunker("auto", doc)
            chunks.extend(chunker.chunk(doc, max_chars=max_chars))
    return chunks


def evaluate(
    knowledge_dirs: list[str | Path],
    queries: list[dict],
    *,
    k: int = 3,
    max_chars: int = 600,
    min_bm25: float = 0.0,
) -> dict:
    store = InMemoryStore()
    store.build(load_chunks(knowledge_dirs, max_chars=max_chars), {})
    retriever = Retriever(store, None, top_k=k, min_bm25=min_bm25)
    rows = []
    positive = 0
    hit_count = 0
    reciprocal = 0.0
    negative = 0
    false_negative = 0
    cross_total = 0
    cross_full = 0
    for item in queries:
        query = str(item.get("query", ""))
        expected = list(item.get("expected") or [])
        hits = retriever.search(query, k=k)
        # recall@k 按条目去重：同一 entry 的多个块只占一个名额。
        unique: list[str] = []
        for hit in hits:
            if hit.chunk.entry_id not in unique:
                unique.append(hit.chunk.entry_id)
        if expected:
            positive += 1
            rank = next((index for index, entry in enumerate(unique[:k])
                         if entry in expected), None)
            ok = rank is not None
            hit_count += 1 if ok else 0
            reciprocal += 1.0 / (rank + 1) if ok else 0.0
            all_expected = all(entry in unique[:k] for entry in expected)
            if len(expected) > 1:
                cross_total += 1
                cross_full += 1 if all_expected else 0
            rows.append({"id": item.get("id"), "query": query,
                         "expected": expected, "hits": unique, "ok": ok,
                         "all_expected": all_expected,
                         "rank": None if rank is None else rank + 1})
        else:
            negative += 1
            false = bool(unique)
            false_negative += 1 if false else 0
            rows.append({"id": item.get("id"), "query": query,
                         "expected": [], "hits": unique, "ok": not false,
                         "all_expected": True, "rank": None})
    recall = hit_count / positive if positive else 0.0
    mrr = reciprocal / positive if positive else 0.0
    false_rate = false_negative / negative if negative else 0.0
    return {
        "k": k,
        "min_bm25": min_bm25,
        "positive": positive,
        "negative": negative,
        "hit": hit_count,
        "recall": recall,
        "mrr": mrr,
        "negative_false_rate": false_rate,
        "cross_total": cross_total,
        "cross_full": cross_full,
        "cross_full_rate": cross_full / cross_total if cross_total else 0.0,
        "rows": rows,
    }


def render_report(result: dict, *, mode: str, queries_hash: str = "") -> str:
    lines = [
        f"# 检索评测：{mode}（{date.today().isoformat()}）",
        "",
        f"- **评测集**：`tests/fixtures/knowledge_queries.json`，sha256 `{queries_hash}`",
        "- **指标口径**：recall@k 按**条目去重**（同一 entry 多块只占一名，"
        "期望条目任一命中即算命中）；负样本 = top-k 无任何条目。",
        f"- **准入阈值**：评估用 `min_bm25={result['min_bm25']:.1f}`"
        "（0 = 纯排序质量；线上默认 1.0），负样本误召回按同口径统计。",
        "",
        f"- recall@{result['k']}：{result['recall']:.3f}（门槛 ≥ {MIN_RECALL:.2f}）",
        f"- MRR：{result['mrr']:.3f}",
        f"- 负样本误召回率：{result['negative_false_rate']:.3f}"
        f"（门槛 ≤ {MAX_NEGATIVE_RATE:.2f}）",
        f"- 跨条目全命中：{result['cross_full']}/{result['cross_total']}"
        f"（{result['cross_full_rate']:.3f}，仅记录，不设门槛）",
        f"- 正样本 {result['positive']} / 负样本 {result['negative']}",
        "",
        "| ID | 查询 | 期望 | Top-k（条目去重） | 结果 |",
        "|---|---|---|---|---|",
    ]
    for row in result["rows"]:
        hits = ", ".join(row["hits"]) or "—"
        anchor = "（跨）" if len(row["expected"]) > 1 else ""
        lines.append(
            f"| {row['id']} | {row['query']} | {', '.join(row['expected']) or '（负）'} "
            f"| {hits} | {'✅' if row['ok'] else '❌'}{anchor} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BM25 检索评测")
    parser.add_argument("--mode", choices=("bm25",), default="bm25")
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--knowledge-dir", action="append", default=None)
    parser.add_argument("--queries", default=str(DEFAULT_QUERIES))
    parser.add_argument("--out", default=None)
    parser.add_argument("--min-bm25", type=float, default=0.0,
                        help="准入阈值；0=纯排序，1.0=线上默认")
    args = parser.parse_args(argv)
    dirs = args.knowledge_dir or [str(ROOT / "knowledge")]
    result = evaluate(dirs, load_queries(args.queries), k=args.k,
                      min_bm25=args.min_bm25)
    queries_hash = hashlib.sha256(
        Path(args.queries).read_bytes()).hexdigest()
    report = render_report(result, mode=args.mode, queries_hash=queries_hash)
    out = Path(args.out) if args.out else (
        DEFAULT_OUT_DIR / f"{date.today().isoformat()}-{args.mode}.md")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    print(json.dumps({key: result[key] for key in
                      ("k", "min_bm25", "positive", "negative", "hit", "recall",
                       "mrr", "negative_false_rate", "cross_total", "cross_full",
                       "cross_full_rate")}, ensure_ascii=False, indent=2))
    ok = (result["recall"] >= MIN_RECALL
          and result["negative_false_rate"] <= MAX_NEGATIVE_RATE)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
