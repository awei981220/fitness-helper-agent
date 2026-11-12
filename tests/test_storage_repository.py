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

from storage import repository as repo
from storage.engine import init_db, reset_engine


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

        with self.assertRaises(PermissionError):
            repo.append_message(sid, attacker, role="user", content="越权写入")
        with self.assertRaises(PermissionError):
            repo.list_messages(sid, attacker)
        # 越权写入失败后，会话内容未被污染
        self.assertEqual(len(repo.list_messages(sid, owner)), 1)

    def test_sessions_list_scoped_to_user(self):
        u1, u2 = self.make_user("alice"), self.make_user("bob")
        repo.create_session(u1)
        self.assertEqual(len(repo.list_user_sessions(u2)), 0)


class TestMemoryEntries(RepositoryTestBase):
    def test_supersede_leaves_trace(self):
        uid = self.make_user()
        old_id = repo.add_memory_entry(uid, kind="preference",
                                       content="用户不吃牛肉", source="user")
        new_id = repo.add_memory_entry(uid, kind="preference",
                                       content="用户恢复吃牛肉了", source="user")
        repo.mark_superseded(uid, old_id, new_id)

        active = repo.list_memory_entries(uid)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["id"], new_id)

        full = repo.list_memory_entries(uid, include_superseded=True)
        self.assertEqual(len(full), 2)
        old = [e for e in full if e["id"] == old_id][0]
        self.assertEqual(old["superseded_by"], new_id)  # 留痕可溯

    def test_cross_user_supersede_denied(self):
        u1, u2 = self.make_user("alice"), self.make_user("bob")
        eid = repo.add_memory_entry(u1, kind="fact", content="A的记忆")
        with self.assertRaises(PermissionError):
            repo.mark_superseded(u2, eid, 999)


if __name__ == "__main__":
    unittest.main()
