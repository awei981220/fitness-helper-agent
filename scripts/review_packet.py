#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DSH 审查包生成器（只读）。

用途：把"自上次评审基线以来发生的一切变更"打包成一份可复现的快照，
供只读审查会话使用。审查者只依赖这份快照 + 设计文档下结论，避免
"边写边审"和"审错版本"。

用法：
    python scripts/review_packet.py                  # 输出审查包（Markdown）
    python scripts/review_packet.py --check          # 有未评审变更时退出码 1
    python scripts/review_packet.py --base <sha>     # 临时覆盖台账基线
    python scripts/review_packet.py --ids B1-9,B1-1  # 附带对应设计条款原文
    python scripts/review_packet.py --no-diff        # 只看清单，不带完整 diff
    python scripts/review_packet.py --out packet.md  # 写入文件（UTF-8）
    python scripts/review_packet.py --update-baseline  # 评审通过后推进基线

基线来源：docs/评审/评审台账.md 中的标记行
    <!-- review-baseline: <sha> -->
审查记录目录 docs/评审/ 自身不计入"待评审变更"，避免报告一落盘就触发误报。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REVIEW_DIR = "docs/评审"
LEDGER = ROOT / REVIEW_DIR / "评审台账.md"
PLAN = ROOT / "docs" / "阶段1复审结论与整改方案.md"
BASELINE_MARK = re.compile(r"<!--\s*review-baseline:\s*([0-9a-fA-F]{7,40})\s*-->")
EXCLUDE_REVIEW = f":(exclude){REVIEW_DIR}"
MAX_UNTRACKED_BYTES = 64 * 1024
MAX_PACKET_BYTES = 400 * 1024


def default_test_command() -> str:
    """优先使用项目 .venv（含 alembic 等依赖），避免误用系统 Python。"""
    for rel, exe in ((".venv/Scripts/python.exe", ".venv\\Scripts\\python.exe"),
                     (".venv/bin/python", ".venv/bin/python")):
        if (ROOT / rel).exists():
            return f"{exe} -B -m unittest discover -s tests"
    return "python -B -m unittest discover -s tests"


def _git_env() -> dict[str, str]:
    """只读会话里禁止 git 刷新索引（否则会尝试写 .git/index）。"""
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def git(*args: str) -> str:
    """执行 git 命令并返回解码后的 stdout；失败直接终止。"""
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-c", "color.ui=false", *args],
        cwd=str(ROOT),
        capture_output=True,
        env=_git_env(),
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise SystemExit(f"git {' '.join(args)} 失败（退出码 {proc.returncode}）：{err}")
    return proc.stdout.decode("utf-8", "replace")


def git_ok(*args: str) -> bool:
    proc = subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True, env=_git_env())
    return proc.returncode == 0


def read_baseline() -> str | None:
    """从台账中读取评审基线。"""
    if not LEDGER.exists():
        return None
    match = BASELINE_MARK.search(LEDGER.read_text(encoding="utf-8"))
    return match.group(1) if match else None


def update_baseline(sha: str) -> None:
    """把台账里的基线标记替换为给定提交。"""
    if not LEDGER.exists():
        raise SystemExit(f"台账不存在：{LEDGER.relative_to(ROOT)}")
    text = LEDGER.read_text(encoding="utf-8")
    marker = f"<!-- review-baseline: {sha} -->"
    if not BASELINE_MARK.search(text):
        raise SystemExit("台账缺少 <!-- review-baseline: ... --> 标记行")
    text = BASELINE_MARK.sub(marker, text, count=1)
    LEDGER.write_text(text, encoding="utf-8", newline="\n")
    print(f"已推进评审基线：{sha}")


def untracked_files() -> list[str]:
    out = git("ls-files", "--others", "--exclude-standard", "--", ".", EXCLUDE_REVIEW)
    return [line for line in out.splitlines() if line.strip()]


def pending_snapshot(base: str) -> dict:
    """收集待评审快照：提交、已跟踪改动、未跟踪文件。"""
    commits = git("log", "--date=short", "--format=%h %ad %s", f"{base}..HEAD").strip()
    commit_count = int(git("rev-list", "--count", f"{base}..HEAD").strip() or 0)
    tracked = git("diff", "--name-status", "HEAD", "--", ".", EXCLUDE_REVIEW).strip()
    untracked = untracked_files()
    return {
        "commits": commits,
        "commit_count": commit_count,
        "tracked": tracked,
        "untracked": untracked,
        "base": base,
        "head": git("rev-parse", "--short", "HEAD").strip(),
        "branch": git("rev-parse", "--abbrev-ref", "HEAD").strip(),
    }


def is_pending(snap: dict) -> bool:
    return bool(snap["commit_count"] or snap["tracked"] or snap["untracked"])


def read_text_file(path: Path, limit: int) -> str:
    """读取文本文件；二进制或超长时给出说明。"""
    raw = path.read_bytes()
    if b"\x00" in raw[:8000]:
        return f"（二进制文件，{len(raw)} 字节，已跳过）"
    text = raw[:limit].decode("utf-8", "replace")
    if len(raw) > limit:
        text += f"\n…（已截断，原文件 {len(raw)} 字节）"
    return text


def diff_of(base: str | None) -> str:
    """base→工作区的完整 diff（含已跟踪的未提交改动）。"""
    if base:
        return git("diff", "--no-color", "--no-ext-diff", base, "--", ".", EXCLUDE_REVIEW)
    return git("diff", "--no-color", "--no-ext-diff", "HEAD", "--", ".", EXCLUDE_REVIEW)


def read_plan_text() -> str:
    return PLAN.read_text(encoding="utf-8") if PLAN.exists() else ""


def extract_clause(ident: str) -> str:
    """从整改方案中抽取某个 ID 的条款原文（B1-x 取小节，D-x 取决策行）。"""
    text = read_plan_text()
    if not text:
        return "（未找到整改方案文档）"
    heading = re.search(rf"^###\s+{re.escape(ident)}[　\s]", text, re.MULTILINE)
    if heading:
        start = heading.start()
        rest = text[heading.end():]
        nxt = re.search(r"^#{2,3}\s+", rest, re.MULTILINE)
        end = heading.end() + nxt.start() if nxt else len(text)
        return text[start:end].strip()
    row = re.search(rf"^\|\s*{re.escape(ident)}\s*\|.*$", text, re.MULTILINE)
    return row.group(0).strip() if row else f"（未找到 {ident} 的条款）"


DOC_SUFFIXES = {".md", ".markdown", ".txt"}


def build_packet(snap: dict, ids: list[str], with_diff: bool) -> str:
    head = snap["head"]
    body = diff_of(snap["base"])
    untracked_blocks: list[str] = []
    digests: list[str] = []
    for rel in snap["untracked"]:
        path = ROOT / rel
        if not path.is_file():
            continue
        raw = path.read_bytes()
        digests.append(f"{rel}:{hashlib.sha256(raw).hexdigest()}")
        if path.suffix.lower() in DOC_SUFFIXES:
            untracked_blocks.append(f"### 新文件：`{rel}`\n\n（文档，{len(raw)} 字节，按需阅读，未内联）")
            continue
        content = read_text_file(path, MAX_UNTRACKED_BYTES)
        untracked_blocks.append(f"### 新文件：`{rel}`\n\n```\n{content}\n```")

    fingerprint_src = "\n".join([snap["base"], head, snap["tracked"], body, *digests])
    fingerprint = hashlib.sha256(fingerprint_src.encode("utf-8")).hexdigest()[:16]

    lines: list[str] = []
    lines.append("# DSH 审查包（只读快照）")
    lines.append("")
    lines.append(f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f"- 仓库分支：`{snap['branch']}`　HEAD：`{head}`")
    lines.append(f"- 评审基线：`{snap['base']}`")
    lines.append(f"- 基线以来提交数：{snap['commit_count']}")
    lines.append(f"- 快照指纹：`{fingerprint}`（审查期间若变化，说明对象已漂移，需重新取包）")
    lines.append(f"- 建议验证命令：`{default_test_command()}`（`-B` 不写字节码，只读会话可运行）")
    lines.append("")

    counter = [0]

    def section(title: str) -> None:
        counter[0] += 1
        lines.append(f"## {counter[0]}. {title}")
        lines.append("")

    section("基线以来的提交")
    if snap["commits"]:
        lines.append("```")
        lines.append(snap["commits"])
        lines.append("```")
    else:
        lines.append("（无新提交，本次审查对象是工作区未提交改动）")
    lines.append("")

    section("未提交的已跟踪改动")
    if snap["tracked"]:
        lines.append("```")
        lines.append(snap["tracked"])
        lines.append("```")
    else:
        lines.append("（无）")
    lines.append("")

    section("未跟踪的新文件")
    if snap["untracked"]:
        lines.extend(f"- `{rel}`" for rel in snap["untracked"])
    else:
        lines.append("（无）")
    lines.append("")

    if with_diff:
        section("完整 diff（基线 → 工作区）")
        if len(body.encode("utf-8")) > MAX_PACKET_BYTES:
            body = body[: MAX_PACKET_BYTES // 2] + "\n…（diff 过大已截断，请分批审查）\n"
        lines.append("```diff")
        lines.append(body.rstrip())
        lines.append("```")
        lines.append("")

    if untracked_blocks:
        section("未跟踪文件内容")
        lines.extend(untracked_blocks)
        lines.append("")

    if ids:
        section("对应设计条款（摘自整改方案）")
        for ident in ids:
            lines.append(f"### {ident}")
            lines.append("")
            lines.append(extract_clause(ident))
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    # Windows 控制台默认 GBK，统一改为 UTF-8，避免中文与箭头符号写入失败。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="生成 DSH 只读审查包")
    parser.add_argument("--base", help="覆盖台账基线（提交 SHA）")
    parser.add_argument("--ids", help="逗号分隔的整改项 ID，如 B1-9,B1-1")
    parser.add_argument("--check", action="store_true", help="存在待评审变更时退出码 1")
    parser.add_argument("--no-diff", action="store_true", help="不输出完整 diff")
    parser.add_argument("--out", help="写入文件（UTF-8），默认输出到 stdout")
    parser.add_argument("--update-baseline", action="store_true", help="把当前 HEAD 写回台账基线")
    parser.add_argument("--force", action="store_true", help="配合 --update-baseline：工作区不干净也强制推进")
    args = parser.parse_args()

    if args.update_baseline:
        dirty = git("status", "--porcelain", "--", ".", EXCLUDE_REVIEW).strip()
        if dirty and not args.force:
            raise SystemExit(
                "工作区仍有未提交改动，基线只能指向提交：\n"
                f"{dirty}\n先提交本批（或加 --force 强制推进）。"
            )
        update_baseline(git("rev-parse", "--short", "HEAD").strip())
        return 0

    base = args.base or read_baseline()
    if not base:
        raise SystemExit("台账中没有基线标记，请先设置 <!-- review-baseline: <sha> -->")
    if not git_ok("rev-parse", "--verify", f"{base}^{{commit}}"):
        raise SystemExit(f"基线不是有效提交：{base}")

    snap = pending_snapshot(base)

    if args.check:
        if is_pending(snap):
            print(f"待评审：基线 {base} → HEAD {snap['head']}")
            print(f"  新提交 {snap['commit_count']} 个 / 已跟踪改动 "
                  f"{len(snap['tracked'].splitlines())} 个 / 新文件 {len(snap['untracked'])} 个")
            return 1
        print(f"无待评审变更（基线 {base} 与工作区一致）")
        return 0

    ids = [item.strip() for item in (args.ids or "").split(",") if item.strip()]
    packet = build_packet(snap, ids, with_diff=not args.no_diff)

    if args.out:
        out_path = Path(args.out)
        if not out_path.is_absolute():
            out_path = ROOT / out_path
        out_path.write_text(packet, encoding="utf-8", newline="\n")
        print(f"审查包已写入：{out_path}")
    else:
        sys.stdout.write(packet)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
