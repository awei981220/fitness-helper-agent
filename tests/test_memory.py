"""
memory/ 模块测试（1E）

运行方式（在项目根目录）：
    python -m unittest tests.test_memory -v
"""

import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # 支持单模块运行（R-1A-15）

from memory.manager import MemoryManager, recall
from storage import repository as repo
from storage.engine import init_db
from storage.errors import ConflictError, NotFoundError
from _support import reset_engine


class MemoryTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self._old_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = f"sqlite:///{self.tmp.name}"
        reset_engine()
        init_db()
        self.mgr = MemoryManager()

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

    def make_user(self, name="alice") -> int:
        return repo.create_user(name, "h_" + name)


class TestLongTermMemory(MemoryTestBase):
    def test_remember_and_recall(self):
        uid = self.make_user()
        self.mgr.remember(uid, kind="preference", content="用户不吃牛肉",
                          source="user")
        self.mgr.remember(uid, kind="preference", content="早餐喜欢吃燕麦和鸡蛋",
                          source="user")

        hits = self.mgr.recall(uid, "用户想了解一下牛肉相关的饮食建议")
        self.assertGreaterEqual(len(hits), 1)
        self.assertTrue(any("牛肉" in h.content for h in hits))

    def test_recall_no_hit_returns_empty(self):
        uid = self.make_user()
        self.mgr.remember(uid, kind="fact", content="每周练三次腿", source="agent")
        self.assertEqual(self.mgr.recall(uid, "深海鱼油补剂"), [])

    def test_recall_isolated_between_users(self):
        a, b = self.make_user("alice"), self.make_user("bob")
        self.mgr.remember(a, kind="preference", content="A 的秘密偏好", source="user")
        self.assertEqual(self.mgr.recall(b, "秘密"), [])

    def test_supersede_preserves_kind_and_trace(self):
        uid = self.make_user()
        old_id = self.mgr.remember(uid, kind="preference",
                                   content="用户乳糖不耐受", source="user")
        new_id = self.mgr.supersede(uid, old_id, "用户已恢复乳制品摄入",
                                    source="user")
        active = self.mgr.list_memories(uid)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["id"], new_id)
        self.assertEqual(active[0]["kind"], "preference")  # kind 被继承

        full = repo.list_memory_entries(uid, include_superseded=True)
        old = [e for e in full if e["id"] == old_id][0]
        self.assertEqual(old["superseded_by"], new_id)     # 留痕可溯

    def test_supersede_foreign_entry_denied(self):
        a, b = self.make_user("alice"), self.make_user("bob")
        eid = self.mgr.remember(a, kind="fact", content="A 的记忆")
        # B1-2：跨用户/不存在统一 NotFoundError（不暴露资源是否存在）
        with self.assertRaises(NotFoundError):
            self.mgr.supersede(b, eid, "篡改")

    def test_supersede_twice_raises_conflict(self):
        """B1-4：已作废条目再次作废抛 ConflictError，不留双有效。"""
        uid = self.make_user()
        old_id = self.mgr.remember(uid, kind="fact", content="v1")
        self.mgr.supersede(uid, old_id, "v2")
        with self.assertRaises(ConflictError):
            self.mgr.supersede(uid, old_id, "v3")
        active = self.mgr.list_memories(uid)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["content"], "v2")

    def test_supersede_nonexistent_raises_not_found(self):
        uid = self.make_user()
        with self.assertRaises(NotFoundError):
            self.mgr.supersede(uid, 99999, "x")


class TestShortTermMemory(MemoryTestBase):
    def test_context_roundtrip(self):
        uid = self.make_user()
        sid = self.mgr.create_session(uid)
        self.mgr.append_message(uid, sid, "user", "我想减脂")
        self.mgr.append_message(uid, sid, "assistant", "好的，先了解你的情况")
        ctx = self.mgr.get_context(uid, sid)
        self.assertEqual([m["role"] for m in ctx], ["user", "assistant"])

    def test_context_ownership_enforced(self):
        owner, attacker = self.make_user("alice"), self.make_user("bob")
        sid = self.mgr.create_session(owner)
        # B1-2：统一 NotFoundError（不区分不存在/他人，防枚举）
        with self.assertRaises(NotFoundError):
            self.mgr.get_context(attacker, sid)


class TestUserSnapshot(MemoryTestBase):
    def test_snapshot_assembly(self):
        uid = self.make_user()
        repo.save_profile(uid, {"目标": "减脂", "age": 30})
        d = date(2026, 11, 12)
        repo.upsert_body_record(uid, d, weight_kg=70.0)
        repo.create_plan(uid, {"week": 1})
        self.mgr.remember(uid, kind="preference", content="不吃牛肉", source="user")

        snap = self.mgr.get_user_snapshot(uid)
        self.assertEqual(snap.profile["目标"], "减脂")
        self.assertEqual(len(snap.recent_weight_trend), 1)
        self.assertIsNotNone(snap.active_plan)
        self.assertEqual(len(snap.active_memories), 1)

        block = snap.to_prompt_block()
        self.assertIn("用户画像快照", block)
        self.assertIn("不吃牛肉", block)

    def test_snapshot_cache_invalidation_on_remember(self):
        uid = self.make_user()
        snap1 = self.mgr.get_user_snapshot(uid)
        self.assertEqual(snap1.active_memories, [])

        self.mgr.remember(uid, kind="fact", content="新记忆", source="agent")
        snap2 = self.mgr.get_user_snapshot(uid)  # 写操作后缓存应失效
        self.assertEqual(len(snap2.active_memories), 1)

    def test_snapshot_isolated_between_users(self):
        a, b = self.make_user("alice"), self.make_user("bob")
        repo.save_profile(a, {"目标": "增肌"})
        self.assertIsNone(self.mgr.get_user_snapshot(b).profile)


if __name__ == "__main__":
    unittest.main()
