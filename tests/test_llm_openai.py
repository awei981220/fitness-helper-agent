"""③.5：OpenAICompatibleLLM 适配器单元测试（httpx MockTransport，
无真实网络）。覆盖：

- 成功路径：content 提取、reasoning_content 思考内容被忽略；
- 请求体契约：system 角色（MiniMax 等不接受 developer）、
  max_completion_tokens 新规范参数；
- 重试：429/5xx/网络错误按退避重试后成功；401/400 不重试；
- 超时/重试耗尽 → LLMUnavailableError；429 耗尽 →
  LLMRateLimitedError；
- 单日 token 预算（成本上限）：超限即 LLMBudgetExceededError
  且不发请求；
- 密钥脱敏：repr 不含完整 api_key；
- build_llm_from_env：AGENT_API_KEY 存在 → 真实适配器；
  缺省 → ScriptedLLM 兜底。

运行方式（在项目根目录）：
    python -m unittest tests.test_llm_openai -v
"""

import asyncio
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import httpx

from agent.llm import (
    LLMAuthenticationError, LLMBudgetExceededError, LLMError,
    LLMRateLimitedError, LLMUnavailableError, OpenAICompatibleLLM,
    ScriptedLLM, _strip_think, build_llm_from_env,
)


def _json_response(content: str, prompt_tokens: int = 10,
                   completion_tokens: int = 5) -> httpx.Response:
    return httpx.Response(200, json={
        "choices": [{"index": 0,
                     "message": {"role": "assistant", "content": content,
                                 "reasoning_content": "思考过程不应外露"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": prompt_tokens,
                  "completion_tokens": completion_tokens,
                  "total_tokens": prompt_tokens + completion_tokens},
    })


class OpenAICompatTest(unittest.TestCase):
    def make_llm(self, handler, **kwargs) -> OpenAICompatibleLLM:
        timeout = kwargs.pop("timeout_seconds", 1.0)
        retries = kwargs.pop("max_retries", 1)
        return OpenAICompatibleLLM(
            base_url="https://example.test/v1", model="m-test",
            api_key="sk-test-secret",
            client=httpx.AsyncClient(
                transport=httpx.MockTransport(handler), timeout=timeout),
            max_retries=retries, **kwargs)

    def complete(self, llm: OpenAICompatibleLLM):
        return asyncio.run(llm.complete(
            "system 提示词", [{"role": "user", "content": "你好"}],
            context={"facts": {}}))

    def test_context_serialized_into_system_prompt(self):
        # ⑤走查实证回归：真实适配器必须把 context（工具事实/计划
        # JSON/记忆）组装进 prompt，否则模型看不到材料只能空答
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            seen["messages"] = body["messages"]
            return _json_response("ok")

        llm = self.make_llm(handler)
        asyncio.run(llm.complete(
            "system 提示词", [{"role": "user", "content": "你好"}],
            context={"facts": {"bmi": 22.9},
                     "plan": {"weeks": [{"days": ["深蹲"]}]}}))
        system_msg = seen["messages"][0]
        self.assertEqual(system_msg["role"], "system")
        self.assertIn("【本轮事实材料", system_msg["content"])
        self.assertIn('"bmi": 22.9', system_msg["content"])
        self.assertIn("深蹲", system_msg["content"])
        # 对话轮次不被 context 污染
        self.assertEqual(len(seen["messages"]), 2)

    def test_context_absent_system_unchanged(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["system"] = json.loads(request.content)["messages"][0]
            return _json_response("ok")

        asyncio.run(self.make_llm(handler).complete(
            "纯 system", [{"role": "user", "content": "你好"}]))
        self.assertEqual(seen["system"]["content"], "纯 system")

    def test_success_extracts_content_ignores_reasoning(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            # 请求体契约：system 角色 + max_completion_tokens
            self.assertEqual(body["messages"][0]["role"], "system")
            self.assertNotIn("developer",
                             [m["role"] for m in body["messages"]])
            self.assertIn("max_completion_tokens", body)
            self.assertEqual(body["model"], "m-test")
            # 鉴权头
            self.assertEqual(
                request.headers["Authorization"], "Bearer sk-test-secret")
            return _json_response("  最终回答  ")

        out = self.complete(self.make_llm(handler))
        self.assertEqual(out, "最终回答")   # strip + 思考内容不外露

    def test_usage_exposed_as_last_usage(self):
        # R-35-14：供应商 usage 透存 last_usage，供编排层写入
        # DoneEvent.usage（staging 冒烟报告按此估算费用）
        llm = self.make_llm(lambda request: _json_response(
            "ok", prompt_tokens=321, completion_tokens=65))
        self.complete(llm)
        self.assertEqual(llm.last_usage, {
            "prompt_tokens": 321, "completion_tokens": 65,
            "total_tokens": 386})

    def test_retry_on_429_then_success(self):
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(429, json={"error": "rate limited"})
            return _json_response("ok")

        llm = self.make_llm(handler, max_retries=2)
        out = self.complete(llm)
        self.assertEqual(out, "ok")
        self.assertEqual(calls["n"], 2)

    def test_429_respects_retry_after_header(self):
        # R-LLM-06：429 响应的 Retry-After 头必须被解析并透传
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, json={"error": "slow down"},
                                headers={"Retry-After": "2"})

        with self.assertRaises(LLMRateLimitedError) as ctx:
            self.complete(self.make_llm(handler, max_retries=0))
        self.assertEqual(ctx.exception.retry_after, 2.0)

    def test_429_malformed_retry_after_falls_back(self):
        # 非法 Retry-After 头不应导致解析异常，retry_after=None
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, json={"error": "slow"},
                                headers={"Retry-After": "not-a-number"})

        with self.assertRaises(LLMRateLimitedError) as ctx:
            self.complete(self.make_llm(handler, max_retries=0))
        self.assertIsNone(ctx.exception.retry_after)

    def test_429_negative_retry_after_falls_back(self):
        # R-LLM-11：负值 Retry-After 回退 None，不得进入负值 sleep
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, json={"error": "slow"},
                                headers={"Retry-After": "-1"})

        with self.assertRaises(LLMRateLimitedError) as ctx:
            self.complete(self.make_llm(handler, max_retries=0))
        self.assertIsNone(ctx.exception.retry_after)

    def test_429_http_date_retry_after_parsed(self):
        # R-LLM-11：HTTP-date 格式 Retry-After 解析为剩余秒数
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime
        when = format_datetime(datetime.now(timezone.utc)
                               + timedelta(seconds=2))

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, json={"error": "slow"},
                                headers={"Retry-After": when})

        with self.assertRaises(LLMRateLimitedError) as ctx:
            self.complete(self.make_llm(handler, max_retries=0))
        self.assertIsNotNone(ctx.exception.retry_after)
        self.assertGreater(ctx.exception.retry_after, 0.0)
        self.assertLessEqual(ctx.exception.retry_after, 2.0)

    def test_non_dict_choice_raises_llm_error(self):
        # R-LLM-10：choices[0] 非 dict（如字符串）时 .get 抛
        # AttributeError，须类型化为 LLMError 而非原始异常
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "choices": ["not-a-dict"],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                          "total_tokens": 2},
            })

        with self.assertRaises(LLMError):
            self.complete(self.make_llm(handler, max_retries=1))

    def test_aclose_does_not_close_injected_client(self):
        # R-LLM-09：注入的 client 由注入方管，aclose 不得越权关闭
        injected = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda r: _json_response("ok")))
        llm = OpenAICompatibleLLM(
            base_url="https://example.test/v1", model="m",
            api_key="sk-test-secret", client=injected)
        asyncio.run(llm.aclose())
        self.assertFalse(injected.is_closed)
        asyncio.run(injected.aclose())   # 测试自己清理

    def test_lazy_client_created_and_owned(self):
        # R-LLM-09：未注入时惰性自建，aclose 后归 LLM 自己关闭
        llm = OpenAICompatibleLLM(
            base_url="https://example.test/v1", model="m",
            api_key="sk-test-secret", timeout_seconds=1.0)

        async def scenario():
            client = await llm._client_or_create()
            self.assertIs(client, await llm._client_or_create())
            await llm.aclose()
            self.assertTrue(client.is_closed)

        asyncio.run(scenario())

    def test_client_construction_error_maps_unavailable(self):
        # R-⑥1-03 连带：NO_PROXY 含 "[::1]" 时 AsyncClient 构造抛
        # InvalidURL（不是 HTTPError），必须映射为 LLMUnavailableError。
        llm = OpenAICompatibleLLM(
            base_url="https://example.test/v1", model="m",
            api_key="sk-test-secret", timeout_seconds=1.0)

        async def scenario():
            with mock.patch("agent.llm.httpx.AsyncClient",
                            side_effect=httpx.InvalidURL("Invalid port: ':1]'")):
                with self.assertRaises(LLMUnavailableError):
                    await llm._client_or_create()

        asyncio.run(scenario())
        self.assertIsNone(llm._client)

    def test_non_json_body_raises_llm_error(self):
        # R-LLM-06：200 但响应体非 JSON → LLMError（类型化），
        # 不抛 httpx 原始 json 异常
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>gateway page</html>")

        with self.assertRaises(LLMError):
            self.complete(self.make_llm(handler, max_retries=1))

    def test_legacy_max_tokens_uses_old_param_name(self):
        # R-LLM-06：legacy_max_tokens=True 时 payload 用旧参数名
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            seen.update(body)
            return _json_response("ok")

        self.complete(self.make_llm(handler, legacy_max_tokens=True))
        self.assertIn("max_tokens", seen)
        self.assertNotIn("max_completion_tokens", seen)

    def test_retry_on_5xx_then_success(self):
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] <= 2:
                return httpx.Response(503, text="boom")
            return _json_response("ok")

        out = self.complete(self.make_llm(handler, max_retries=2))
        self.assertEqual(out, "ok")
        self.assertEqual(calls["n"], 3)

    def test_401_no_retry_raises_auth_error(self):
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(401, json={"error": "unauthorized"})

        with self.assertRaises(LLMAuthenticationError):
            self.complete(self.make_llm(handler, max_retries=3))
        self.assertEqual(calls["n"], 1)   # 鉴权失败不重试

    def test_400_raises_llm_error_no_retry(self):
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(400, json={"error": "bad request"})

        with self.assertRaises(LLMError):
            self.complete(self.make_llm(handler, max_retries=3))
        self.assertEqual(calls["n"], 1)

    def test_timeout_exhausted_raises_unavailable(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("read timeout")

        with self.assertRaises(LLMUnavailableError):
            self.complete(self.make_llm(handler, max_retries=2))

    def test_429_exhausted_raises_rate_limited(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, json={"error": "slow down"})

        with self.assertRaises(LLMRateLimitedError):
            self.complete(self.make_llm(handler, max_retries=1))

    def test_daily_budget_blocks_and_counts_usage(self):
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return _json_response("ok", prompt_tokens=100,
                                  completion_tokens=50)

        llm = self.make_llm(handler, daily_token_budget=150)
        self.assertEqual(self.complete(llm), "ok")     # 100+50=150 恰好用尽
        with self.assertRaises(LLMBudgetExceededError):
            self.complete(llm)
        self.assertEqual(calls["n"], 1)           # 超限后不再发请求

    def test_daily_budget_resets_on_new_day(self):
        # R-LLM-02：跨日（UTC）预算计数归零，可再次调用
        from datetime import date as _date, timedelta as _td
        from datetime import datetime as _dt, timezone as _tz
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return _json_response("ok", prompt_tokens=100,
                                  completion_tokens=50)

        llm = self.make_llm(handler, daily_token_budget=150)
        self.assertEqual(self.complete(llm), "ok")
        with self.assertRaises(LLMBudgetExceededError):
            self.complete(llm)
        # 模拟跨日：把记账日拨回昨天，下一次调用应归零并重算
        llm._budget_day = _dt.now(_tz.utc).date() - _td(days=1)
        self.assertEqual(self.complete(llm), "ok")
        self.assertEqual(llm._tokens_today, 150)
        self.assertEqual(calls["n"], 2)

    def test_repr_redacts_api_key(self):
        llm = OpenAICompatibleLLM(
            base_url="https://example.test/v1", model="m",
            api_key="sk-full-secret-key-1234567890")
        r = repr(llm)
        self.assertNotIn("sk-full-secret-key-1234567890", r)
        self.assertIn("***", r)


class StripThinkTest(unittest.TestCase):
    def test_basic_block_removed(self):
        self.assertEqual(
            _strip_think("前<think>思考 123</think>后"), "前后")

    def test_multiple_blocks(self):
        self.assertEqual(
            _strip_think("<think>a</think>中<think>b</think>尾"), "中尾")

    def test_unclosed_block_drops_think_residue(self):
        self.assertEqual(_strip_think("答<think>没闭合"), "答")

    def test_no_think_passthrough(self):
        self.assertEqual(_strip_think("普通回答"), "普通回答")

    def test_think_numbers_do_not_leak(self):
        # 思考块内的无来源数字必须剥除（否则触发输出校验误伤）
        out = _strip_think("<think>数字 999 无来源</think>最终建议")
        self.assertNotIn("999", out)


class BuildLLMFromEnvTest(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in (
            "AGENT_API_KEY", "AGENT_BASE_URL", "AGENT_MODEL", "APP_ENV",
            "AGENT_LLM_REQUIRED")}

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_key_present_builds_real_adapter(self):
        # 隔离本机 .env（避免 load_dotenv 把真实 AGENT_API_KEY 读入）
        with mock.patch("dotenv.load_dotenv"):
            os.environ["AGENT_API_KEY"] = "sk-xyz"
            os.environ["AGENT_BASE_URL"] = "https://api.minimaxi.com/v1"
            os.environ["AGENT_MODEL"] = "MiniMax-M3"
            llm = build_llm_from_env()
        self.assertIsInstance(llm, OpenAICompatibleLLM)

    def test_key_absent_falls_back_to_scripted(self):
        with mock.patch("dotenv.load_dotenv"):
            os.environ.pop("AGENT_API_KEY", None)
            os.environ.pop("APP_ENV", None)
            os.environ.pop("AGENT_LLM_REQUIRED", None)
            llm = build_llm_from_env()
        self.assertIsInstance(llm, ScriptedLLM)

    def test_production_without_key_fails_closed(self):
        # R-LLM-01：生产环境缺 key 必须启动失败，绝不静默降级
        with mock.patch("dotenv.load_dotenv"):
            os.environ.pop("AGENT_API_KEY", None)
            os.environ["APP_ENV"] = "production"
            os.environ.pop("AGENT_LLM_REQUIRED", None)
            with self.assertRaises(RuntimeError):
                build_llm_from_env()

    def test_llm_required_without_key_fails_closed(self):
        # R-LLM-01：显式 AGENT_LLM_REQUIRED=1 同样 fail-closed
        with mock.patch("dotenv.load_dotenv"):
            os.environ.pop("AGENT_API_KEY", None)
            os.environ.pop("APP_ENV", None)
            os.environ["AGENT_LLM_REQUIRED"] = "1"
            with self.assertRaises(RuntimeError):
                build_llm_from_env()


if __name__ == "__main__":
    unittest.main()
