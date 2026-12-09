"""2B 复审修复批（R-2B-01~25）配套测试。

每缺陷至少一条用例：
- R-2B-01：chat 双请求采集状态连续（app 级单例 agent）、首轮主动下发
  第一问；SSE 流式首帧即事件（text/event-stream）；
- R-2B-02：红线 blocked 用户 POST /plans 返回 422 guard_refused；
- R-2B-03：找回密码存在/不存在用户名响应字段一致（防枚举），
  dev 通道关闭时响应不含令牌、开启时仅存在用户含令牌；
- R-2B-05：档案变更（revision 变化）后旧红线评估失效，须重新评估；
- R-2B-06：/body/trends 与 /trends 取最近 N 条（升序），非最旧 N 条；
- R-2B-07：数据导出 JSON 含按会话分组的 messages；
- R-2B-08：软删 30 天边界可撤销、31 天 ConflictError；
- R-2B-10/19：chat 文案引用计划内中文数字（十二周）通过输出校验；
  免责声明反向声明（这不是非医疗建议）被拒；
- R-2B-13：API 限流 429（rate_limited + Retry-After）；
- R-2B-16：access 过期不连带 refresh（refresh 仍 200）；
- R-2B-22：重置口令成功后旧 refresh 族全部吊销。

运行方式（在项目根目录）：
    python -m unittest tests.test_2b_fixpack -v
"""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fastapi.testclient import TestClient

from agent import FitnessAgent
from agent.guard import validate_output
from agent.llm import ScriptedLLM
from agent.safety import assess_and_record
from api.config import ApiSettings
from api.main import create_app
from api.privacy import PRIVACY_POLICY_VERSION
from api.secrets import SecretStore
from storage import repository as repo
from storage.engine import init_db
from storage.errors import ConflictError
from tools.profile import Profile

from _support import create_backdated_user, reset_engine

_TEST_SECRET = "test-secret-not-for-production"


def _settings(**overrides) -> ApiSettings:
    # G-25：jwt_secret 字段已移除，改经 SecretStore 注入（G-17）
    base = {"secrets": SecretStore.single(_TEST_SECRET),
            "cookie_secure": False}
    base.update(overrides)
    return ApiSettings(**base)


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


def _valid_plan() -> dict:
    return {
        "schema_version": 1,
        "start_date": "2026-11-16",
        "end_date": "2026-12-14",
        "current_week": 1,
        "weeks": [{"week": 1, "days": [{"day": 1, "focus": "下肢",
                                        "slots": [{
                                            "slot_id": "w1d1s1",
                                            "exercise_id": None,
                                            "exercise_name": "深蹲",
                                            "sets": 4, "reps": "8-12",
                                            "rest_sec": 120,
                                            "note": None}]}]}],
    }


class FixpackTestBase(unittest.TestCase):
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

    def make_client(self, llm: ScriptedLLM | None = None,
                    **settings_overrides) -> TestClient:
        # R-LLM-03：缺省注入 ScriptedLLM，避免本机 .env 有真 key 时
        # create_app 按环境变量装配真实适配器去调外部 API
        if llm is None:
            llm = ScriptedLLM()
        self.client = TestClient(create_app(
            settings=_settings(**settings_overrides), llm=llm))
        return self.client

    def register(self, username: str, password: str = "password-123") -> dict:
        r = self.client.post("/api/v1/auth/register",
                             json={"username": username,
                                   "password": password,
                                   "consent_version":
                                       PRIVACY_POLICY_VERSION})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def auth_headers(self, username: str,
                     password: str = "password-123") -> dict:
        tokens = self.register(username, password)
        return {"Authorization": f"Bearer {tokens['access_token']}"}

    def csrf_headers(self) -> dict:
        return {"X-CSRF-Token": self.client.cookies.get("csrf_token", "")}

    def _uid(self, username: str) -> int:
        return repo.get_user_by_username(username).id

    def pass_safety_gate(self, username: str,
                         **profile_overrides) -> dict:
        """注册 + 存档案 + 红线评估（未阻塞），返回已认证请求头。"""
        tokens = self.register(username)
        profile = _valid_profile_dict(**profile_overrides)
        repo.save_profile(self._uid(username), profile)
        assess_and_record(self._uid(username), Profile(**profile))
        return {"Authorization": f"Bearer {tokens['access_token']}"}

    @staticmethod
    def parse_sse(body: str) -> list:
        """解析 SSE 正文为事件字典列表（忽略 [DONE] 帧）。"""
        events = []
        for frame in body.split("\n\n"):
            data = [ln[6:] for ln in frame.splitlines()
                    if ln.startswith("data: ")]
            if data and data[0].strip() != "[DONE]":
                events.append(json.loads(data[0]))
        return events


class TestChatSessionAffinity(FixpackTestBase):
    """R-2B-01：chat 每请求重建 agent 曾导致采集状态丢失。"""

    def test_two_requests_keep_intake_state(self):
        llm = ScriptedLLM()  # 不推响应：被调用即 AssertionError
        client = self.make_client(llm=llm)
        headers = self.auth_headers("alice")
        sid = repo.create_session(self._uid("alice"))

        r1 = client.post("/api/v1/chat", headers=headers,
                         json={"session_id": sid, "text": "你好"})
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertIn("text/event-stream", r1.headers["content-type"])
        ev1 = self.parse_sse(r1.text)
        done1 = [e for e in ev1 if e.get("finish_reason")]
        self.assertEqual(done1[-1]["finish_reason"], "intake_question")
        first_q = "".join(e.get("token", "") for e in ev1 if e.get("token"))

        # 第二个请求：状态须保留（继续第二题，而不是重新下发第一问）
        r2 = client.post("/api/v1/chat", headers=headers,
                         json={"session_id": sid, "text": "男"})
        self.assertEqual(r2.status_code, 200, r2.text)
        ev2 = self.parse_sse(r2.text)
        done2 = [e for e in ev2 if e.get("finish_reason")]
        self.assertEqual(done2[-1]["finish_reason"], "intake_question")
        second_q = "".join(e.get("token", "") for e in ev2 if e.get("token"))
        self.assertNotEqual(first_q, second_q)

    def test_new_session_id_returned_in_header(self):
        # R-2B-26：服务端创建的会话经 X-Session-Id 回传，客户端续传即可续采
        client = self.make_client(llm=ScriptedLLM())
        headers = self.auth_headers("alice")
        r1 = client.post("/api/v1/chat", headers=headers,
                         json={"text": "你好"})
        self.assertEqual(r1.status_code, 200, r1.text)
        sid = r1.headers.get("X-Session-Id")
        self.assertIsNotNone(sid)

        r2 = client.post("/api/v1/chat", headers=headers,
                         json={"session_id": int(sid), "text": "男"})
        self.assertEqual(r2.status_code, 200, r2.text)
        ev2 = self.parse_sse(r2.text)
        self.assertFalse(any(e.get("type") == "cancelled" for e in ev2))
        done2 = [e for e in ev2 if e.get("finish_reason")]
        self.assertEqual(done2[-1]["finish_reason"], "intake_question")
        second_q = "".join(e.get("token", "") for e in ev2
                           if e.get("token"))
        self.assertNotIn("男/女", second_q)  # 已推进到第二问

    def test_session_id_header_exposed_via_cors(self):
        # R-2B-37：独立 SPA 经浏览器 fetch 只能读 expose_headers 白名单内的
        # 自定义响应头；带 Origin 的实际请求须回 access-control-expose-headers
        client = self.make_client(llm=ScriptedLLM())
        headers = {**self.auth_headers("alice"),
                   "Origin": "http://localhost:5173"}
        r = client.post("/api/v1/chat", headers=headers,
                        json={"text": "你好"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.headers.get("access-control-allow-origin"),
                         "http://localhost:5173")
        exposed = r.headers.get("access-control-expose-headers", "")
        self.assertIn("x-session-id", exposed.lower())

    def test_idle_cancel_does_not_pollute_next_message(self):
        # R-2B-27：空闲 cancel 为 no-op，下一条消息正常进入采集
        client = self.make_client(llm=ScriptedLLM())
        headers = self.auth_headers("alice")
        sid = repo.create_session(self._uid("alice"))
        r = client.post(f"/api/v1/chat/{sid}/cancel", headers=headers)
        self.assertEqual(r.status_code, 204, r.text)
        r2 = client.post("/api/v1/chat", headers=headers,
                         json={"session_id": sid, "text": "你好"})
        self.assertEqual(r2.status_code, 200, r2.text)
        ev = self.parse_sse(r2.text)
        self.assertFalse(any(e.get("type") == "cancelled" for e in ev))
        done = [e for e in ev if e.get("finish_reason")]
        self.assertEqual(done[-1]["finish_reason"], "intake_question")

    def test_cancel_endpoint_returns_204(self):
        client = self.make_client(llm=ScriptedLLM())
        headers = self.auth_headers("alice")
        sid = repo.create_session(self._uid("alice"))
        r = client.post(f"/api/v1/chat/{sid}/cancel", headers=headers)
        self.assertEqual(r.status_code, 204, r.text)


class TestPlanSafetyGate(FixpackTestBase):
    """R-2B-02/05：POST /plans 前置红线评估 + 档案 revision 一致性。"""

    def test_blocked_user_post_plans_422(self):
        client = self.make_client()
        headers = self.pass_safety_gate("alice", diseases=["高血压"])
        r = client.post("/api/v1/plans", headers=headers,
                        json={"plan": _valid_plan()})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["error"]["code"], "guard_refused")
        self.assertIn("高血压", r.json()["error"]["detail"])

    def test_profile_change_invalidates_assessment(self):
        client = self.make_client()
        headers = self.pass_safety_gate("alice")
        repo.save_profile(self._uid("alice"),
                          _valid_profile_dict(weight_kg=71.0))
        r = client.post("/api/v1/plans", headers=headers,
                        json={"plan": _valid_plan()})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertIn("重新评估", r.json()["error"]["detail"])
        assess_and_record(self._uid("alice"),
                          Profile(**_valid_profile_dict(weight_kg=71.0)))
        ok = client.post("/api/v1/plans", headers=headers,
                         json={"plan": _valid_plan()})
        self.assertEqual(ok.status_code, 201, ok.text)


class TestPasswordResetFlow(FixpackTestBase):
    """R-2B-03/22：统一响应防枚举、dev 通道令牌、重置吊销 refresh 族。"""

    def _request_reset(self, username: str):
        return self.client.post("/api/v1/auth/password-reset/request",
                                json={"username": username})

    def test_unified_response_no_enumeration(self):
        self.make_client()
        self.register("alice")
        existing = self._request_reset("alice").json()
        missing = self._request_reset("nobody").json()
        self.assertEqual(existing, missing)  # 字段完全一致
        self.assertTrue(existing["ok"])
        self.assertNotIn("token", existing)  # dev 通道关闭：不回传令牌

    def test_dev_channel_returns_token_only_for_existing(self):
        self.make_client(password_reset_dev_channel=True)
        self.register("alice")
        existing = self._request_reset("alice").json()
        self.assertIn("token", existing)
        missing = self._request_reset("nobody").json()
        self.assertNotIn("token", missing)

    def test_reset_revokes_all_refresh_tokens(self):
        self.make_client(password_reset_dev_channel=True)
        self.register("alice")
        token = self._request_reset("alice").json()["token"]
        r = self.client.post("/api/v1/auth/password-reset/confirm",
                             json={"token": token,
                                   "new_password": "new-password-1"})
        self.assertEqual(r.status_code, 204, r.text)
        refresh = self.client.post("/api/v1/auth/refresh",
                                   headers=self.csrf_headers(), json={})
        self.assertEqual(refresh.status_code, 401, refresh.text)
        relogin = self.client.post("/api/v1/auth/login",
                                   json={"username": "alice",
                                         "password": "new-password-1"})
        self.assertEqual(relogin.status_code, 200, relogin.text)


class TestTrendsTakeMostRecentN(FixpackTestBase):
    """R-2B-06：trends 取最近 N 条（升序），曾被实现成最旧 N 条。"""

    def setUp(self):
        super().setUp()
        self.client = self.make_client()
        # 回溯注册（历史日期须晚于账户创建日），令牌直签（不经 register）
        uid = create_backdated_user("alice", 20)
        for i in range(5):  # 最近 5 天各一条
            repo.upsert_body_record(uid, date.today() - timedelta(days=i),
                                    weight_kg=70.0 - i)
        from api.security import issue_token_pair
        token = issue_token_pair(_settings(), uid)["access_token"]
        self.headers = {"Authorization": f"Bearer {token}"}

    def test_body_trends_returns_latest_n_ascending(self):
        r = self.client.get("/api/v1/body/trends?weight_days=2",
                            headers=self.headers)
        self.assertEqual(r.status_code, 200, r.text)
        series = r.json()["series"]
        self.assertEqual(len(series), 2)
        dates = [s["date"] for s in series]
        self.assertEqual(dates, sorted(dates))               # 升序
        self.assertEqual(dates[-1], date.today().isoformat())  # 最新

    def test_combined_trends_returns_latest_n(self):
        r = self.client.get("/api/v1/trends?weight_days=2&checkin_days=2",
                            headers=self.headers)
        self.assertEqual(r.status_code, 200, r.text)
        series = r.json()["weight_series"]
        self.assertEqual(len(series), 2)
        self.assertEqual(series[-1]["date"], date.today().isoformat())


class TestExportIncludesMessages(FixpackTestBase):
    """R-2B-07：数据可携带权导出须含会话消息。"""

    def test_export_json_has_grouped_messages(self):
        self.make_client()
        headers = self.auth_headers("alice")
        uid = self._uid("alice")
        sid = repo.create_session(uid)
        repo.append_message(sid, uid, "user", "我想减脂")
        repo.append_message(sid, uid, "assistant", "好的，先做个评估。")
        r = self.client.get("/api/v1/export", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertIn("messages", data)
        groups = [g for g in data["messages"] if g["items"]]
        self.assertTrue(groups)
        self.assertEqual(groups[0]["session_id"], sid)
        roles = [m["role"] for m in groups[0]["items"]]
        self.assertEqual(roles, ["user", "assistant"])
        self.assertIn("created_at", groups[0]["items"][0])


class TestRestoreGraceBoundary(FixpackTestBase):
    """R-2B-08：软删 30 天宽限期边界（30 可撤销、31 拒绝）。"""

    def test_restore_within_and_beyond_grace(self):
        uid = repo.create_user("grace", "h")

        repo.soft_delete_user(uid)
        deleted_at = repo.get_user(uid).deleted_at  # 实际软删时间
        repo.restore_user(uid, now=deleted_at + timedelta(days=30))
        self.assertIsNone(repo.get_user(uid).deleted_at)

        repo.soft_delete_user(uid)
        deleted_at = repo.get_user(uid).deleted_at
        with self.assertRaises(ConflictError):
            repo.restore_user(uid, now=deleted_at + timedelta(days=31))


class TestGuardChineseNumerals(FixpackTestBase):
    """R-2B-19：中文数字纳入可溯校验；免责声明防反向声明。"""

    def test_chinese_numerals_checked(self):
        ok = validate_output("计划共十二周，每次训练三组。非医疗建议",
                             {12.0, 3.0})
        self.assertEqual(ok, [])
        bad = validate_output("计划共十二周，每次训练三组。非医疗建议",
                              set())
        self.assertTrue(any("12" in f for f in bad))
        self.assertTrue(any("3" in f for f in bad))

    def test_negated_disclaimer_rejected(self):
        text = "随便聊聊。这不是非医疗建议，可以替代就医。"
        failures = validate_output(text, set(), require_disclaimer=True)
        self.assertTrue(any("反向" in f for f in failures), failures)


class TestChatReferencesPlanNumbers(FixpackTestBase):
    """R-2B-10：chat 文案引用计划内数字（含中文数字）不得误判无来源。"""

    def test_chat_answer_with_plan_weeks_passes_guard(self):
        llm = ScriptedLLM(["你的计划共十二周，当前第 1 周。非医疗建议"])
        client = self.make_client(llm=llm)
        headers = self.pass_safety_gate("alice")
        r = client.post("/api/v1/plans", headers=headers,
                        json={"plan": _valid_plan()})
        self.assertEqual(r.status_code, 201, r.text)

        chat = client.post("/api/v1/chat", headers=headers,
                           json={"text": "我的计划有几周？"})
        self.assertEqual(chat.status_code, 200, chat.text)
        ev = self.parse_sse(chat.text)
        done = [e for e in ev if e.get("finish_reason")]
        self.assertEqual(done[-1]["finish_reason"], "chat", chat.text)
        self.assertIn("十二周", done[-1]["text"])


class TestMultiTurnChatHistory(FixpackTestBase):
    """R-2B-09：chat 第二轮 LLM messages 必须带历史（含第一轮）。"""

    def test_second_turn_includes_first_message(self):
        uid = repo.create_user("alice", "h")
        sid = repo.create_session(uid)
        profile = _valid_profile_dict()
        repo.save_profile(uid, profile)
        assess_and_record(uid, Profile(**profile))
        repo.create_plan(uid, _valid_plan())

        llm = ScriptedLLM(["好的，第一周从下肢开始。非医疗建议",
                           "第二天是上肢推。非医疗建议"])
        agent = FitnessAgent(llm)

        async def collect(text):
            return [ev async for ev in
                    agent.handle_message(uid, sid, text)]

        asyncio.run(collect("今天练什么？"))
        second = asyncio.run(collect("明天呢？"))
        dones = [e for e in second if getattr(e, "finish_reason", None)]
        self.assertEqual(dones[-1].finish_reason, "chat")
        self.assertEqual(llm.call_count, 2)
        second_msgs = llm.calls[1]["messages"]
        user_texts = [m["content"] for m in second_msgs
                      if m["role"] == "user"]
        self.assertIn("今天练什么？", user_texts)
        self.assertIn("明天呢？", user_texts)
        assistant_texts = [m["content"] for m in second_msgs
                           if m["role"] == "assistant"]
        self.assertIn("第一周从下肢开始", assistant_texts[0])


class TestAccessExpiryDoesNotBreakRefresh(FixpackTestBase):
    """R-2B-16：access 过期不得连带 refresh 失效（职责分离）。"""

    def test_expired_access_still_allows_refresh(self):
        client = self.make_client(access_token_ttl_seconds=-5)
        tokens = self.register("alice")
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        denied = client.get("/api/v1/account", headers=headers)
        self.assertEqual(denied.status_code, 401, denied.text)

        refresh = client.post("/api/v1/auth/refresh",
                              headers=self.csrf_headers(), json={})
        self.assertEqual(refresh.status_code, 200, refresh.text)
        self.assertIn("access_token", refresh.json())


class TestApiRateLimit(FixpackTestBase):
    """R-2B-13：API 级限流（chat/plans/trends 等已挂载）。"""

    def test_api_limiter_returns_429(self):
        client = self.make_client(rate_limit_max_requests=2)
        headers = self.auth_headers("alice")
        for _ in range(2):
            r = client.get("/api/v1/trends", headers=headers)
            self.assertEqual(r.status_code, 200, r.text)
        limited = client.get("/api/v1/trends", headers=headers)
        self.assertEqual(limited.status_code, 429, limited.text)
        self.assertEqual(limited.json()["error"]["code"], "rate_limited")
        self.assertIn("Retry-After", limited.headers)


class TestIntakeFirstQuestion(FixpackTestBase):
    """R-2B-33：首问落 assistant 消息；字段齐全但非法给引导而非 500。"""

    async def _collect(self, agent, uid, sid, text):
        return [ev async for ev in agent.handle_message(uid, sid, text)]

    def test_first_question_persisted(self):
        uid = repo.create_user("alice", "h")
        sid = repo.create_session(uid)
        agent = FitnessAgent(ScriptedLLM())
        asyncio.run(self._collect(agent, uid, sid, "你好"))
        msgs = repo.list_messages(sid, uid)
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"])
        self.assertIn("男/女", msgs[1]["content"])  # 首问已入历史

    def test_all_fields_invalid_recovers_via_finish_intake(self):
        # R-2B-33 + v0.9 R-IL-68：齐全但非法 → 复用 _finish_intake 恢复
        # 流程（定位首个问题字段并复述重问），不再走通用引导
        uid = repo.create_user("alice", "h")
        sid = repo.create_session(uid)
        repo.save_profile(uid, _valid_profile_dict(sex="男"))  # 齐全但非法
        agent = FitnessAgent(ScriptedLLM())
        events = asyncio.run(self._collect(agent, uid, sid, "你好"))
        self.assertFalse(any(getattr(e, "code", None) == "internal_error"
                             for e in events))
        dones = [e for e in events if getattr(e, "finish_reason", None)]
        self.assertEqual(dones[-1].finish_reason, "intake_retry")
        text = "".join(getattr(e, "token", "") for e in events)
        self.assertIn("重新回答：您的生理性别（男/女）？", text)  # 字段级重问
        self.assertNotIn("请检查已填写的健康信息", text)  # 通用引导已移除


class TestSnapshotRecentTrend(FixpackTestBase):
    """R-2B-36：画像快照的近期体重趋势取最近 N 条（升序）。"""

    def test_snapshot_trend_takes_most_recent_n(self):
        from memory.manager import MemoryManager, _SNAPSHOT_CACHE
        _SNAPSHOT_CACHE.clear()
        uid = create_backdated_user("alice", 20)
        for i in range(5):
            repo.upsert_body_record(uid, date.today() - timedelta(days=i),
                                    weight_kg=70.0 - i)
        snap = MemoryManager().get_user_snapshot(uid, weight_days=3)
        dates = [r["date"] for r in snap.recent_weight_trend]
        self.assertEqual(len(dates), 3)
        self.assertEqual(dates, sorted(dates))            # 升序
        self.assertEqual(dates[-1], date.today())          # 最近


class TestEnvFileLoading(FixpackTestBase):
    """R-2B-28：仅配置 .env 时 load_settings 须一致加载。"""

    def test_load_settings_reads_dotenv(self):
        from unittest import mock
        from api.config import load_settings

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env_path = os.path.join(root, ".env")
        backup = (open(env_path, "rb").read()
                  if os.path.exists(env_path) else None)
        keys = ("JWT_SECRET", "JWT_SECRETS", "APP_ENV",
                "PASSWORD_RESET_DEV_CHANNEL")
        with mock.patch.dict(os.environ):
            for k in keys:
                os.environ.pop(k, None)
            try:
                with open(env_path, "w", encoding="utf-8") as f:
                    f.write("APP_ENV=development\n"
                            "JWT_SECRET=dotenv-secret-for-test\n"
                            "PASSWORD_RESET_DEV_CHANNEL=true\n")
                settings = load_settings()
                # G-25：jwt_secret 字段移除，经 SecretStore 访问（G-17）
                self.assertEqual(settings.secrets.verify_key("k1"),
                                 "dotenv-secret-for-test")
                self.assertTrue(settings.password_reset_dev_channel)
            finally:
                if backup is None:
                    os.remove(env_path)
                else:
                    with open(env_path, "wb") as f:
                        f.write(backup)


class TestResidualP2Fixpack(FixpackTestBase):
    """残留技术债修复（R-2B-29/31/34 与 R-2B-33 余项）配套用例。"""

    async def _collect(self, agent, uid, sid, text):
        return [ev async for ev in agent.handle_message(uid, sid, text)]


class TestSnapshotCacheKeyPerDb(TestResidualP2Fixpack):
    """R-2B-29：快照缓存键含 factory/DB，两库同 user_id 互不串。"""

    def setUp(self):
        super().setUp()
        from memory.manager import _SNAPSHOT_CACHE
        _SNAPSHOT_CACHE.clear()
        self.tmp2 = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp2.close()
        from storage.engine import EngineFactory, init_db
        self.url2 = f"sqlite:///{self.tmp2.name}"
        self.f2 = EngineFactory(self.url2)
        init_db(self.url2)

    def tearDown(self):
        from memory.manager import _SNAPSHOT_CACHE
        _SNAPSHOT_CACHE.clear()
        self.f2.dispose()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.tmp2.name + suffix)
            except OSError:
                pass
        super().tearDown()

    def test_same_user_id_different_db_no_cache_leak(self):
        from memory.manager import MemoryManager
        uid1 = repo.create_user("alice", "h")               # 默认库（tmp1）
        uid2 = repo.create_user("alice", "h", factory=self.f2)  # 第二库
        repo.save_profile(uid1, _valid_profile_dict(sex="male"))
        repo.save_profile(uid2, _valid_profile_dict(sex="female"),
                          factory=self.f2)
        snap_default = MemoryManager().get_user_snapshot(uid1)
        snap_f2 = MemoryManager(self.f2).get_user_snapshot(uid1)  # 同 user_id
        self.assertEqual(snap_default.profile["sex"], "male")
        self.assertEqual(snap_f2.profile["sex"], "female")  # 未被默认库缓存污染


class TestRevokedTokenPurge(TestResidualP2Fixpack):
    """R-2B-31：revoked_tokens 随吊销事件清扫过期行（只增不减收口）。"""

    def _count_revoked(self) -> int:
        from sqlalchemy import func, select
        from storage.engine import session_scope
        from storage.models import RevokedToken
        with session_scope() as s:
            return s.execute(select(func.count()).select_from(
                RevokedToken)).scalar()

    def test_expired_rows_swept_on_revoke_event(self):
        from datetime import datetime, timezone
        past = datetime.now(timezone.utc) - timedelta(days=1)
        future = datetime.now(timezone.utc) + timedelta(days=1)
        repo.revoke_access_token("jti-old", past)      # 已过期行
        self.assertEqual(self._count_revoked(), 1)
        repo.revoke_access_token("jti-new", future)    # 触发随事件清扫
        self.assertEqual(self._count_revoked(), 1)     # 旧行被清，新行保留
        self.assertTrue(repo.is_access_token_revoked("jti-new"))

    def test_purge_expired_revoked_tokens_explicit(self):
        from datetime import datetime, timezone
        from storage.engine import session_scope
        from storage.models import RevokedToken
        past = datetime.now(timezone.utc) - timedelta(days=2)
        with session_scope() as s:  # 直插两行过期记录（绕过随事件清扫）
            s.add(RevokedToken(jti="jti-a", expires_at=past))
            s.add(RevokedToken(jti="jti-b", expires_at=past))
        removed = repo.purge_expired_revoked_tokens()
        self.assertEqual(removed, 2)
        self.assertEqual(self._count_revoked(), 0)


class TestIdempotencyKeyConflict(TestResidualP2Fixpack):
    """R-2B-31：同幂等键不同请求体 → 409（不再静默当新请求执行）。"""

    def _post_plan(self, client, headers, plan, key):
        return client.post("/api/v1/plans", headers=headers,
                           json={"plan": plan, "idempotency_key": key})

    def test_same_key_different_body_returns_409(self):
        client = self.make_client()
        headers = self.pass_safety_gate("alice")
        r1 = self._post_plan(client, headers, _valid_plan(), "key-1")
        self.assertEqual(r1.status_code, 201, r1.text)

        plan_b = _valid_plan()
        plan_b["weeks"][0]["days"][0]["slots"][0]["exercise_name"] = "卧推"
        r2 = self._post_plan(client, headers, plan_b, "key-1")
        self.assertEqual(r2.status_code, 409, r2.text)
        self.assertEqual(r2.json()["error"]["code"], "conflict")

        # 同键同体仍回放首次响应
        r3 = self._post_plan(client, headers, _valid_plan(), "key-1")
        self.assertEqual(r3.status_code, 201, r3.text)
        self.assertTrue(r3.json()["idempotent_replay"])
        self.assertEqual(r3.json()["plan_id"], r1.json()["plan_id"])


class TestDeletionScheduledAt(TestResidualP2Fixpack):
    """R-2B-34：deletion_scheduled_at 语义 = deleted_at + 30 天宽限期。"""

    def test_scheduled_at_is_deleted_at_plus_grace(self):
        from types import SimpleNamespace
        from api.routes.account import get_account
        uid = repo.create_user("alice", "h")
        self.assertIsNone(get_account(
            user=SimpleNamespace(id=uid), factory=None
        )["deletion_scheduled_at"])  # 未删除时为 None
        repo.soft_delete_user(uid)
        out = get_account(user=SimpleNamespace(id=uid), factory=None)
        deleted_at = repo.get_user(uid).deleted_at
        self.assertEqual(out["deletion_scheduled_at"],
                         deleted_at + timedelta(days=30))


class TestExportMessagesSingleQuery(TestResidualP2Fixpack):
    """R-2B-34：导出消息一次性批量查询（消除每会话一次查询的 N+1）。"""

    def test_export_uses_single_messages_query(self):
        from sqlalchemy import event
        from storage.engine import get_factory
        uid = repo.create_user("alice", "h")
        for i in range(3):
            sid = repo.create_session(uid)
            for j in range(2):
                repo.append_message(sid, uid, "user", f"msg-{i}-{j}")
        statements: list[str] = []

        def _record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        engine = get_factory().engine
        event.listen(engine, "before_cursor_execute", _record)
        try:
            repo.export_user_data(uid)
        finally:
            event.remove(engine, "before_cursor_execute", _record)
        messages_selects = [s for s in statements
                            if "FROM MESSAGES" in s.upper()
                            and "SELECT" in s.upper()]
        self.assertEqual(len(messages_selects), 1)


class TestResidualRateLimitCoverage(TestResidualP2Fixpack):
    """R-2B-34：account/checkins/profile/plans GET/chat sessions 等补挂限流。"""

    def _assert_limited(self, client, headers, method, url):
        for _ in range(2):
            r = client.request(method, url, headers=headers)
            self.assertEqual(r.status_code, 200, r.text)
        limited = client.request(method, url, headers=headers)
        self.assertEqual(limited.status_code, 429, limited.text)
        self.assertEqual(limited.json()["error"]["code"], "rate_limited")

    def test_checkins_get_limited(self):
        client = self.make_client(rate_limit_max_requests=2)
        self._assert_limited(client, self.auth_headers("alice"), "GET",
                             "/api/v1/checkins")

    def test_plans_history_get_limited(self):
        client = self.make_client(rate_limit_max_requests=2)
        self._assert_limited(client, self.auth_headers("alice"), "GET",
                             "/api/v1/plans/history")

    def test_chat_sessions_get_limited(self):
        client = self.make_client(rate_limit_max_requests=2)
        self._assert_limited(client, self.auth_headers("alice"), "GET",
                             "/api/v1/chat/sessions")

    def test_account_get_limited(self):
        client = self.make_client(rate_limit_max_requests=2)
        self._assert_limited(client, self.auth_headers("alice"), "GET",
                             "/api/v1/account")


class TestIntakeResetEntry(TestResidualP2Fixpack):
    """R-2B-33 余项（P3）：齐全非法旧档案提供「重置」采集出口。"""

    def test_reset_restarts_intake_and_deactivates_profile(self):
        uid = repo.create_user("alice", "h")
        sid = repo.create_session(uid)
        repo.save_profile(uid, _valid_profile_dict(sex="男"))  # 齐全但非法
        agent = FitnessAgent(ScriptedLLM())
        events = asyncio.run(self._collect(agent, uid, sid, "你好"))
        dones = [e for e in events if getattr(e, "finish_reason", None)]
        self.assertEqual(dones[-1].finish_reason, "intake_retry")

        events = asyncio.run(self._collect(agent, uid, sid, "重置"))
        dones = [e for e in events if getattr(e, "finish_reason", None)]
        self.assertEqual(dones[-1].finish_reason, "intake_question")
        self.assertIn("重新开始", "".join(
            getattr(e, "token", "") for e in events))
        # 旧档案版本作废（历史留痕），采集从第一问重来
        self.assertIsNone(repo.get_current_profile(uid))
        self.assertTrue(any(not h["is_current"]
                            for h in repo.list_profile_history(uid)))


if __name__ == "__main__":
    unittest.main()
