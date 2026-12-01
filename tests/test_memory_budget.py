"""⑥-4 上下文预算测试（存储文档 §6.6）。

运行方式（项目根目录）：
    python -m unittest tests.test_memory_budget -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent.context import (
    CONTEXT_TOKEN_BUDGET_DEFAULT, KNOWLEDGE_BLOCK_TOKEN_BUDGET,
    KNOWLEDGE_ITEM_CHAR_MAX, MEMORY_BLOCK_TOKEN_BUDGET,
    MEMORY_ITEM_CHAR_MAX, MEMORY_ITEM_MAX, assemble,
)
from rag.text import estimate_tokens


class TestContextBudget(unittest.TestCase):
    def test_negative_or_float_budget_rejected(self):
        for budget in (-1, 0, 1.5, True):
            with self.assertRaises(ValueError):
                assemble("sys", budget=budget)

    def test_knowledge_stops_at_budget_without_skipping(self):
        blocks = ["知" * 400, "识" * 500, "小" * 10]
        result = assemble("sys", knowledge_blocks=blocks)
        self.assertEqual(result.knowledge_blocks, ["知" * 400])
        self.assertEqual(result.used["knowledge"], 400)
        self.assertEqual(result.used["knowledge_dropped"], [])

    def test_knowledge_single_item_limit_dropped(self):
        block = "知" * (KNOWLEDGE_ITEM_CHAR_MAX + 1)
        from unittest.mock import patch
        with patch("agent.context.logger") as logger_mock:
            result = assemble("sys", knowledge_blocks=[block])
        self.assertEqual(result.knowledge_blocks, [])
        self.assertEqual(len(result.used["knowledge_dropped"]), 1)
        self.assertTrue(logger_mock.warning.called)

    def test_memory_stops_at_budget_and_count(self):
        blocks = ["记" * 100 for _ in range(8)]
        result = assemble("sys", memory_blocks=blocks)
        self.assertLessEqual(len(result.memory_blocks), MEMORY_ITEM_MAX)
        self.assertLessEqual(result.used["memory"], MEMORY_BLOCK_TOKEN_BUDGET)

    def test_memory_single_item_limit_dropped(self):
        result = assemble("sys", memory_blocks=["记" * (MEMORY_ITEM_CHAR_MAX + 1)])
        self.assertEqual(result.memory_blocks, [])
        self.assertEqual(len(result.used["memory_dropped"]), 1)

    def test_facts_and_plan_not_trimmed(self):
        facts = {"bmi": 22.5}
        plan = {"weeks": [1, 2, 3]}
        result = assemble("sys", facts=facts, plan=plan,
                          knowledge_blocks=["知" * 600],
                          memory_blocks=["记" * 300])
        self.assertIs(result.context["facts"], facts)
        self.assertIs(result.context["plan"], plan)

    def test_history_budget_uses_remainder_and_keeps_latest(self):
        history = [{"role": "user", "content": "历" * 60} for _ in range(5)]
        result = assemble("sys", history=history, budget=100)
        self.assertEqual(len(result.messages), 1)
        self.assertEqual(result.messages[0]["content"], "历" * 60)

    def test_history_budget_after_knowledge_and_memory(self):
        history = [{"role": "user", "content": "历" * 100} for _ in range(40)]
        result = assemble(
            "sys",
            knowledge_blocks=["知" * 600],
            memory_blocks=["记" * 300],
            history=history,
            budget=CONTEXT_TOKEN_BUDGET_DEFAULT,
        )
        expected = (CONTEXT_TOKEN_BUDGET_DEFAULT - result.used["knowledge"]
                    - result.used["memory"])
        self.assertEqual(result.used["history"] <= expected, True)
        self.assertGreaterEqual(len(result.messages), 1)

    def test_single_block_at_limit_is_kept(self):
        result = assemble("sys", knowledge_blocks=["知" * 600],
                          memory_blocks=["记" * 300])
        self.assertEqual(len(result.knowledge_blocks), 1)
        self.assertEqual(len(result.memory_blocks), 1)
        self.assertLessEqual(estimate_tokens(result.knowledge_blocks[0]),
                             KNOWLEDGE_BLOCK_TOKEN_BUDGET)

    def test_history_summary_counts_against_budget(self):
        """⑥-5（R-⑥4 观察项 3）：早前对话摘要纳入 4000 总预算记账。"""
        summary = "摘" * 60
        history = [{"role": "user", "content": "历" * 30} for _ in range(4)]
        result = assemble("sys", history=history, history_summary=summary,
                          budget=100)
        self.assertEqual(result.used["summary"], 60)
        self.assertEqual(result.used["remaining"], 40)
        self.assertIn("[早前对话摘要] " + summary, result.system)
        self.assertEqual(result.used["history"], 30)
        self.assertEqual(len(result.messages), 1)

    def test_summary_accounting_with_knowledge_and_memory(self):
        summary = "摘" * 100
        result = assemble(
            "sys", knowledge_blocks=["知" * 200],
            memory_blocks=["记" * 100], history_summary=summary,
            history=[{"role": "user", "content": "历" * 50}],
            budget=CONTEXT_TOKEN_BUDGET_DEFAULT)
        self.assertEqual(result.used["summary"], 100)
        expected = (CONTEXT_TOKEN_BUDGET_DEFAULT - result.used["knowledge"]
                    - result.used["memory"] - result.used["summary"])
        self.assertEqual(result.used["remaining"], expected)
        self.assertIn("[早前对话摘要]", result.system)


if __name__ == "__main__":
    unittest.main()
