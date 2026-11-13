"""
storage/repository.py 测试（1C）

重点覆盖：档案版本化、打卡/体重幂等 upsert、会话归属校验（隔离防线第二道）。

运行方式（在项目根目录）：
    python -m unittest tests.test_storage_repository -v
"""

import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # 支持单模块运行（R-1A-15）

from sqlalchemy import func, select

from storage import repository as repo
from storage.engine import init_db, session_scope
from storage.errors import (
    ConflictError, DomainError, NotFoundError, PermissionDeniedError,
)
from storage.models import WorkoutLog
from _support import reset_engine


class RepositoryTestBase(unittest.TestCase):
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

    def make_user(self, username="alice") -> int:
        return repo.create_user(username, password_hash="hash_" + username)


class TestUsers(RepositoryTestBase):
    def test_create_and_lookup(self):
        uid = self.make_user()
        found = repo.get_user_by_username("alice")
        self.assertEqual(found.id, uid)
        self.assertIsNone(repo.get_user_by_username("nobody"))


class TestProfiles(RepositoryTestBase):
    def test_versioned_updates(self):
        uid = self.make_user()
        repo.save_profile(uid, {"目标": "减脂", "age": 30})
        repo.save_profile(uid, {"目标": "增肌", "age": 31})

        current = repo.get_current_profile(uid)
        self.assertEqual(current["目标"], "增肌")

        history = repo.list_profile_history(uid)
        self.assertEqual(len(history), 2)
        self.assertTrue(history[0]["is_current"])   # 最新在前
        self.assertFalse(history[1]["is_current"])

    def test_no_profile_returns_none(self):
        uid = self.make_user()
        self.assertIsNone(repo.get_current_profile(uid))


class TestIdempotentUpserts(RepositoryTestBase):
    def test_body_record_upsert(self):
        uid = self.make_user()
        d = date(2026, 11, 12)
        repo.upsert_body_record(uid, d, weight_kg=70.0)
        repo.upsert_body_record(uid, d, weight_kg=69.2)  # 同日重复提交

        records = repo.list_body_records(uid)
        self.assertEqual(len(records), 1)              # 不重复
        self.assertEqual(records[0]["weight_kg"], 69.2)  # 值被更新

    def test_checkin_upsert(self):
        uid = self.make_user()
        d = date(2026, 11, 12)
        repo.upsert_checkin(uid, d, workout_done=False, diet_followed=False)
        repo.upsert_checkin(uid, d, workout_done=True, diet_followed=True,
                            weight_kg=69.8, note="补记")

        checkins = repo.list_checkins(uid)
        self.assertEqual(len(checkins), 1)
        self.assertTrue(checkins[0]["workout_done"])
        self.assertEqual(checkins[0]["note"], "补记")

    def test_same_date_different_users_independent(self):
        u1, u2 = self.make_user("alice"), self.make_user("bob")
        d = date(2026, 11, 12)
        repo.upsert_checkin(u1, d, True, True)
        repo.upsert_checkin(u2, d, False, False)
        self.assertEqual(len(repo.list_checkins(u1)), 1)
        self.assertEqual(len(repo.list_checkins(u2)), 1)
        self.assertFalse(repo.list_checkins(u2)[0]["workout_done"])


class TestPlans(RepositoryTestBase):
    def test_plan_versioning(self):
        uid = self.make_user()
        repo.create_plan(uid, {"week": 1})
        repo.create_plan(uid, {"week": 5})  # 新计划自动归档旧的

        active = repo.get_active_plan(uid)
        self.assertEqual(active, {"week": 5})


class TestSessionOwnership(RepositoryTestBase):
    def test_message_flow_owner_ok(self):
        uid = self.make_user()
        sid = repo.create_session(uid)
        repo.append_message(sid, uid, role="user", content="你好")
        repo.append_message(sid, uid, role="assistant", content="你好！")
        msgs = repo.list_messages(sid, uid)
        self.assertEqual(len(msgs), 2)

    def test_cross_user_access_denied(self):
        owner, attacker = self.make_user("alice"), self.make_user("bob")
        sid = repo.create_session(owner)
        repo.append_message(sid, owner, role="user", content="私密内容")

        # B1-2：不存在与他人统一 NotFoundError（同文案，防枚举）
        with self.assertRaises(NotFoundError):
            repo.append_message(sid, attacker, role="user", content="越权写入")
        with self.assertRaises(NotFoundError):
            repo.list_messages(sid, attacker)
        # 越权写入失败后，会话内容未被污染
        self.assertEqual(len(repo.list_messages(sid, owner)), 1)

    def test_nonexistent_and_foreign_session_same_error(self):
        """R-1A-11："不存在"与"他人会话"必须同异常类型、同文案（防枚举）。"""
        uid = self.make_user()
        other_sid = repo.create_session(self.make_user("bob"))
        with self.assertRaises(NotFoundError) as ctx1:
            repo.list_messages(99999, uid)            # 不存在
        with self.assertRaises(NotFoundError) as ctx2:
            repo.list_messages(other_sid, uid)        # 属于他人
        self.assertEqual(type(ctx1.exception), type(ctx2.exception))
        self.assertEqual(str(ctx1.exception), str(ctx2.exception))

    def test_sessions_list_scoped_to_user(self):
        u1, u2 = self.make_user("alice"), self.make_user("bob")
        repo.create_session(u1)
        self.assertEqual(len(repo.list_user_sessions(u2)), 0)


class TestMemoryEntries(RepositoryTestBase):
    """B1-4/E2：作废唯一入口为 supersede_memory（单事务原子，mark_superseded 已删除）。"""

    def test_supersede_leaves_trace(self):
        uid = self.make_user()
        old_id = repo.add_memory_entry(uid, kind="preference",
                                       content="用户不吃牛肉", source="user")
        new_id = repo.supersede_memory(uid, old_id, "用户恢复吃牛肉了",
                                       source="user")

        active = repo.list_memory_entries(uid)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["id"], new_id)

        full = repo.list_memory_entries(uid, include_superseded=True)
        self.assertEqual(len(full), 2)
        old = [e for e in full if e["id"] == old_id][0]
        self.assertEqual(old["superseded_by"], new_id)  # 留痕可溯

    def test_cross_user_supersede_denied_no_pollution(self):
        """R-1A-11：跨用户作废被拒；发起方与目标方记忆均不受影响。"""
        u1, u2 = self.make_user("alice"), self.make_user("bob")
        eid = repo.add_memory_entry(u1, kind="fact", content="A的记忆")
        # B1-2：旧条目属于他人 → NotFoundError（不暴露存在性）
        with self.assertRaises(NotFoundError):
            repo.supersede_memory(u2, eid, "篡改")
        self.assertEqual(len(repo.list_memory_entries(u1)), 1)  # A 无污染
        self.assertEqual(len(repo.list_memory_entries(u2)), 0)  # B 无新建

    def test_supersede_chain_legal(self):
        """留痕链可延伸：A→B→C 合法，最终仅 C 有效。"""
        uid = self.make_user()
        a = repo.add_memory_entry(uid, kind="fact", content="v1")
        b = repo.supersede_memory(uid, a, "v2")
        c = repo.supersede_memory(uid, b, "v3")
        active = repo.list_memory_entries(uid)
        self.assertEqual([e["id"] for e in active], [c])

    def test_supersede_twice_raises_conflict(self):
        """B1-4：已作废条目再次作废抛 ConflictError。"""
        uid = self.make_user()
        old_id = repo.add_memory_entry(uid, kind="fact", content="v1")
        repo.supersede_memory(uid, old_id, "v2")
        with self.assertRaises(ConflictError):
            repo.supersede_memory(uid, old_id, "v3")

    def test_supersede_nonexistent_raises_not_found(self):
        uid = self.make_user()
        with self.assertRaises(NotFoundError):
            repo.supersede_memory(uid, 99999, "x")


class TestPatchUpsertSemantics(RepositoryTestBase):
    """B1-1：PATCH 语义——只更新显式传入字段，未传保持原值。"""

    def test_checkin_partial_update_keeps_unset_fields(self):
        uid = self.make_user()
        d = date(2026, 11, 12)
        repo.upsert_checkin(uid, d, True, True, weight_kg=60.0, note="晨跑")
        # 只更新布尔：weight/note 必须保留
        repo.upsert_checkin(uid, d, False, False)

        row = repo.list_checkins(uid)[0]
        self.assertFalse(row["workout_done"])
        self.assertEqual(row["weight_kg"], 60.0)
        self.assertEqual(row["note"], "晨跑")

    def test_checkin_explicit_none_clears(self):
        uid = self.make_user()
        d = date(2026, 11, 12)
        repo.upsert_checkin(uid, d, True, True, weight_kg=60.0, note="x")
        repo.upsert_checkin(uid, d, weight_kg=None, note=None)

        row = repo.list_checkins(uid)[0]
        self.assertIsNone(row["weight_kg"])
        self.assertIsNone(row["note"])

    def test_body_record_partial_update_keeps_body_fat(self):
        uid = self.make_user()
        d = date(2026, 11, 12)
        repo.upsert_body_record(uid, d, weight_kg=70.0, body_fat_pct=20.0,
                                waist_cm=80.0)
        # 只更新体重：体脂/腰围保留
        repo.upsert_body_record(uid, d, weight_kg=69.5)

        row = repo.list_body_records(uid)[0]
        self.assertEqual(row["weight_kg"], 69.5)
        self.assertEqual(row["body_fat_pct"], 20.0)
        self.assertEqual(row["waist_cm"], 80.0)

    def test_empty_values_is_noop(self):
        """B1-1/A12：全空调用不生成非法 SQL，也不产生行。"""
        uid = self.make_user()
        d = date(2026, 11, 12)
        repo.upsert_checkin(uid, d)
        repo.upsert_body_record(uid, d)
        self.assertEqual(repo.list_checkins(uid), [])
        self.assertEqual(repo.list_body_records(uid), [])

    def test_first_write_missing_required_raises(self):
        """B1-1：行不存在且缺必填字段 → 领域异常，不留半行。"""
        uid = self.make_user()
        d = date(2026, 11, 12)
        with self.assertRaises(DomainError):
            repo.upsert_checkin(uid, d, note="只有备注")          # 缺两个布尔
        with self.assertRaises(DomainError):
            repo.upsert_body_record(uid, d, body_fat_pct=20.0)    # 缺体重
        self.assertEqual(repo.list_checkins(uid), [])
        self.assertEqual(repo.list_body_records(uid), [])

    def test_required_field_explicit_none_raises(self):
        """R-1A-08：必填字段显式 None 前置抛 DomainError（而非 SQL IntegrityError）。"""
        uid = self.make_user()
        d = date(2026, 11, 12)
        with self.assertRaises(DomainError):
            repo.upsert_checkin(uid, d, workout_done=True, diet_followed=None)
        with self.assertRaises(DomainError):
            repo.upsert_body_record(uid, d, weight_kg=None, body_fat_pct=20.0)
        self.assertEqual(repo.list_checkins(uid), [])
        self.assertEqual(repo.list_body_records(uid), [])

    def test_upsert_nonexistent_user_raises(self):
        """R-1A-01：外键指向不存在的用户 → DomainError，不静默丢写。"""
        d = date(2026, 11, 12)
        with self.assertRaises(DomainError):
            repo.upsert_checkin(99999, d, True, True)
        with self.assertRaises(DomainError):
            repo.upsert_body_record(99999, d, weight_kg=60.0)
        self.assertEqual(repo.list_checkins(99999), [])


class TestWorkoutLogOwnership(RepositoryTestBase):
    """B1-2：引用型外键（plan_id）归属校验。"""

    def test_cross_user_plan_reference_denied(self):
        owner, attacker = self.make_user("alice"), self.make_user("bob")
        plan_id = repo.create_plan(owner, {"week": 1})
        with self.assertRaises(PermissionDeniedError):
            repo.add_workout_log(attacker, date(2026, 11, 12), "深蹲",
                                 sets=[], plan_id=plan_id)

    def test_cross_user_plan_reference_leaves_no_row(self):
        """R-1A-11：越权引用被拒时，日志表不落任何行。"""
        owner, attacker = self.make_user("alice"), self.make_user("bob")
        plan_id = repo.create_plan(owner, {"week": 1})
        with self.assertRaises(PermissionDeniedError):
            repo.add_workout_log(attacker, date(2026, 11, 12), "深蹲",
                                 sets=[], plan_id=plan_id)
        with session_scope() as s:
            n = s.execute(select(func.count()).select_from(WorkoutLog)).scalar()
        self.assertEqual(n, 0)

    def test_nonexistent_plan_reference_denied(self):
        uid = self.make_user()
        with self.assertRaises(NotFoundError):
            repo.add_workout_log(uid, date(2026, 11, 12), "深蹲",
                                 sets=[], plan_id=99999)

    def test_own_plan_reference_ok(self):
        uid = self.make_user()
        plan_id = repo.create_plan(uid, {"week": 1})
        log_id = repo.add_workout_log(uid, date(2026, 11, 12), "深蹲",
                                      sets=[{"reps": 5}], plan_id=plan_id)
        self.assertIsInstance(log_id, int)


if __name__ == "__main__":
    unittest.main()
