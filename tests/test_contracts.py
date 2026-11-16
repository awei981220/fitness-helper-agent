"""2A（B2-1/B2-5/B2-8）契约、catalog 与仓储行为测试。

覆盖：
1. contracts/（Plan/NutritionPlan/MealLog/Exercise）Pydantic 形状校验；
2. exercises 目录只读接口（迁移 seed，E1 白名单）+ knowledge frontmatter 映射；
3. exercise_id 写入校验（B2-1 item 7）、plan schema_version 入库（B2-8）；
4. consent/timezone（B2-5 item 8/9）、D11 日期范围校验；
5. append_message 落 user_id（B2-2）。

catalog/目录类用例在"经 Alembic 升级到 head"的库上运行（seed 只走迁移，E1）；
纯契约为无库用例。

运行方式（在项目根目录）：
    python -m unittest tests.test_contracts -v
"""

import os
import sys
import tempfile
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from alembic import command
from alembic.config import Config

from sqlalchemy import create_engine, inspect, select, text

from contracts.exercise import Exercise as ExerciseContract
from contracts.nutrition import (MealLog, NutritionPlan, upcast_nutrition)
from contracts.plan import (DayPlan, ExerciseSlot, Plan, WeekPlan, upcast_plan)
from knowledge.retriever import KnowledgeRetriever
from storage import repository as repo
from storage.engine import session_scope
from storage.models import Message, WorkoutPlan
from storage.errors import DomainError
from _support import create_backdated_user, reset_engine

MIGRATIONS_INI = os.path.join(
    os.path.dirname(__file__), "..", "storage", "migrations", "alembic.ini")


def _alembic_cfg() -> Config:
    cfg = Config(os.path.abspath(MIGRATIONS_INI))
    cfg.set_main_option("script_location", os.path.join(
        os.path.dirname(os.path.abspath(MIGRATIONS_INI))))
    return cfg


# ---------------------------------------------------------------------------
# 契约形状（纯 Pydantic，无库）
# ---------------------------------------------------------------------------

def _sample_plan(**overrides) -> Plan:
    base = dict(
        schema_version=1,
        start_date=date(2026, 11, 16), end_date=date(2026, 12, 27),
        current_week=1,
        weeks=[WeekPlan(week=1, days=[
            DayPlan(day=1, focus="下肢", slots=[
                ExerciseSlot(slot_id="w1d1s1", exercise_id="barbell_squat",
                             exercise_name="杠铃深蹲", sets=5, reps="5",
                             rest_sec=180)])])])
    base.update(overrides)
    return Plan(**base)


class TestPlanContract(unittest.TestCase):
    def test_valid_plan(self):
        p = _sample_plan()
        self.assertEqual(p.weeks[0].days[0].slots[0].exercise_id,
                         "barbell_squat")

    def test_end_before_start_rejected(self):
        with self.assertRaises(ValueError):
            _sample_plan(end_date=date(2026, 11, 15))

    def test_week_numbers_must_be_contiguous(self):
        weeks = [WeekPlan(week=1, days=[DayPlan(day=1, slots=[
            ExerciseSlot(slot_id="s", exercise_name="俯卧撑", sets=3,
                         reps="8-12")])]),
            WeekPlan(week=3, days=[DayPlan(day=1, slots=[
                ExerciseSlot(slot_id="s2", exercise_name="俯卧撑", sets=3,
                             reps="8-12")])])]
        with self.assertRaises(ValueError):
            Plan(start_date=date(2026, 11, 16), end_date=date(2027, 1, 1),
                 weeks=weeks)

    def test_current_week_beyond_plan_rejected(self):
        with self.assertRaises(ValueError):
            _sample_plan(current_week=2)

    def test_custom_action_without_catalog_id(self):
        """自定义动作 exercise_id=None，exercise_name 必填（展示快照）。"""
        slot = ExerciseSlot(slot_id="x1", exercise_id=None,
                            exercise_name="壶铃摆动", sets=3, reps="10")
        self.assertIsNone(slot.exercise_id)
        with self.assertRaises(ValueError):
            ExerciseSlot(slot_id="x2", exercise_id=None, exercise_name="",
                         sets=3, reps="10")

    def test_slot_bounds(self):
        with self.assertRaises(ValueError):
            ExerciseSlot(slot_id="b1", exercise_name="深蹲", sets=0, reps="5")
        with self.assertRaises(ValueError):
            ExerciseSlot(slot_id="b2", exercise_name="深蹲", sets=3,
                         reps="5", rest_sec=-1)

    def test_json_roundtrip(self):
        """验收"Schema 能表达现有 M2/M3/M4 数据"：dict 序列化往返无损。"""
        p = _sample_plan(current_week=1)
        d = p.model_dump(mode="json")
        p2 = Plan.model_validate(d)
        self.assertEqual(p2, p)


class TestNutritionContracts(unittest.TestCase):
    def test_nutrition_plan_valid(self):
        np_ = NutritionPlan(target_kcal=2000, protein_g=140, fat_g=60,
                            carb_g=220,
                            meals_template=[{"meal": "早餐",
                                             "items": [{"name": "燕麦",
                                                        "portion": "50g"}]}])
        self.assertEqual(np_.schema_version, 1)

    def test_nutrition_plan_rejects_nonpositive(self):
        with self.assertRaises(ValueError):
            NutritionPlan(target_kcal=0, protein_g=140, fat_g=60, carb_g=0,
                          meals_template=[{"meal": "早餐",
                                           "items": [{"name": "x"}]}])

    def test_meal_log_eaten_at(self):
        log = MealLog(meal="午餐", items=[{"name": "鸡胸肉", "portion": "150g",
                                         "kcal": 250}], eaten_at=date.today())
        self.assertEqual(log.meal, "午餐")
        with self.assertRaises(ValueError):
            MealLog(meal="午餐", items=[{"name": "x", "kcal": -5}],
                    eaten_at=date.today())


class TestExerciseContract(unittest.TestCase):
    def test_valid_exercise(self):
        e = ExerciseContract(id="barbell_squat", name="杠铃深蹲",
                             pattern="squat", primary_muscles=["股四头肌"],
                             equipment="杠铃", level="初中级",
                             contraindications=["膝"], aliases=["深蹲"])
        self.assertEqual(e.id, "barbell_squat")

    def test_rejects_bad_fields(self):
        with self.assertRaises(ValueError):
            ExerciseContract(id="", name="深蹲", pattern="squat",
                             equipment="杠铃", level="新手")
        with self.assertRaises(ValueError):
            ExerciseContract(id="x" * 33, name="深蹲", pattern="squat",
                             equipment="杠铃", level="新手")


# ---------------------------------------------------------------------------
# 迁移库基类（catalog seed 来源，E1）
# ---------------------------------------------------------------------------

class MigratedDbTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self._old_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = f"sqlite:///{self.tmp.name}"
        command.upgrade(_alembic_cfg(), "head")
        reset_engine()  # 强制重建工厂，指向迁移后的库

    def tearDown(self):
        reset_engine()
        if self._old_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = self._old_url
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.tmp.name + suffix)
            except OSError:
                pass

    def make_user(self, username="alice") -> int:
        return repo.create_user(username, password_hash="hash_" + username)


class TestCatalogReadOnly(MigratedDbTestBase):
    """2A/B2-1/D12/E1：全局只读目录（seed 只走迁移，双用户视图一致）。"""

    def test_seed_nine_exercises(self):
        rows = repo.list_exercises()
        self.assertEqual(len(rows), 9)
        ids = {r["id"] for r in rows}
        self.assertIn("barbell_squat", ids)
        self.assertIn("plank", ids)

    def test_filter_by_equipment(self):
        bodyweight = repo.list_exercises(equipment="自重")
        self.assertTrue(bodyweight)
        self.assertTrue(all(r["equipment"] == "自重" for r in bodyweight))
        self.assertIn("push_up", {r["id"] for r in bodyweight})

    def test_filter_by_level_and_pattern(self):
        rows = repo.list_exercises(level="新手")
        self.assertEqual({r["id"] for r in rows},
                         {"push_up", "lunge", "plank"})
        squat_pattern = repo.list_exercises(pattern="squat")
        self.assertEqual([r["id"] for r in squat_pattern], ["barbell_squat"])

    def test_exclude_contraindications(self):
        """验收：catalog 可按 contraindications 过滤（膝伤用户剔除深蹲/箭步蹲）。"""
        rows = repo.list_exercises(exclude_contraindications=["膝"])
        ids = {r["id"] for r in rows}
        self.assertNotIn("barbell_squat", ids)
        self.assertNotIn("lunge", ids)
        self.assertIn("plank", ids)

    def test_get_exercise_and_aliases(self):
        e = repo.get_exercise("pull_up")
        self.assertEqual(e["name"], "引体向上")
        self.assertIn("引体", e["aliases"])
        self.assertIsNone(repo.get_exercise("no_such_move"))

    def test_catalog_identical_across_users(self):
        """E1：目录无用户维度——两用户读到完全相同的目录。"""
        a, b = self.make_user("alice"), self.make_user("bob")
        self.assertEqual(repo.list_exercises(), repo.list_exercises())
        self.assertEqual(a != b, True)  # 用户本身不同（防断言退化）

    def test_knowledge_frontmatter_mapping(self):
        """B2-1 item 6：knowledge 与 catalog 映射通过。"""
        retriever = KnowledgeRetriever()
        entries = retriever.list_exercise_entries()
        self.assertEqual(len(entries), 9)
        catalog_ids = {r["id"] for r in repo.list_exercises()}
        self.assertEqual({e["id"] for e in entries}, catalog_ids)
        self.assertTrue(all(e["id"] == e["exercise_id"] for e in entries))
        hit = retriever.get("barbell_squat")
        self.assertEqual(hit["exercise_id"], "barbell_squat")
        self.assertIn("杠铃深蹲", hit["content"])
        self.assertIsNone(retriever.get("nonexistent"))


class TestExerciseIdWrite(MigratedDbTestBase):
    """B2-1 item 7：日志/plan 接入 exercise_id，exercise_name 保留快照。"""

    def test_log_with_valid_exercise_id(self):
        uid = self.make_user()
        repo.add_workout_log(uid, date.today(), "杠铃深蹲",
                             sets=[{"reps": 5}],
                             exercise_id="barbell_squat")
        rows = repo.list_body_records(uid)  # 无关查询保持空
        self.assertEqual(rows, [])
        with session_scope() as s:
            from storage.models import WorkoutLog
            row = s.execute(select(WorkoutLog)).scalars().one()
            self.assertEqual(row.exercise_id, "barbell_squat")
            self.assertEqual(row.exercise_name, "杠铃深蹲")  # 快照保留

    def test_log_with_unknown_exercise_id_rejected(self):
        uid = self.make_user()
        with self.assertRaises(DomainError):
            repo.add_workout_log(uid, date.today(), "深蹲", sets=[],
                                 exercise_id="no_such_move")

    def test_keyed_upsert_replaces_exercise_id(self):
        uid = self.make_user()
        repo.add_workout_log(uid, date.today(), "深蹲", sets=[],
                             idempotency_key="k1",
                             exercise_id="barbell_squat")
        repo.add_workout_log(uid, date.today(), "深蹲（加重）", sets=[],
                             idempotency_key="k1", exercise_id="lunge")
        with session_scope() as s:
            from storage.models import WorkoutLog
            rows = s.execute(select(WorkoutLog)).scalars().all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].exercise_id, "lunge")


class TestPlanSchemaVersion(MigratedDbTestBase):
    """B2-1 item 8 / B2-8：plan_json 契约版本入库，非法值响亮失败。"""

    def _versions(self, uid):
        with session_scope() as s:
            rows = s.execute(select(WorkoutPlan).where(
                WorkoutPlan.user_id == uid)).scalars().all()
            return sorted(r.schema_version for r in rows)

    def test_default_version_one(self):
        uid = self.make_user()
        repo.create_plan(uid, {"schema_version": 1, "week": 1})
        self.assertEqual(self._versions(uid), [1])

    def test_future_version_write_rejected(self):
        """R-2A-11：高于当前契约版本拒绝写入（否则写后读不回来）。"""
        uid = self.make_user()
        for future in (2, 99):
            with self.assertRaises(DomainError, msg=f"version={future!r}"):
                repo.create_plan(uid, {"schema_version": future})
        self.assertEqual(self._versions(uid), [])  # 不留半行

    def test_write_then_read_roundtrip(self):
        """R-2A-11：写读对称——写入的 plan 必须能经读取侧 upcast 读回。"""
        uid = self.make_user()
        repo.create_plan(uid, {"schema_version": 1, "week": 1})
        plan = repo.get_active_plan(uid)
        self.assertEqual(plan, {"week": 1, "schema_version": 1})

    def test_invalid_version_rejected(self):
        uid = self.make_user()
        for bad in (0, -1, "2", True):
            with self.assertRaises(DomainError, msg=f"version={bad!r}"):
                repo.create_plan(uid, {"schema_version": bad})
        self.assertEqual(self._versions(uid), [])  # 不留半行


class TestConsentAndTimezone(MigratedDbTestBase):
    """B2-5 item 8/9：consent 记录与 users.timezone。"""

    def test_create_user_defaults(self):
        uid = self.make_user()
        u = repo.get_user(uid)
        self.assertEqual(u.timezone, "Asia/Shanghai")
        self.assertIsNone(u.consent_version)
        self.assertIsNone(u.consent_at)

    def test_create_user_with_timezone_and_consent(self):
        uid = repo.create_user("tz", "h", timezone="Europe/Berlin",
                               consent_version="v1.0")
        u = repo.get_user(uid)
        self.assertEqual(u.timezone, "Europe/Berlin")
        self.assertEqual(u.consent_version, "v1.0")
        self.assertIsNotNone(u.consent_at)

    def test_record_consent_updates(self):
        uid = self.make_user()
        repo.record_consent(uid, "v2.1")
        u = repo.get_user(uid)
        self.assertEqual(u.consent_version, "v2.1")
        self.assertIsNotNone(u.consent_at)

    def test_record_consent_unknown_user_rejected(self):
        with self.assertRaises(DomainError):
            repo.record_consent(99999, "v1.0")


class TestDateRangeValidationD11(MigratedDbTestBase):
    """2A/D11：日期范围校验（不早于创建日、不晚于今天 +1）。"""

    def test_today_ok_tomorrow_ok(self):
        """D11：不晚于当前日期 +1 天（时区冗余，允许"明天"）。"""
        uid = self.make_user()
        repo.upsert_checkin(uid, date.today(), True, True)
        repo.upsert_checkin(uid, date.today() + timedelta(days=1), True, True)
        self.assertEqual(len(repo.list_checkins(uid)), 2)

    def test_yesterday_rejected_for_fresh_user(self):
        """D11：不早于账户创建日——新用户"补记昨天"被拒绝（防伪造过期日期）。"""
        uid = self.make_user()  # 刚注册
        with self.assertRaises(DomainError):
            repo.upsert_checkin(uid, date.today() - timedelta(days=1),
                                True, True)

    def test_yesterday_ok_for_backdated_user(self):
        """D11 下界随创建日移动：老用户可记录昨天。"""
        uid = create_backdated_user("old", 10, factory=None)
        repo.upsert_checkin(uid, date.today() - timedelta(days=1), True, True)
        self.assertEqual(len(repo.list_checkins(uid)), 1)

    def test_before_account_creation_rejected(self):
        uid = self.make_user()
        with self.assertRaises(DomainError):
            repo.upsert_checkin(uid, date.today() - timedelta(days=400),
                                True, True)
        with self.assertRaises(DomainError):
            repo.upsert_body_record(uid, date.today() - timedelta(days=400),
                                    weight_kg=60.0)
        with self.assertRaises(DomainError):
            repo.add_workout_log(uid, date.today() - timedelta(days=400),
                                 "深蹲", sets=[])
        self.assertEqual(repo.list_checkins(uid), [])

    def test_future_beyond_one_day_rejected(self):
        uid = self.make_user()
        with self.assertRaises(DomainError):
            repo.upsert_checkin(uid, date.today() + timedelta(days=2),
                                True, True)
        with self.assertRaises(DomainError):
            repo.upsert_body_record(uid, date.today() + timedelta(days=2),
                                    weight_kg=60.0)
        with self.assertRaises(DomainError):
            repo.add_workout_log(uid, date.today() + timedelta(days=2),
                                 "深蹲", sets=[])


class TestUpcastPlanNutrition(unittest.TestCase):
    """R-2A-01：plan/nutrition 载荷版本化读取（旧版按 v1 通过/未来版本拒读）。"""

    def test_old_plan_defaults_to_v1(self):
        legacy = {"week": 1}  # 2A 之前写入，无 schema_version
        d = upcast_plan(legacy)
        self.assertEqual(d["schema_version"], 1)
        self.assertNotIn("schema_version", legacy)  # 原 dict 不被改
        self.assertEqual(upcast_plan({"schema_version": 1}), {"schema_version": 1})

    def test_future_or_invalid_plan_version_rejected(self):
        for bad in (99, 0, -1, "2", True, None):
            with self.assertRaises(ValueError, msg=f"version={bad!r}"):
                upcast_plan({"schema_version": bad})

    def test_old_nutrition_defaults_and_future_rejected(self):
        self.assertEqual(upcast_nutrition({"target_kcal": 2000})["schema_version"], 1)
        with self.assertRaises(ValueError):
            upcast_nutrition({"schema_version": 99})


class TestPlanReadUpcastIntegration(MigratedDbTestBase):
    """R-2A-01：读取路径（get_active_plan）统一过 upcast_plan。"""

    def test_legacy_plan_read_returns_stamped_version(self):
        uid = self.make_user()
        repo.create_plan(uid, {"week": 1})  # 旧自由形状
        plan = repo.get_active_plan(uid)
        self.assertEqual(plan["week"], 1)
        self.assertEqual(plan["schema_version"], 1)  # 读取输出归一化

    def test_future_version_plan_read_rejected(self):
        """高于当前契约版本的 plan_json 直接写入库后，读取必须响亮失败。"""
        uid = self.make_user()
        with session_scope() as s:
            s.add(WorkoutPlan(user_id=uid, plan_json={"schema_version": 99},
                              plan_version=1, schema_version=99,
                              status="active", activated_at=None))
        # R-2A-12：契约层 ValueError 统一映射为 DomainError（仓储层约定）
        with self.assertRaises(DomainError):
            repo.get_active_plan(uid)


class TestLogSlotAndUpdatedAt(MigratedDbTestBase):
    """R-2A-02/09：日志落 slot_id（计划槽位定位）+ updated_at 审计刷新。"""

    def test_slot_id_written_and_replaced_by_keyed_upsert(self):
        uid = self.make_user()
        repo.add_workout_log(uid, date.today(), "杠铃深蹲", sets=[],
                             idempotency_key="k1", slot_id="w1d1s1",
                             exercise_id="barbell_squat")
        repo.add_workout_log(uid, date.today(), "杠铃深蹲", sets=[],
                             idempotency_key="k1", slot_id="w1d2s1",
                             exercise_id="barbell_squat")
        from storage.models import WorkoutLog
        with session_scope() as s:
            row = s.execute(select(WorkoutLog)).scalars().one()
            self.assertEqual(row.slot_id, "w1d2s1")  # 幂等命中整单替换
            self.assertIsNotNone(row.updated_at)     # R-2A-09：更新后审计非空

    def test_free_training_slot_id_none(self):
        uid = self.make_user()
        repo.add_workout_log(uid, date.today(), "自由训练", sets=[])
        from storage.models import WorkoutLog
        with session_scope() as s:
            row = s.execute(select(WorkoutLog)).scalars().one()
            self.assertIsNone(row.slot_id)


class TestD11UserTimezone(MigratedDbTestBase):
    """R-2A-03：D11 日期边界按 user.timezone 换算（B2-5 item 9）。"""

    def test_negative_offset_created_day_accepted(self):
        """UTC naive 会把负偏移时区的创建日算早一天、误拒合法"本地同日"。

        以 America/New_York 换算出的创建日为记录日：新逻辑恒接受
        （旧 UTC naive 逻辑在北京时间 0-13 点窗口会误拒）。
        """
        uid = repo.create_user("tz-ny", "h", timezone="America/New_York")
        from zoneinfo import ZoneInfo
        from datetime import datetime, timezone as tzmod
        u = repo.get_user(uid)
        created_day = u.created_at.replace(
            tzinfo=tzmod.utc).astimezone(ZoneInfo("America/New_York")).date()
        repo.upsert_checkin(uid, created_day, True, True)  # 不抛即通过
        self.assertEqual(len(repo.list_checkins(uid)), 1)

    def test_future_beyond_local_tomorrow_rejected(self):
        # R-2B-38：按用户时区计算"本地今天 +2"，不依赖服务器本地时钟
        from zoneinfo import ZoneInfo
        from datetime import datetime
        uid = repo.create_user("tz-ki", "h", timezone="Pacific/Kiritimati")
        local_today = datetime.now(ZoneInfo("Pacific/Kiritimati")).date()
        with self.assertRaises(DomainError):
            repo.upsert_checkin(uid, local_today + timedelta(days=2),
                                True, True)

    def test_unknown_timezone_rejected_loudly(self):
        """时区非法是配置错误，不静默回退（R-2A-03）。"""
        uid = self.make_user()
        with session_scope() as s:
            s.execute(text("UPDATE users SET timezone = 'Mars/Phobos'"
                           f" WHERE id = {uid}"))
        with self.assertRaises(DomainError):
            repo.upsert_checkin(uid, date.today(), True, True)
        with session_scope() as s:  # 清理触发器无关，仅防泄漏
            s.execute(text(f"UPDATE users SET timezone = 'Asia/Shanghai'"
                           f" WHERE id = {uid}"))


class TestAppendMessageUserId(MigratedDbTestBase):
    """B2-2：消息随会话属主落 user_id。"""

    def test_message_carries_session_owner_user_id(self):
        uid = self.make_user()
        sid = repo.create_session(uid)
        repo.append_message(sid, uid, "user", "你好")
        with session_scope() as s:
            row = s.execute(select(Message)).scalars().one()
            self.assertEqual(row.user_id, uid)


if __name__ == "__main__":
    unittest.main()
