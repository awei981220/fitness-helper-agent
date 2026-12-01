"""
2B 记忆层与数据权利测试（B2-3/B2-4/B2-6/B2-7 仓储侧）

覆盖：
- B2-4 墓碑删除：删除后不可召回/不进快照/列表默认不可见、留痕可审计、
  跨用户拒绝、重复删除/作废条目拒绝；
- B2-6 上下文窗口：超预算裁剪 + 确定性摘要归档 + 归档边界、预算内直通、
  非法预算拒绝、归档幂等重放；
- B2-6 召回：bigram 命中、置信阈值过滤、MemoryHit.confidence、
  内容去重、top_k 上限与非法值；
- B2-9 item 4：role/kind/source 白名单前置拒绝；
- B2-3：红线评估落库 + 硬查询；
- B2-7：软删/撤销/到期硬删 CASCADE、导出完整性、refresh 轮换/吊销、
  access jti 吊销、密码重置令牌单次消费。

运行方式（在项目根目录）：
    python -m unittest tests.test_2b_memory -v
"""

import os
import sys
import tempfile
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # 支持单模块运行（R-1A-15）

from memory.manager import (
    CONTEXT_TOKEN_BUDGET_DEFAULT, RECALL_CONFIDENCE_THRESHOLD,
    RECALL_TOP_K_MAX, MemoryManager, recall,
)
from storage import repository as repo
from storage.engine import init_db
from storage.errors import ConflictError, DomainError, NotFoundError
from _support import create_backdated_user, reset_engine


class Test2BBase(unittest.TestCase):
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


class TestTombstoneDelete(Test2BBase):
    """B2-4：删除语义与墓碑。"""

    def test_deleted_entry_invisible_everywhere_but_auditable(self):
        uid = self.make_user()
        keep = self.mgr.remember(uid, kind="fact", content="每周练三次腿")
        gone = self.mgr.remember(uid, kind="preference", content="不吃牛肉")
        self.mgr.delete_memory(uid, gone)

        # 召回/列表/快照均不可见（牛肉仅存在于被删条目）
        hits = self.mgr.recall(uid, "牛肉")
        self.assertEqual(hits, [])
        self.assertNotIn(gone, [h.entry_id for h in self.mgr.recall(uid, "练")])
        listed = self.mgr.list_memories(uid)
        self.assertNotIn(gone, [e["id"] for e in listed])
        snap = self.mgr.get_user_snapshot(uid)
        self.assertNotIn(gone, [m["id"] for m in snap.active_memories])

        # 审计面：行保留、content 置空、墓碑字段齐全
        audit = repo.list_memory_entries(uid, include_deleted=True)
        row = next(e for e in audit if e["id"] == gone)
        self.assertEqual(row["content"], "")
        self.assertIsNotNone(row["deleted_at"])
        self.assertEqual(row["deleted_by"], "user")
        self.assertIsNone(row["superseded_by"])

    def test_cross_user_delete_rejected_same_message(self):
        a, b = self.make_user("a"), self.make_user("b")
        eid = self.mgr.remember(a, kind="fact", content="A 的私密记忆")
        with self.assertRaises(NotFoundError) as ctx:
            self.mgr.delete_memory(b, eid)
        self.assertEqual(str(ctx.exception), "记忆条目不存在")
        # 未受影响
        self.assertTrue(self.mgr.recall(a, "私密"))

    def test_double_delete_and_superseded_rejected(self):
        uid = self.make_user()
        eid = self.mgr.remember(uid, kind="fact", content="v1")
        self.mgr.delete_memory(uid, eid)
        with self.assertRaises(ConflictError):
            self.mgr.delete_memory(uid, eid)
        # 已作废条目不可删除（留痕链须完整）
        old = self.mgr.remember(uid, kind="fact", content="旧结论")
        self.mgr.supersede(uid, old, "新结论")
        with self.assertRaises(ConflictError):
            self.mgr.delete_memory(uid, old)
        # 不存在的条目
        with self.assertRaises(NotFoundError):
            self.mgr.delete_memory(uid, 99999)

    def test_agent_cascade_delete_via_system(self):
        uid = self.make_user()
        eid = self.mgr.remember(uid, kind="fact", content="待清理")
        repo.delete_memory(uid, eid, deleted_by="system")
        row = next(e for e in repo.list_memory_entries(
                uid, include_deleted=True) if e["id"] == eid)
        self.assertEqual(row["deleted_by"], "system")

    def test_delete_invalidates_snapshot_cache(self):
        uid = self.make_user()
        eid = self.mgr.remember(uid, kind="fact", content="缓存内容")
        _ = self.mgr.get_user_snapshot(uid)  # 填充缓存
        self.mgr.delete_memory(uid, eid)
        snap = self.mgr.get_user_snapshot(uid)  # 缓存应已失效
        self.assertNotIn(eid, [m["id"] for m in snap.active_memories])


class TestContextWindow(Test2BBase):
    """B2-6：滑动窗口 + token 预算 + 确定性归档。"""

    def _session_with_messages(self, uid: int, n: int, size: int = 200) -> int:
        sid = self.mgr.create_session(uid)
        for i in range(n):
            self.mgr.append_message(uid, sid, "user",
                                    f"第{i}条消息 " + "字" * size)
        return sid

    def test_over_budget_trims_and_archives(self):
        uid = self.make_user()
        sid = self._session_with_messages(uid, n=8, size=200)
        ctx = self.mgr.get_context(uid, sid, token_budget=1000)
        # 保留窗口是连续后缀且估算不超限
        self.assertLessEqual(len(ctx), 8)
        self.assertGreaterEqual(len(ctx), 1)
        total = sum(len(m["content"]) for m in ctx)  # 全 CJK，1 字 ≈ 1 token
        max_single = max(len(m["content"]) for m in ctx)
        # 除最新一条允许单条溢出外，累计不超限
        self.assertLessEqual(total, 1000 + max_single)
        self.assertLess(len(ctx), 8)  # 确有裁剪
        # 归档留痕：summary 与边界（保留窗口最早一条的时间）
        sessions = repo.list_user_sessions(uid)
        self.assertIsNotNone(sessions[0]["summary"])
        self.assertIn("归档", sessions[0]["summary"])
        self.assertIsNotNone(sessions[0]["ended_at"])

    def test_under_budget_passthrough_no_archive(self):
        uid = self.make_user()
        sid = self._session_with_messages(uid, n=3, size=10)
        ctx = self.mgr.get_context(uid, sid, token_budget=CONTEXT_TOKEN_BUDGET_DEFAULT)
        self.assertEqual(len(ctx), 3)
        sessions = repo.list_user_sessions(uid)
        self.assertIsNone(sessions[0]["summary"])
        self.assertIsNone(sessions[0]["ended_at"])

    def test_archive_replay_idempotent_same_summary(self):
        uid = self.make_user()
        sid = self._session_with_messages(uid, n=6, size=100)
        self.mgr.get_context(uid, sid, token_budget=200)
        s1 = repo.list_user_sessions(uid)[0]["summary"]
        # 再次调用：保留窗口相同 → 摘要内容不变（确定性，不追加）
        self.mgr.get_context(uid, sid, token_budget=200)
        s2 = repo.list_user_sessions(uid)[0]["summary"]
        self.assertEqual(s1, s2)

    def test_invalid_budget_rejected(self):
        uid = self.make_user()
        sid = self.mgr.create_session(uid)
        for bad in (0, -1, True, "100"):
            with self.assertRaises(ValueError):
                self.mgr.get_context(uid, sid, token_budget=bad)

    def test_default_call_compatible(self):
        uid = self.make_user()
        sid = self.mgr.create_session(uid)
        self.mgr.append_message(uid, sid, "user", "你好")
        ctx = self.mgr.get_context(uid, sid)  # 无预算 = 全部
        self.assertEqual(len(ctx), 1)


class TestRecallBigram(Test2BBase):
    """B2-6：bigram 召回 + 置信过滤 + 去重 + top_k 上限。"""

    def test_bigram_chinese_match(self):
        uid = self.make_user()
        self.mgr.remember(uid, kind="fact", content="用户左膝有旧伤，深蹲需替换")
        self.mgr.remember(uid, kind="fact", content="用户喜欢早上空腹有氧")
        hits = self.mgr.recall(uid, "左膝 旧伤")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].content, "用户左膝有旧伤，深蹲需替换")
        # ⑥-4：score 改为 RRF 融合分（<1），词面命中看 components["bm25"]
        self.assertGreater(hits[0].components["bm25"], 0)
        self.assertIn("rrf", hits[0].components)

    def test_confidence_below_threshold_not_recalled(self):
        uid = self.make_user()
        low = self.mgr.remember(uid, kind="fact", content="燕麦早餐",
                                confidence=RECALL_CONFIDENCE_THRESHOLD - 0.01)
        high = self.mgr.remember(uid, kind="fact", content="燕麦晚餐",
                                 confidence=0.9)
        hits = self.mgr.recall(uid, "燕麦")
        ids = [h.entry_id for h in hits]
        self.assertNotIn(low, ids)
        self.assertIn(high, ids)
        self.assertTrue(all(h.confidence >= RECALL_CONFIDENCE_THRESHOLD
                            for h in hits))

    def test_top_k_cap(self):
        uid = self.make_user()
        for i in range(RECALL_TOP_K_MAX + 5):
            self.mgr.remember(uid, kind="fact",
                              content=f"用户每周训练计划包含深蹲第{i}版")
        hits = self.mgr.recall(uid, "深蹲", top_k=RECALL_TOP_K_MAX + 50)
        self.assertEqual(len(hits), RECALL_TOP_K_MAX)  # 上限生效

    def test_dedup_identical_content(self):
        # 两条内容完全相同的条目命中同一查询，只返回一次
        uid = self.make_user()
        self.mgr.remember(uid, kind="fact", content="用户深蹲计划", source="agent")
        self.mgr.remember(uid, kind="fact", content="用户深蹲计划", source="user")
        self.mgr.remember(uid, kind="fact", content="用户硬拉计划")
        hits = self.mgr.recall(uid, "深蹲", top_k=5)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].content, "用户深蹲计划")

    def test_invalid_top_k_rejected(self):
        uid = self.make_user()
        for bad in (0, -3, True, "5"):
            with self.assertRaises(ValueError):
                self.mgr.recall(uid, "任意", top_k=bad)

    def test_deleted_and_superseded_not_recalled(self):
        uid = self.make_user()
        e1 = self.mgr.remember(uid, kind="fact", content="旧手机号 138")
        e2 = self.mgr.remember(uid, kind="fact", content="现手机号 139")
        self.mgr.supersede(uid, e1, "现手机号 139（更新）")
        e3 = self.mgr.remember(uid, kind="fact", content="备用手机号 137")
        self.mgr.delete_memory(uid, e3)
        hits = self.mgr.recall(uid, "手机号")
        ids = [h.entry_id for h in hits]
        self.assertNotIn(e1, ids)
        self.assertNotIn(e3, ids)
        self.assertIn(e2, ids)

    def test_empty_query_returns_empty(self):
        uid = self.make_user()
        self.mgr.remember(uid, kind="fact", content="something")
        self.assertEqual(self.mgr.recall(uid, "   "), [])
        self.assertEqual(self.mgr.recall(uid, "！!@#"), [])


class TestWhitelistValidation(Test2BBase):
    """B2-9 item 4：枚举白名单（Python 侧前置拒绝，与迁移 CHECK 同集）。"""

    def test_message_role_whitelist(self):
        uid = self.make_user()
        sid = self.mgr.create_session(uid)
        for bad in ("system", "admin", "", "USER"):
            with self.assertRaises(DomainError):
                repo.append_message(sid, uid, bad, "x")
        # 白名单内正常写入
        self.assertTrue(repo.append_message(sid, uid, "user", "ok") > 0)
        self.assertTrue(repo.append_message(sid, uid, "assistant", "ok") > 0)

    def test_memory_kind_source_whitelist(self):
        uid = self.make_user()
        for bad_kind in ("note", "秘密", ""):
            with self.assertRaises(DomainError):
                repo.add_memory_entry(uid, kind=bad_kind, content="x")
        for bad_source in ("hacker", "llm", ""):
            with self.assertRaises(DomainError):
                repo.add_memory_entry(uid, kind="fact", content="x",
                                      source=bad_source)
        # 白名单内正常写入
        self.assertTrue(repo.add_memory_entry(uid, kind="profile",
                                              content="x", source="tools") > 0)


class TestSafetyAssessment(Test2BBase):
    """B2-3 item 3：红线评估落库与硬查询。"""

    def test_record_and_latest_query(self):
        uid = self.make_user()
        self.assertIsNone(repo.get_latest_safety_assessment(uid))
        rid = repo.record_safety_assessment(uid, blocked=True,
                                            reasons=["存在基础疾病：高血压"],
                                            profile_version=2, source="intake")
        self.assertTrue(rid > 0)
        latest = repo.get_latest_safety_assessment(uid)
        self.assertTrue(latest["blocked"])
        self.assertEqual(latest["reasons"], ["存在基础疾病：高血压"])
        self.assertEqual(latest["profile_version"], 2)
        self.assertEqual(latest["source"], "intake")
        # 多条时取最新
        repo.record_safety_assessment(uid, blocked=False, reasons=[],
                                      profile_version=2)
        self.assertFalse(repo.get_latest_safety_assessment(uid)["blocked"])

    def test_record_for_missing_user_rejected(self):
        with self.assertRaises(DomainError):
            repo.record_safety_assessment(99999, blocked=False, reasons=[],
                                          profile_version=1)


class TestAccountLifecycle(Test2BBase):
    """B2-7 item 4：软删 → 撤销 → 到期硬删 CASCADE；导出。"""

    def test_soft_delete_blocks_login_and_restore(self):
        uid = self.make_user()
        repo.soft_delete_user(uid)
        dto = repo.get_user_by_username("alice")
        self.assertIsNotNone(dto.deleted_at)  # 认证层据此拒绝
        repo.soft_delete_user(uid)  # 幂等 no-op
        repo.restore_user(uid)
        self.assertIsNone(repo.get_user_by_username("alice").deleted_at)

    def test_purge_after_grace_cascades(self):
        uid = self.make_user()
        self.mgr.remember(uid, kind="fact", content="待随账号删除")
        repo.soft_delete_user(uid)
        # 宽限期内不硬删
        self.assertEqual(repo.purge_due_deletions(), 0)
        self.assertIsNotNone(repo.get_user(uid))
        # 模拟 31 天后：硬删 + CASCADE
        future = (repo._utcnow() + timedelta(days=31))
        self.assertEqual(repo.purge_due_deletions(now=future), 1)
        self.assertIsNone(repo.get_user(uid))
        self.assertEqual(repo.list_memory_entries(uid, include_deleted=True),
                         [])

    def test_purge_not_due_yet_keeps_user(self):
        uid = self.make_user()
        repo.soft_delete_user(uid)
        future = repo._utcnow() + timedelta(days=29)
        self.assertEqual(repo.purge_due_deletions(now=future), 0)
        self.assertIsNotNone(repo.get_user(uid))

    def test_soft_restore_missing_user_rejected(self):
        with self.assertRaises(DomainError):
            repo.soft_delete_user(99999)
        with self.assertRaises(DomainError):
            repo.restore_user(99999)

    def test_export_covers_all_domains(self):
        uid = self.make_user()
        self.mgr.remember(uid, kind="fact", content="导出验证")
        repo.record_safety_assessment(uid, blocked=False, reasons=[],
                                      profile_version=1)
        data = repo.export_user_data(uid)
        for key in ("user", "profile_history", "body_records", "plans",
                    "workout_logs", "checkins", "sessions", "memories",
                    "safety_assessments"):
            self.assertIn(key, data)
        self.assertEqual(data["user"].username, "alice")
        self.assertEqual(data["memories"][0]["content"], "导出验证")
        self.assertEqual(len(data["safety_assessments"]), 1)


class TestTokenLifecycle(Test2BBase):
    """B2-7 item 1：refresh 轮换/吊销、access jti 吊销、密码重置。"""

    def test_refresh_rotation_chain(self):
        uid = self.make_user()
        exp = repo._utcnow() + timedelta(days=30)
        repo.create_refresh_token(uid, "h1", exp, user_agent="test")
        repo.rotate_refresh_token("h1", "h2", exp)
        old = repo.get_refresh_token("h1")
        self.assertIsNotNone(old["revoked_at"])
        new = repo.get_refresh_token("h2")
        self.assertIsNotNone(new)
        self.assertEqual(old["replaced_by"] is not None, True)
        # 已吊销旧令牌不能再轮换（重放拒绝）
        with self.assertRaises(ConflictError):
            repo.rotate_refresh_token("h1", "h3", exp)
        with self.assertRaises(DomainError):
            repo.rotate_refresh_token("nope", "h4", exp)

    def test_create_refresh_token_truncates_long_user_agent(self):
        """长尾 UA（无头浏览器 129+ 字符）入库前截断至列宽 128，
        不再触发 StringDataRightTruncation 使登录 500（⑤ 批走查实证）。"""
        uid = self.make_user()
        exp = repo._utcnow() + timedelta(days=30)
        long_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) " \
            "AppleWebKit/537.36 (KHTML, like Gecko) " \
            "HeadlessChrome/157.0.0.0 Safari/537.36 Edg/157.0.0.0 EXTRA"
        self.assertGreater(len(long_ua), 128)
        repo.create_refresh_token(uid, "h-long", exp, user_agent=long_ua)
        with repo.session_scope() as s:
            from storage.models import RefreshToken
            from sqlalchemy import select
            row = s.execute(select(RefreshToken).where(
                RefreshToken.token_hash == "h-long")).scalars().one()
            self.assertEqual(len(row.user_agent), 128)
            self.assertEqual(row.user_agent, long_ua[:128])

    def test_revoke_all_user_tokens(self):
        uid = self.make_user()
        exp = repo._utcnow() + timedelta(days=30)
        repo.create_refresh_token(uid, "h1", exp)
        repo.create_refresh_token(uid, "h2", exp)
        self.assertEqual(repo.revoke_all_user_refresh_tokens(uid), 2)
        self.assertTrue(repo.get_refresh_token("h1")["revoked_at"])
        self.assertTrue(repo.get_refresh_token("h2")["revoked_at"])

    def test_access_revocation_idempotent(self):
        self.assertFalse(repo.is_access_token_revoked("jti-1"))
        exp = repo._utcnow() + timedelta(minutes=15)
        repo.revoke_access_token("jti-1", exp)
        repo.revoke_access_token("jti-1", exp)  # 幂等
        self.assertTrue(repo.is_access_token_revoked("jti-1"))

    def test_password_reset_single_use(self):
        uid = self.make_user()
        exp = repo._utcnow() + timedelta(hours=1)
        repo.create_password_reset(uid, "rh", exp)
        self.assertEqual(repo.consume_password_reset("rh"), uid)
        self.assertIsNone(repo.consume_password_reset("rh"))  # 已用
        self.assertIsNone(repo.consume_password_reset("unknown"))  # 不存在
        # 过期
        repo.create_password_reset(uid, "rh2", exp)
        future = repo._utcnow() + timedelta(hours=2)
        self.assertIsNone(repo.consume_password_reset("rh2", now=future))

