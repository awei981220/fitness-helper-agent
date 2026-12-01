"""
memory/ 模块测试（1E）

运行方式（在项目根目录）：
    python -m unittest tests.test_memory -v
"""

import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # 支持单模块运行（R-1A-15）

from memory.manager import (
    _SNAPSHOT_CACHE, DEDUPE_JACCARD, MEMORY_ACTIVE_CAP,
    SNAPSHOT_CACHE_MAX_ENTRIES, SNAPSHOT_TTL_SECONDS, MemoryManager,
    jaccard_similarity, recall,
)
from storage import repository as repo
from storage.engine import init_db
from storage.errors import ConflictError, DomainError, NotFoundError
from _support import create_backdated_user, reset_engine


class MemoryTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self._old_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = f"sqlite:///{self.tmp.name}"
        reset_engine()
        init_db()
        _SNAPSHOT_CACHE.clear()  # R-2B-17：模块级共享缓存须逐用例隔离
        self.mgr = MemoryManager()

    def tearDown(self):
        _SNAPSHOT_CACHE.clear()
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
        d = date.today()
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

    # ---- 1C/B1-5：缓存 key/LRU/失效策略 ----

    def test_snapshot_cache_hit_returns_same_object(self):
        uid = self.make_user()
        self.assertIs(self.mgr.get_user_snapshot(uid),
                      self.mgr.get_user_snapshot(uid))

    def test_snapshot_cache_keyed_by_weight_days(self):
        """B1-5：key 为 (user_id, weight_days)，不同天数互不串且各占缓存。"""
        # 2A/D11：历史日期须晚于账户创建日——用 20 天前注册的用户
        uid = create_backdated_user("trend", 20)
        for i in range(10):
            repo.upsert_body_record(
                uid, date.today() - timedelta(days=9 - i), weight_kg=70.0 - i)

        snap7 = self.mgr.get_user_snapshot(uid, weight_days=7)
        snap14 = self.mgr.get_user_snapshot(uid, weight_days=14)
        self.assertEqual(len(snap7.recent_weight_trend), 7)
        self.assertEqual(len(snap14.recent_weight_trend), 10)  # 只有 10 条，全取
        self.assertIsNot(snap7, snap14)
        self.assertEqual(len(_SNAPSHOT_CACHE), 2)  # 两个 key 各一份
        # 再取 7 天命中缓存，不新增条目
        self.assertIs(self.mgr.get_user_snapshot(uid, weight_days=7), snap7)

    def test_append_message_does_not_invalidate_snapshot(self):
        """B1-5：messages 不在快照内，append_message 不再使缓存失效。"""
        uid = self.make_user()
        sid = self.mgr.create_session(uid)
        snap1 = self.mgr.get_user_snapshot(uid)
        self.mgr.append_message(uid, sid, "user", "今天练了腿")
        self.assertIs(self.mgr.get_user_snapshot(uid), snap1)

    def test_invalidate_user_clears_all_weight_variants(self):
        """B1-5：invalidate_user 删除该用户全部 weight_days 变体。"""
        uid = self.make_user()
        self.mgr.get_user_snapshot(uid, weight_days=7)
        self.mgr.get_user_snapshot(uid, weight_days=14)
        self.assertEqual(len(_SNAPSHOT_CACHE), 2)

        self.mgr.invalidate_user(uid)
        self.assertEqual(len(_SNAPSHOT_CACHE), 0)
        snap = self.mgr.get_user_snapshot(uid, weight_days=7)
        self.assertIsNot(snap, self.mgr.get_user_snapshot(uid, weight_days=14))

    def test_invalidate_user_does_not_touch_other_users(self):
        a, b = self.make_user("alice"), self.make_user("bob")
        snap_b = self.mgr.get_user_snapshot(b)
        self.mgr.get_user_snapshot(a)
        self.mgr.invalidate_user(a)
        self.assertIs(self.mgr.get_user_snapshot(b), snap_b)  # b 的缓存仍在

    def test_snapshot_cache_lru_eviction(self):
        """B1-5：超 SNAPSHOT_CACHE_MAX_ENTRIES 淘汰最久未用的条目。"""
        first_uid = None
        for i in range(SNAPSHOT_CACHE_MAX_ENTRIES + 4):
            uid = repo.create_user(f"u{i}", f"h{i}")
            if first_uid is None:
                first_uid = uid
            self.mgr.get_user_snapshot(uid)

        self.assertEqual(len(_SNAPSHOT_CACHE),
                         SNAPSHOT_CACHE_MAX_ENTRIES)
        self.assertNotIn((first_uid, 7), _SNAPSHOT_CACHE)  # 最老已淘汰
        # 重取最老用户：重新计算（不是原对象），且淘汰后仍不超上限
        snap = self.mgr.get_user_snapshot(first_uid)  # 重新计算，能组装即可
        self.assertIsNone(snap.profile)
        self.assertEqual(len(_SNAPSHOT_CACHE),
                         SNAPSHOT_CACHE_MAX_ENTRIES)

    def test_snapshot_cache_ttl_expiry(self):
        """B1-5：TTL（SNAPSHOT_TTL_SECONDS）过期后重取是新对象。"""
        uid = self.make_user()
        with mock.patch("memory.manager.time.monotonic") as mono:
            mono.return_value = 1000.0
            snap1 = self.mgr.get_user_snapshot(uid)
            mono.return_value = 1000.0 + SNAPSHOT_TTL_SECONDS - 1  # 未过期
            self.assertIs(self.mgr.get_user_snapshot(uid), snap1)
            mono.return_value = 1000.0 + SNAPSHOT_TTL_SECONDS + 1  # 已过期
            snap2 = self.mgr.get_user_snapshot(uid)
        self.assertIsNot(snap1, snap2)

    # ---- 1C 评审修复批（R-1C-02/03）----

    def test_snapshot_cache_ttl_refreshes_external_writes(self):
        """R-1C-02：外部写（save_profile 不经本模块）靠 TTL 兜底收敛——
        TTL 内命中旧快照（profile=None），过期后重算须反映外部写。"""
        uid = self.make_user()
        with mock.patch("memory.manager.time.monotonic") as mono:
            mono.return_value = 1000.0
            self.assertIsNone(self.mgr.get_user_snapshot(uid).profile)
            repo.save_profile(uid, {"v": 1})  # 外部写，不主动失效缓存
            mono.return_value = 1000.0 + SNAPSHOT_TTL_SECONDS + 1
            snap = self.mgr.get_user_snapshot(uid)
        self.assertEqual(snap.profile, {"v": 1})  # 过期后内容收敛

    def test_snapshot_weight_days_zero_raises(self):
        """R-1C-03：weight_days 须为正整数，0 经 repository limit 校验
        抛 DomainError（旧实现 days=0 返回全部的行为不再保留，响亮失败）。"""
        uid = self.make_user()
        with self.assertRaises(DomainError):
            self.mgr.get_user_snapshot(uid, weight_days=0)


class TestMemoryGovernance(MemoryTestBase):
    """⑥-5/存储 §6.3：近重复判定（Jaccard ≥ 0.85）与容量软上限（200）。"""

    def test_constants_match_design(self):
        self.assertEqual(DEDUPE_JACCARD, 0.85)
        self.assertEqual(MEMORY_ACTIVE_CAP, 200)

    def test_jaccard_and_near_duplicate(self):
        self.assertAlmostEqual(
            jaccard_similarity("偏好早晨空腹训练", "偏好早晨空腹训练了"),
            0.875)
        self.assertEqual(jaccard_similarity("每周三练腿", "每周三练腿。"), 1.0)
        self.assertEqual(jaccard_similarity("", "任意内容"), 0.0)

        uid = self.make_user()
        existing = self.mgr.remember(uid, kind="preference",
                                     content="偏好早晨空腹训练",
                                     source="user")
        near = self.mgr.find_near_duplicate(
            uid, "preference", "偏好早晨空腹训练了")
        self.assertIsNotNone(near)
        self.assertEqual(near["id"], existing)
        # 不同 kind 是不同事实，不互为近重复
        self.assertIsNone(self.mgr.find_near_duplicate(
            uid, "fact", "偏好早晨空腹训练了"))
        self.assertIsNone(self.mgr.find_near_duplicate(
            uid, "preference", "完全无关的另一条偏好"))

    def test_active_capacity_soft_limit(self):
        uid = self.make_user()
        with mock.patch("memory.manager.MEMORY_ACTIVE_CAP", 2):
            self.assertFalse(self.mgr.is_at_capacity(uid))
            self.mgr.remember(uid, kind="fact", content="记忆一", source="user")
            self.mgr.remember(uid, kind="fact", content="记忆二", source="user")
            self.assertTrue(self.mgr.is_at_capacity(uid))
            # 用户显式保存不受软上限限制（只拒绝新的 Agent 候选）
            self.mgr.remember(uid, kind="fact", content="记忆三", source="user")
            self.assertEqual(self.mgr.active_memory_count(uid), 3)

    def test_capacity_ignores_superseded_and_deleted(self):
        uid = self.make_user()
        first = self.mgr.remember(uid, kind="fact", content="旧记忆",
                                  source="user")
        with mock.patch("memory.manager.MEMORY_ACTIVE_CAP", 1):
            self.assertTrue(self.mgr.is_at_capacity(uid))
            self.mgr.supersede(uid, first, "新记忆", source="user")
            # 作废后 active 计数下降（新条目占 1，仍达上限）
            self.assertTrue(self.mgr.is_at_capacity(uid))
            active = self.mgr.list_memories(uid)
            self.mgr.delete_memory(uid, active[0]["id"])
            self.assertFalse(self.mgr.is_at_capacity(uid))


if __name__ == "__main__":
    unittest.main()
