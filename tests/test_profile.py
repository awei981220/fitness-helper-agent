"""
tools/profile.py 单元测试

运行方式（在项目根目录）：
    python -m unittest tests.test_profile -v

开发约定：任何代码改动须先通过全部测试方可推送。
"""

import unittest
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tools.profile import (
    Profile, validate_profile, check_safety_redline,
    goal_to_calc_params, profile_to_dict, profile_from_dict,
)


def make_good_profile(**overrides):
    """构造一个通过校验的标准档案，可用 overrides 覆盖任意字段。"""
    base = dict(sex="male", age=30, height_cm=175, weight_kg=70,
                diseases=["无"], injuries=["无"], pregnancy=False,
                primary_goal="减脂", daily_activity="中度活动")
    base.update(overrides)
    return Profile(**base)


class TestValidation(unittest.TestCase):
    def test_good_profile_passes(self):
        self.assertEqual(validate_profile(make_good_profile()), [])

    def test_basic_identity_bounds(self):
        self.assertTrue(validate_profile(make_good_profile(age=5)))
        self.assertTrue(validate_profile(make_good_profile(height_cm=90)))
        self.assertTrue(validate_profile(make_good_profile(weight_kg=400)))
        self.assertTrue(validate_profile(make_good_profile(sex="unknown")))

    def test_body_composition_bounds(self):
        self.assertTrue(validate_profile(make_good_profile(body_fat_pct=80)))
        self.assertTrue(validate_profile(make_good_profile(waist_cm=300)))
        # 合法值不报错
        self.assertEqual(
            validate_profile(make_good_profile(body_fat_pct=18, waist_cm=80)), [])

    def test_goal_enums(self):
        self.assertTrue(validate_profile(make_good_profile(primary_goal="飞天")))
        self.assertTrue(validate_profile(make_good_profile(secondary_goal="飞天")))
        self.assertTrue(validate_profile(make_good_profile(goal_horizon_weeks=2)))

    def test_training_conditions(self):
        self.assertTrue(validate_profile(make_good_profile(environment="太空舱")))
        self.assertTrue(validate_profile(make_good_profile(days_per_week=7)))
        self.assertTrue(validate_profile(make_good_profile(session_minutes="半天")))
        self.assertTrue(validate_profile(make_good_profile(experience="宗师")))

    def test_lifestyle_and_diet(self):
        self.assertTrue(validate_profile(make_good_profile(daily_activity="躺平")))
        self.assertTrue(validate_profile(make_good_profile(sleep_hours=20)))
        self.assertTrue(validate_profile(make_good_profile(eat_out_freq="只吃外卖")))


class TestSafetyRedline(unittest.TestCase):
    def test_healthy_passes(self):
        r = check_safety_redline(make_good_profile())
        self.assertFalse(r["blocked"])
        self.assertIn("通过", r["advice"])

    def test_disease_blocks(self):
        for d in ["高血压", "糖尿病", "心脏病"]:
            r = check_safety_redline(make_good_profile(diseases=[d]))
            self.assertTrue(r["blocked"], f"{d} 应触发红线")
            self.assertIn(d, r["reasons"][0])

    def test_other_disease_blocks_conservatively(self):
        r = check_safety_redline(make_good_profile(diseases=["其他"]))
        self.assertTrue(r["blocked"])

    def test_pregnancy_blocks(self):
        r = check_safety_redline(make_good_profile(sex="female", pregnancy=True))
        self.assertTrue(r["blocked"])
        self.assertIn("孕产", r["reasons"][0])

    def test_injuries_do_not_block(self):
        # 伤病不触发红线（走动作降阶规则），但疾病会
        r = check_safety_redline(make_good_profile(injuries=["腰膝"]))
        self.assertFalse(r["blocked"])


class TestGoalMapping(unittest.TestCase):
    def test_cut_mapping(self):
        p = make_good_profile()
        params = goal_to_calc_params(p)
        self.assertEqual(params["calc_goal"], "cut")
        self.assertEqual(params["activity"], "moderate")
        self.assertEqual(params["protein_per_kg"], 2.0)  # 减脂高蛋白保护瘦体重

    def test_bulk_mapping(self):
        params = goal_to_calc_params(make_good_profile(primary_goal="增肌"))
        self.assertEqual(params["calc_goal"], "bulk")

    def test_activity_mapping(self):
        self.assertEqual(
            goal_to_calc_params(make_good_profile(daily_activity="久坐"))["activity"],
            "sedentary")
        self.assertEqual(
            goal_to_calc_params(make_good_profile(daily_activity="体力工作"))["activity"],
            "very_active")

    def test_unknown_goal_fallback(self):
        p = make_good_profile()
        p.primary_goal = "不存在的目标"
        params = goal_to_calc_params(p)  # 不应抛异常，回退到维持
        self.assertEqual(params["calc_goal"], "maintain")


class TestSerialization(unittest.TestCase):
    """对象 ↔ dict 往返（持久化职责在 storage/，本层只测纯序列化）。"""

    def test_roundtrip(self):
        p = make_good_profile(secondary_goal="力量提升", body_fat_pct=18)
        d = profile_to_dict(p)
        self.assertIsInstance(d, dict)
        self.assertEqual(d["primary_goal"], "减脂")

        loaded = profile_from_dict(d)
        self.assertEqual(loaded.secondary_goal, "力量提升")
        self.assertEqual(loaded.age, 30)
        self.assertEqual(loaded.body_fat_pct, 18)

    def test_roundtrip_still_valid(self):
        p = make_good_profile(body_fat_pct=18)
        self.assertEqual(validate_profile(profile_from_dict(profile_to_dict(p))), [])

    def test_dict_is_jsonable(self):
        """序列化结果必须可被 json  dumps（storage 的 JSON 列依赖这一点）。"""
        import json
        d = profile_to_dict(make_good_profile())
        self.assertEqual(json.loads(json.dumps(d, ensure_ascii=False)), d)


if __name__ == "__main__":
    unittest.main()
