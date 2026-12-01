"""
2B API 层测试（B2-7 + 错误码表契约 + R-2A-08 钩子配套）。

覆盖：
- 认证生命周期：注册（令牌 + httpOnly Cookie）、重复注册 409、错口令 401、
  refresh 滑动轮换、旧令牌重放触发重用检测吊销令牌族、登出吊销 access；
- 软删：删除后禁登录/禁已认证访问、宽限期内 restore 放行（唯一例外）；
- 数据权利：consent 记录、导出 JSON 与 CSV（UTF-8 BOM）；
- 资源集隔离：跨用户删除记忆 404（墓碑删除在仓储层收口）；
- checkins 游标分页（倒序 + next_cursor）；
- 错误码表：请求形状非法 400 invalid_request、领域校验 422
  validation_failed、CSRF 拒绝 403 forbidden、限流 429 rate_limited；
- 幂等键：同键重放首次响应（进程内缓存，B2-7 item 3）；
- R-2A-08：请求经 rls_context 依赖设置/复位 contextvar（SQLite no-op
  不报错，PG 侧验证见 tests/test_postgres.py TestPgRLS）。

运行方式（在项目根目录）：
    python -m unittest tests.test_api -v
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # 支持单模块运行（R-1A-15）

from fastapi.testclient import TestClient

from agent.llm import ScriptedLLM
from agent.safety import assess_and_record
from api.config import ApiSettings
from api.main import create_app
from api.privacy import PRIVACY_POLICY_VERSION
from api.secrets import SecretStore
from api.security import issue_token_pair
from storage import repository as repo
from storage.engine import init_db
from tools.profile import Profile

from _support import reset_engine

_TEST_SECRET = "test-secret-not-for-production"


def _settings(**overrides) -> ApiSettings:
    # cookie_secure=False：TestClient 走 http，secure Cookie 会被丢弃
    # G-25：jwt_secret 字段已移除，改经 SecretStore 注入（G-17）
    base = {"secrets": SecretStore.single(_TEST_SECRET),
            "cookie_secure": False}
    base.update(overrides)
    return ApiSettings(**base)


def _valid_plan() -> dict:
    """最小合法计划（exercise_id=None 跳过目录校验，仅验形状与 slot 唯一）。"""
    return {
        "schema_version": 1,
        "start_date": "2026-11-16",
        "end_date": "2026-12-14",
        "current_week": 1,
        "weeks": [{
            "week": 1,
            "days": [{
                "day": 1,
                "focus": "下肢",
                "slots": [{
                    "slot_id": "w1d1s1",
                    "exercise_id": None,
                    "exercise_name": "深蹲",
                    "sets": 4,
                    "reps": "8-12",
                    "rest_sec": 120,
                    "note": None,
                }],
            }],
        }],
    }


def _valid_profile_dict(**overrides) -> dict:
    base = {"sex": "male", "age": 30, "height_cm": 175, "weight_kg": 70.0,
            "diseases": ["无"], "injuries": ["无"], "medications": "无",
            "pregnancy": False, "ed_weight_distress": False,
            "ed_binge_purge": False, "primary_goal": "减脂",
            "goal_horizon_weeks": 12, "environment": "商业健身房",
            "days_per_week": 3, "session_minutes": "30-60",
            "experience": "新手(<6月)", "daily_activity": "久坐",
            "dietary_restrictions": [], "eat_out_freq": "几乎自己做饭"}
    base.update(overrides)
    return base


class ApiTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self._old_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = f"sqlite:///{self.tmp.name}"
        reset_engine()
        init_db()
        # R-LLM-03：显式注入 ScriptedLLM，避免本机 .env 有真 key 时
        # 装配真实适配器去调外部 API
        self.client = TestClient(create_app(settings=_settings(),
                                            llm=ScriptedLLM()))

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

    def register(self, username: str, password: str = "password-123") -> dict:
        r = self.client.post("/api/v1/auth/register",
                             json={"username": username, "password": password,
                                   "consent_version": PRIVACY_POLICY_VERSION})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def auth(self, username: str, password: str = "password-123") -> dict:
        tokens = self.register(username, password)
        return {"Authorization": f"Bearer {tokens['access_token']}"}

    def login(self, username: str, password: str = "password-123") -> dict:
        r = self.client.post("/api/v1/auth/login",
                             json={"username": username, "password": password})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _uid(self, username: str) -> int:
        return repo.get_user_by_username(username).id

    def csrf_headers(self) -> dict:
        """双提交：从 Cookie 罐取 csrf_token 值放入请求头。"""
        token = self.client.cookies.get("csrf_token", "")
        return {"X-CSRF-Token": token}


class TestAuthLifecycle(ApiTestBase):
    def test_register_returns_tokens_and_http_only_cookie(self):
        r = self.client.post(
            "/api/v1/auth/register",
            json={"username": "alice", "password": "password-123",
                  "consent_version": PRIVACY_POLICY_VERSION})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIn("access_token", body)
        # R-2B-14：响应体不再含 refresh_token（仅经 httpOnly Cookie 下发）
        self.assertNotIn("refresh_token", body)
        self.assertEqual(body["expires_in"], 15 * 60)
        set_cookie = r.headers.get("set-cookie", "")
        self.assertIn("HttpOnly", set_cookie)          # refresh Cookie 不可读
        self.assertIn("refresh_token=", set_cookie)

    def test_login_with_long_user_agent_succeeds(self):
        """长尾 UA（无头浏览器 129+ 字符）登录不再 500——
        user_agent 入库前按列宽 128 截断（2026-11-19 staging 走查实证）。"""
        self.register("alice")
        r = self.client.post("/api/v1/auth/login",
                             json={"username": "alice",
                                   "password": "password-123"},
                             headers={"user-agent": "X" * 200})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("access_token", r.json())
        self.assertIn("refresh_token=", r.headers.get("set-cookie", ""))

    def test_register_duplicate_conflict(self):
        self.register("alice")
        r = self.client.post(
            "/api/v1/auth/register",
            json={"username": "alice", "password": "password-456"})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"]["code"], "conflict")

    def test_register_requires_current_consent_version(self):
        # R-35-01：注册必须显式同意当前政策版本（含外部 AI 条款）；
        # 缺省/旧版本一律 422 validation_failed
        for payload in ({"username": "noconsent", "password": "password-123"},
                        {"username": "stale", "password": "password-123",
                         "consent_version": "1.1"}):
            r = self.client.post("/api/v1/auth/register", json=payload)
            self.assertEqual(r.status_code, 422, f"{payload}: {r.text}")
            self.assertEqual(r.json()["error"]["code"], "validation_failed")
        # 用户名不得被失败的注册占用
        self.assertIsNone(repo.get_user_by_username("noconsent"))
        self.assertIsNone(repo.get_user_by_username("stale"))

    def test_login_wrong_password_unauthorized(self):
        self.register("alice")
        r = self.client.post("/api/v1/auth/login",
                             json={"username": "alice",
                                   "password": "wrong-password"})
        self.assertEqual(r.status_code, 401, r.text)
        self.assertEqual(r.json()["error"]["code"], "unauthorized")

    def test_refresh_rotates_and_reuse_revokes_family(self):
        tokens = self.register("alice")
        access = {"Authorization": f"Bearer {tokens['access_token']}"}

        def refresh():
            headers = dict(access)
            headers.update(self.csrf_headers())  # 每次响应轮换 csrf Cookie
            # R-2B-14：refresh 只走 httpOnly Cookie（Cookie 罐自动携带）
            return self.client.post("/api/v1/auth/refresh",
                                    headers=headers, json={})

        old_cookie = self.client.cookies.get("refresh_token")
        r1 = refresh()
        self.assertEqual(r1.status_code, 200, r1.text)
        new_cookie = self.client.cookies.get("refresh_token")
        self.assertNotEqual(new_cookie, old_cookie)  # 轮换

        # 旧令牌重放 → 重用检测：吊销令牌族 + 401
        del self.client.cookies["refresh_token"]
        self.client.cookies.set("refresh_token", old_cookie,
                                path="/api/v1/auth")
        replay = refresh()
        self.assertEqual(replay.status_code, 401, replay.text)
        self.assertIn("重用", replay.json()["error"]["detail"])

        # 令牌族已全部吊销：合法的新轮换令牌同样失效
        del self.client.cookies["refresh_token"]
        self.client.cookies.set("refresh_token", new_cookie,
                                path="/api/v1/auth")
        after = refresh()
        self.assertEqual(after.status_code, 401, after.text)
        relogin = self.client.post("/api/v1/auth/login",
                                   json={"username": "alice",
                                         "password": "password-123"})
        self.assertEqual(relogin.status_code, 200, relogin.text)

    def test_logout_revokes_access_token(self):
        tokens = self.register("alice")
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        ok = self.client.get("/api/v1/account", headers=headers)
        self.assertEqual(ok.status_code, 200, ok.text)

        out_headers = dict(headers)
        out_headers.update(self.csrf_headers())
        out = self.client.post("/api/v1/auth/logout",
                               headers=out_headers, json={})
        self.assertEqual(out.status_code, 204, out.text)

        denied = self.client.get("/api/v1/account", headers=headers)
        self.assertEqual(denied.status_code, 401, denied.text)
        self.assertEqual(denied.json()["error"]["code"], "unauthorized")

    def test_refresh_requires_csrf_double_submit(self):
        tokens = self.register("alice")
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        r = self.client.post("/api/v1/auth/refresh", headers=headers, json={})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(r.json()["error"]["code"], "forbidden")

    def test_refresh_accepts_empty_body_cookie_only(self):
        """浏览器前端只发 Cookie + CSRF 头不带 JSON body（R-FE 修复）：
        payload 整体可缺省，空体不得 422/400。"""
        self.register("alice")
        headers = self.csrf_headers()
        r = self.client.post("/api/v1/auth/refresh", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("access_token", r.json())


class TestSoftDeleteAndConsent(ApiTestBase):
    def test_soft_delete_blocks_login_and_restore_allows(self):
        tokens = self.register("alice")
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        # R-2B-25：删号须口令再认证
        bad = self.client.post("/api/v1/account/delete", headers=headers,
                               json={"password": "wrong-password"})
        self.assertEqual(bad.status_code, 403, bad.text)
        r = self.client.post("/api/v1/account/delete", headers=headers,
                             json={"password": "password-123"})
        self.assertEqual(r.status_code, 204, r.text)

        # 即刻禁登录、禁普通已认证访问
        relogin = self.client.post("/api/v1/auth/login",
                                   json={"username": "alice",
                                         "password": "password-123"})
        self.assertEqual(relogin.status_code, 401, relogin.text)
        denied = self.client.get("/api/v1/account", headers=headers)
        self.assertEqual(denied.status_code, 401, denied.text)

        # 宽限期内 restore：软删放行的唯一端点
        restore = self.client.post("/api/v1/account/restore", headers=headers)
        self.assertEqual(restore.status_code, 204, restore.text)
        ok = self.client.post("/api/v1/auth/login",
                              json={"username": "alice",
                                    "password": "password-123"})
        self.assertEqual(ok.status_code, 200, ok.text)

    def test_consent_recorded_and_visible(self):
        tokens = self.register("alice")
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        # R-2B-25：同意版本走 JSON body（不进 URL）；R-2C-06：只接受
        # 当前政策版本（api.privacy.PRIVACY_POLICY_VERSION = "1.3"）
        stale = self.client.post("/api/v1/account/consent", headers=headers,
                                 json={"version": "1.2"})
        self.assertEqual(stale.status_code, 422, stale.text)
        r = self.client.post("/api/v1/account/consent", headers=headers,
                             json={"version": "1.3"})
        self.assertEqual(r.status_code, 204, r.text)
        account = self.client.get("/api/v1/account", headers=headers)
        self.assertEqual(account.json()["consent_version"], "1.3")
        self.assertEqual(account.json()["privacy_policy_version"], "1.3")
        self.assertTrue(account.json()["consent_up_to_date"])


class TestDataRights(ApiTestBase):
    def test_export_json_contains_core_sections(self):
        headers = self.auth("alice")
        repo.upsert_body_record(  # 造一条数据验证导出非空
            self._uid("alice"), date.today(), weight_kg=70.0)
        r = self.client.get("/api/v1/export", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        for key in ("user", "profile_history", "body_records", "plans",
                    "checkins", "sessions", "memories",
                    "safety_assessments"):
            self.assertIn(key, data)

    def test_export_csv_has_bom_and_sections(self):
        headers = self.auth("alice")
        uid = self._uid("alice")
        repo.upsert_body_record(uid, date.today(), weight_kg=70.0)
        repo.upsert_checkin(uid, date.today(), workout_done=True,
                          diet_followed=True)
        r = self.client.get("/api/v1/export/csv", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.text.startswith("\ufeff"))
        self.assertIn("# body_records", r.text)
        self.assertIn("# checkins", r.text)
        self.assertIn("70.0", r.text)

    def test_memory_delete_cross_user_not_found(self):
        tokens_a = self.register("alice")
        self.register("bob")
        uid_b = self._uid("bob")
        entry_id = repo.add_memory_entry(
            uid_b, kind="preference", source="user",
            content="喜欢早晨训练")
        headers_a = {"Authorization": f"Bearer {tokens_a['access_token']}"}
        r = self.client.delete(f"/api/v1/memories/{entry_id}",
                               headers=headers_a)
        self.assertEqual(r.status_code, 404, r.text)
        self.assertEqual(r.json()["error"]["code"], "not_found")
        # 墓碑删除未发生：bob 的记忆仍在
        rows = repo.list_memory_entries(uid_b, include_deleted=True)
        self.assertFalse(any(e["deleted_at"] is not None for e in rows))

class TestCheckinsPagination(ApiTestBase):
    """日期校验窗口为 [注册日, 今天+1]：注册日回溯 10 天以获得 5 个合法日期。"""

    def test_cursor_pagination_descending(self):
        uid = self._backdated_uid("alice", days_ago=10)
        tokens = issue_token_pair(_settings(), uid)
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        # 不写死日历日期：否则运行日一过就会被账户创建日校验拒绝。
        days = [(date.today() - timedelta(days=offset)).isoformat()
                for offset in (4, 3, 2, 1, 0)]
        for d in days:
            repo.upsert_checkin(uid, date.fromisoformat(d),
                                workout_done=True, diet_followed=True,
                                note=f"n-{d}")

        page1 = self.client.get("/api/v1/checkins?limit=2", headers=headers)
        self.assertEqual(page1.status_code, 200, page1.text)
        body1 = page1.json()
        self.assertEqual(len(body1["items"]), 2)
        self.assertEqual(body1["items"][0]["date"], days[4])
        self.assertEqual(body1["next_cursor"], days[3])

        page2 = self.client.get(
            f"/api/v1/checkins?limit=2&cursor={body1['next_cursor']}",
            headers=headers)
        body2 = page2.json()
        self.assertEqual(body2["items"][0]["date"], days[2])
        self.assertEqual(body2["items"][1]["date"], days[1])
        self.assertEqual(body2["next_cursor"], days[1])

        page3 = self.client.get(
            f"/api/v1/checkins?limit=2&cursor={body2['next_cursor']}",
            headers=headers)
        body3 = page3.json()
        self.assertEqual(len(body3["items"]), 1)
        self.assertEqual(body3["items"][0]["date"], days[0])
        self.assertIsNone(body3["next_cursor"])

    def _backdated_uid(self, username: str, days_ago: int) -> int:
        """注册后把 created_at 回溯（测试专用，同 _support 约定）。"""
        uid = repo.create_user(username, "hash_" + username)
        from datetime import datetime, timedelta, timezone
        from storage.engine import session_scope
        from storage.models import User
        created = (datetime.now(timezone.utc).replace(tzinfo=None)
                   - timedelta(days=days_ago))
        with session_scope() as s:
            s.get(User, uid).created_at = created
        return uid


class TestErrorCodeContract(ApiTestBase):
    def test_invalid_request_shape_maps_400(self):
        r = self.client.post("/api/v1/auth/register", json={})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["error"]["code"], "invalid_request")

    def test_domain_validation_maps_422(self):
        headers = self.auth("alice")
        r = self.client.put("/api/v1/checkins/2026-11-01",
                            headers=headers, json={})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["error"]["code"], "validation_failed")

    def test_missing_auth_maps_401(self):
        r = self.client.get("/api/v1/account")
        self.assertEqual(r.status_code, 401, r.text)
        self.assertEqual(r.json()["error"]["code"], "unauthorized")


class TestProfileWriteValidation(ApiTestBase):
    """档案写入口契约校验（与 agent 侧同一 validate_profile）。"""

    def _profile(self, **overrides) -> dict:
        return _valid_profile_dict(**overrides)

    def test_invalid_sex_rejected_at_api_entry(self):
        headers = self.auth("alice")
        r = self.client.put("/api/v1/profile", headers=headers,
                            json={"profile": self._profile(sex="男")})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["error"]["code"], "validation_failed")
        # 未落库：读取仍为空
        got = self.client.get("/api/v1/profile", headers=headers)
        self.assertIsNone(got.json()["profile"])

    def test_valid_profile_saved_and_diet_target_computable(self):
        headers = self.auth("alice")
        r = self.client.put("/api/v1/profile", headers=headers,
                            json={"profile": self._profile()})
        self.assertEqual(r.status_code, 200, r.text)
        target = self.client.get("/api/v1/diet/target", headers=headers)
        self.assertEqual(target.status_code, 200, target.text)
        body = target.json()
        self.assertIn("tdee", body)
        self.assertIn("macros", body)
        self.assertGreater(body["tdee"]["target_kcal"], 0)


class TestRateLimit(ApiTestBase):
    def test_auth_rate_limit_returns_429(self):
        self.register("alice")
        limited = TestClient(create_app(settings=_settings(
            auth_rate_limit_max_requests=2), llm=ScriptedLLM()))
        for i in range(2):
            r = limited.post("/api/v1/auth/login",
                             json={"username": "alice",
                                   "password": "wrong-password"})
            self.assertEqual(r.status_code, 401, r.text)
        r = limited.post("/api/v1/auth/login",
                         json={"username": "alice",
                               "password": "wrong-password"})
        self.assertEqual(r.status_code, 429, r.text)
        self.assertEqual(r.json()["error"]["code"], "rate_limited")
        self.assertIn("Retry-After", r.headers)


class TestPlanIdempotency(ApiTestBase):
    def _pass_safety_gate(self, username: str) -> dict:
        """R-2B-02：POST /plans 前置红线评估——注册、存档案并评估（未阻塞）。

        返回已认证请求头。"""
        tokens = self.register(username)
        uid = self._uid(username)
        profile = _valid_profile_dict()
        repo.save_profile(uid, profile)
        assess_and_record(uid, Profile(**profile))
        return {"Authorization": f"Bearer {tokens['access_token']}"}

    def test_idempotency_key_replays_first_response(self):
        headers = self._pass_safety_gate("alice")
        payload = {"plan": _valid_plan()}
        key = "idem-key-0001"
        r1 = self.client.post("/api/v1/plans", headers={
            **headers, "Idempotency-Key": key}, json=payload)
        self.assertEqual(r1.status_code, 201, r1.text)
        plan_id = r1.json()["plan_id"]

        r2 = self.client.post("/api/v1/plans", headers={
            **headers, "Idempotency-Key": key}, json=payload)
        self.assertEqual(r2.status_code, 201, r2.text)
        self.assertEqual(r2.json()["plan_id"], plan_id)
        self.assertTrue(r2.json()["idempotent_replay"])

        # 不同键正常新建（幂等缓存不误伤）
        r3 = self.client.post("/api/v1/plans", headers={
            **headers, "Idempotency-Key": "idem-key-0002"}, json=payload)
        self.assertNotEqual(r3.json()["plan_id"], plan_id)


class TestChatHistoryMessages(ApiTestBase):
    """R-FE-07：GET /chat/{id}/messages 续传加载历史消息。"""

    def test_messages_listed_in_order_and_owner_only(self):
        tokens = self.register("alice")
        uid = self._uid("alice")
        sid = repo.create_session(uid)
        repo.append_message(sid, uid, "user", "你好")
        repo.append_message(sid, uid, "assistant", "你好！")
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}

        r = self.client.get(f"/api/v1/chat/{sid}/messages", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        items = r.json()["items"]
        self.assertEqual([m["role"] for m in items], ["user", "assistant"])
        self.assertEqual(items[1]["content"], "你好！")

        # 他人会话/不存在统一 404 不枚举（B1-2 归属口径）
        bob = self.register("bob")
        r2 = self.client.get(
            f"/api/v1/chat/{sid}/messages",
            headers={"Authorization": f"Bearer {bob['access_token']}"})
        self.assertEqual(r2.status_code, 404, r2.text)

    def test_messages_limit_returns_tail_with_truncated_flag(self):
        """R-FE-14：长会话不一次全量返回——limit 截断为尾部并标记。"""
        tokens = self.register("alice")
        uid = self._uid("alice")
        sid = repo.create_session(uid)
        for i in range(5):
            repo.append_message(sid, uid, "user", f"msg-{i}")
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}

        r = self.client.get(f"/api/v1/chat/{sid}/messages?limit=2",
                            headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual([m["content"] for m in body["items"]],
                         ["msg-3", "msg-4"])
        self.assertTrue(body["truncated"])

        # 上限钳制：limit=999 → 最多 200，仍完整返回短会话
        r2 = self.client.get(f"/api/v1/chat/{sid}/messages?limit=999",
                             headers=headers)
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertEqual(len(r2.json()["items"]), 5)


class TestChatKnowledgeCitations(ApiTestBase):
    """R-⑥4-08：SSE done.citations 路由层断言（知识命中 + [K1] 引用）。"""

    def test_sse_done_citations(self):
        from rag.models import Chunk, ScoredChunk

        tokens = self.register("alice")
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        uid = self._uid("alice")
        repo.save_profile(uid, _valid_profile_dict())
        repo.create_plan(uid, _valid_plan())
        chunk = Chunk(
            chunk_id="squat#动作要领", entry_id="squat", modality="text",
            title="深蹲", heading_path="深蹲 › 动作要领",
            text="膝盖方向与脚尖一致。", embed_text="深蹲 动作要领",
            locator={"heading": "动作要领"}, tags=(), source="k.md",
            content_hash="0" * 64, meta={})

        class _Retriever:
            def search(self, query, *, k=4, filters=None):
                return [ScoredChunk(chunk, 0.9, {"mode": "bm25"})]

            def chunks_for(self, filters):
                return []

        llm = ScriptedLLM([
            "深蹲时膝盖对准脚尖 [K1]。本工具的所有内容均为一般健身信息，"
            "非医疗建议，请根据自身情况调整并咨询专业人士。"])
        client = TestClient(create_app(settings=_settings(), llm=llm,
                                       retriever=_Retriever()))
        with client.stream("POST", "/api/v1/chat", headers=headers,
                           json={"text": "深蹲膝盖怎么放"}) as response:
            body = response.read().decode()
        events = [json.loads(line[6:]) for line in body.splitlines()
                  if line.startswith("data: {")]
        done = [event for event in events if event.get("type") == "done"]
        self.assertTrue(done, body[:500])
        self.assertEqual(done[-1]["citations"][0]["key"], "K1")
        self.assertTrue(done[-1]["citations"][0]["cited"])


class TestMemoryCreate(ApiTestBase):
    """① 记忆写入 A：POST /memories 契约——kind 白名单、长度上限、
    全空白拒绝、同内容查重 409（按用户+kind 作用域）、幂等键重放、
    限流、source/confidence 服务端固定、列表/召回即刻可见。"""

    def _create(self, headers, kind="fact", content="偏好早晨空腹训练",
                **extra):
        payload = {"kind": kind, "content": content}
        payload.update(extra)
        return self.client.post("/api/v1/memories", headers=headers,
                                json=payload)

    def test_create_201_visible_in_list_and_recall(self):
        headers = self.auth("alice")
        r = self._create(headers)
        self.assertEqual(r.status_code, 201, r.text)
        entry_id = r.json()["entry_id"]
        self.assertNotIn("idempotent_replay", r.json())

        items = self.client.get("/api/v1/memories", headers=headers).json()
        mine = [e for e in items["items"] if e["id"] == entry_id]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["source"], "user")      # 服务端固定
        self.assertEqual(mine[0]["confidence"], 1.0)
        self.assertEqual(mine[0]["kind"], "fact")

        hits = self.client.get("/api/v1/memories/recall?q=空腹",
                               headers=headers).json()
        self.assertTrue(any(h["entry_id"] == entry_id for h in hits["items"]))

    def test_kind_whitelist_enforced(self):
        headers = self.auth("alice")
        r = self.client.post("/api/v1/memories", headers=headers,
                             json={"kind": "note", "content": "合法内容"})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["error"]["code"], "invalid_request")

    def test_supersede_201_409_and_cross_user_404(self):
        headers = self.auth("alice")
        entry_id = self._create(headers).json()["entry_id"]
        r = self.client.post(
            f"/api/v1/memories/{entry_id}/supersede", headers=headers,
            json={"content": "改成晚上训练"})
        self.assertEqual(r.status_code, 201, r.text)
        new_id = r.json()["entry_id"]
        self.assertNotEqual(new_id, entry_id)
        items = self.client.get("/api/v1/memories", headers=headers).json()
        ids = {item["id"] for item in items["items"]}
        self.assertIn(new_id, ids)
        self.assertNotIn(entry_id, ids)          # 旧条目作废后默认不可见
        # 同一旧条目重复作废 → 409
        again = self.client.post(
            f"/api/v1/memories/{entry_id}/supersede", headers=headers,
            json={"content": "再次修改"})
        self.assertEqual(again.status_code, 409, again.text)
        # 他人条目 → 404（同文案防枚举）
        bob = self.auth("bob")
        other = self.client.post(
            f"/api/v1/memories/{new_id}/supersede", headers=bob,
            json={"content": "越权修改"})
        self.assertEqual(other.status_code, 404, other.text)

    def test_content_bounds_and_blank_rejected(self):
        headers = self.auth("alice")
        empty = self.client.post("/api/v1/memories", headers=headers,
                                 json={"kind": "fact", "content": ""})
        self.assertEqual(empty.status_code, 400, empty.text)
        blank = self._create(headers, content="   \n\t  ")
        self.assertEqual(blank.status_code, 422, blank.text)
        self.assertEqual(blank.json()["error"]["code"], "validation_failed")
        ok = self._create(headers, content="长" * 2000)
        self.assertEqual(ok.status_code, 201, ok.text)
        too_long = self._create(headers, content="长" * 2001)
        self.assertEqual(too_long.status_code, 400, too_long.text)

    def test_unauthenticated_401(self):
        r = self.client.post("/api/v1/memories",
                             json={"kind": "fact", "content": "x"})
        self.assertEqual(r.status_code, 401, r.text)

    def test_duplicate_content_conflict_per_user_and_kind(self):
        headers_a = self.auth("alice")
        headers_b = self.auth("bob")
        first = self._create(headers_a, content="每周三练")
        self.assertEqual(first.status_code, 201, first.text)

        dup = self._create(headers_a, content="每周三练")
        self.assertEqual(dup.status_code, 409, dup.text)
        self.assertEqual(dup.json()["error"]["code"], "conflict")

        # 不同 kind = 不同事实，不拦截
        other_kind = self._create(headers_a, kind="preference",
                                  content="每周三练")
        self.assertEqual(other_kind.status_code, 201, other_kind.text)

        # 查重按用户隔离：bob 写同内容不受 alice 影响
        bob_ok = self._create(headers_b, content="每周三练")
        self.assertEqual(bob_ok.status_code, 201, bob_ok.text)

    def test_near_duplicate_content_conflict(self):
        """⑥-5/存储 §6.3：同 kind 近重复（Jaccard ≥ 0.85）不静默双写。"""
        headers = self.auth("alice")
        first = self._create(headers, content="偏好早晨空腹训练")
        self.assertEqual(first.status_code, 201, first.text)
        near = self._create(headers, content="偏好早晨空腹训练了")
        self.assertEqual(near.status_code, 409, near.text)
        self.assertEqual(near.json()["error"]["code"], "conflict")
        self.assertIn("相近", near.json()["error"]["detail"])
        # 不同 kind 不互为近重复
        other_kind = self._create(headers, kind="preference",
                                  content="偏好早晨空腹训练了")
        self.assertEqual(other_kind.status_code, 201, other_kind.text)

    def test_explicit_save_over_capacity_returns_warning(self):
        """⑥-5：显式保存不受容量限制，但超软上限时响应提示。"""
        from unittest import mock
        headers = self.auth("alice")
        with mock.patch("memory.manager.MEMORY_ACTIVE_CAP", 1), \
                mock.patch("api.routes.memories.MEMORY_ACTIVE_CAP", 1):
            first = self._create(headers, content="偏好早晨训练")
            self.assertEqual(first.status_code, 201, first.text)
            self.assertNotIn("capacity_warning", first.json())
            second = self._create(headers, content="喜欢游泳")
            self.assertEqual(second.status_code, 201, second.text)
            self.assertIn("capacity_warning", second.json())
            self.assertIn("软上限 1", second.json()["capacity_warning"])

    def test_duplicate_check_ignores_superseded_and_deleted(self):
        """已作废/已删除条目不占查重位：留痕行不阻断重新保存。"""
        headers = self.auth("alice")
        uid = self._uid("alice")
        r1 = self._create(headers, content="旧结论：每天跑步")
        entry_id = r1.json()["entry_id"]
        repo.supersede_memory(uid, entry_id, "新结论：隔天跑步")
        again = self._create(headers, content="旧结论：每天跑步")
        self.assertEqual(again.status_code, 201, again.text)

        r2 = self._create(headers, content="临时笔记")
        e2 = r2.json()["entry_id"]
        self.client.delete(f"/api/v1/memories/{e2}", headers=headers)
        again2 = self._create(headers, content="临时笔记")
        self.assertEqual(again2.status_code, 201, again2.text)

    def test_idempotency_key_replay_and_mismatch(self):
        headers = self.auth("alice")
        payload = {"kind": "fact", "content": "目标体重 70kg"}
        h = {**headers, "Idempotency-Key": "mem-idem-0001"}
        r1 = self.client.post("/api/v1/memories", headers=h, json=payload)
        self.assertEqual(r1.status_code, 201, r1.text)
        entry_id = r1.json()["entry_id"]

        r2 = self.client.post("/api/v1/memories", headers=h, json=payload)
        self.assertEqual(r2.status_code, 201, r2.text)
        self.assertEqual(r2.json()["entry_id"], entry_id)
        self.assertTrue(r2.json()["idempotent_replay"])
        # 只落库一条
        items = self.client.get("/api/v1/memories", headers=headers).json()
        self.assertEqual(
            len([e for e in items["items"]
                 if e["content"] == "目标体重 70kg"]), 1)

        # 同键不同体 = 客户端误用，409（R-2B-31）
        r3 = self.client.post("/api/v1/memories", headers=h,
                              json={"kind": "fact",
                                    "content": "完全不同的内容"})
        self.assertEqual(r3.status_code, 409, r3.text)

    def test_create_rate_limited(self):
        tokens = self.register("alice")  # 注册请求也占 api 限流计数，
        # 放在默认客户端，受限客户端只数 create 自身
        limited = TestClient(create_app(settings=_settings(
            rate_limit_max_requests=2), llm=ScriptedLLM()))
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        for i in range(2):
            r = limited.post("/api/v1/memories", headers=headers,
                             json={"kind": "fact", "content": f"内容-{i}"})
            self.assertEqual(r.status_code, 201, r.text)
        r = limited.post("/api/v1/memories", headers=headers,
                         json={"kind": "fact", "content": "第三次"})
        self.assertEqual(r.status_code, 429, r.text)
        self.assertEqual(r.json()["error"]["code"], "rate_limited")

    def test_concurrent_same_key_single_row(self):
        """R-M1-02：per-key 锁串行 check→business→store——并发同键
        重试只落一条，后到者回放首次响应。"""
        import threading
        tokens = self.register("alice")
        headers = {"Authorization": f"Bearer {tokens['access_token']}",
                   "Idempotency-Key": "mem-conc-0001"}
        payload = {"kind": "fact", "content": "并发安全内容"}
        results: list = []
        barrier = threading.Barrier(2)

        def worker():
            client = TestClient(create_app(settings=_settings(),
                                           llm=ScriptedLLM()))
            barrier.wait(timeout=10)
            results.append(client.post("/api/v1/memories", headers=headers,
                                       json=payload))

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(results), 2)
        for r in results:
            self.assertEqual(r.status_code, 201, r.text)
        entry_ids = {r.json()["entry_id"] for r in results}
        self.assertEqual(len(entry_ids), 1, f"并发双写: {entry_ids}")
        items = self.client.get("/api/v1/memories", headers={
            "Authorization": f"Bearer {tokens['access_token']}"}).json()
        self.assertEqual(
            len([e for e in items["items"]
                 if e["content"] == "并发安全内容"]), 1)

    def test_header_key_too_long_rejected(self):
        """R-M1-04：Idempotency-Key 头超 64 字符响亮拒绝（防刷内存）。"""
        tokens = self.register("alice")
        headers = {"Authorization": f"Bearer {tokens['access_token']}",
                   "Idempotency-Key": "x" * 65}
        r = self.client.post("/api/v1/memories", headers=headers,
                             json={"kind": "fact", "content": "正常内容"})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["error"]["code"], "validation_failed")

    def test_key_namespace_isolation(self):
        """R-M1-01：同 key 在 plans 与 memories 命名空间互不命中。"""
        headers = TestPlanIdempotency._pass_safety_gate(self, "alice")
        plan_key = "ns-shared-key-0001"
        r1 = self.client.post("/api/v1/plans", headers={
            **headers, "Idempotency-Key": plan_key},
            json={"plan": _valid_plan()})
        self.assertEqual(r1.status_code, 201, r1.text)
        plan_id = r1.json()["plan_id"]

        # memories 用同 key 不同体：不得命中 plans 缓存（不得 409/回放）
        tokens = self.login("alice")
        mem_headers = {"Authorization": f"Bearer {tokens['access_token']}",
                       "Idempotency-Key": plan_key}
        r2 = self.client.post("/api/v1/memories", headers=mem_headers,
                              json={"kind": "fact", "content": "与计划无关"})
        self.assertEqual(r2.status_code, 201, r2.text)
        self.assertNotEqual(r2.json().get("plan_id"), plan_id)
        self.assertNotIn("idempotent_replay", r2.json())

        # memories 同 key 同体重放：命中自己的缓存而非 plans 的
        r3 = self.client.post("/api/v1/memories", headers=mem_headers,
                              json={"kind": "fact", "content": "与计划无关"})
        self.assertEqual(r3.status_code, 201, r3.text)
        self.assertTrue(r3.json()["idempotent_replay"])
        self.assertEqual(r3.json()["entry_id"], r2.json()["entry_id"])


class TestIdempotencyEviction(unittest.TestCase):
    """R-M1-04：幂等缓存容量治理——过期清理 + LRU 淘汰 + 键长校验。"""

    def test_lru_eviction_when_over_capacity(self):
        import api.idempotency as idem
        old_max = idem._CACHE_MAX_ENTRIES
        idem._CACHE_MAX_ENTRIES = 3
        try:
            for i in range(4):
                idem.idempotency_store(
                    "test-ns", 999999, f"k{i}", f"f{i}", {"n": i})
            # 最久未用的 k0 被淘汰，k3 保留
            self.assertIsNone(idem.idempotency_replay("test-ns", 999999,
                                                      "k0"))
            hit = idem.idempotency_replay("test-ns", 999999, "k3")
            self.assertIsNotNone(hit)
            self.assertEqual(hit[0], "f3")
            # 命名空间隔离：其他 namespace 的同名 key 不命中
            self.assertIsNone(idem.idempotency_replay("other-ns", 999999,
                                                      "k3"))
        finally:
            idem._CACHE_MAX_ENTRIES = old_max
            for i in range(4):  # 清测试痕迹，防串其他用例
                idem._idem_cache.pop(("test-ns", 999999, f"k{i}"), None)


if __name__ == "__main__":
    unittest.main()


class TestMemoryCandidates(ApiTestBase):
    """④ 记忆写入 B：候选列表 / 确认 / 拒绝端点。

    - GET /memories/candidates：仅本人 pending；
    - accept：写入正式记忆（source=agent，confidence=候选值）并失效
      快照；查重命中已有条目时关联置 accepted（幂等友好，不 409）；
    - decline：204，候选留审计痕；
    - 重复决选 → 409；跨用户 → 404（仓储层收口）。
    """

    def _mk(self, uid: int, content: str = "偏好晚间训练") -> int:
        sid = repo.create_session(uid)
        return repo.add_memory_candidate(uid, sid, "preference", content,
                                         confidence=0.7)

    def test_list_candidates_pending_only(self):
        headers = self.auth("alice")
        uid = self._uid("alice")
        cid = self._mk(uid)
        repo.decide_memory_candidate(uid, cid, "declined")
        self._mk(uid, "偏好早晨空腹有氧")
        r = self.client.get("/api/v1/memories/candidates", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        items = r.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["content"], "偏好早晨空腹有氧")
        self.assertEqual(items[0]["kind"], "preference")

    def test_accept_writes_agent_sourced_memory(self):
        headers = self.auth("alice")
        uid = self._uid("alice")
        cid = self._mk(uid)
        r = self.client.post(
            f"/api/v1/memories/candidates/{cid}/accept", headers=headers)
        self.assertEqual(r.status_code, 201, r.text)
        entry_id = r.json()["entry_id"]
        entries = repo.list_memory_entries(uid)
        hit = [e for e in entries if e["id"] == entry_id]
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0]["source"], "agent")
        self.assertEqual(hit[0]["confidence"], 0.7)
        # 候选已决，不再出现在 pending 列表
        r2 = self.client.get("/api/v1/memories/candidates", headers=headers)
        self.assertEqual(r2.json()["items"], [])

    def test_accept_dedupes_existing_entry(self):
        headers = self.auth("alice")
        uid = self._uid("alice")
        existing = repo.add_memory_entry(uid, kind="preference",
                                         content="偏好晚间训练",
                                         source="user", confidence=1.0)
        cid = self._mk(uid)
        r = self.client.post(
            f"/api/v1/memories/candidates/{cid}/accept", headers=headers)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["entry_id"], existing)  # 关联已有条目
        # 未产生重复条目
        entries = repo.list_memory_entries(uid)
        self.assertEqual(
            [e for e in entries if e["content"] == "偏好晚间训练"],
            [e for e in entries if e["id"] == existing])

    def test_decline_returns_204(self):
        headers = self.auth("alice")
        uid = self._uid("alice")
        cid = self._mk(uid)
        r = self.client.post(
            f"/api/v1/memories/candidates/{cid}/decline", headers=headers)
        self.assertEqual(r.status_code, 204, r.text)
        self.assertEqual(repo.list_pending_candidates(uid), [])
        self.assertEqual(repo.list_memory_entries(uid), [])

    def test_double_decide_conflict(self):
        headers = self.auth("alice")
        uid = self._uid("alice")
        cid = self._mk(uid)
        r1 = self.client.post(
            f"/api/v1/memories/candidates/{cid}/accept", headers=headers)
        self.assertEqual(r1.status_code, 201, r1.text)
        r2 = self.client.post(
            f"/api/v1/memories/candidates/{cid}/decline", headers=headers)
        self.assertEqual(r2.status_code, 409, r2.text)

    def test_cross_user_candidate_not_found(self):
        tokens_a = self.register("alice")
        self.register("bob")
        cid = self._mk(self._uid("bob"))
        headers_a = {"Authorization":
                     f"Bearer {tokens_a['access_token']}"}
        r = self.client.post(
            f"/api/v1/memories/candidates/{cid}/decline", headers=headers_a)
        self.assertEqual(r.status_code, 404, r.text)
        self.assertEqual(r.json()["error"]["code"], "not_found")


class TestMemoryCandidateFixR2M2(ApiTestBase):
    """④ 复审修复 R-M2-01/02：accept 原子性 + 候选纳入导出。

    - accept 已 declined 候选 → 409 且绝不先建记忆（无孤儿条目）；
    - accept 已 accepted 且其记忆已删的候选 → 409 且不新建孤儿条目；
    - export JSON 含 memory_candidates（pending + declined 审计痕）。
    """

    def _mk(self, uid: int, content: str = "偏好晚间训练") -> int:
        sid = repo.create_session(uid)
        return repo.add_memory_candidate(uid, sid, "preference", content)

    def test_accept_declined_candidate_no_orphan_entry(self):
        headers = self.auth("alice")
        uid = self._uid("alice")
        cid = self._mk(uid)
        r = self.client.post(
            f"/api/v1/memories/candidates/{cid}/decline", headers=headers)
        self.assertEqual(r.status_code, 204, r.text)
        r = self.client.post(
            f"/api/v1/memories/candidates/{cid}/accept", headers=headers)
        self.assertEqual(r.status_code, 409, r.text)
        # 原子性：先建记忆再 409 的窗口必须不存在
        self.assertEqual(repo.list_memory_entries(uid), [])

    def test_accept_accepted_with_deleted_memory_no_orphan(self):
        headers = self.auth("alice")
        uid = self._uid("alice")
        cid = self._mk(uid)
        r = self.client.post(
            f"/api/v1/memories/candidates/{cid}/accept", headers=headers)
        self.assertEqual(r.status_code, 201, r.text)
        entry_id = r.json()["entry_id"]
        repo.delete_memory(uid, entry_id, deleted_by="user")
        # 候选已 accepted（状态机一次性）→ 再 accept 响亮 409，
        # 且不得因其记忆被删而新建孤儿条目
        r = self.client.post(
            f"/api/v1/memories/candidates/{cid}/accept", headers=headers)
        self.assertEqual(r.status_code, 409, r.text)
        live = [e for e in repo.list_memory_entries(uid)
                if e["deleted_at"] is None]
        self.assertEqual(live, [])

    def test_export_contains_memory_candidates(self):
        headers = self.auth("alice")
        uid = self._uid("alice")
        cid_pending = self._mk(uid, "偏好早晨空腹有氧")
        cid_declined = self._mk(uid, "不喜跑步")
        repo.decide_memory_candidate(uid, cid_declined, "declined")
        r = self.client.get("/api/v1/export", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        cands = r.json().get("memory_candidates")
        self.assertIsNotNone(cands)
        by_id = {c["candidate_id"]: c for c in cands}
        self.assertIn(cid_pending, by_id)
        self.assertIn(cid_declined, by_id)
        self.assertEqual(by_id[cid_pending]["status"], "pending")
        self.assertEqual(by_id[cid_declined]["status"], "declined")
