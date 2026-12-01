"""上线门禁第 1 批（数据保留 + Z4 维护调度）测试——SQLite 侧。

依据 docs/上线门禁方案设计.md §5.5 验收清单，PG 侧见
tests/test_postgres.py::TestPgMaintenance：

- password_resets 过期边界（±1 天）；
- refresh 链式物理删除无 FK 冲突（SET NULL 后行状态）；
- archive_stale_sessions 三分支（已关闭超期 / 活跃长会话不归档 /
  无消息闲会话按 started_at 可归档）；
- 归档生成确定性内容摘要（角色分布 + 首末摘录）且小会话归档后
  摘要可用（G-24）；归档后新消息触发 token 预算不覆盖归档说明（G-24）；
- summary 追加与 2000 字符截断（G-29 审计链口径）；
- 分页删除大数据量（G-28 逐页事务）；
- 逐页事务"先摘要后删除"、中途失败重入续跑不重复不丢摘要（G-28）；
- 幂等性：已归档会话不被重复选中、重复调度零追加零计数、新消息激活
  重新入周期（G-31）；
- 锁冲突与异常释放（G-21）；部分失败不影响其余项（G-06）；
- close 端点归属校验（他人会话 404 不枚举，G-19）+ 显式关闭落库；
- 隐私政策版本升版 + 账户信息含 message_retention_days（G-18）；
- CLI exit code 契约（0 全成 / 1 有失败 / 2 锁冲突）。

运行方式（在项目根目录）：
    python -m unittest tests.test_maintenance -v
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fastapi.testclient import TestClient  # noqa: E402

from agent.llm import ScriptedLLM  # noqa: E402
from api.main import create_app  # noqa: E402
from api.privacy import (  # noqa: E402
    AI_DATA_FLOW_CLAUSE, MESSAGE_RETENTION_CLAUSE, MESSAGE_RETENTION_DAYS,
    PRIVACY_POLICY_VERSION,
)
from api.secrets import SecretStore  # noqa: E402
from maintenance import MaintenanceLockError, run_maintenance  # noqa: E402
from memory.manager import MemoryManager  # noqa: E402
from storage import repository as repo  # noqa: E402
from storage.engine import EngineFactory, init_db, session_scope  # noqa: E402
from storage.errors import NotFoundError  # noqa: E402
from storage.models import ConversationSession, Message, RefreshToken  # noqa: E402

from _support import reset_engine  # noqa: E402

# 固定时间锚点：全部用例显式注入，消除对运行时钟的依赖
NOW = datetime(2026, 11, 17, 8, 0, 0)
_TEST_SECRET = "test-secret-not-for-production"


def _settings(**overrides):
    from api.config import ApiSettings
    # G-25：jwt_secret 字段已移除，改经 SecretStore 注入（G-17）
    base = {"secrets": SecretStore.single(_TEST_SECRET),
            "cookie_secure": False}
    base.update(overrides)
    return ApiSettings(**base)


class MaintenanceTestBase(unittest.TestCase):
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
        lock_path = os.path.join(os.getcwd(), ".fitness_maintenance.lock")
        if os.path.exists(lock_path):
            os.remove(lock_path)
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.tmp.name + suffix)
            except OSError:
                pass

    # ------------------------------------------------------------------
    # 造数助手
    # ------------------------------------------------------------------

    def make_user(self, username="alice") -> int:
        return repo.create_user(username, password_hash="h",
                                timezone="Asia/Shanghai")

    def backdate_session(self, session_id: int, days: int) -> None:
        started = NOW - timedelta(days=days)
        with session_scope() as s:
            s.get(ConversationSession, session_id).started_at = started

    def backdate_messages(self, session_id: int, days: int) -> None:
        created = NOW - timedelta(days=days)
        with session_scope() as s:
            for m in s.query(Message).filter_by(session_id=session_id):
                m.created_at = created

    def closed_overdue_session(self, user_id: int, days: int = 200) -> int:
        sid = repo.create_session(user_id)
        repo.append_message(sid, user_id, "user", "旧消息")
        repo.close_session(sid, user_id, now=NOW - timedelta(days=days))
        return sid

    def archived_at(self, session_id: int):
        with session_scope() as s:
            return s.get(ConversationSession, session_id).archived_at


# ---------------------------------------------------------------------------
# close_session（G-02/G-19）
# ---------------------------------------------------------------------------

class TestCloseSession(MaintenanceTestBase):
    def test_close_sets_closed_at_and_repeat_refreshes(self):
        uid = self.make_user()
        sid = repo.create_session(uid)
        repo.close_session(sid, uid, now=NOW - timedelta(days=2))
        with session_scope() as s:
            self.assertEqual(s.get(ConversationSession, sid).closed_at,
                             NOW - timedelta(days=2))
        # 重复关闭 = 刷新关闭时间（幂等，无副作用）
        repo.close_session(sid, uid, now=NOW)
        with session_scope() as s:
            self.assertEqual(s.get(ConversationSession, sid).closed_at, NOW)

    def test_close_other_user_same_message_as_nonexistent(self):
        uid = self.make_user("alice")
        other = self.make_user("bob")
        sid = repo.create_session(uid)
        with self.assertRaises(NotFoundError) as ctx_other:
            repo.close_session(sid, other)
        with self.assertRaises(NotFoundError) as ctx_none:
            repo.close_session(999999, other)
        self.assertEqual(str(ctx_other.exception), str(ctx_none.exception),
                         "他人会话与不存在统一文案，防枚举（G-19）")

    def test_new_message_clears_closed_and_archived_marks(self):
        uid = self.make_user()
        sid = self.closed_overdue_session(uid)
        repo.archive_stale_sessions(now=NOW)
        self.assertIsNotNone(self.archived_at(sid))  # 已归档
        repo.append_message(sid, uid, "user", "回来了")
        with session_scope() as s:
            sess = s.get(ConversationSession, sid)
            self.assertIsNone(sess.archived_at)
            self.assertIsNone(sess.closed_at)


# ---------------------------------------------------------------------------
# 令牌清理（password_resets ±1 天边界；refresh 链 SET NULL）
# ---------------------------------------------------------------------------

class TestPurgeExpiredTokens(MaintenanceTestBase):
    def test_password_reset_boundary_plus_minus_one_day(self):
        uid = self.make_user()
        # expires_at + 1 天整：仍在物理保留期（now <= expires_at + 1d 不删）
        repo.create_password_reset(uid, "h-keep",
                                   NOW - timedelta(days=1))
        # 超过 1 天宽限：物理删除
        repo.create_password_reset(uid, "h-drop",
                                   NOW - timedelta(days=1, seconds=1))
        self.assertEqual(repo.purge_expired_password_resets(now=NOW), 1)

        def _remaining(token_hash: str) -> int:
            from storage.models import PasswordReset
            with session_scope() as s:
                return s.query(PasswordReset).filter_by(
                    token_hash=token_hash).count()

        self.assertEqual(_remaining("h-drop"), 0)
        self.assertEqual(_remaining("h-keep"), 1, "边界值（恰好 +1 天）保留")

    def test_refresh_chain_purge_no_fk_conflict_and_set_null(self):
        uid = self.make_user()
        expires = NOW - timedelta(days=10)
        r1 = repo.create_refresh_token(uid, "rh-1", expires)
        r2 = repo.create_refresh_token(uid, "rh-2", expires)
        with session_scope() as s:
            s.get(RefreshToken, r2).replaced_by = r1
        # 链式删除（先删被指向的旧行）不再 FK 冲突；行状态 SET NULL
        with session_scope() as s:
            s.delete(s.get(RefreshToken, r1))
        row = repo.get_refresh_token("rh-2")
        self.assertIsNone(row["replaced_by"], "replaced_by 应被置 NULL（G-11）")
        self.assertIsNone(repo.get_refresh_token("rh-1"))
        # 过期超 7 天保留窗口 → 物理删除
        self.assertEqual(repo.purge_expired_refresh_tokens(now=NOW), 1)
        self.assertIsNone(repo.get_refresh_token("rh-2"))

    def test_revoked_future_expiry_token_purged_after_window(self):
        """R-2C-04：清理口径 = COALESCE(revoked_at, expires_at)——

        吊销时间在 7 天窗口外、expires_at 仍在未来的令牌同样物理删除；
        未吊销但过期超窗的也删除；窗口内的保留。"""
        uid = self.make_user()
        r_revoked = repo.create_refresh_token(uid, "rh-revoked",
                                              NOW + timedelta(days=30))
        repo.create_refresh_token(uid, "rh-expired",
                                  NOW - timedelta(days=10))
        repo.create_refresh_token(uid, "rh-keep",
                                  NOW + timedelta(days=30))
        with session_scope() as s:
            s.get(RefreshToken, r_revoked).revoked_at = (NOW - timedelta(
                days=8))
        self.assertEqual(repo.purge_expired_refresh_tokens(now=NOW), 2)
        self.assertIsNone(repo.get_refresh_token("rh-revoked"),
                          "吊销超窗的令牌不得因未过期而滞留（R-2C-04）")
        self.assertIsNone(repo.get_refresh_token("rh-expired"))
        self.assertIsNotNone(repo.get_refresh_token("rh-keep"))


# ---------------------------------------------------------------------------
# archive_stale_sessions（三分支 / 摘要 / 分页 / G-28 / G-31）
# ---------------------------------------------------------------------------

class TestArchiveStaleSessions(MaintenanceTestBase):
    def test_three_branches_selection(self):
        uid = self.make_user()
        closed_sid = self.closed_overdue_session(uid)          # 分支 1
        active_sid = repo.create_session(uid)                  # 分支外：活跃
        self.backdate_session(active_sid, 190)
        repo.append_message(active_sid, uid, "user", "最近消息")
        idle_sid = repo.create_session(uid)                    # 分支 2：无消息
        self.backdate_session(idle_sid, 190)
        # 归档边界内的新鲜会话：不归档
        fresh_sid = repo.create_session(uid)
        repo.append_message(fresh_sid, uid, "user", "新")

        result = repo.archive_stale_sessions(now=NOW)
        archived = {d["session_id"] for d in result["sessions"] if d["archived"]}
        self.assertEqual(archived, {closed_sid, idle_sid})
        self.assertEqual(repo.list_messages(closed_sid, uid), [])
        self.assertEqual(len(repo.list_messages(active_sid, uid)), 1)
        self.assertEqual(len(repo.list_messages(fresh_sid, uid)), 1)
        # 会话壳保留（G-29：审计链 = 最新摘要窗口 + 会话壳 + 时间线）
        with session_scope() as s:
            shell = s.get(ConversationSession, closed_sid)
            self.assertIsNotNone(shell)
            self.assertIsNotNone(shell.archived_at)
            self.assertIsNotNone(shell.closed_at)

    def test_idle_session_with_old_messages_archived_by_activity(self):
        uid = self.make_user()
        sid = repo.create_session(uid)
        self.backdate_session(sid, 400)
        repo.append_message(sid, uid, "user", "很旧的消息")
        self.backdate_messages(sid, 190)  # 最近一条消息也在 180 天外
        result = repo.archive_stale_sessions(now=NOW)
        self.assertIn(sid, {d["session_id"] for d in result["sessions"]})

    def test_archive_generates_deterministic_digest_and_keeps_summary(self):
        uid = self.make_user()
        sid = repo.create_session(uid)
        repo.append_message(sid, uid, "user", "第一句内容")
        repo.append_message(sid, uid, "assistant", "第二句回答内容")
        repo.append_message(sid, uid, "user", "最后一句内容")
        self.backdate_session(sid, 190)
        self.backdate_messages(sid, 190)
        repo.archive_stale_sessions(now=NOW)
        summary = repo.get_session_summary(sid, uid)
        # 内容摘要：角色分布 + 首/末摘录（与 get_context 预算摘要同口径）
        self.assertIn("角色分布 {'user': 2, 'assistant': 1}", summary)
        self.assertIn("首条摘录：第一句内容", summary)
        self.assertIn("末条摘录：最后一句内容", summary)
        # 清理说明在后（G-19：内容摘要在前、清理说明在后）
        self.assertLess(summary.index("角色分布"), summary.index("[归档"))
        self.assertIn("[归档 2026-11-17 UTC] 已清理 3 条消息明细", summary)
        self.assertEqual(repo.list_messages(sid, uid), [])
        self.assertIsNotNone(self.archived_at(sid))

    def test_repeat_run_zero_append_zero_count(self):
        uid = self.make_user()
        sid = self.closed_overdue_session(uid)
        first = repo.archive_stale_sessions(now=NOW)
        summary = repo.get_session_summary(sid, uid)
        second = repo.archive_stale_sessions(now=NOW)
        self.assertEqual(second["archived_sessions"], 0)
        self.assertEqual(second["deleted_messages"], 0)
        self.assertEqual(second["sessions"], [])
        self.assertEqual(repo.get_session_summary(sid, uid), summary,
                         "重复调度零追加（G-31）")
        self.assertEqual(first["deleted_messages"], 1)

    def test_new_message_after_archive_reactivates_cycle(self):
        uid = self.make_user()
        sid = self.closed_overdue_session(uid)
        repo.archive_stale_sessions(now=NOW)
        repo.append_message(sid, uid, "user", "重新激活")
        self.assertIsNone(self.archived_at(sid))
        # 有新消息：不入归档周期；旧消息已删、新消息保留
        result = repo.archive_stale_sessions(now=NOW)
        self.assertEqual(result["archived_sessions"], 0)
        self.assertEqual([m["content"] for m in repo.list_messages(sid, uid)],
                         ["重新激活"])

    def test_pagination_large_volume(self):
        uid = self.make_user()
        sid = repo.create_session(uid)
        for i in range(1200):
            repo.append_message(sid, uid, "user", f"消息{i:04d}")
        self.backdate_session(sid, 190)
        self.backdate_messages(sid, 190)
        result = repo.archive_stale_sessions(now=NOW, page_size=500)
        self.assertEqual(result["deleted_messages"], 1200)
        self.assertEqual(repo.list_messages(sid, uid), [])
        self.assertIsNotNone(self.archived_at(sid))
        # 3 页各留一份摘要 + 清理说明（逐页追加，G-28）：
        # 两页各 500 条 + 末页 200 条
        summary = repo.get_session_summary(sid, uid)
        self.assertEqual(summary.count("已归档清理"), 3)
        self.assertEqual(summary.count("已清理 500 条消息明细"), 2)
        self.assertIn("已清理 200 条消息明细", summary)

    def test_mid_failure_resume_continues_without_duplicate(self):
        """G-28：逐页事务"先摘要后删除"——第二页摘要生成失败时，

        第一页的摘要+删除已同事务提交；重跑只续未处理页，
        摘要不重复、消息不丢。"""
        uid = self.make_user()
        sid = repo.create_session(uid)
        repo.append_message(sid, uid, "user", "旧消息")
        repo.append_message(sid, uid, "user", "第二页")
        repo.close_session(sid, uid, now=NOW - timedelta(days=200))
        real_digest = repo._build_archive_digest
        calls = {"n": 0}

        def flaky_digest(page):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("第二页摘要失败")
            return real_digest(page)

        with mock.patch.object(repo, "_build_archive_digest",
                               side_effect=flaky_digest):
            with self.assertRaises(RuntimeError):
                repo.archive_stale_sessions(now=NOW, page_size=1)
        # 第一页已提交：摘要在位、消息已删；中途失败可重入
        summary = repo.get_session_summary(sid, uid)
        self.assertIn("已归档清理 1 条消息明细", summary)
        self.assertEqual(len(repo.list_messages(sid, uid)), 1)
        self.assertIsNone(self.archived_at(sid))
        # 重跑续跑：补第二页摘要 + 收尾置位，摘要不重复
        result = repo.archive_stale_sessions(now=NOW, page_size=1)
        self.assertTrue(result["sessions"][0]["archived"])
        summary = repo.get_session_summary(sid, uid)
        self.assertEqual(summary.count("已归档清理"), 2)
        self.assertEqual(repo.list_messages(sid, uid), [])
        self.assertIsNotNone(self.archived_at(sid))

    def test_concurrent_new_message_survives_archive_watermark(self):
        """R-2C-01（P0）：归档循环进行中途新 append 的消息（水位线外）

        不得被当作下一页删除，收尾不得置 archived_at——会话保持活跃，
        下轮归档不选中（G-31）。"""
        uid = self.make_user()
        # 先凑齐两页旧消息再关闭（append 会清零 closed_at，须在最后）
        sid = repo.create_session(uid)
        repo.append_message(sid, uid, "user", "第一页旧消息")
        repo.append_message(sid, uid, "user", "第二页旧消息")
        repo.close_session(sid, uid, now=NOW - timedelta(days=200))
        real_digest = repo._build_archive_digest
        # 模拟并发客户端：独立工厂/连接（默认工厂 pool_size=1，同池
        # 重入会自锁；生产为不同请求各持连接，此处如实模拟）
        late_factory = EngineFactory(f"sqlite:///{self.tmp.name}")
        calls = {"n": 0}

        def digest_with_late_append(page):
            calls["n"] += 1
            if calls["n"] == 2:
                # 模拟归档期间用户回到会话发新消息（清零归档/关闭标记）
                repo.append_message(sid, uid, "user", "归档期间新消息",
                                    factory=late_factory)
            return real_digest(page)

        try:
            with mock.patch.object(repo, "_build_archive_digest",
                                   side_effect=digest_with_late_append):
                result = repo.archive_stale_sessions(now=NOW, page_size=1)
        finally:
            late_factory.dispose()
        detail = result["sessions"][0]
        self.assertFalse(detail["archived"])
        # 水位线内两页旧消息正常删除；新消息既未被删也未被计数
        self.assertEqual(detail["deleted_messages"], 2)
        self.assertEqual([m["content"] for m in repo.list_messages(sid, uid)],
                         ["归档期间新消息"])
        self.assertIsNone(self.archived_at(sid))
        # 下轮：有新消息，会话重新活跃，不入归档周期
        second = repo.archive_stale_sessions(now=NOW, page_size=1)
        self.assertEqual(second["archived_sessions"], 0)
        self.assertEqual([m["content"] for m in repo.list_messages(sid, uid)],
                         ["归档期间新消息"])

    def test_candidate_to_watermark_window_new_message_skipped(self):
        """R-2C-09（P0）：候选选出后、水位线事务前的新消息已把会话

        重新激活——水位线事务内重新校验归档条件，本轮不删不置位，
        下轮也不选中（新消息 created_at 在 180 天内）。"""
        uid = self.make_user()
        sid = self.closed_overdue_session(uid)
        real_archive = repo._archive_session_messages
        calls = {"n": 0}

        def archive_with_late_append(session_id, now, factory, page_size):
            calls["n"] += 1
            if calls["n"] == 1:
                # 模拟候选选出后、该会话水位线事务前的并发 append
                repo.append_message(sid, uid, "user", "候选后新消息")
            return real_archive(session_id, now, factory, page_size)

        with mock.patch.object(repo, "_archive_session_messages",
                               side_effect=archive_with_late_append):
            result = repo.archive_stale_sessions(now=NOW)
        self.assertEqual(result["archived_sessions"], 0)
        self.assertEqual(result["deleted_messages"], 0)
        # 旧消息与新消息全部幸存；会话保持未归档
        self.assertEqual([m["content"] for m in repo.list_messages(sid, uid)],
                         ["旧消息", "候选后新消息"])
        self.assertIsNone(self.archived_at(sid))
        # 下轮：有新消息，不入归档周期
        second = repo.archive_stale_sessions(now=NOW)
        self.assertEqual(second["archived_sessions"], 0)

    def test_summary_truncation_keeps_newest_entries(self):
        """G-29：summary 超 2000 字符 → 保留最新完整条目，

        旧内容以"……（早期归档说明已截断）"收尾。"""
        uid = self.make_user()
        sid = self.closed_overdue_session(uid)
        with session_scope() as s:
            s.get(ConversationSession, sid).summary = "旧" * 1970
        repo.archive_stale_sessions(now=NOW)
        summary = repo.get_session_summary(sid, uid)
        self.assertLessEqual(len(summary), repo.SUMMARY_MAX_CHARS)
        self.assertTrue(summary.startswith(repo.SUMMARY_TRUNCATION_MARKER))
        # 最新归档条目（摘要 + 清理说明）完整保留
        self.assertIn("已归档清理 1 条消息明细", summary)
        self.assertIn("[归档 2026-11-17 UTC] 已清理 1 条消息明细", summary)
        self.assertNotIn("旧旧旧", summary)


# ---------------------------------------------------------------------------
# G-24：归档后新消息触发 token 预算不覆盖归档说明
# ---------------------------------------------------------------------------

class TestBudgetSummaryPrependMerge(MaintenanceTestBase):
    def test_budget_summary_prepends_and_preserves_archive_notes(self):
        uid = self.make_user()
        sid = repo.create_session(uid)
        # 先有保留策略归档说明
        repo.archive_session_summary(sid, uid, "[旧归档说明]", NOW)
        # token 预算归档：新摘要插前、旧条目原样保留
        boundary = NOW - timedelta(hours=1)
        repo.archive_session_summary(sid, uid, "预算摘要A", boundary)
        summary = repo.get_session_summary(sid, uid)
        self.assertTrue(summary.startswith("预算摘要A"))
        self.assertIn("[旧归档说明]", summary)
        with session_scope() as s:
            self.assertEqual(s.get(ConversationSession, sid).ended_at,
                             boundary)

    def test_token_budget_trim_keeps_newest_head_and_marker_tail(self):
        """R-2C-02（P1）：token 预算路径超 2000 字符时保头部最新预算窗口

        （keep_newest_tail=False），不得按归档路径的"保尾部"丢新留旧；
        被丢弃的旧内容整段去除，截断标记收尾。"""
        uid = self.make_user()
        sid = repo.create_session(uid)
        with session_scope() as s:
            s.get(ConversationSession, sid).summary = "旧" * 1900
        new_summary = "预算摘要" + "新" * 300   # 合计远超 2000
        repo.archive_session_summary(sid, uid, new_summary, NOW)
        summary = repo.get_session_summary(sid, uid)
        self.assertTrue(summary.startswith("预算摘要"),
                        "token 路径必须保头部最新预算窗口")
        self.assertTrue(summary.endswith(repo.SUMMARY_TRUNCATION_MARKER))
        self.assertLessEqual(len(summary), repo.SUMMARY_MAX_CHARS)
        self.assertNotIn("旧旧旧", summary, "旧窗口整段丢弃")

    def test_post_archive_budget_trim_keeps_notes_usable(self):
        """完整链路：归档 → 新消息 → 超预算裁剪 → 归档说明仍在且摘要可用。"""
        uid = self.make_user()
        sid = repo.create_session(uid)
        repo.append_message(sid, uid, "user", "旧消息")
        repo.close_session(sid, uid, now=NOW - timedelta(days=200))
        repo.archive_stale_sessions(now=NOW)
        # 归档后新消息重新激活会话；再来一轮触发预算裁剪
        repo.append_message(sid, uid, "user", "归档后的新消息一")
        repo.append_message(sid, uid, "assistant", "归档后的新消息二")
        mgr = MemoryManager()
        ctx = mgr.get_context(uid, sid, token_budget=1)
        self.assertEqual(ctx[-1]["content"], "归档后的新消息二")
        summary = repo.get_session_summary(sid, uid)
        self.assertIn("已归档清理 1 条消息明细", summary)
        self.assertIn("[归档 2026-11-17 UTC]", summary)
        # 预算摘要在前、归档说明完整保留在后（G-24 前置合并不覆盖）
        self.assertLess(summary.index("已按 token 预算归档"),
                        summary.index("已归档清理"))


# ---------------------------------------------------------------------------
# run_maintenance 编排（G-06/G-21）与 CLI exit code 契约
# ---------------------------------------------------------------------------

class TestRunMaintenance(MaintenanceTestBase):
    def test_all_ok_structured_report_exit_0(self):
        uid = self.make_user()
        self.closed_overdue_session(uid)
        repo.create_password_reset(uid, "h-drop",
                                   NOW - timedelta(days=2))
        report = run_maintenance(now=NOW)
        self.assertEqual(report.exit_code, 0)
        by_name = {t.name: t for t in report.tasks}
        self.assertEqual(set(by_name), {
            "purge_due_deletions", "purge_expired_password_resets",
            "purge_expired_refresh_tokens", "purge_expired_revoked_tokens",
            "archive_stale_sessions", "purge_decided_memory_candidates",
            # ⑥-5：情景记忆巩固每日固定执行
            "consolidate_memories"})
        self.assertTrue(all(t.status == "ok" for t in report.tasks))
        self.assertEqual(by_name["purge_expired_password_resets"].rows, 1)
        self.assertEqual(by_name["archive_stale_sessions"].rows, 1)
        self.assertEqual(by_name["consolidate_memories"].status, "ok")
        self.assertEqual(
            by_name["archive_stale_sessions"].detail["archived_sessions"], 1)

    def test_consolidation_task_creates_weekly_report(self):
        """⑥-5：维护轮次固定执行情景记忆巩固（周报落库、行数入报告）。"""
        from datetime import date as _date, time as _time
        from _support import create_backdated_user
        uid = create_backdated_user("consolidate", 30)
        today = _date.today()
        monday = today - timedelta(days=today.isoweekday() - 1)
        start = monday - timedelta(weeks=1)
        repo.upsert_body_record(uid, start + timedelta(days=1),
                                weight_kg=70.0)
        report = run_maintenance(now=datetime.combine(today, _time(3, 0)))
        by_name = {t.name: t for t in report.tasks}
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(by_name["consolidate_memories"].status, "ok")
        self.assertEqual(by_name["consolidate_memories"].rows, 1)
        reports = [entry for entry in repo.list_memory_entries(uid)
                   if entry.get("dedupe_key")]
        self.assertEqual(len(reports), 1)
        self.assertIn("7 天平均体重 70.0kg", reports[0]["content"])

    def test_partial_failure_does_not_block_others(self):
        """G-06：一项失败（error）不影响其余任务执行。"""
        uid = self.make_user()
        self.closed_overdue_session(uid)
        with mock.patch.object(repo, "purge_expired_revoked_tokens",
                               side_effect=RuntimeError("模拟清扫故障")):
            report = run_maintenance(now=NOW)
        self.assertEqual(report.exit_code, 1)
        by_name = {t.name: t for t in report.tasks}
        self.assertEqual(by_name["purge_expired_revoked_tokens"].status,
                         "error")
        self.assertIn("模拟清扫故障",
                      by_name["purge_expired_revoked_tokens"].error)
        # 其余任务照常执行（归档在清单中位于失败项之后）
        self.assertEqual(by_name["archive_stale_sessions"].status, "ok")
        self.assertEqual(by_name["archive_stale_sessions"].rows, 1)

    def test_lock_conflict_raises_and_recovers(self):
        """G-21：文件锁被占用 → MaintenanceLockError（CLI 映射 exit 2）；

        释放后下一轮正常（锁不泄漏、异常路径正确释放）。"""
        uid = self.make_user()
        self.closed_overdue_session(uid)
        import maintenance.runner as runner
        lock_path = os.path.join(os.getcwd(), runner.LOCK_FILE_NAME)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with self.assertRaises(MaintenanceLockError):
                run_maintenance(now=NOW)
        finally:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        # 锁释放后恢复（证明冲突异常路径未泄漏锁）
        report = run_maintenance(now=NOW)
        self.assertEqual(report.exit_code, 0)
        by_name = {t.name: t for t in report.tasks}
        self.assertEqual(by_name["archive_stale_sessions"].rows, 1)

    def test_run_maintenance_reads_backup_db_url_env(self):
        """R-2C-03（P1）：未显式传 factory/url 时，run_maintenance 读取

        环境变量 BACKUP_DB_URL 指向的独立库执行维护；DATABASE_URL
        指向的主库不受影响（生产维护角色部署路径）。"""
        from storage.engine import EngineFactory
        backup_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        backup_tmp.close()
        old_backup = os.environ.get("BACKUP_DB_URL")
        os.environ["BACKUP_DB_URL"] = f"sqlite:///{backup_tmp.name}"
        bf = EngineFactory(os.environ["BACKUP_DB_URL"])
        try:
            init_db(url=os.environ["BACKUP_DB_URL"])
            # 主库（DATABASE_URL）：一个到期会话，本轮不应被动
            uid_main = self.make_user()
            sid_main = self.closed_overdue_session(uid_main)
            # 备份库：一个到期会话，应被本轮归档
            uid_b = repo.create_user("backup-user", password_hash="h",
                                     factory=bf)
            sid_b = repo.create_session(uid_b, factory=bf)
            repo.append_message(sid_b, uid_b, "user", "备份库旧消息",
                                factory=bf)
            repo.close_session(sid_b, uid_b,
                               now=NOW - timedelta(days=200), factory=bf)
            report = run_maintenance(now=NOW)
            self.assertEqual(report.exit_code, 0)
            by_name = {t.name: t for t in report.tasks}
            self.assertEqual(by_name["archive_stale_sessions"].rows, 1)
            self.assertEqual(repo.list_messages(sid_b, uid_b, factory=bf), [])
            with session_scope(factory=bf) as s:
                self.assertIsNotNone(
                    s.get(ConversationSession, sid_b).archived_at)
            # 主库会话原封不动（未归档、消息还在）
            self.assertIsNone(self.archived_at(sid_main))
            self.assertEqual(len(repo.list_messages(sid_main, uid_main)), 1)
        finally:
            bf.dispose()
            if old_backup is None:
                os.environ.pop("BACKUP_DB_URL", None)
            else:
                os.environ["BACKUP_DB_URL"] = old_backup
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(backup_tmp.name + suffix)
                except OSError:
                    pass


class TestMaintenanceCli(MaintenanceTestBase):
    def _load_cli(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "..", "scripts", "maintenance.py")
        spec = importlib.util.spec_from_file_location(
            "maintenance_cli", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["maintenance_cli"] = module
        spec.loader.exec_module(module)
        return module

    def test_cli_exit_0_and_json_summary(self):
        self.make_user()
        env = dict(os.environ)
        env["DATABASE_URL"] = f"sqlite:///{self.tmp.name}"
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        proc = subprocess.run(
            [sys.executable, os.path.join("scripts", "maintenance.py")],
            capture_output=True, text=True, env=env, cwd=root)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        summary = json.loads(proc.stdout)
        self.assertEqual(summary["exit_code"], 0)
        self.assertEqual(len(summary["tasks"]), 7)
        self.assertTrue(all(t["status"] == "ok" for t in summary["tasks"]))

    def test_cli_lock_conflict_exit_2(self):
        module = self._load_cli()
        import io
        import contextlib
        with mock.patch("maintenance_cli.run_maintenance") as run:
            run.side_effect = MaintenanceLockError("锁被占用（测试）")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(module.main(), 2)

    def test_cli_task_failure_exit_1(self):
        """§6 告警契约：有任务失败 exit 1（监控非 0 即告警）。"""
        module = self._load_cli()
        import io
        import contextlib
        from maintenance.runner import MaintenanceReport, TaskResult
        report = MaintenanceReport(tasks=[
            TaskResult(name="purge_due_deletions", status="error",
                       error="boom（测试）")])
        with mock.patch("maintenance_cli.run_maintenance",
                        return_value=report), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(module.main(), 1)

    def test_cli_explicit_url_overrides_env(self):
        """R-4A-01：--url 显式目标库覆盖 BACKUP_DB_URL 环境，
        灾难恢复重放维护不会误连生产库。"""
        module = self._load_cli()
        import io
        import contextlib
        url = f"sqlite:///{self.tmp.name}"
        with mock.patch.dict(
                os.environ,
                {"BACKUP_DB_URL": "postgresql+psycopg://prod@h/db"},
                clear=False):
            with mock.patch("maintenance_cli.run_maintenance") as run, \
                    contextlib.redirect_stdout(io.StringIO()):
                run.return_value.exit_code = 0
                run.return_value.to_dict.return_value = {"exit_code": 0}
                self.assertEqual(module.main(["--url", url]), 0)
            run.assert_called_once_with(url=url)


# ---------------------------------------------------------------------------
# G-18：隐私政策升版 + 账户信息保留期字段；G-19 close 端点
# ---------------------------------------------------------------------------

class TestPrivacyPolicyVisible(MaintenanceTestBase):
    def test_policy_version_bumped_and_clause_covers_retention(self):
        self.assertEqual(PRIVACY_POLICY_VERSION, "1.3")
        self.assertEqual(MESSAGE_RETENTION_DAYS,
                         repo.MESSAGE_RETENTION_DAYS)
        self.assertIn("180 天", MESSAGE_RETENTION_CLAUSE)
        self.assertIn("归档删除", MESSAGE_RETENTION_CLAUSE)
        self.assertIn("账号删除", MESSAGE_RETENTION_CLAUSE)

    def test_v12_ai_data_flow_clause_covers_supplier_terms(self):
        """v1.2 外部 AI 条款：供应商名称、处理目的、无零留存口径、
        口令/令牌不出域——用户知情同意的最小完备集。"""
        self.assertIn("MiniMax", AI_DATA_FLOW_CLAUSE)
        self.assertIn("提升算法", AI_DATA_FLOW_CLAUSE)
        self.assertIn("零留存", AI_DATA_FLOW_CLAUSE)
        self.assertIn("口令", AI_DATA_FLOW_CLAUSE)
        self.assertIn("导出", AI_DATA_FLOW_CLAUSE)   # 不同意时的权利出口

    def test_account_info_contains_message_retention_days(self):
        client = TestClient(create_app(settings=_settings(), llm=ScriptedLLM()))
        r = client.post("/api/v1/auth/register",
                        json={"username": "alice",
                              "password": "password-123",
                              "consent_version": PRIVACY_POLICY_VERSION})
        self.assertEqual(r.status_code, 200, r.text)
        headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
        r = client.get("/api/v1/account", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["message_retention_days"],
                         repo.MESSAGE_RETENTION_DAYS)

    def test_account_info_policy_version_and_consent_freshness(self):
        """R-2C-06：账户响应带 privacy_policy_version 与 consent_up_to_date，

        consent 端点只接受当前政策版本（旧/未知版本 422）。"""
        client = TestClient(create_app(settings=_settings(), llm=ScriptedLLM()))
        r = client.post("/api/v1/auth/register",
                        json={"username": "alice",
                              "password": "password-123",
                              "consent_version": PRIVACY_POLICY_VERSION})
        self.assertEqual(r.status_code, 200, r.text)
        headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
        r = client.get("/api/v1/account", headers=headers)
        self.assertEqual(r.json()["privacy_policy_version"], "1.3")
        # R-35-01：注册即同意当前版本；存量旧版本用户用 repo 直改模拟
        # （注册路由已拒绝旧版本，API 路径无法再产出失覆盖用户）
        self.assertTrue(r.json()["consent_up_to_date"])
        repo.record_consent(repo.get_user_by_username("alice").id, "1.1")
        r = client.get("/api/v1/account", headers=headers)
        self.assertFalse(r.json()["consent_up_to_date"])
        # v1.2：政策增量条款随账户信息下发（前端知情同意载体）
        clauses = r.json()["privacy_clauses"]
        self.assertIn("180 天", clauses["message_retention"])
        self.assertIn("MiniMax", clauses["ai_data_flow"])
        self.assertIn("向量化", clauses["embedding"])
        # 记录当前版本同意 → up_to_date 翻转
        r = client.post("/api/v1/account/consent", json={"version": "1.3"},
                        headers=headers)
        self.assertEqual(r.status_code, 204, r.text)
        r = client.get("/api/v1/account", headers=headers)
        self.assertTrue(r.json()["consent_up_to_date"])
        # 旧/未知版本显式拒绝（validation_failed / 422）
        for stale in ("1.0", "1.1", "2.0", "v1.1"):
            r = client.post("/api/v1/account/consent",
                            json={"version": stale}, headers=headers)
            self.assertEqual(r.status_code, 422, f"{stale}: {r.text}")
            self.assertEqual(r.json()["error"]["code"], "validation_failed")
        # 拒绝路径不得污染已记录的同意版本
        r = client.get("/api/v1/account", headers=headers)
        self.assertTrue(r.json()["consent_up_to_date"])


class TestCloseEndpoint(MaintenanceTestBase):
    def _client_with_auth(self):
        client = TestClient(create_app(settings=_settings(), llm=ScriptedLLM()))
        r = client.post("/api/v1/auth/register",
                        json={"username": "alice",
                              "password": "password-123",
                              "consent_version": PRIVACY_POLICY_VERSION})
        self.assertEqual(r.status_code, 200, r.text)
        return client, {"Authorization": f"Bearer {r.json()['access_token']}"}

    def test_close_own_session_204_and_persisted(self):
        client, headers = self._client_with_auth()
        uid = repo.get_user_by_username("alice").id
        sid = repo.create_session(uid)
        r = client.post(f"/api/v1/chat/{sid}/close", headers=headers)
        self.assertEqual(r.status_code, 204, r.text)
        with session_scope() as s:
            closed = s.get(ConversationSession, sid).closed_at
        self.assertIsNotNone(closed)

    def test_close_other_or_nonexistent_session_404_same_body(self):
        client, _ = self._client_with_auth()
        uid = repo.get_user_by_username("alice").id
        sid = repo.create_session(uid)
        bob = {"Authorization": self._bob_token()}
        r_other = client.post(f"/api/v1/chat/{sid}/close", headers=bob)
        r_none = client.post("/api/v1/chat/999999/close", headers=bob)
        self.assertEqual(r_other.status_code, 404)
        self.assertEqual(r_none.status_code, 404)
        self.assertEqual(r_other.json()["error"]["detail"],
                         r_none.json()["error"]["detail"],
                         "他人会话与不存在统一文案，防枚举（G-19）")

    def _bob_token(self) -> str:
        client = TestClient(create_app(settings=_settings(), llm=ScriptedLLM()))
        r = client.post("/api/v1/auth/register",
                        json={"username": "bob",
                              "password": "password-123",
                              "consent_version": PRIVACY_POLICY_VERSION})
        self.assertEqual(r.status_code, 200, r.text)
        return f"Bearer {r.json()['access_token']}"


if __name__ == "__main__":
    unittest.main()


# R-M2-08：已决记忆候选到期物理清除（180 天口径，pending 永不清理）
class TestPurgeDecidedMemoryCandidates(MaintenanceTestBase):
    def _backdate_decided_at(self, candidate_id: int, when: datetime) -> None:
        """直接改 decided_at（decide 恒盖真实当前戳，造旧数据唯一途径）。"""
        from sqlalchemy import update
        from storage.models import MemoryCandidate
        with session_scope() as s:
            s.execute(update(MemoryCandidate)
                      .where(MemoryCandidate.id == candidate_id)
                      .values(decided_at=when))

    def test_purge_removes_old_decided_keeps_pending_and_recent(self):
        uid = repo.create_user("mc-user", "h")
        sid = repo.create_session(uid)
        old_accepted = repo.add_memory_candidate(uid, sid, "fact", "旧事实")
        old_declined = repo.add_memory_candidate(uid, sid, "fact", "旧拒绝")
        repo.decide_memory_candidate(uid, old_accepted, "accepted",
                                     entry_id=None)
        repo.decide_memory_candidate(uid, old_declined, "declined")
        pending = repo.add_memory_candidate(uid, sid, "fact", "待确认事实")
        recent = repo.add_memory_candidate(uid, sid, "fact", "新近拒绝")
        repo.decide_memory_candidate(uid, recent, "declined")
        # 回溯 200 天：cutoff（now-180d）之前 → 清除；recent 保持当前戳
        self._backdate_decided_at(old_accepted,
                                  datetime.utcnow() - timedelta(days=200))
        self._backdate_decided_at(old_declined,
                                  datetime.utcnow() - timedelta(days=200))
        n = repo.purge_decided_memory_candidates()
        self.assertEqual(n, 2)
        left = repo.list_memory_candidates(uid, include_all_status=True)
        left_ids = {c["candidate_id"] for c in left}
        self.assertIn(pending, left_ids)   # pending 永不清理
        self.assertIn(recent, left_ids)    # 新窗口内已决保留
        self.assertNotIn(old_accepted, left_ids)
        self.assertNotIn(old_declined, left_ids)

    def test_purge_idempotent_and_accepted_memory_untouched(self):
        uid = repo.create_user("mc-user2", "h")
        sid = repo.create_session(uid)
        cid = repo.add_memory_candidate(uid, sid, "fact", "会转入正式记忆")
        entry_id = repo.add_memory_entry(uid, kind="fact",
                                         content="会转入正式记忆",
                                         source="agent", confidence=0.7)
        repo.decide_memory_candidate(uid, cid, "accepted", entry_id=entry_id)
        self._backdate_decided_at(cid, datetime.utcnow()
                                  - timedelta(days=200))
        n = repo.purge_decided_memory_candidates()
        self.assertEqual(n, 1)
        # 幂等：重跑零追加
        self.assertEqual(repo.purge_decided_memory_candidates(), 0)
        # accepted 候选清除不影响正式记忆条目
        self.assertEqual(
            [e for e in repo.list_memory_entries(uid)
             if e["deleted_at"] is None and e["id"] == entry_id],
            repo.list_memory_entries(uid))
