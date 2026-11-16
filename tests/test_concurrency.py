"""
并发专项测试（1D）

覆盖（SQLite WAL + 单写连接池 + 幂等 upsert 重试策略下的行为）：
1. 多用户并发写同日打卡：人人有份，互不覆盖；
2. 同用户并发写不同日期：全部落库；
3. 同用户并发写同一日期（最严苛）：无异常、恰好一行、值为某次合法写入。

说明（R-1A-06）：线程用例在 pool_size=1 下实际串行化 SQLite 写入，验证的是
"重试收敛"语义而非真实并行竞争；真实多进程竞争用例归 1A-PG（Postgres）。

运行方式（在项目根目录）：
    python -m unittest tests.test_concurrency -v
"""

import os
import sys
import tempfile
import threading
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # 支持单模块运行（R-1A-15）

from sqlalchemy import select, func

from storage import repository as repo
from storage.engine import init_db, session_scope
from storage.models import UserProfile, WorkoutLog, WorkoutPlan
from _support import create_backdated_user, reset_engine


class ConcurrencyTestBase(unittest.TestCase):
    THREADS = 8

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self._old_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = f"sqlite:///{self.tmp.name}"
        reset_engine()
        init_db()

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

    def run_threads(self, fn):
        """并行执行 fn(i)，收集异常；任何线程异常则测试失败。"""
        errors = []
        threads = [threading.Thread(
            target=lambda i=i: self._guard(fn, i, errors))
            for i in range(self.THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [], f"并发执行出现异常: {errors}")

    @staticmethod
    def _guard(fn, i, errors):
        try:
            fn(i)
        except Exception as e:  # noqa: BLE001 —— 测试需要收集一切异常
            errors.append(f"thread{i}: {type(e).__name__}: {e}")


class TestConcurrentCheckins(ConcurrencyTestBase):
    def test_different_users_same_date(self):
        users = [repo.create_user(f"u{i}", "h") for i in range(self.THREADS)]
        d = date.today()
        self.run_threads(lambda i: repo.upsert_checkin(
            users[i], d, workout_done=True, diet_followed=False))
        for u in users:
            rows = repo.list_checkins(u)
            self.assertEqual(len(rows), 1, "每用户恰好一行")
            self.assertTrue(rows[0]["workout_done"])

    def test_same_user_different_dates(self):
        # 2A/D11：日期不得早于账户创建日——8 个不同日期须用 30 天前注册的用户
        uid = create_backdated_user("solo", 30)
        base = date.today() - timedelta(days=self.THREADS - 1)
        self.run_threads(lambda i: repo.upsert_checkin(
            uid, base + timedelta(days=i), True, True, note=f"day-{i}"))
        self.assertEqual(len(repo.list_checkins(uid)), self.THREADS)

    def test_same_user_same_date_race(self):
        """最严苛：8 线程抢写同一用户同一日期。期望：恰好一行、无异常。"""
        uid = repo.create_user("race", "h")
        d = date.today()
        self.run_threads(lambda i: repo.upsert_checkin(
            uid, d, workout_done=bool(i % 2), diet_followed=True,
            note=f"write-{i}"))
        rows = repo.list_checkins(uid)
        self.assertEqual(len(rows), 1, "重复提交必须收敛为一行")
        valid_notes = {f"write-{i}" for i in range(self.THREADS)}
        self.assertIn(rows[0]["note"], valid_notes, "值必须来自某次合法写入")


class TestConcurrentBodyRecords(ConcurrencyTestBase):
    def test_same_user_same_date_race(self):
        uid = repo.create_user("race2", "h")
        d = date.today()
        self.run_threads(lambda i: repo.upsert_body_record(
            uid, d, weight_kg=round(70.0 - i * 0.1, 1)))
        records = repo.list_body_records(uid)
        self.assertEqual(len(records), 1)
        self.assertTrue(any(
            abs(records[0]["weight_kg"] - (70.0 - i * 0.1)) < 1e-6
            for i in range(self.THREADS)))


class TestConcurrentProfiles(ConcurrencyTestBase):
    """B1-3：并发 save_profile 收敛——恰好一个 current、版本单调 1..N。

    说明：SQLite 线程用例在 pool_size=1 下实际串行（R-1A-06），验证收敛
    语义；真实并行竞争（败者 ConflictError）由 1B-PG 多进程用例覆盖。
    """

    def test_concurrent_save_profile_single_current_monotonic(self):
        uid = repo.create_user("race-profile", "h")
        self.run_threads(lambda i: repo.save_profile(uid, {"v": i}))
        with session_scope() as s:
            rows = s.execute(select(UserProfile).where(
                UserProfile.user_id == uid)).scalars().all()
        currents = [r for r in rows if r.is_current]
        self.assertEqual(len(currents), 1, "并发写档案必须收敛唯一 current")
        versions = sorted(r.schema_version for r in rows)
        self.assertEqual(versions, list(range(1, self.THREADS + 1)),
                         "schema_version 必须单调不重不漏")


class TestConcurrentPlans(ConcurrencyTestBase):
    """B1-3：并发 create_plan 收敛——恰好一个 active、版本单调 1..N。"""

    def test_concurrent_create_plan_single_active_monotonic(self):
        uid = repo.create_user("race-plan", "h")
        self.run_threads(lambda i: repo.create_plan(uid, {"week": i}))
        with session_scope() as s:
            rows = s.execute(select(WorkoutPlan).where(
                WorkoutPlan.user_id == uid)).scalars().all()
        actives = [r for r in rows if r.status == "active"]
        self.assertEqual(len(actives), 1, "并发建计划必须收敛唯一 active")
        versions = sorted(r.plan_version for r in rows)
        self.assertEqual(versions, list(range(1, self.THREADS + 1)),
                         "plan_version 必须单调不重不漏")


class TestConcurrentWorkoutLogByKey(ConcurrencyTestBase):
    """B1-11：并发同幂等键收敛为一行（重试更新路径）。"""

    def test_concurrent_same_key_converges_to_one_row(self):
        uid = repo.create_user("race-log", "h")
        d = date.today()
        self.run_threads(lambda i: repo.add_workout_log(
            uid, d, "深蹲", sets=[{"reps": 5 + i}], idempotency_key="race-key"))
        with session_scope() as s:
            n = s.execute(select(func.count()).select_from(WorkoutLog).where(
                WorkoutLog.user_id == uid)).scalar()
        self.assertEqual(n, 1, "并发同 key 必须收敛为一行")

    def test_concurrent_distinct_keys_all_land(self):
        uid = repo.create_user("race-log2", "h")
        d = date.today()
        self.run_threads(lambda i: repo.add_workout_log(
            uid, d, "深蹲", sets=[], idempotency_key=f"key-{i}"))
        with session_scope() as s:
            n = s.execute(select(func.count()).select_from(WorkoutLog).where(
                WorkoutLog.user_id == uid)).scalar()
        self.assertEqual(n, self.THREADS, "不同 key 各落一行")


if __name__ == "__main__":
    unittest.main()
