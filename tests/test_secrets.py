"""上线门禁第 2 批（密钥管理）测试——kid/JWT_SECRETS/SecretStore/G-17/G-25。

依据 docs/上线门禁方案设计.md §3.3 验收清单：

- kid 签发 / 按 kid 验签；无 kid 存量令牌按 k1 回退通过（G-04）；
  未知 kid 拒绝（防回滚）；
- JWT_SECRETS 单独配置启动；仅配 JWT_SECRET 兼容为 kid=k1；
- 多 active / 坏 JSON / kid 重复 / 缺字段响亮失败（SecretConfigError），
  且错误消息不含 secret 值（G-15）；
- 轮换共存窗口：新签令牌用新 active kid，旧 kid 令牌仍可验签；
- rehash 时机：argon2 旧参数哈希登录校验成功后判定需 rehash；
- asdict / repr / 异常消息 / 日志四类路径不含 secret（G-17，直接对
  dataclasses.asdict(settings) 结果断言）；
- algorithms 显式白名单：拒绝非 HS256 令牌（G-22）；
- repository.update_password_hash：rehash 落库后新哈希可校验登录。

运行方式（在项目根目录）：
    python -m unittest tests.test_secrets -v
"""

import dataclasses
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import jwt as pyjwt  # noqa: E402

from api.config import ApiSettings, load_settings  # noqa: E402
from api.secrets import SecretConfigError, SecretStore  # noqa: E402
from api.security import (  # noqa: E402
    AuthError, _create_access_token, decode_access_token, hash_password,
    password_needs_rehash, verify_password,
)
from storage import repository as repo  # noqa: E402
from storage.engine import init_db  # noqa: E402

from _support import reset_engine  # noqa: E402

_S1 = "secret-alpha-not-for-production"
_S2 = "secret-beta-not-for-production"
_S3 = "secret-gamma-not-for-production"


def _settings_with(entries) -> ApiSettings:
    return ApiSettings(secrets=SecretStore(entries), cookie_secure=False)


class SecretTestBase(unittest.TestCase):
    """decode_access_token 依赖吊销检查（库内查询），用例需真实库。"""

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


# ---------------------------------------------------------------------------
# SecretStore：配置解析与校验（G-15）
# ---------------------------------------------------------------------------

class TestSecretStoreConfig(unittest.TestCase):
    def test_single_active_roundtrip(self):
        store = SecretStore.single(_S1)
        self.assertEqual(store.signing_key(), ("k1", _S1))
        self.assertEqual(store.verify_key("k1"), _S1)
        self.assertIsNone(store.verify_key("nope"))

    def test_multi_active_rejected_without_secret_in_message(self):
        with self.assertRaises(SecretConfigError) as ctx:
            SecretStore([{"kid": "k1", "secret": _S1, "active": True},
                         {"kid": "k2", "secret": _S2, "active": True}])
        msg = str(ctx.exception)
        self.assertIn("active", msg)
        for s in (_S1, _S2):
            self.assertNotIn(s, msg, "错误消息不得携带 secret（G-15）")

    def test_bad_json_rejected_via_from_env(self):
        with mock.patch.dict(os.environ, {"JWT_SECRETS": "{not-json"}):
            with self.assertRaises(SecretConfigError) as ctx:
                SecretStore.from_env()
        self.assertIn("JSON", str(ctx.exception))

    def test_dup_kid_and_missing_secret_rejected(self):
        with self.assertRaises(SecretConfigError) as ctx:
            SecretStore([{"kid": "k1", "secret": _S1, "active": True},
                         {"kid": "k1", "secret": _S2}])
        self.assertIn("重复", str(ctx.exception))
        with self.assertRaises(SecretConfigError) as ctx2:
            SecretStore([{"kid": "k1", "active": True}])
        self.assertIn("secret", str(ctx2.exception))
        self.assertNotIn(_S1, str(ctx2.exception))

    def test_active_must_be_bool_rejected_otherwise(self):
        """R-2D-01：active 必须是 JSON 布尔——"false"/1/"true" 等常见

        配置错误不得被 bool() 静默转成 True（轮换语义被破坏）；
        R-2D-06：错误消息只报类型、不回显 active 原值（防误填 secret 泄露）。"""
        for bad_active in ("false", "true", 1, 0, "yes"):
            with self.assertRaises(SecretConfigError) as ctx:
                # kid 特意不含数字：避免与数值型 bad_active 的 str 撞名
                SecretStore([{"kid": "primary", "secret": _S1,
                              "active": bad_active}])
            msg = str(ctx.exception)
            self.assertIn("active", msg)
            self.assertIn("布尔", msg)
            self.assertNotIn(_S1, msg, "错误消息不得携带 secret（G-15）")
            self.assertNotIn(str(bad_active), msg,
                             "R-2D-06：active 原值不落错误消息")

    def test_jwt_secrets_wins_when_both_env_set(self):
        """§3.1 优先级：JWT_SECRETS 与 JWT_SECRET 共存时后者被忽略。"""
        raw = json.dumps([{"kid": "k2", "secret": _S2, "active": True}])
        with mock.patch.dict(os.environ, {"JWT_SECRETS": raw,
                                          "JWT_SECRET": _S1}, clear=False):
            store = SecretStore.from_env()
        self.assertEqual(store.signing_key(), ("k2", _S2))

    def test_jwt_secrets_env_only_startup(self):
        raw = json.dumps([{"kid": "k2", "secret": _S2, "active": True},
                          {"kid": "k1", "secret": _S1}])
        with mock.patch.dict(os.environ, {"JWT_SECRETS": raw}, clear=False):
            for k in ("JWT_SECRET", "APP_ENV"):
                os.environ.pop(k, None)
            settings = load_settings()
        kid, secret = settings.secrets.signing_key()
        self.assertEqual((kid, secret), ("k2", _S2))

    def test_legacy_jwt_secret_env_compatible_as_k1(self):
        with mock.patch.dict(os.environ, {"JWT_SECRET": _S1}, clear=False):
            os.environ.pop("JWT_SECRETS", None)
            store = SecretStore.from_env()
        self.assertEqual(store.signing_key(), ("k1", _S1))


# ---------------------------------------------------------------------------
# kid 签发/验签（G-04/G-22）
# ---------------------------------------------------------------------------

class TestKidSignVerify(SecretTestBase):
    def test_sign_includes_active_kid_and_verify_by_kid(self):
        settings = _settings_with(
            [{"kid": "k1", "secret": _S1},
             {"kid": "k2", "secret": _S2, "active": True}])
        token, jti, _exp = _create_access_token(settings, user_id=7)
        self.assertEqual(pyjwt.get_unverified_header(token)["kid"], "k2")
        payload = decode_access_token(settings, token)
        self.assertEqual(payload["sub"], "7")
        self.assertEqual(payload["jti"], jti)

    def test_legacy_token_without_kid_verifies_as_k1(self):
        settings = _settings_with(
            [{"kid": "k1", "secret": _S1, "active": True},
             {"kid": "k2", "secret": _S2}])
        legacy = pyjwt.encode({"sub": "9", "jti": "legacy-jti",
                               "exp": 4_102_444_800, "iat": 1_760_000_000,
                               "typ": "access"}, _S1, algorithm="HS256")
        payload = decode_access_token(settings, legacy)
        self.assertEqual(payload["sub"], "9")

    def test_unknown_kid_rejected(self):
        settings = _settings_with(
            [{"kid": "k1", "secret": _S1, "active": True}])
        forged = pyjwt.encode({"sub": "9", "jti": "x",
                               "exp": 4_102_444_800, "iat": 1_760_000_000,
                               "typ": "access"}, _S3, algorithm="HS256",
                              headers={"kid": "evil"})
        with self.assertRaises(AuthError) as ctx:
            decode_access_token(settings, forged)
        self.assertIn("kid", str(ctx.exception))

    def test_rotation_window_new_sign_old_verify(self):
        """轮换共存：旧 kid 保留验签能力，新签令牌走新 active kid。"""
        settings = _settings_with(
            [{"kid": "k1", "secret": _S1},
             {"kid": "k2", "secret": _S2, "active": True}])
        old = pyjwt.encode({"sub": "5", "jti": "old-jti",
                            "exp": 4_102_444_800, "iat": 1_760_000_000,
                            "typ": "access"}, _S1, algorithm="HS256",
                           headers={"kid": "k1"})
        self.assertEqual(decode_access_token(settings, old)["jti"], "old-jti")
        new, _jti, _exp = _create_access_token(settings, user_id=5)
        self.assertEqual(pyjwt.get_unverified_header(new)["kid"], "k2")
        self.assertEqual(decode_access_token(settings, new)["sub"], "5")

    def test_algorithms_whitelist_rejects_non_hs256(self):
        settings = _settings_with(
            [{"kid": "k1", "secret": _S1, "active": True}])
        hs512 = pyjwt.encode({"sub": "9", "jti": "x",
                              "exp": 4_102_444_800, "iat": 1_760_000_000,
                              "typ": "access"}, _S1, algorithm="HS512",
                             headers={"kid": "k1"})
        with self.assertRaises(AuthError):
            decode_access_token(settings, hs512)


# ---------------------------------------------------------------------------
# G-17：asdict/repr/异常消息/日志路径不含 secret
# ---------------------------------------------------------------------------

class TestSecretNotLeaked(unittest.TestCase):
    def test_asdict_does_not_expand_secret_store(self):
        settings = _settings_with(
            [{"kid": "k1", "secret": _S1, "active": True}])
        d = dataclasses.asdict(settings)
        # asdict 对非 dataclass 字段走 deepcopy；SecretStore 覆写
        # __deepcopy__ 返回自身（R-2D-02 防线），身份保持且副本无 secret
        self.assertIs(d["secrets"], settings.secrets, "asdict 不复制副本")
        serialized = json.dumps(d, default=str, ensure_ascii=False)
        self.assertNotIn(_S1, serialized)
        self.assertIn("<redacted>", serialized)

    def test_repr_redacted(self):
        store = SecretStore.single(_S1)
        self.assertNotIn(_S1, repr(store))
        self.assertNotIn(_S1, repr(_settings_with(
            [{"kid": "k1", "secret": _S1, "active": True}])))

    def test_exception_message_no_secret(self):
        with self.assertRaises(SecretConfigError) as ctx:
            SecretStore([{"kid": "k1", "secret": _S1, "active": True},
                         {"kid": "k2", "secret": _S2, "active": True}])
        self.assertNotIn(_S1, str(ctx.exception))
        self.assertNotIn(_S2, str(ctx.exception))

    def test_log_line_simulation_no_secret(self):
        """日志调用点模拟：格式化 settings/store 进日志行，不脱敏不出。"""
        import logging
        settings = _settings_with(
            [{"kid": "k1", "secret": _S1, "active": True}])
        record = logging.LogRecord("t", logging.INFO, __file__, 0,
                                   "settings=%r store=%r", (settings,
                                                            settings.secrets),
                                   None)
        self.assertNotIn(_S1, record.getMessage())


# ---------------------------------------------------------------------------
# rehash 时机（§3.2/G-12 更正）
# ---------------------------------------------------------------------------

class TestRehashTiming(SecretTestBase):
    def test_weak_params_hash_flags_rehash_and_still_verifies(self):
        from argon2 import PasswordHasher
        weak = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1)
        old_hash = weak.hash("password-123")
        self.assertTrue(verify_password(old_hash, "password-123"))
        self.assertTrue(password_needs_rehash(old_hash),
                        "旧参数哈希应判定需要 rehash")
        fresh = hash_password("password-123")
        self.assertFalse(password_needs_rehash(fresh),
                         "当前参数哈希不应 rehash")

    def test_update_password_hash_persists(self):
        uid = repo.create_user("alice", password_hash=hash_password("old-pw"),
                               timezone="Asia/Shanghai")
        new_hash = hash_password("rotated-pw")
        repo.update_password_hash(uid, new_hash)
        dto = repo.get_user_by_username("alice")
        self.assertEqual(dto.password_hash, new_hash)
        self.assertTrue(verify_password(dto.password_hash, "rotated-pw"))
        self.assertFalse(verify_password(dto.password_hash, "old-pw"))

    def test_login_route_rehashes_weak_hash_end_to_end(self):
        """R-2D-03：G-12 验收路径——登录路由端到端 rehash 落库。"""
        from argon2 import PasswordHasher
        from fastapi.testclient import TestClient
        from agent.llm import ScriptedLLM
        from api.main import create_app
        weak = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1)
        old_hash = weak.hash("password-123")
        repo.create_user("alice", password_hash=old_hash,
                         timezone="Asia/Shanghai")
        # R-LLM-03：注入 ScriptedLLM，避免 .env 真 key 装配真实适配器
        client = TestClient(create_app(settings=_settings_with(
            [{"kid": "k1", "secret": _S1, "active": True}]),
            llm=ScriptedLLM()))
        ok = client.post("/api/v1/auth/login",
                         json={"username": "alice",
                               "password": "password-123"})
        self.assertEqual(ok.status_code, 200, ok.text)
        dto = repo.get_user_by_username("alice")
        self.assertNotEqual(dto.password_hash, old_hash,
                            "登录成功后应 rehash 落库（G-12）")
        self.assertTrue(verify_password(dto.password_hash, "password-123"),
                        "rehash 后同一口令仍可校验")
        # 失败路径不改哈希：错误口令登录 401，哈希原样
        before = dto.password_hash
        bad = client.post("/api/v1/auth/login",
                          json={"username": "alice", "password": "wrong"})
        self.assertEqual(bad.status_code, 401, bad.text)
        self.assertEqual(repo.get_user_by_username("alice").password_hash,
                         before)

    def test_corrupted_hash_login_401_not_500(self):
        """R-2D-05：损坏哈希按认证失败处理（401），不打 500、不改哈希。"""
        from fastapi.testclient import TestClient
        from agent.llm import ScriptedLLM
        from api.main import create_app
        repo.create_user("alice", password_hash="not-a-valid-argon2-hash",
                         timezone="Asia/Shanghai")
        # R-LLM-03：注入 ScriptedLLM，避免 .env 真 key 装配真实适配器
        client = TestClient(create_app(settings=_settings_with(
            [{"kid": "k1", "secret": _S1, "active": True}]),
            llm=ScriptedLLM()))
        r = client.post("/api/v1/auth/login",
                        json={"username": "alice", "password": "password-123"})
        self.assertEqual(r.status_code, 401, r.text)
        dto = repo.get_user_by_username("alice")
        self.assertEqual(dto.password_hash, "not-a-valid-argon2-hash")
        # 单元语义：损坏哈希 verify_password 返回 False（不抛）
        self.assertFalse(verify_password("not-a-valid-argon2-hash", "x"))


if __name__ == "__main__":
    unittest.main()
