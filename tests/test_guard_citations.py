"""⑥-3 知识引用校验测试：`[K#]` 完整性 + 知识数字进入 allowed。

运行方式（项目根目录）：
    python -m unittest tests.test_guard_citations -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent import guard

DISCLAIMER = "本工具的所有内容均为一般健身信息，非医疗建议，请根据自身情况调整并咨询专业人士。"


class TestCitationGuard(unittest.TestCase):
    def test_extract_citations_dedup_order(self):
        self.assertEqual(guard.extract_citations("见 [K1] 与 [K2]，再次 [K1]"),
                         ["K1", "K2"])
        self.assertEqual(guard.extract_citations("无引用"), [])

    def test_valid_citation_passes(self):
        text = f"深蹲时膝盖对准脚尖 [K1]。{DISCLAIMER}"
        self.assertEqual(
            guard.validate_output(text, set(), allowed_citations={"K1"}), [])

    def test_out_of_range_citation_fails(self):
        text = f"深蹲时膝盖对准脚尖 [K9]。{DISCLAIMER}"
        failures = guard.validate_output(text, set(), allowed_citations={"K1"})
        self.assertTrue(any("K9" in item and "引用" in item for item in failures))

    def test_empty_allowed_rejects_any_citation(self):
        text = f"没有材料却引用 [K1]。{DISCLAIMER}"
        failures = guard.validate_output(text, set(), allowed_citations=set())
        self.assertTrue(any("K1" in item for item in failures))

    def test_none_skips_citation_check(self):
        text = f"引用 [K9]。{DISCLAIMER}"
        self.assertEqual(guard.validate_output(text, set()), [])

    def test_knowledge_numbers_enter_allowed(self):
        knowledge = [{"key": "K1", "text": "蛋白质 1.6–2.2 g/kg，训练后 20–40 g。"}]
        allowed = guard.collect_allowed_numbers({"knowledge": knowledge})
        text = f"建议每公斤体重 1.6 克蛋白质，训练后 20 克。[K1] {DISCLAIMER}"
        self.assertEqual(guard.validate_output(text, allowed,
                                              allowed_citations={"K1"}), [])


if __name__ == "__main__":
    unittest.main()
