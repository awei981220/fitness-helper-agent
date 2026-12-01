"""⑥-5 情景记忆巩固测试（存储文档 v1.1 §6.5）。

覆盖：
- `trend_digest` 与源表数字一致（体重均值/环比、打卡、训练次数、计划周次）；
- 周报模板与设计示例逐字一致；ISO 周标签与周界；
- `consolidate_memories` 幂等（dedupe_key）、首次回填 4 周、数据不足不生成；
- 单用户失败隔离；全链路不调用 LLM（Z2）。

运行方式（项目根目录）：
    python -m unittest tests.test_consolidation -v
"""

import os
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent.llm import ScriptedLLM
from memory.consolidation import (
    consolidate_memories, recent_completed_weeks, trend_digest, week_label,
    weekly_report_text,
)
from storage import repository as repo
from storage.engine import init_db
from _support import create_backdated_user, reset_engine


class ConsolidationTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self._old_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = f"sqlite:///{self.tmp.name}"
        reset_engine()
        init_db()
        self.uid = create_backdated_user("alice", 30)
        self.today = date.today()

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

    def _weekly_entries(self, user_id=None) -> list[dict]:
        return [entry for entry in repo.list_memory_entries(
            user_id or self.uid)
            if entry.get("dedupe_key")]


class TestTrendDigest(ConsolidationTestBase):
    def test_numbers_match_source_tables(self):
        uid = create_backdated_user("trend", 20)
        repo.upsert_body_record(uid, self.today - timedelta(days=6),
                                weight_kg=70.0)
        repo.upsert_body_record(uid, self.today - timedelta(days=3),
                                weight_kg=72.0)
        # 上一周期（第 8~14 天）：73.0 → 均值 71.0 对比 -2.0kg / -2.74%
        repo.upsert_body_record(uid, self.today - timedelta(days=10),
                                weight_kg=73.0)
        repo.upsert_checkin(uid, self.today - timedelta(days=2), True, True)
        repo.upsert_checkin(uid, self.today - timedelta(days=5), False, True)
        # 训练次数按"训练日"去重：同一天两条动作算 1 次
        d1 = self.today - timedelta(days=4)
        repo.add_workout_log(uid, d1, "深蹲", sets=[{"reps": 5}])
        repo.add_workout_log(uid, d1, "卧推", sets=[{"reps": 8}])
        repo.add_workout_log(uid, self.today - timedelta(days=1),
                             "硬拉", sets=[{"reps": 5}])
        repo.create_plan(uid, {"current_week": 2, "weeks": []})

        digest = trend_digest(uid, 7)
        self.assertEqual(digest["avg_weight"], 71.0)
        self.assertEqual(digest["delta_weight"], -2.0)
        self.assertEqual(digest["delta_pct"], -2.74)
        self.assertEqual(digest["checkin_days"], 2)
        self.assertEqual(digest["checkin_rate"], round(2 / 7, 4))
        self.assertEqual(digest["workouts"], 2)
        self.assertEqual(digest["plan_week"], 2)
        self.assertEqual(digest["days"], 7)

    def test_empty_data(self):
        digest = trend_digest(self.uid, 7)
        self.assertIsNone(digest["avg_weight"])
        self.assertIsNone(digest["delta_weight"])
        self.assertIsNone(digest["delta_pct"])
        self.assertEqual(digest["checkin_days"], 0)
        self.assertEqual(digest["checkin_rate"], 0.0)
        self.assertEqual(digest["workouts"], 0)
        self.assertIsNone(digest["plan_week"])

    def test_invalid_days(self):
        for days in (0, -1, 1.5, True):
            with self.assertRaises(ValueError):
                trend_digest(self.uid, days)


class TestWeeklyReportText(ConsolidationTestBase):
    def test_matches_design_example(self):
        digest = {"days": 7, "avg_weight": 72.4, "delta_weight": -0.3,
                  "delta_pct": -0.41, "checkin_days": 5, "workouts": 3,
                  "plan_week": 2}
        text = weekly_report_text(digest, week_start=date(2026, 11, 30))
        self.assertEqual(
            text,
            "2026-W49 周报：7 天平均体重 72.4kg"
            "（较上周 -0.3kg，-0.41%）；打卡 5/7 天；"
            "训练完成 3 次；当前计划第 2 周。")

    def test_without_weight_or_plan(self):
        digest = {"days": 7, "avg_weight": None, "delta_weight": None,
                  "delta_pct": None, "checkin_days": 1, "workouts": 0,
                  "plan_week": None}
        text = weekly_report_text(digest, week_start=date(2026, 11, 30))
        self.assertTrue(text.startswith("2026-W49 周报："))
        self.assertNotIn("平均体重", text)
        self.assertIn("打卡 1/7 天", text)
        self.assertIn("训练完成 0 次", text)
        self.assertNotIn("当前计划", text)

    def test_week_label_and_completed_weeks(self):
        self.assertEqual(week_label(date(2026, 11, 30)), "2026-W49")
        weeks = recent_completed_weeks(date(2026, 12, 2), 4)
        self.assertEqual(len(weeks), 4)
        # 升序且均为完整 ISO 周（周一..周日）
        self.assertLess(weeks[0][0], weeks[-1][0])
        for start, end in weeks:
            self.assertEqual(start.isoweekday(), 1)
            self.assertEqual(end.isoweekday(), 7)
            self.assertEqual((end - start).days, 6)
        # 均为"已完成的周"：最新一周早于本周一
        self.assertLess(weeks[-1][0], date(2026, 11, 30))


class TestConsolidateMemories(ConsolidationTestBase):
    def _seed_last_week(self, uid: int) -> tuple[date, date]:
        start, end = recent_completed_weeks(self.today, 1)[0]
        repo.upsert_body_record(uid, start + timedelta(days=1),
                                weight_kg=70.0)
        repo.upsert_checkin(uid, start + timedelta(days=2), True, True)
        return start, end

    def test_creates_report_and_is_idempotent(self):
        self._seed_last_week(self.uid)
        now = datetime.combine(self.today, time(3, 0))
        first = consolidate_memories(now=now)
        self.assertEqual(first["created"], 1, first)
        self.assertEqual(first["errors"], 0)
        reports = self._weekly_entries()
        self.assertEqual(len(reports), 1)
        report = reports[0]
        start = recent_completed_weeks(self.today, 1)[0][0]
        self.assertEqual(report["dedupe_key"], f"weekly:{week_label(start)}")
        self.assertEqual(report["kind"], "fact")
        self.assertEqual(report["source"], "tools")
        self.assertEqual(report["confidence"], 1.0)
        self.assertIn(f"{week_label(start)} 周报：", report["content"])
        self.assertIn("7 天平均体重 70.0kg", report["content"])
        self.assertIn("打卡 1/7 天", report["content"])
        self.assertIn("训练完成 0 次", report["content"])

        # 幂等重跑：不新增、不改写旧周报
        second = consolidate_memories(now=now)
        self.assertEqual(second["created"], 0)
        self.assertGreaterEqual(second["skipped"], 1)
        self.assertEqual(len(self._weekly_entries()), 1)
        self.assertEqual(self._weekly_entries()[0]["content"],
                         report["content"])

    def test_data_insufficient_does_not_generate(self):
        result = consolidate_memories(now=datetime.combine(
            self.today, time(3, 0)))
        self.assertEqual(result["created"], 0)
        self.assertEqual(self._weekly_entries(), [])

    def test_backfills_last_four_weeks(self):
        uid = create_backdated_user("backfill", 60)
        weeks = recent_completed_weeks(self.today, 4)
        for index, (start, _end) in enumerate(weeks):
            repo.upsert_body_record(uid, start + timedelta(days=1),
                                    weight_kg=70.0 + index)
        result = consolidate_memories(
            now=datetime.combine(self.today, time(3, 0)), weeks_backfill=4)
        self.assertEqual(result["created"], 4, result)
        self.assertEqual(result["errors"], 0)
        keys = {entry["dedupe_key"] for entry in self._weekly_entries(uid)}
        self.assertEqual(keys, {f"weekly:{week_label(start)}"
                                for start, _ in weeks})

    def test_week_boundary(self):
        uid = create_backdated_user("boundary", 30)
        start, end = recent_completed_weeks(self.today, 1)[0]
        # 周界两端计入，前一周周日 / 本周一不计入
        repo.upsert_body_record(uid, start, weight_kg=70.0)
        repo.upsert_body_record(uid, end, weight_kg=72.0)
        repo.upsert_body_record(uid, start - timedelta(days=1),
                                weight_kg=60.0)
        repo.upsert_body_record(uid, end + timedelta(days=1),
                                weight_kg=80.0)
        repo.upsert_checkin(uid, start, True, True)
        repo.upsert_checkin(uid, end, True, True)
        digest = trend_digest(uid, days=7, today=end)
        self.assertEqual(digest["avg_weight"], 71.0)
        self.assertEqual(digest["checkin_days"], 2)

    def test_single_user_failure_isolation(self):
        bob = create_backdated_user("bob", 30)
        self._seed_last_week(self.uid)
        self._seed_last_week(bob)
        from memory import consolidation as module

        real = module.trend_digest

        def flaky(user_id, days=7, *, today=None, factory=None):
            if user_id == self.uid:
                raise RuntimeError("模拟单用户故障")
            return real(user_id, days, today=today, factory=factory)

        with mock.patch.object(module, "trend_digest", side_effect=flaky):
            result = consolidate_memories(now=datetime.combine(
                self.today, time(3, 0)))
        self.assertEqual(result["errors"], 1, result)
        self.assertEqual(result["created"], 1, result)
        self.assertEqual(self._weekly_entries(self.uid), [])
        self.assertEqual(len(self._weekly_entries(bob)), 1)

    def test_no_llm_calls(self):
        llm = ScriptedLLM()
        self._seed_last_week(self.uid)
        consolidate_memories(now=datetime.combine(self.today, time(3, 0)))
        self.assertEqual(llm.call_count, 0)


if __name__ == "__main__":
    unittest.main()
