"""
文档行宽检查测试（2B/B2-9 item 5：开发约定 §7 纳入自动化检查）。

覆盖：
- 超宽正文行按 (行号, 字符宽) 报告（Unicode 字符计，CJK 一字一符）；
- 代码围栏内超宽行豁免；
- 表格行（含长表格）豁免；
- docs/评审（审查方资产）与 .venv/.git/node_modules 目录豁免；
- main() 退出码：违规 1 / 通过 0。

运行方式（在项目根目录）：
    python -m unittest tests.test_lint_docs -v
"""

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(
    os.path.dirname(__file__), "..", "scripts"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # 支持单模块运行（R-1A-15）

import lint_docs


def _write(tmpdir: str, relpath: str, content: str) -> str:
    path = os.path.join(tmpdir, relpath)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


class TestViolationsInFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_long_prose_line_reported(self):
        path = _write(self.tmp, "a.md",
                      "正文" + "字" * 200 + "\n短行\n")
        self.assertEqual(lint_docs.violations_in_file(path), [(1, 202)])

    def test_cjk_counts_as_single_character(self):
        # 149 个汉字 = 149 字符（按字节计则超限——锁定字符口径）
        path = _write(self.tmp, "a.md", "汉" * 149 + "\n" + "汉" * 151 + "\n")
        self.assertEqual(lint_docs.violations_in_file(path), [(2, 151)])

    def test_code_fence_exempted(self):
        long_line = "x = '" + "y" * 300 + "'"
        path = _write(self.tmp, "a.md",
                      "```python\n" + long_line + "\n```\n")
        self.assertEqual(lint_docs.violations_in_file(path), [])

    def test_table_rows_exempted(self):
        long_row = "| " + "列" * 200 + " |"
        path = _write(self.tmp, "a.md",
                      "| a | b |\n|---|---|\n" + long_row + "\n")
        self.assertEqual(lint_docs.violations_in_file(path), [])

    def test_prose_after_table_still_checked(self):
        long_line = "正文" + "字" * 200
        path = _write(self.tmp, "a.md",
                      "| a |\n|---|\n| b |\n\n" + long_line + "\n")
        self.assertEqual(lint_docs.violations_in_file(path), [(5, 202)])

    def test_fence_toggle_resets_table_state(self):
        path = _write(self.tmp, "a.md",
                      "| a |\n```\n| not a table, just code\n```\n"
                      + "正" * 200 + "\n")
        self.assertEqual(lint_docs.violations_in_file(path), [(5, 200)])


class TestCollectionAndExclusion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_excluded_dirs_not_collected(self):
        for rel in ("ok.md", ".venv/inner.md", ".git/inner.md",
                    "node_modules/inner.md",
                    os.path.join("docs", "评审", "inner.md")):
            _write(self.tmp, rel, "x\n")
        got = [os.path.relpath(p, self.tmp)
               for p in lint_docs.iter_markdown(self.tmp)]
        self.assertEqual(got, ["ok.md"])

    def test_non_markdown_not_collected(self):
        _write(self.tmp, "a.py", "print(1)\n")
        self.assertEqual(lint_docs.iter_markdown(self.tmp), [])


class TestMainExitCode(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_main_passes_on_clean_tree(self):
        _write(self.tmp, "ok.md", "短行\n")
        self.assertEqual(lint_docs.main(["lint_docs.py", self.tmp]), 0)

    def test_main_fails_on_violation(self):
        _write(self.tmp, "bad.md", "超" * 200 + "\n")
        self.assertEqual(lint_docs.main(["lint_docs.py", self.tmp]), 1)


class TestRepositoryDocsClean(unittest.TestCase):
    """门禁：仓库受检范围内（含 docs/评审 豁免）当前必须零超宽。"""

    def test_repo_docs_within_width(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        bad = []
        for path in lint_docs.iter_markdown(root):
            bad.extend((path, lineno, width)
                       for lineno, width
                       in lint_docs.violations_in_file(path))
        self.assertEqual(bad, [], f"存在超宽行: {bad[:5]}")


if __name__ == "__main__":
    unittest.main()
