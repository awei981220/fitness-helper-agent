"""
tools/profile.py 单元测试（2A/B2-5/B2-8 扩展：必填健康筛查、ED 两题、
疾病同义词归一、18+ 硬校验、过轻+减脂红线、载荷 upcaster）

运行方式（在项目根目录）：
    python -m unittest tests.test_profile -v

开发约定：任何代码改动须先通过全部测试方可推送。
"""

import unittest
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tools.profile import (
    Profile, validate_profile, validate_profile_fields, check_safety_redline,
    goal_to_calc_params, profile_to_dict, profile_from_dict,
    normalize_diseases, normalize_injuries, upcast_profile,
    PROFILE_SCHEMA_VERSION, DISEASE_SYNONYMS,
)


def make_good_profile(**overrides):
    """构造一个通过校验的标准档案，可用 overrides 覆盖任意字段。

    2A/B2-5：健康筛查四字段 + ED 两题全部显式回答（必填，无默认值）。
    """
    base = dict(sex="male", age=30, height_cm=175, weight_kg=70,
                diseases=["无"], injuries=["无"], medications=None,
                pregnancy=False,
                ed_weight_distress=False, ed_binge_purge=False,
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

    def test_age_under_18_rejected_d7(self):
        """2A/B2-5/D7：MVP 硬校验 18+。"""
        errors = validate_profile(make_good_profile(age=17))
        self.assertTrue(any("18" in e for e in errors))
        # 边界：18 岁通过
        self.assertEqual(validate_profile(make_good_profile(age=18)), [])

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


class TestHealthScreeningRequired(unittest.TestCase):
    """2A/B2-5 item 1：筛查必填，显式回答；缺项/未知枚举/ED 留空均报错。"""

    def test_ed_questions_none_rejected(self):
        errors = validate_profile(make_good_profile(ed_weight_distress=None))
        self.assertTrue(any("ED" in e for e in errors))
        errors = validate_profile(make_good_profile(ed_binge_purge=None))
        self.assertTrue(any("ED" in e for e in errors))

    def test_ed_both_none_merged_single_message(self):
        # R-IL-73：两个 ED 字段均 None → 合并为一条（与旧 validate_profile
        # 单条口径一致），字段名取 ed_weight_distress（恢复流程定位重问）
        errors = validate_profile_fields(
            make_good_profile(ed_weight_distress=None, ed_binge_purge=None))
        ed_errors = [e for e in errors if "ED" in e[1]]
        self.assertEqual(len(ed_errors), 1)
        self.assertEqual(ed_errors[0][0], "ed_weight_distress")

    def test_ed_single_none_targets_unanswered_field(self):
        # 仅一个 None 时字段名取实际未答者
        errors = validate_profile_fields(
            make_good_profile(ed_weight_distress=False, ed_binge_purge=None))
        ed_errors = [e for e in errors if "ED" in e[1]]
        self.assertEqual(len(ed_errors), 1)
        self.assertEqual(ed_errors[0][0], "ed_binge_purge")

    def test_unknown_disease_rejected(self):
        errors = validate_profile(make_good_profile(diseases=["哮喘"]))
        self.assertTrue(any("哮喘" in e for e in errors))

    def test_unknown_injury_rejected(self):
        errors = validate_profile(make_good_profile(injuries=["手腕"]))
        self.assertTrue(any("手腕" in e for e in errors))

    def test_health_fields_no_default_mixin(self):
        """必填筛查字段（四显式项）无默认值：漏传即 TypeError（响亮失败）。

        ed_* 两题允许缺省为 None（兼容 v1 旧档案读取），但 validate_profile
        对 None 一律拒绝（见 test_ed_questions_none_rejected）——两道闸门。
        """
        base = dict(sex="male", age=30, height_cm=175, weight_kg=70,
                    diseases=["无"], injuries=["无"], medications=None,
                    pregnancy=False, ed_weight_distress=False,
                    ed_binge_purge=False)
        for missing in ("diseases", "injuries", "medications", "pregnancy"):
            kwargs = {k: v for k, v in base.items() if k != missing}
            with self.assertRaises(TypeError, msg=f"漏传 {missing} 必须失败"):
                Profile(**kwargs)


class TestDiseaseSynonyms(unittest.TestCase):
    """2A/B2-5 item 2：疾病枚举 + 同义词归一。"""

    def test_variants_normalize(self):
        self.assertEqual(normalize_diseases(["高血压病"]), ["高血压"])
        self.assertEqual(normalize_diseases(["hypertension"]), ["高血压"])
        self.assertEqual(normalize_diseases(["2型糖尿病"]), ["糖尿病"])
        self.assertEqual(normalize_diseases(["冠心病"]), ["心脏病"])
        self.assertEqual(normalize_diseases(["无"]), ["无"])

    def test_synonym_table_covers_each_standard(self):
        for standard, variants in DISEASE_SYNONYMS.items():
            self.assertIn(standard, variants)

    def test_diseases_dedup_preserves_order(self):
        # R-IL-79：归一后去重保序（"高血压病"+"高血压" → 单条"高血压"）
        self.assertEqual(normalize_diseases(["高血压病", "高血压"]),
                         ["高血压"])
        self.assertEqual(normalize_diseases(["糖尿病", "冠心病", "血糖高"]),
                         ["糖尿病", "心脏病"])


class TestInjurySynonyms(unittest.TestCase):
    """R-IL-79：伤病口语同义归一（拍板范围：膝盖/腰/背部/颈椎/肩膀）。"""

    def test_variants_normalize(self):
        self.assertEqual(normalize_injuries(["膝盖"]), ["膝"])
        self.assertEqual(normalize_injuries(["膝关节"]), ["膝"])
        self.assertEqual(normalize_injuries(["背部"]), ["腰"])
        self.assertEqual(normalize_injuries(["颈椎", "肩膀"]), ["肩颈"])
        self.assertEqual(normalize_injuries(["无"]), ["无"])

    def test_dedup_preserves_order(self):
        self.assertEqual(normalize_injuries(["膝", "膝盖", "腰"]),
                         ["膝", "腰"])

    def test_unlisted_words_still_rejected(self):
        # 未列入拍板同义词的（"手腕"）归一后仍无法识别 → 校验响亮拒绝
        errors = validate_profile_fields(make_good_profile(injuries=["手腕"]))
        self.assertTrue(any("无法识别的伤病部位" in e[1] for e in errors))
        # 拍板同义词通过校验（不报错）
        errors = validate_profile_fields(make_good_profile(injuries=["膝盖"]))
        self.assertFalse(any(e[0] == "injuries" for e in errors))

    def test_variant_triggers_same_redline(self):
        """变体疾病名与标准名命中同一红线（验收：变体疾病名触发红线）。"""
        for variant in ("高血压病", "血压高", "hypertension"):
            r = check_safety_redline(make_good_profile(diseases=[variant]))
            self.assertTrue(r["blocked"], f"{variant} 应触发红线")
            self.assertIn("高血压", r["reasons"][0])


class TestSafetyRedline(unittest.TestCase):
    def test_healthy_passes(self):
        r = check_safety_redline(make_good_profile())
        self.assertFalse(r["blocked"])
        self.assertIn("通过", r["advice"])
        self.assertEqual(r["cautions"], [])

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

    def test_ed_any_yes_blocks(self):
        """2A/B2-5 item 4：ED 两题任一"是"→ 就医引导，不生成计划。"""
        for field in ("ed_weight_distress", "ed_binge_purge"):
            r = check_safety_redline(make_good_profile(**{field: True}))
            self.assertTrue(r["blocked"], f"{field}=True 应触发红线")
            self.assertIn("医生", r["advice"])  # 就医引导
        # 两题均"否"不触发
        self.assertFalse(check_safety_redline(
            make_good_profile(ed_weight_distress=False,
                              ed_binge_purge=False))["blocked"])

    def test_ed_unanswered_blocks(self):
        """ED 未筛查也不得生成计划（防静默跳过筛查）。"""
        p = make_good_profile(ed_binge_purge=None)
        r = check_safety_redline(p)
        self.assertTrue(r["blocked"])
        self.assertTrue(any("未完成" in x for x in r["reasons"]))

    def test_underweight_cut_goal_blocks(self):
        """2A/B2-5 item 5：BMI<18.5 且减脂目标被拦截。"""
        # 45kg / 165cm → BMI 16.5
        r = check_safety_redline(make_good_profile(weight_kg=45, height_cm=165,
                                                   primary_goal="减脂"))
        self.assertTrue(r["blocked"])
        self.assertTrue(any("过轻" in x for x in r["reasons"]))
        # 过轻但目标是增肌/维持 → 不因此拦截
        r2 = check_safety_redline(make_good_profile(weight_kg=45, height_cm=165,
                                                    primary_goal="增肌"))
        self.assertFalse(any("过轻" in x for x in r2["reasons"]))

    def test_injuries_caution_not_block(self):
        """2A/B2-5 item 6：伤病不阻塞，但给出动作替代/退阶提示。"""
        r = check_safety_redline(make_good_profile(injuries=["膝", "腰"]))
        self.assertFalse(r["blocked"])
        self.assertTrue(any("膝" in c for c in r["cautions"]))
        self.assertTrue(any("腰" in c for c in r["cautions"]))

    def test_medications_caution_not_block(self):
        """2A/B2-5 item 6：服药至少提示就医（不阻塞）。"""
        r = check_safety_redline(make_good_profile(medications="二甲双胍"))
        self.assertFalse(r["blocked"])
        self.assertTrue(any("药物" in c for c in r["cautions"]))

    def test_injuries_do_not_block(self):
        # 伤病不触发红线（走动作降阶规则），但疾病会
        r = check_safety_redline(make_good_profile(injuries=["腰膝"]))
        self.assertFalse(r["blocked"])


class TestScreeningEmptyListRejected(unittest.TestCase):
    """R-2A-05：空列表 = 未回答，必须显式选择（无则填 ['无']）。"""

    def test_empty_diseases_rejected(self):
        errors = validate_profile(make_good_profile(diseases=[]))
        self.assertTrue(any("疾病筛查" in e for e in errors))

    def test_empty_injuries_rejected(self):
        errors = validate_profile(make_good_profile(injuries=[]))
        self.assertTrue(any("伤病筛查" in e for e in errors))

    def test_explicit_none_choice_passes(self):
        self.assertEqual(
            validate_profile(make_good_profile(diseases=["无"],
                                               injuries=["无"])), [])


class TestBodyFatRedline(unittest.TestCase):
    """R-2A-04：体脂低于必需下限 + 减脂目标 → 就医引导（B2-5 item 5 补体脂）。"""

    def test_female_below_essential_fat_blocked(self):
        r = check_safety_redline(make_good_profile(
            sex="female", body_fat_pct=11.0, primary_goal="减脂"))
        self.assertTrue(r["blocked"])
        self.assertTrue(any("体脂率" in x for x in r["reasons"]))

    def test_male_above_floor_not_blocked_by_fat(self):
        r = check_safety_redline(make_good_profile(
            sex="male", body_fat_pct=6.0, primary_goal="减脂"))
        self.assertFalse(any("体脂率" in x for x in r["reasons"]))

    def test_body_fat_ignored_for_non_cut_goal(self):
        r = check_safety_redline(make_good_profile(
            sex="female", body_fat_pct=11.0, primary_goal="增肌"))
        self.assertFalse(any("体脂率" in x for x in r["reasons"]))

    def test_missing_body_fat_skips_check(self):
        """未测体脂不阻塞（BMI 判据独立生效）。"""
        r = check_safety_redline(make_good_profile(body_fat_pct=None))
        self.assertFalse(r["blocked"])

    def test_invalid_sex_no_keyerror(self):
        """R-2A-13：直接调用未经 validate 且 sex 非法时不 KeyError。"""
        p = make_good_profile(sex="unknown", body_fat_pct=3.0,
                              primary_goal="减脂")
        r = check_safety_redline(p)  # 体脂判据跳过；BMI 判据不受影响
        self.assertFalse(any("体脂率" in x for x in r["reasons"]))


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

    def test_payload_carries_schema_version(self):
        """2A/B2-8：载荷写入契约版本。"""
        d = profile_to_dict(make_good_profile())
        self.assertEqual(d["schema_version"], PROFILE_SCHEMA_VERSION)


class TestUpcastProfile(unittest.TestCase):
    """2A/B2-8 item 1：profile_json v1→v2 upcaster。"""

    def _v1_dict(self):
        """v1 档案（无 ed_* 字段、无 schema_version）。"""
        return dict(sex="female", age=28, height_cm=162, weight_kg=55,
                    diseases=["无"], injuries=["无"], medications=None,
                    pregnancy=False, primary_goal="维持健康",
                    daily_activity="轻度活动")

    def test_v1_upcast_adds_ed_fields(self):
        d = upcast_profile(self._v1_dict())
        self.assertEqual(d["schema_version"], 2)
        self.assertIsNone(d["ed_weight_distress"])
        self.assertIsNone(d["ed_binge_purge"])
        # 原字段不动
        self.assertEqual(d["primary_goal"], "维持健康")

    def test_upcasted_v1_fails_validation_until_screening_completed(self):
        """旧档案升级后 ED 筛查为空 → 校验拒绝（不得静默当作已筛查）。"""
        p = profile_from_dict(self._v1_dict())
        errors = validate_profile(p)
        self.assertTrue(any("ED" in e for e in errors))

    def test_upcasted_v1_readable(self):
        """验收"旧 profile 可读"：升级后可还原对象并读到原字段。"""
        p = profile_from_dict(self._v1_dict())
        self.assertEqual(p.age, 28)
        self.assertEqual(p.weight_kg, 55)

    def test_v2_passthrough(self):
        d = profile_to_dict(make_good_profile())
        d2 = upcast_profile(d)
        self.assertEqual(d2["schema_version"], 2)
        self.assertFalse(d2["ed_weight_distress"])

    def test_future_version_rejected(self):
        with self.assertRaises(ValueError):
            upcast_profile({"schema_version": PROFILE_SCHEMA_VERSION + 1})


if __name__ == "__main__":
    unittest.main()
