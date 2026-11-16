"""文档行宽检查（2B/B2-9 item 5，对应开发约定 §7）。

规则：项目内所有 Markdown 文件**正文**行宽 ≤ 150 字符（按 Unicode
字符计，非字节）；代码围栏内的行与表格行不受限制（折行会破坏结构）。

用法：
    python scripts/lint_docs.py [路径 ...]   # 缺省扫仓库内全部 Markdown

退出码：0 = 通过；1 = 存在超宽行（逐条打印 file:line:width）。

豁免目录：.git / .venv / node_modules / docs/评审（审查方资产，
行宽整改由 DSH 侧自行决定）。
"""

from __future__ import annotations

import os
import sys

MAX_WIDTH = 150
# 逐项为路径段元组：匹配任一段连续子序列即豁免（正斜杠口径）
_EXCLUDED_PARTS = ((".git",), (".venv",), ("node_modules",),
                   ("docs", "评审"))


def _is_excluded(path: str) -> bool:
    # 统一用正斜杠切分，兼容 Windows 反斜杠路径
    normalized = os.path.normpath(path).replace(os.sep, "/")
    parts = normalized.split("/")
    n = len(parts)
    for exc in _EXCLUDED_PARTS:
        m = len(exc)
        if any(tuple(parts[i:i + m]) == exc for i in range(n - m + 1)):
            return True
    return False


def iter_markdown(root: str) -> list[str]:
    """收集 root 下全部受检 Markdown 文件（排序保证输出稳定）。"""
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in
                       (".git", ".venv", "node_modules")]
        for name in filenames:
            if not name.endswith(".md"):
                continue
            full = os.path.join(dirpath, name)
            if _is_excluded(full):
                continue
            found.append(full)
    return sorted(found)


def violations_in_file(path: str, max_width: int = MAX_WIDTH
                       ) -> list[tuple[int, int]]:
    """返回 [(行号, 行宽), ...]；跳过代码围栏与表格行。"""
    hits: list[tuple[int, int]] = []
    in_fence = False
    in_table = False
    with open(path, encoding="utf-8") as f:
        for lineno, raw in enumerate(f, start=1):
            line = raw.rstrip("\n").rstrip("\r")
            if line.lstrip().startswith("```"):
                in_fence = not in_fence
                in_table = False
                continue
            if in_fence:
                continue
            if line.lstrip().startswith("|"):
                in_table = True
                continue
            if in_table and not line.strip():
                # 表格后的空行仍属表格块；非空非表行则正文重新开始
                continue
            in_table = False
            width = len(line)
            if width > max_width:
                hits.append((lineno, width))
    return hits


def main(argv: list[str]) -> int:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    targets = argv[1:] or [root]
    bad = 0
    for target in targets:
        files = ([target] if os.path.isfile(target)
                 else iter_markdown(target))
        for path in files:
            if not path.endswith(".md") or _is_excluded(path):
                continue
            for lineno, width in violations_in_file(path):
                try:
                    rel = os.path.relpath(path, root)
                except ValueError:  # 跨盘符（如临时目录在 C:）
                    rel = path
                print(f"{rel}:{lineno}: {width} 字符（上限 {MAX_WIDTH}）")
                bad += 1
    if bad:
        print(f"\n文档行宽检查未通过：{bad} 处超宽（开发约定 §7）。",
              file=sys.stderr)
        return 1
    print("文档行宽检查通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
