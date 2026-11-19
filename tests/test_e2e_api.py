"""③ 批：确定性 API 级 E2E（进 CI 的唯一门禁）。

场景全部经 HTTP（TestClient = httpx 进程内真实请求），ScriptedLLM
驱动，输出确定可断言：

- E2E-1 新用户全流程旅程：注册（consent）→ 档案 → 对话采集到计划
  （SSE 事件序）→ 记忆显式保存 → 召回 → 导出（JSON/CSV 覆盖全域）
  → 登出吊销；
- E2E-2 会话续传：无 session 首聊 → X-Session-Id → 历史消息加载
  → 续聊采集状态连续；
- E2E-3 令牌生命周期：refresh 轮换（旧 refresh 重用吊销）、CSRF
  双提交、logout 后 refresh/access 全吊销；
- E2E-4 数据权利：consent 重确认、软删 → 登录拒绝 → 宽限期内撤销
  恢复。

设计约束：
- 与单元/契约测试互补而非重复——这里只断"多步旅程的端到端
  不变量"，单端点细节归 tests/test_api.py 等；
- ScriptedLLM 耗尽即 AssertionError，E2E 不假绿；
- 计划文案复用 tools 计算结果（数字可溯），输出校验天然通过。

运行方式（在项目根目录）：
    python -m unittest tests.test_e2e_api -v
"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fastapi.testclient import TestClient

from agent.llm import ScriptedLLM
from api.config import ApiSettings
from api.main import create_app
from api.secrets import SecretStore
from storage import repository as repo
from storage.engine import init_db, session_scope
from storage.models import Exercise
from tools.metabolism import calc_macros, calc_tdee
from tools.profile import Profile, goal_to_calc_params, profile_to_dict

from _support import reset_engine

_TEST_SECRET = "test-secret-not-for-production"

# 采集答案按 INTAKE_FIELDS 当前题序硬编码（R-E2E-03：确定性是优点，
# 但采集字段/顺序变更时本文件会大面积红——属契约变更的显式信号，
# 改 agent/intake.py 题序时须同步此处与 tests/test_agent.py）。
INTAKE_ANSWERS = (
    "男", "30", "175", "70", "无", "无", "无", "否", "否", "否",
    "增肌", "12", "商业健身房", "3", "30-60", "新手(<6月)", "轻度活动",
    "无", "几乎自己做饭",
)

_EXERCISE_SEED = (
    ("goblet_squat", "高脚杯深蹲", "squat", ["股四头肌"], "哑铃", "初中级", ["膝"]),
    ("bodyweight_squat", "自重深蹲", "squat", ["股四头肌"], "自重", "新手", []),
    ("db_rdl", "哑铃罗马尼亚硬拉", "hinge", ["腘绳肌"], "哑铃", "中级", ["腰"]),
    ("glute_bridge", "臀桥", "hinge", ["臀大肌"], "自重", "新手", []),
    ("db_bench_press", "哑铃卧推", "horizontal_push", ["胸大肌"], "哑铃",
     "初中级", ["肩"]),
)


def _settings(**overrides) -> ApiSettings:
    base = {"secrets": SecretStore.single(_TEST_SECRET),
            "cookie_secure": False}
    base.update(overrides)
    return ApiSettings(**base)


def _profile_dict(**overrides) -> dict:
    base = {"sex": "male", "age": 30, "height_cm": 175, "weight_kg": 70.0,
            "diseases": ["无"], "injuries": ["无"], "medications": "无",
            "pregnancy": False, "ed_weight_distress": False,
            "ed_binge_purge": False, "primary_goal": "增肌",
            "goal_horizon_weeks": 12, "environment": "商业健身房",
            "days_per_week": 3, "session_minutes": "30-60",
            "experience": "新手(<6月)", "daily_activity": "轻度活动",
            "dietary_restrictions": [], "eat_out_freq": "几乎自己做饭"}
    base.update(overrides)
    return base


def _plan_text(p: Profile) -> str:
    """与编排层工具结果完全一致的合规文案（数字可溯，guard 恒过）。

    须含免责声明（输出校验强制）；训练次数等数字由 plan/facts
    注入 allowed 集，文案引用即合规。"""
    params = goal_to_calc_params(p)
    tdee = calc_tdee(p.weight_kg, p.height_cm, p.age, p.sex,
                     params["activity"], params["calc_goal"])
    macros = calc_macros(p.weight_kg, tdee.target_kcal,
                         params["protein_per_kg"], params["fat_per_kg"])
    return (f"你的每日目标热量为 {tdee.target_kcal} 千卡，蛋白质 "
            f"{macros.protein_g} 克、脂肪 {macros.fat_g} 克、碳水 "
            f"{macros.carb_g} 克。建议按训练日分配三餐。{DISCLAIMER}")


DISCLAIMER = ("本工具的所有内容均为一般健身信息，非医疗建议，"
              "请根据自身情况调整并咨询专业人士。")


class E2ETestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self._old_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = f"sqlite:///{self.tmp.name}"
        reset_engine()
        init_db()
        self._seed_exercises()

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

    def _seed_exercises(self) -> None:
        with session_scope() as s:
            for (eid, name, pattern, muscles, equipment, level,
                 contra) in _EXERCISE_SEED:
                s.add(Exercise(id=eid, name=name, pattern=pattern,
                               primary_muscles=muscles, equipment=equipment,
                               level=level, contraindications=contra,
                               aliases=[], source_ref=None))

    def make_client(self, llm: ScriptedLLM | None = None,
                    **settings_overrides) -> TestClient:
        # R-LLM-03：缺省注入 ScriptedLLM，避免本机 .env 有真 key 时
        # create_app 按环境变量装配真实适配器去调外部 API
        if llm is None:
            llm = ScriptedLLM()
        self.client = TestClient(create_app(
            settings=_settings(**settings_overrides), llm=llm))
        return self.client

    # -- 旅程级辅助 -----------------------------------------------------

    def register(self, username: str, password: str = "password-123",
                 consent_version: str = "1.2") -> dict:
        r = self.client.post("/api/v1/auth/register",
                             json={"username": username,
                                   "password": password,
                                   "consent_version": consent_version})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def auth_headers(self, username: str,
                     password: str = "password-123") -> dict:
        r = self.client.post("/api/v1/auth/login",
                             json={"username": username,
                                   "password": password})
        self.assertEqual(r.status_code, 200, r.text)
        return {"Authorization": f"Bearer {r.json()['access_token']}"}

    def csrf_headers(self) -> dict:
        return {"X-CSRF-Token": self.client.cookies.get("csrf_token", "")}

    def parse_sse(self, text: str) -> list[dict]:
        """SSE 帧解析：data 行 JSON（[DONE] 收尾帧跳过）。"""
        events = []
        for frame in text.split("\n\n"):
            data = [ln[6:] for ln in frame.splitlines()
                    if ln.startswith("data: ")]
            if data and data[0].strip() != "[DONE]":
                events.append(json.loads(data[0]))
        return events

    def chat(self, headers: dict, text: str,
             session_id: int | None = None) -> tuple[list[dict], int | None]:
        """POST /chat 并解析事件；返回 (事件列表, X-Session-Id)。"""
        payload = {"text": text}
        if session_id is not None:
            payload["session_id"] = session_id
        r = self.client.post("/api/v1/chat", headers=headers, json=payload)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("text/event-stream", r.headers["content-type"])
        sid = r.headers.get("X-Session-Id")
        return self.parse_sse(r.text), int(sid) if sid else None

    def finish_reason(self, events: list[dict]) -> str:
        dones = [e for e in events if e.get("finish_reason")]
        self.assertTrue(dones, f"缺少 done 事件: {events}")
        return dones[-1]["finish_reason"]

    def run_full_intake(self, headers: dict,
                        llm: ScriptedLLM) -> int:
        """首聊 + 全部采集答案 → 计划生成；返回会话 ID。"""
        events, sid = self.chat(headers, "你好，我想开始增肌")
        self.assertIsNotNone(sid)
        self.assertEqual(self.finish_reason(events), "intake_question")
        for answer in INTAKE_ANSWERS:
            events, _ = self.chat(headers, answer, session_id=sid)
        self.assertEqual(self.finish_reason(events), "plan")
        return sid


class TestE2ENewUserJourney(E2ETestBase):
    """E2E-1：注册 → 档案 → 采集到计划 → 记忆 → 导出 → 登出。"""

    def setUp(self):
        super().setUp()
        self.llm = ScriptedLLM([_plan_text(Profile(**_profile_dict()))])
        self.client = self.make_client(llm=self.llm)

    def test_full_journey(self):
        # 注册（consent 1.2）→ access token 下发、refresh 走 httpOnly Cookie
        tokens = self.register("journey")
        self.assertIn("access_token", tokens)
        self.assertNotIn("refresh_token", tokens)   # 仅 Cookie 下发
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}

        # 对话：无档案走采集全程 → 计划生成（SSE done.finish_reason=plan）；
        # 档案由采集工具落库（save_user_profile）
        sid = self.run_full_intake(headers, self.llm)
        r = self.client.get("/api/v1/profile", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["profile"]["primary_goal"], "增肌")

        # 档案更新：PUT 后 GET 回读一致（乐观锁细节归契约测试，E2E 断旅程）
        profile = _profile_dict(daily_activity="中度活动")
        r = self.client.put("/api/v1/profile", headers=headers,
                            json={"profile": profile,
                                  "expected_version": None})
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.get("/api/v1/profile", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["profile"]["daily_activity"], "中度活动")

        # 记忆：显式保存 → 列表可见 → 召回命中
        r = self.client.post("/api/v1/memories", headers=headers,
                             json={"kind": "preference",
                                   "content": "不喜欢跑步，偏好哑铃训练"})
        self.assertEqual(r.status_code, 201, r.text)
        r = self.client.get("/api/v1/memories", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(r.json()["items"]), 1)
        r = self.client.get("/api/v1/memories/recall",
                            headers=headers, params={"q": "哑铃"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(any("哑铃" in m["content"]
                            for m in r.json()["items"]))

        # 导出：JSON 覆盖会话消息/记忆/计划/档案全域
        r = self.client.get("/api/v1/export", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertIn(sid, [m["session_id"] for m in data["messages"]])
        sess_items = next(m["items"] for m in data["messages"]
                          if m["session_id"] == sid)
        self.assertTrue(any("增肌" in i["content"] for i in sess_items))
        self.assertEqual(len(data["memories"]), 1)
        self.assertGreaterEqual(len(data["plans"]), 1)
        self.assertEqual(data["profile_history"][0]["profile"]
                         ["primary_goal"], "增肌")

        # CSV 导出含分节与 BOM 表头
        r = self.client.get("/api/v1/export/csv", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("# body_records", r.text)
        self.assertIn("# checkins", r.text)

        # 登出：access 与 refresh 全吊销
        out_headers = dict(headers)
        out_headers.update(self.csrf_headers())
        r = self.client.post("/api/v1/auth/logout", headers=out_headers)
        self.assertEqual(r.status_code, 204, r.text)
        r = self.client.get("/api/v1/export", headers=headers)
        self.assertEqual(r.status_code, 401, r.text)
        r = self.client.post("/api/v1/auth/refresh",
                             headers=self.csrf_headers())
        self.assertEqual(r.status_code, 401, r.text)

    def test_export_not_found_session_isolation(self):
        """旅程数据只属本人：他人导出不含其会话/记忆。"""
        self.register("journey")
        headers = self.auth_headers("journey")
        self.run_full_intake(headers, self.llm)
        self.client.post("/api/v1/memories", headers=headers,
                         json={"kind": "fact", "content": "左膝旧伤"})

        self.register("bystander")
        other = self.auth_headers("bystander")
        r = self.client.get("/api/v1/export", headers=other)
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(len(data["messages"]), 0)
        self.assertEqual(len(data["memories"]), 0)


class TestE2ESessionResume(E2ETestBase):
    """E2E-2：会话续传——X-Session-Id、历史消息、采集状态连续。"""

    def test_resume_loads_history_and_continues_intake(self):
        llm = ScriptedLLM()
        client = self.make_client(llm=llm)
        self.register("alice")
        headers = self.auth_headers("alice")

        # 首聊（服务端建会话）→ 采集第一问
        events, sid = self.chat(headers, "你好")
        self.assertIsNotNone(sid)
        self.assertEqual(self.finish_reason(events), "intake_question")

        # 历史消息端点：消息已落库（首问 assistant 收尾），前端续传可渲染
        r = client.get(f"/api/v1/chat/{sid}/messages", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        msgs = r.json()["items"]
        self.assertEqual(msgs[0]["role"], "user")
        self.assertEqual(msgs[0]["content"], "你好")
        self.assertEqual(msgs[-1]["role"], "assistant")

        # 答两题后离开；重新打开会话续聊：状态连续（不是重新第一问）
        self.chat(headers, INTAKE_ANSWERS[0], session_id=sid)
        events2, _ = self.chat(headers, INTAKE_ANSWERS[1], session_id=sid)
        q2 = "".join(e.get("token", "") for e in events2
                     if e.get("type") == "token")
        self.assertEqual(self.finish_reason(events2), "intake_question")
        events3, _ = self.chat(headers, INTAKE_ANSWERS[2], session_id=sid)
        q3 = "".join(e.get("token", "") for e in events3
                     if e.get("type") == "token")
        # 采集状态机推进：继续下一题，绝不回到第一问或重复同题
        self.assertEqual(self.finish_reason(events3), "intake_question")
        self.assertTrue(q3)
        self.assertNotEqual(q3, q2)


class TestE2ETokenLifecycle(E2ETestBase):
    """E2E-3：令牌生命周期——refresh 轮换、重用吊销、CSRF、登出。"""

    def test_refresh_rotation_and_logout_revocation(self):
        client = self.make_client(llm=ScriptedLLM())
        tokens = self.register("alice")
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}

        # refresh 轮换：旧 refresh 重用 → 令牌族吊销
        old_refresh = client.cookies.get("refresh_token")
        r = client.post("/api/v1/auth/refresh",
                        headers=self.csrf_headers())
        self.assertEqual(r.status_code, 200, r.text)
        new_access = r.json()["access_token"]
        client.cookies.set("refresh_token", old_refresh,
                           path="/api/v1/auth")
        r = client.post("/api/v1/auth/refresh",
                        headers=self.csrf_headers())
        self.assertEqual(r.status_code, 401, r.text)
        self.assertIn("重用", r.json()["error"]["detail"])

        # 旧 access 仍可用（access 过期不连带 refresh，反之吊销族只影响
        # refresh 族）——重登恢复
        r = client.post("/api/v1/auth/login",
                        json={"username": "alice",
                              "password": "password-123"})
        self.assertEqual(r.status_code, 200, r.text)
        headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

        # CSRF 双提交：无头 403
        r = client.post("/api/v1/auth/refresh")
        self.assertEqual(r.status_code, 403, r.text)

        # logout → refresh 与 access 全吊销
        out_headers = dict(headers)
        out_headers.update(self.csrf_headers())
        r = client.post("/api/v1/auth/logout", headers=out_headers)
        self.assertEqual(r.status_code, 204, r.text)
        r = client.get("/api/v1/account", headers=headers)
        self.assertEqual(r.status_code, 401, r.text)
        r = client.post("/api/v1/auth/refresh",
                        headers=self.csrf_headers())
        self.assertEqual(r.status_code, 401, r.text)


class TestE2EDataRights(E2ETestBase):
    """E2E-4：数据权利——consent 重确认、软删、撤销恢复。"""

    def test_consent_reconfirm_soft_delete_restore(self):
        client = self.make_client(llm=ScriptedLLM())
        self.register("alice", consent_version="1.2")
        headers = self.auth_headers("alice")

        # 政策升版（PRIVACY_POLICY_VERSION=1.2）→ 存量 1.1 用户失覆盖：
        # 注册路由已拒绝旧版本，用 repo 直改模拟存量用户
        repo.record_consent(repo.get_user_by_username("alice").id, "1.1")
        r = client.post("/api/v1/account/consent", headers=headers,
                        json={"version": "1.2"})
        self.assertEqual(r.status_code, 204, r.text)

        # 软删 → 即刻无法登录/访问
        r = client.post("/api/v1/account/delete", headers=headers,
                        json={"password": "password-123"})
        self.assertEqual(r.status_code, 204, r.text)
        r = client.post("/api/v1/auth/login",
                        json={"username": "alice",
                              "password": "password-123"})
        self.assertEqual(r.status_code, 401, r.text)

        # 宽限期内撤销删除 → 已认证已删用户唯一放行端点（原 access 仍有效）
        r = client.post("/api/v1/account/restore", headers=headers)
        self.assertEqual(r.status_code, 204, r.text)
        headers = self.auth_headers("alice")
        r = client.get("/api/v1/account", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        # 重登后新 refresh 族生效，续期恢复可用
        r = client.post("/api/v1/auth/refresh",
                        headers=self.csrf_headers())
        self.assertEqual(r.status_code, 200, r.text)

    def test_chat_blocked_until_consent_current(self):
        """R-35-01：对话会把健康信息发给外部 AI 供应商——同意必须覆盖

        当前政策版本。存量失覆盖用户登录可用（读类端点不阻断），
        POST /chat 一律 403；重新同意后恢复。"""
        client = self.make_client(llm=ScriptedLLM())
        self.register("alice")          # 注册即同意当前版本（1.2）
        headers = self.auth_headers("alice")
        # 模拟政策升版后的存量用户：直改库把同意降回 1.1
        repo.record_consent(repo.get_user_by_username("alice").id, "1.1")

        r = client.post("/api/v1/chat", headers=headers,
                        json={"text": "你好"})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(r.json()["error"]["code"], "forbidden")

        # 重新同意当前版本 → 对话放行（会话经 SSE 建链，此处只验门）
        r = client.post("/api/v1/account/consent", headers=headers,
                        json={"version": "1.2"})
        self.assertEqual(r.status_code, 204, r.text)
        with client.stream("POST", "/api/v1/chat", headers=headers,
                           json={"text": "你好"}) as s:
            self.assertEqual(s.status_code, 200, s.read().decode()[:200])


if __name__ == "__main__":
    unittest.main()
