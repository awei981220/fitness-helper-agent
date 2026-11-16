"""
tools/metabolism.py 单元测试

运行方式（在项目根目录）：
    python -m unittest tests.test_metabolism -v

开发约定：任何代码改动须先通过全部测试方可推送。
"""

import unittest
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tools.metabolism import (
    calc_bmr_mifflin, calc_tdee, calc_macros, calc_bmi, weekly_loss_check,
    ACTIVITY_FACTORS, CUT_DEFICIT, BULK_SURPLUS,
)


class TestBMR(unittest.TestCase):
    def test_male_formula(self):
        # Mifflin-St Jeor：10w + 6.25h - 5a + 5 = 1648.75
        self.assertEqual(calc_bmr_mifflin(70, 175, 30, "male"), 1648.75)

    def test_female_formula(self):
        # Mifflin-St Jeor：10w + 6.25h - 5a - 161 = 1264.0
        self.assertEqual(calc_bmr_mifflin(60, 160, 35, "female"), 1264.0)

    def test_invalid_inputs(self):
        for args in [(10, 175, 30, "male"),      # 体重过低
                     (70, 90, 30, "male"),       # 身高过低
                     (70, 175, 5, "male"),       # 年龄过低
                     (70, 175, 30, "unknown")]:  # 性别非法
            with self.assertRaises(ValueError):
                calc_bmr_mifflin(*args)


class TestTDEE(unittest.TestCase):
    def test_activity_levels(self):
        bmr = calc_bmr_mifflin(70, 175, 30, "male")  # 1649
        for key, factor in ACTIVITY_FACTORS.items():
            res = calc_tdee(70, 175, 30, "male", key, goal="maintain")
            self.assertEqual(res.tdee, round(bmr * factor))
            self.assertEqual(res.target_kcal, res.tdee)  # maintain 目标=TDEE

    def test_cut_deficit_conservative(self):
        res = calc_tdee(70, 175, 30, "male", "moderate", goal="cut")
        # 目标热量基于未取整的 TDEE 计算：TDEE × (1 - 15%) 后取整
        raw_tdee = calc_bmr_mifflin(70, 175, 30, "male") * ACTIVITY_FACTORS["moderate"]
        self.assertEqual(res.target_kcal, round(raw_tdee * (1 - CUT_DEFICIT[0])))

    def test_bulk_surplus(self):
        res = calc_tdee(70, 175, 30, "male", "moderate", goal="bulk")
        self.assertEqual(res.target_kcal, round(res.tdee * (1 + BULK_SURPLUS[1])))

    def test_invalid_params(self):
        with self.assertRaises(ValueError):
            calc_tdee(70, 175, 30, "male", "奥运级")
        with self.assertRaises(ValueError):
            calc_tdee(70, 175, 30, "male", "moderate", goal="飞天")

    def test_kcal_floor_applied_female_d10(self):
        """2A/B2-5/D10：小体重女性减脂，目标不得低于 max(BMR, 1200)。"""
        # 45kg/150cm/30y 女：BMR=1076.5，久坐 TDEE≈1292，cut 目标≈1098
        res = calc_tdee(45, 150, 30, "female", "sedentary", goal="cut")
        self.assertTrue(res.floor_applied)
        self.assertEqual(res.target_kcal, 1200)

    def test_kcal_floor_by_sex_constant_d10(self):
        """男性下限 1500 高于 BMR 时，以 1500 为准。"""
        # 60kg/170cm/45y 男：BMR=1442.5 < 1500
        res = calc_tdee(60, 170, 45, "male", "sedentary", goal="cut")
        self.assertTrue(res.floor_applied)
        self.assertEqual(res.target_kcal, 1500)

    def test_kcal_floor_not_applied_when_target_above(self):
        """正常体型不触发下限，行为与 1A 完全一致。"""
        res = calc_tdee(70, 175, 30, "male", "moderate", goal="cut")
        self.assertFalse(res.floor_applied)
        raw = (calc_bmr_mifflin(70, 175, 30, "male")
               * ACTIVITY_FACTORS["moderate"] * (1 - CUT_DEFICIT[0]))
        self.assertEqual(res.target_kcal, round(raw))


class TestMacros(unittest.TestCase):
    def test_default_split(self):
        m = calc_macros(70, 2400)
        self.assertEqual(m.protein_g, 126.0)   # 1.8 × 70
        self.assertEqual(m.fat_g, 70.0)        # 1.0 × 70
        # 碳水 = 余量 / 4
        expected_carb = (2400 - 126 * 4 - 70 * 9) / 4
        self.assertAlmostEqual(m.carb_g, round(expected_carb, 1), delta=0.2)
        # 三项占比之和 ≈ 100%
        total = m.protein_kcal_pct + m.fat_kcal_pct + m.carb_kcal_pct
        self.assertAlmostEqual(total, 100.0, delta=0.5)

    def test_out_of_range_notes(self):
        # 蛋白超上限 → notes 提示
        m = calc_macros(70, 2400, protein_per_kg=3.0)
        self.assertTrue(any("蛋白质" in n for n in m.notes))
        # 脂肪低于下限 → notes 提示
        m2 = calc_macros(70, 2400, fat_per_kg=0.3)
        self.assertTrue(any("脂肪" in n for n in m2.notes))

    def test_low_kcal_warning(self):
        # 热量过低 → 蛋白+脂肪占比超 85%，触发警告
        m = calc_macros(70, 1200)
        self.assertTrue(any("85%" in n for n in m.notes))


class TestBMIAndLossRate(unittest.TestCase):
    def test_bmi(self):
        self.assertEqual(calc_bmi(70, 175), 22.9)

    def test_weekly_loss_safe(self):
        # 70 kg 安全范围 0.35–0.7 kg/周
        r = weekly_loss_check(70, 0.5)
        self.assertTrue(r["ok"])
        self.assertEqual(r["safe_range_kg_per_week"], (0.35, 0.7))

    def test_weekly_loss_unsafe(self):
        self.assertFalse(weekly_loss_check(70, 2.0)["ok"])
        self.assertFalse(weekly_loss_check(70, 0.1)["ok"])  # 低于下限也提示


class TestInputValidation(unittest.TestCase):
    """B1-10：非法输入硬校验（拒绝而非返回不可行结果）。"""

    def test_bmi_rejects_nonpositive(self):
        from tools.metabolism import calc_bmi
        for w, h in ((0, 175), (-1, 175), (70, 0), (70, -5)):
            with self.assertRaises(ValueError):
                calc_bmi(w, h)

    def test_macros_rejects_nonpositive(self):
        from tools.metabolism import calc_macros
        with self.assertRaises(ValueError):
            calc_macros(0, 2000)
        with self.assertRaises(ValueError):
            calc_macros(70, 0)
        with self.assertRaises(ValueError):
            calc_macros(70, -500)

    def test_macros_rejects_infeasible_target(self):
        """蛋白+脂肪超过目标热量时拒绝，不允许碳水静默归零。"""
        from tools.metabolism import InfeasibleTargetError, calc_macros
        with self.assertRaises(InfeasibleTargetError):
            calc_macros(70, 1000)    # 1134 kcal > 1000
        # 边界可行目标不受影响
        m = calc_macros(70, 1200)
        self.assertGreater(m.carb_g, 0)

    def test_errors_are_valueerror_subclass(self):
        """适配器约定：错误类型统一为 ValueError 子类。"""
        from tools.metabolism import InfeasibleTargetError
        self.assertTrue(issubclass(InfeasibleTargetError, ValueError))


if __name__ == "__main__":
    unittest.main()
