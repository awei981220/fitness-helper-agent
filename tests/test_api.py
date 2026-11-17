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

import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # 支持单模块运行（R-1A-15）

from fastapi.testclient import TestClient

from agent.safety import assess_and_record
from api.config import ApiSettings
from api.main import create_app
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
        self.client = TestClient(create_app(settings=_settings()))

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
                             json={"username": username, "password": password})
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
            json={"username": "alice", "password": "password-123"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIn("access_token", body)
        # R-2B-14：响应体不再含 refresh_token（仅经 httpOnly Cookie 下发）
        self.assertNotIn("refresh_token", body)
        self.assertEqual(body["expires_in"], 15 * 60)
        set_cookie = r.headers.get("set-cookie", "")
        self.assertIn("HttpOnly", set_cookie)          # refresh Cookie 不可读
        self.assertIn("refresh_token=", set_cookie)

    def test_register_duplicate_conflict(self):
        self.register("alice")
        r = self.client.post(
            "/api/v1/auth/register",
            json={"username": "alice", "password": "password-456"})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"]["code"], "conflict")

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
        # 当前政策版本（api.privacy.PRIVACY_POLICY_VERSION = "1.1"）
        stale = self.client.post("/api/v1/account/consent", headers=headers,
                                 json={"version": "v1.2"})
        self.assertEqual(stale.status_code, 422, stale.text)
        r = self.client.post("/api/v1/account/consent", headers=headers,
                             json={"version": "1.1"})
        self.assertEqual(r.status_code, 204, r.text)
        account = self.client.get("/api/v1/account", headers=headers)
        self.assertEqual(account.json()["consent_version"], "1.1")
        self.assertEqual(account.json()["privacy_policy_version"], "1.1")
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

    _DAYS = ("2026-11-12", "2026-11-13", "2026-11-14",
             "2026-11-15", "2026-11-16")

    def test_cursor_pagination_descending(self):
        uid = self._backdated_uid("alice", days_ago=10)
        tokens = issue_token_pair(_settings(), uid)
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        for d in self._DAYS:
            repo.upsert_checkin(uid, date.fromisoformat(d),
                                workout_done=True, diet_followed=True,
                                note=f"n-{d}")

        page1 = self.client.get("/api/v1/checkins?limit=2", headers=headers)
        self.assertEqual(page1.status_code, 200, page1.text)
        body1 = page1.json()
        self.assertEqual(len(body1["items"]), 2)
        self.assertEqual(body1["items"][0]["date"], "2026-11-16")
        self.assertEqual(body1["next_cursor"], "2026-11-15")

        page2 = self.client.get(
            f"/api/v1/checkins?limit=2&cursor={body1['next_cursor']}",
            headers=headers)
        body2 = page2.json()
        self.assertEqual(body2["items"][0]["date"], "2026-11-14")
        self.assertEqual(body2["items"][1]["date"], "2026-11-13")
        self.assertEqual(body2["next_cursor"], "2026-11-13")

        page3 = self.client.get(
            f"/api/v1/checkins?limit=2&cursor={body2['next_cursor']}",
            headers=headers)
        body3 = page3.json()
        self.assertEqual(len(body3["items"]), 1)
        self.assertEqual(body3["items"][0]["date"], "2026-11-12")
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
            auth_rate_limit_max_requests=2)))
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


if __name__ == "__main__":
    unittest.main()
