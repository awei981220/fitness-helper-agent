"""上线门禁第 3 批（备份与恢复）测试——backup/restore_check/age/manifest/
BackupSettings/gitignore + 三 CLI（依据 docs/上线门禁方案设计.md §2.3/§4）。

覆盖（SQLite 侧全真实链路，加密经可注入假实现；age/pg_dump 真实端到端
用例按 G-10 门禁：工具缺失 skip，TEST_BACKUP_REQUIRED=1 时 fail）：

- SQLite 在线备份（含并发写入期间）产物可恢复且行数与 manifest 一致；
- integrity_check 对副本执行且失败即报错（无明文/产物残留）；
- G-03 行数核对：副本与源库不一致即失败（源库计数短重试 + 整副本
  重拷一轮后仍不符判截断）；篡改 manifest 行数
  /SHA-256/schema 版本的恢复均失败；
- :memory: 拒绝备份（G-20）；未配置公钥 fail-closed 无产物（G-22）；
  age CLI 缺失 fail（mock which）；
- BACKUP_DB_URL 含口令被拒（G-23）；repr/日志不含 identity（G-16）；
- 滚动清理只删窗口内产物、最新一份永不删、与备份互斥（G-26）；
- 备份新鲜度与 backup/restore_check CLI exit code 契约；
- age 公钥指纹确定性（bech32 失败回退 sha256 前缀）。

运行方式（在项目根目录）：
    python -m unittest tests.test_backup -v
"""

import contextlib
import importlib.util
import io
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.engine.url import make_url  # noqa: E402

import backup.core as core  # noqa: E402
from _support import reset_engine  # noqa: E402
from backup import (  # noqa: E402
    AgeNotFoundError, BackupConfigError, BackupError, BackupLockError,
    BackupSettings, RestoreError, cleanup_backups, run_backup,
    run_restore_check,
)
from backup.restore import replay_maintenance_and_verify  # noqa: E402
from maintenance import maintenance_file_lock  # noqa: E402
from storage import repository as repo  # noqa: E402
from storage.engine import EngineFactory, get_factory, init_db, session_scope  # noqa: E402
from storage.models import User  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 测试用假公钥/identity（非真实 secret，绝不与真实配置混用）
_FAKE_PUBKEY = "age1fakepublickeyforunittestonly000000000000000000000"
_FAKE_IDENTITY = "AGE-SECRET-KEY-FAKE-UNIT-TEST-IDENTITY-NOT-REAL"


def _fake_encrypt(plain_path: str, artifact_path: str, public_key: str) -> None:
    """假加密（测试注入）：拷贝即"密文"——验证链路而非密码学。"""
    shutil.copyfile(plain_path, artifact_path)


def _fake_decrypt(artifact_path: str, plain_path: str,
                  identities: tuple[str, ...]) -> None:
    if not identities:
        raise BackupError("no identity configured")
    shutil.copyfile(artifact_path, plain_path)


def _load_script(name: str):
    """按路径加载 scripts/ 下 CLI 模块（无包结构，importlib 显式加载）。"""
    spec = importlib.util.spec_from_file_location(
        f"script_{name}_under_test",
        os.path.join(_ROOT, "scripts", f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class BackupTestBase(unittest.TestCase):
    """每个用例独立临时目录 + 独立 SQLite 库（2 用户种子数据）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fitness-backup-test-")
        self.db_path = os.path.join(self.tmp, "fitness.db")
        self.backup_dir = os.path.join(self.tmp, "backups")
        self._old_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = f"sqlite:///{self.db_path}"
        reset_engine()
        init_db()
        self.factory = get_factory()
        repo.create_user("alice", password_hash="h_alice",
                         timezone="Asia/Shanghai")
        repo.create_user("bob", password_hash="h_bob",
                         timezone="Asia/Shanghai")
        self.settings = BackupSettings(
            backup_dir=self.backup_dir, keep_days=14,
            age_public_key=_FAKE_PUBKEY,
            age_identities=(_FAKE_IDENTITY,))

    def tearDown(self):
        reset_engine()
        if self._old_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = self._old_url
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_backup(self, **kwargs):
        kwargs.setdefault("_encrypt_file", _fake_encrypt)
        return run_backup(self.settings, factory=self.factory, **kwargs)


class TestSqliteBackup(BackupTestBase):
    def test_online_backup_artifact_manifest_complete(self):
        result = self._run_backup()
        self.assertTrue(result.artifact.endswith(".sqlite.age"))
        self.assertTrue(os.path.exists(result.artifact))
        self.assertTrue(os.path.exists(result.manifest))
        with open(result.manifest, encoding="utf-8") as f:
            m = json.load(f)
        for key in ("created_at_utc", "engine", "schema_version", "tables",
                    "artifact", "artifact_sha256", "age_fingerprint"):
            self.assertIn(key, m, f"manifest 缺字段 {key}")
        self.assertEqual(m["engine"], "sqlite")
        self.assertEqual(m["tables"].get("users"), 2)
        self.assertEqual(m["artifact_sha256"],
                         core._sha256_file(result.artifact))
        self.assertTrue(m["age_fingerprint"].startswith(("age-sha256:",
                                                         "sha256:")))
        # 目录内只允许 .age + manifest，明文临时件必须已清理（§2.3）
        names = os.listdir(self.backup_dir)
        self.assertEqual(sorted(names), sorted([
            os.path.basename(result.artifact),
            os.path.basename(result.manifest)]))

    def test_online_backup_during_concurrent_writes(self):
        """并发写入期间在线备份：产物可恢复且行数自洽（G-03 重试+重拷）。"""
        started = threading.Event()
        done = threading.Event()

        def writer():
            self.assertTrue(started.wait(10), "checkpoint 钩子未触发")
            for i in range(5):
                repo.create_user(f"writer-{i}",
                                 password_hash="h", timezone="UTC")
            done.set()

        t = threading.Thread(target=writer)
        t.start()
        try:
            result = self._run_backup(
                _hooks={"after_checkpoint": started.set})
        finally:
            self.assertTrue(done.wait(10), "写入线程未完成")
            t.join(10)
        with open(result.manifest, encoding="utf-8") as f:
            m = json.load(f)
        # 快照行数介于写入前（2）与写入后（7）之间，且恢复校验整体通过
        self.assertGreaterEqual(m["tables"].get("users"), 2)
        self.assertLessEqual(m["tables"].get("users"), 7)
        check = run_restore_check(self.settings,
                                  _decrypt_file=_fake_decrypt)
        self.assertTrue(check.ok, check.checks)
        final = core.count_tables_sqlite(self.db_path)
        self.assertEqual(final["users"], 7)

    def test_integrity_check_failure_aborts_without_residue(self):
        real_copy = core._sqlite_online_copy

        def tamper_copy(source, target):
            real_copy(source, target)
            with open(target, "wb") as f:
                f.write(b"not a database at all")

        with mock.patch.object(core, "_sqlite_online_copy", tamper_copy):
            with self.assertRaises(BackupError):
                self._run_backup()
        self.assertEqual(os.listdir(self.backup_dir), [],
                         "失败备份不得残留产物/明文")

    def test_g03_count_mismatch_treated_as_truncated(self):
        real_copy = core._sqlite_online_copy

        def truncate_users(source, target):
            real_copy(source, target)
            tgt = sqlite3.connect(target)
            try:
                tgt.execute("DELETE FROM users")
                tgt.commit()
            finally:
                tgt.close()

        with mock.patch.object(core, "_sqlite_online_copy", truncate_users):
            with self.assertRaisesRegex(BackupError, "G-03"):
                self._run_backup()
        self.assertEqual(os.listdir(self.backup_dir), [])

    def test_memory_sqlite_refused(self):
        mem = EngineFactory("sqlite:///:memory:")
        with self.assertRaisesRegex(BackupError, "G-20"):
            run_backup(self.settings, factory=mem,
                       _encrypt_file=_fake_encrypt)

    def test_missing_public_key_fails_closed_no_plaintext(self):
        settings = BackupSettings(backup_dir=self.backup_dir)
        with self.assertRaisesRegex(BackupConfigError, "G-22"):
            run_backup(settings, factory=self.factory,
                       _encrypt_file=_fake_encrypt)
        self.assertFalse(os.path.exists(self.backup_dir),
                         "fail-closed：公钥缺失时备份目录都不应创建")

    def test_missing_age_cli_fails_no_fallback(self):
        with mock.patch.object(core.shutil, "which", return_value=None):
            with self.assertRaises(AgeNotFoundError):
                run_backup(self.settings, factory=self.factory)
        self.assertEqual(os.listdir(self.backup_dir), [],
                         "age 缺失绝不回退明文（G-22）")

    def test_backup_lock_conflict_with_maintenance(self):
        """G-26：备份与维护同一把锁——持有期间备份必须冲突失败。"""
        with maintenance_file_lock():
            with self.assertRaises(BackupLockError):
                self._run_backup()


class TestRestoreCheck(BackupTestBase):
    def test_restore_success_three_layer_checks(self):
        self._run_backup()
        result = run_restore_check(self.settings,
                                   _decrypt_file=_fake_decrypt)
        self.assertTrue(result.ok, result.checks)
        names = [c[0] for c in result.checks]
        for expected in ("artifact_sha256", "integrity_check",
                         "schema_version", "table_counts",
                         "maintenance_replay"):
            self.assertIn(expected, names)

    def test_replay_purges_due_deleted_user(self):
        """G-08：恢复临时库重放维护——到期软删用户物理清除，
        未到期（宽限期内）软删用户必须保留。"""
        uid = repo.create_user("carol", password_hash="h_carol")
        repo.soft_delete_user(uid)
        with session_scope() as s:  # 回溯 deleted_at 到 31 天前（已到期）
            s.get(User, uid).deleted_at = (
                datetime.now(timezone.utc).replace(tzinfo=None)
                - timedelta(days=31))
        replay_maintenance_and_verify(self.factory)
        self.assertIsNone(repo.get_user(uid),
                          "到期软删用户重放后应被物理清除")
        uid2 = repo.create_user("dave", password_hash="h_dave")
        repo.soft_delete_user(uid2)  # deleted_at=现在，宽限期内
        replay_maintenance_and_verify(self.factory)
        self.assertIsNotNone(repo.get_user(uid2),
                             "未到期软删用户重放后必须保留")

    def test_restore_without_identity_fails_loud(self):
        """G-16：无 identity 恢复响亮失败，不做'跳过算绿'。"""
        self._run_backup()
        settings = BackupSettings(
            backup_dir=self.backup_dir,
            age_identities=())  # 无 identity
        with self.assertRaisesRegex(RestoreError, "G-16"):
            run_restore_check(settings, _decrypt_file=_fake_decrypt)

    def test_restore_tampered_artifact_sha_mismatch(self):
        result = self._run_backup()
        with open(result.artifact, "r+b") as f:
            f.seek(0)
            f.write(b"X")
        with self.assertRaisesRegex(RestoreError, "SHA-256"):
            run_restore_check(self.settings, _decrypt_file=_fake_decrypt)

    def test_restore_manifest_row_count_mismatch(self):
        result = self._run_backup()
        with open(result.manifest, encoding="utf-8") as f:
            m = json.load(f)
        m["tables"]["users"] = 999
        with open(result.manifest, "w", encoding="utf-8") as f:
            json.dump(m, f)
        with self.assertRaisesRegex(RestoreError, "行数"):
            run_restore_check(self.settings, _decrypt_file=_fake_decrypt)

    def test_restore_schema_version_mismatch(self):
        result = self._run_backup()
        with open(result.manifest, encoding="utf-8") as f:
            m = json.load(f)
        m["schema_version"] = "deadbeef0000"
        with open(result.manifest, "w", encoding="utf-8") as f:
            json.dump(m, f)
        with self.assertRaisesRegex(RestoreError, "schema 版本"):
            run_restore_check(self.settings, _decrypt_file=_fake_decrypt)

    def test_restore_temp_cleanup_on_failure(self):
        """G-07：失败路径临时产物 finally 清理。"""
        result = self._run_backup()
        with open(result.manifest, encoding="utf-8") as f:
            m = json.load(f)
        m["tables"]["users"] = 999
        with open(result.manifest, "w", encoding="utf-8") as f:
            json.dump(m, f)
        with self.assertRaises(RestoreError):
            run_restore_check(self.settings, _decrypt_file=_fake_decrypt)
        leftovers = [n for n in os.listdir(tempfile.gettempdir())
                     if n.startswith("fitness-restore-")]
        self.assertEqual(leftovers, [], "临时目录不得残留")

    def test_restore_no_artifact_fails(self):
        os.makedirs(self.backup_dir)
        with self.assertRaisesRegex(RestoreError, "无任何 .age"):
            run_restore_check(self.settings, _decrypt_file=_fake_decrypt)


class TestBackupSettings(unittest.TestCase):
    def test_db_url_with_password_rejected(self):
        """G-23：BACKUP_DB_URL 禁含口令——口令只经 PGPASSWORD 传递。"""
        with self.assertRaisesRegex(BackupConfigError, "G-23"):
            BackupSettings(db_url="postgresql+psycopg://maint:secret"
                                 "@localhost:5432/fitness")
        # 无口令 URL 合法
        s = BackupSettings(db_url="postgresql+psycopg://maint@"
                                  "localhost:5432/fitness")
        self.assertEqual(s.db_url,
                         "postgresql+psycopg://maint@localhost:5432/fitness")

    def test_repr_redacts_identities(self):
        s = BackupSettings(age_identities=("SECRET-IDENTITY-XYZ",))
        r = repr(s)
        self.assertNotIn("SECRET-IDENTITY-XYZ", r)
        self.assertIn("<redacted", r)

    def test_log_line_no_secret(self):
        s = BackupSettings(age_identities=("SECRET-IDENTITY-XYZ",),
                           db_url="postgresql+psycopg://maint@h/db")
        record = logging.LogRecord("t", logging.INFO, __file__, 0,
                                   "settings=%r", (s,), None)
        self.assertNotIn("SECRET-IDENTITY-XYZ", record.getMessage())

    def test_from_env_parsing(self):
        env = {"BACKUP_DIR": "/var/backups", "BACKUP_KEEP_DAYS": "30",
               "BACKUP_AGE_PUBLIC_KEY": "age1xxx",
               "BACKUP_AGE_IDENTITY": " id-a , id-b ",
               "BACKUP_DB_URL": "postgresql+psycopg://m@h/db"}
        with mock.patch.dict(os.environ, env, clear=False):
            for k in ("BACKUP_DIR", "BACKUP_KEEP_DAYS",
                      "BACKUP_AGE_PUBLIC_KEY", "BACKUP_AGE_IDENTITY",
                      "BACKUP_DB_URL"):
                os.environ.pop(k, None)
            with mock.patch.dict(os.environ, env):
                s = BackupSettings.from_env()
        self.assertEqual(s.backup_dir, "/var/backups")
        self.assertEqual(s.keep_days, 30)
        self.assertEqual(s.age_identities, ("id-a", "id-b"))

    def test_keep_days_validation(self):
        with self.assertRaises(BackupConfigError):
            BackupSettings(keep_days=0)

    def test_db_url_query_password_rejected(self):
        """R-3A-06：?password= 查询串同样被拒（口令只经 PGPASSWORD）。"""
        with self.assertRaisesRegex(BackupConfigError, "G-23"):
            BackupSettings(
                db_url="postgresql+psycopg://m@h/db?password=secret")
        s = BackupSettings(  # 无口令 query 合法（sslmode 等连接参数）
            db_url="postgresql+psycopg://m@h/db?sslmode=require")
        self.assertIn("sslmode=require", s.db_url)

    def test_vars_raises_slots(self):
        """R-3A-07：__slots__ 使 vars(settings) 抛 TypeError，
        杜绝通过 vars() 反射暴露 identity。"""
        with self.assertRaises(TypeError):
            vars(BackupSettings(age_identities=("SECRET-IDENTITY-XYZ",)))

    def test_repr_strips_query(self):
        """R-3A-06：repr/日志不携带 query 串（可能含敏感参数）。"""
        s = BackupSettings(
            db_url="postgresql+psycopg://m@h/db?sslmode=require")
        self.assertNotIn("sslmode", repr(s))


class TestAgeFingerprint(unittest.TestCase):
    def test_invalid_pubkey_falls_back_to_sha256(self):
        fp = core._age_fingerprint(_FAKE_PUBKEY)
        self.assertTrue(fp.startswith("sha256:"))
        self.assertEqual(len(fp), len("sha256:") + 64)
        self.assertEqual(fp, core._age_fingerprint(_FAKE_PUBKEY),
                         "同一公钥指纹必须确定")

    def test_fingerprint_never_contains_whole_key_material_marker(self):
        fp = core._age_fingerprint("age1qqqqqqqqqqqqqqqqqqqqqqqqqq")
        self.assertNotIn("AGE-SECRET", fp)  # 私钥标记绝不出现


class TestRollingCleanup(BackupTestBase):
    def _drop_artifact(self, name: str, age_days: float) -> str:
        os.makedirs(self.backup_dir, exist_ok=True)
        path = os.path.join(self.backup_dir, name)
        with open(path, "wb") as f:
            f.write(b"ciphertext")
        with open(path + ".manifest.json", "w", encoding="utf-8") as f:
            json.dump({"artifact": name}, f)
        ts = (datetime.now(timezone.utc)
              - timedelta(days=age_days)).timestamp()
        os.utime(path, (ts, ts))
        return path

    def test_cleanup_only_deletes_outside_window(self):
        old = self._drop_artifact("fitness-backup-old.sqlite.age", 20)
        fresh = self._drop_artifact("fitness-backup-new.sqlite.age", 1)
        result = cleanup_backups(self.settings)
        self.assertIn(os.path.basename(old), result.removed)
        self.assertIn(os.path.basename(fresh), result.kept)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(fresh))
        self.assertFalse(os.path.exists(old + ".manifest.json"),
                         "过期产物的 manifest sidecar 一并清理")

    def test_cleanup_never_deletes_newest(self):
        """最新一份永不删除（G-26：防误删当前备份）。"""
        only = self._drop_artifact("fitness-backup-only.sqlite.age", 30)
        result = cleanup_backups(self.settings)
        self.assertEqual(result.removed, [])
        self.assertTrue(os.path.exists(only))

    def test_cleanup_lock_conflict(self):
        self._drop_artifact("fitness-backup-a.sqlite.age", 1)
        with maintenance_file_lock():
            with self.assertRaises(BackupLockError):
                cleanup_backups(self.settings)

    def test_cleanup_with_explicit_factory(self):
        """R-3A-12：显式 factory 注入——按 factory 引擎选锁，正常清理。"""
        old = self._drop_artifact("fitness-backup-old.sqlite.age", 20)
        self._drop_artifact("fitness-backup-new.sqlite.age", 1)  # 最新保护
        result = cleanup_backups(self.settings, factory=self.factory)
        self.assertIn(os.path.basename(old), result.removed)
        self.assertFalse(os.path.exists(old))

    def test_cleanup_explicit_factory_lock_conflict(self):
        """R-3A-12：显式 SQLite factory 与文件锁互斥语义不变。"""
        self._drop_artifact("fitness-backup-a.sqlite.age", 1)
        with maintenance_file_lock():
            with self.assertRaises(BackupLockError):
                cleanup_backups(self.settings, factory=self.factory)


class TestStableCounts(unittest.TestCase):
    """R-3A-11：源库稳定计数——连续两次相同才采信，持续不稳定 fail-closed。"""

    def test_stable_counts_returns_on_repeat(self):
        with mock.patch.object(core, "count_tables_factory",
                               side_effect=[{"a": 1}, {"a": 1}]):
            self.assertEqual(core._stable_counts_factory(object()),
                             {"a": 1})

    def test_stable_counts_unstable_raises(self):
        """持续不稳定抛 BackupError，不记录中间态（G-03 fail-closed）。"""
        seq = [{"a": i} for i in range(3)]
        with mock.patch.object(core, "count_tables_factory",
                               side_effect=seq):
            with self.assertRaisesRegex(BackupError, "持续不稳定"):
                core._stable_counts_factory(object())


class TestCliContracts(BackupTestBase):
    def test_backup_cli_success_and_lock_conflict(self):
        mod = _load_script("backup")
        env = {"BACKUP_DIR": self.backup_dir,
               "BACKUP_AGE_PUBLIC_KEY": _FAKE_PUBKEY,
               "DATABASE_URL": os.environ["DATABASE_URL"]}
        with mock.patch.object(core, "_age_encrypt_file",
                               side_effect=_fake_encrypt), \
                mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("BACKUP_DB_URL", None)
            self.assertEqual(mod.main(), 0)
        # 锁冲突 → exit 2
        with maintenance_file_lock():
            with mock.patch.object(core, "_age_encrypt_file",
                                   side_effect=_fake_encrypt), \
                    mock.patch.dict(os.environ, env, clear=False):
                self.assertEqual(mod.main(), 2)

    def test_backup_cli_missing_pubkey_exit_1(self):
        mod = _load_script("backup")
        env = {"BACKUP_DIR": self.backup_dir,
               "DATABASE_URL": os.environ["DATABASE_URL"]}
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("BACKUP_AGE_PUBLIC_KEY", None)
            self.assertEqual(mod.main(), 1)

    def test_restore_check_cli_no_identity_exit_1(self):
        mod = _load_script("restore_check")
        self._run_backup()
        env = {"BACKUP_DIR": self.backup_dir}
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("BACKUP_AGE_IDENTITY", None)
            self.assertEqual(mod.main(), 1)

    def test_freshness_exit_codes(self):
        mod = _load_script("backup_freshness")
        env = {"BACKUP_DIR": self.backup_dir}
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("BACKUP_DIR", None)
            os.environ.update(env)
            # 无目录 → 1
            self.assertEqual(mod.main(), 1)
            os.makedirs(self.backup_dir)
            # 空目录 → 1
            self.assertEqual(mod.main(), 1)
            # 24 小时内有产物 → 0
            with open(os.path.join(self.backup_dir,
                                   "fitness-backup-x.age"), "wb") as f:
                f.write(b"data")
            self.assertEqual(mod.main(), 0)
            # 产物过期 → 1
            old = (datetime.now(timezone.utc)
                   - timedelta(hours=25)).timestamp()
            os.utime(os.path.join(self.backup_dir,
                                  "fitness-backup-x.age"), (old, old))
            self.assertEqual(mod.main(), 1)

    def test_freshness_bad_config_exit_1_json(self):
        """R-3A-09：配置异常输出结构化 JSON + exit 1，不 traceback。"""
        mod = _load_script("backup_freshness")
        with mock.patch.dict(os.environ, {"BACKUP_KEEP_DAYS": "0"},
                             clear=False):
            with mock.patch("sys.stdout", new=io.StringIO()) as buf:
                self.assertEqual(mod.main(), 1)
        self.assertEqual(json.loads(buf.getvalue())["exit_code"], 1)

    def test_restore_check_cli_bad_config_exit_1_json(self):
        """R-3A-09：restore_check 配置异常同样 JSON + exit 1。"""
        mod = _load_script("restore_check")
        with mock.patch.dict(os.environ, {"BACKUP_KEEP_DAYS": "0"},
                             clear=False):
            with mock.patch("sys.stdout", new=io.StringIO()) as buf:
                self.assertEqual(mod.main(), 1)
        self.assertEqual(json.loads(buf.getvalue())["exit_code"], 1)

    def test_restore_check_cli_log_appends_jsonl(self):
        """§6 恢复演练留痕：--log 追加 JSONL 运行台账（成功也记录）。"""
        self._run_backup()
        mod = _load_script("restore_check")
        log = os.path.join(self.tmp, "logs", "restore.jsonl")
        env = {"BACKUP_DIR": self.backup_dir,
               "BACKUP_AGE_IDENTITY": _FAKE_IDENTITY}
        with mock.patch("backup.restore._age_decrypt_file",
                        side_effect=_fake_decrypt), \
                mock.patch.dict(os.environ, env, clear=False):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(mod.main(["--log", log]), 0)
            # 再次运行追加第二行（不覆盖）
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(mod.main(["--log", log]), 0)
        with open(log, encoding="utf-8") as f:
            lines = f.readlines()
        self.assertEqual(len(lines), 2)
        record = json.loads(lines[0])
        self.assertEqual(record["exit_code"], 0)
        self.assertEqual(record["engine"], "sqlite")
        names = [c[0] for c in record["checks"]]
        self.assertIn("maintenance_replay", names)
        self.assertIn("ts_utc", record)

    def test_restore_check_cli_log_records_failure(self):
        """§6：演练失败同样留痕（exit 1 + error），台账可核对断点。"""
        self._run_backup()
        ages = [n for n in os.listdir(self.backup_dir)
                if n.endswith(".age")]
        self.assertEqual(len(ages), 1)
        with open(os.path.join(self.backup_dir, ages[0]), "r+b") as f:
            f.seek(0)
            f.write(b"X")  # 篡改密文 → SHA-256 校验失败
        mod = _load_script("restore_check")
        log = os.path.join(self.tmp, "restore.jsonl")
        with mock.patch.dict(os.environ,
                             {"BACKUP_DIR": self.backup_dir,
                              "BACKUP_AGE_IDENTITY": _FAKE_IDENTITY},
                             clear=False):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(mod.main(["--log", log]), 1)
        with open(log, encoding="utf-8") as f:
            record = json.loads(f.readline())
        self.assertEqual(record["exit_code"], 1)
        self.assertIn("SHA-256", record["error"])

    def test_restore_check_cli_unknown_arg_rejected(self):
        """R-4A-03：未知参数严格报错，不静默忽略。"""
        mod = _load_script("restore_check")
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                mod.main(["--logg", "/tmp/x.jsonl"])

    def test_restore_corrupt_manifest_fails_structured(self):
        """R-4A-03：manifest 损坏（非合法 JSON）转 RestoreError，
        CLI 输出结构化 JSON exit 1 而非 traceback。"""
        self._run_backup()
        ages = [n for n in os.listdir(self.backup_dir)
                if n.endswith(".age")]
        with open(os.path.join(self.backup_dir,
                               ages[0] + ".manifest.json"),
                  "w", encoding="utf-8") as f:
            f.write("{not-valid-json")
        with self.assertRaisesRegex(RestoreError, "损坏"):
            run_restore_check(self.settings, _decrypt_file=_fake_decrypt)
        mod = _load_script("restore_check")
        with mock.patch.dict(os.environ,
                             {"BACKUP_DIR": self.backup_dir,
                              "BACKUP_AGE_IDENTITY": _FAKE_IDENTITY},
                             clear=False):
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                self.assertEqual(mod.main(), 1)
        self.assertEqual(json.loads(buf.getvalue())["exit_code"], 1)


# ---------------------------------------------------------------------------
# 工具门禁（G-10）：工具缺失 skip；TEST_BACKUP_REQUIRED=1 时 fail 不算绿
# ---------------------------------------------------------------------------

REQUIRED = os.environ.get("TEST_BACKUP_REQUIRED", "").lower() in (
    "1", "true", "yes")


def _tool_gate(name: str, reason: str):
    """G-10 门禁装饰器：工具可用才跑；缺失时 REQUIRED 置位 → fail。"""
    def deco(fn):
        def wrapper(self, *a, **kw):
            if shutil.which(name):
                return fn(self, *a, **kw)
            if REQUIRED:
                self.fail(f"TEST_BACKUP_REQUIRED 已置位但 {name} 不可用："
                          f"{reason}")
            self.skipTest(f"{name} 不可用（{reason}），"
                          "置 TEST_BACKUP_REQUIRED=1 强制")
        return wrapper
    return deco


class TestToolGate(unittest.TestCase):
    def test_gate_fails_when_required_and_missing(self):
        mod = sys.modules[__name__]

        @_tool_gate("age", "测试探针")
        def _probe(self):
            return "ran"

        with mock.patch.object(shutil, "which", return_value=None), \
                mock.patch.object(mod, "REQUIRED", True):
            with self.assertRaises(AssertionError):
                _probe(self)

    def test_gate_skips_when_not_required(self):
        mod = sys.modules[__name__]

        @_tool_gate("age", "x")
        def _probe(self):
            return "ran"

        with mock.patch.object(shutil, "which", return_value=None), \
                mock.patch.object(mod, "REQUIRED", False):
            with self.assertRaises(unittest.SkipTest):
                _probe(self)

    def test_gate_runs_when_tool_available(self):
        @_tool_gate("age", "x")
        def _probe(self):
            return "ran"
        with mock.patch.object(shutil, "which", return_value="/usr/bin/age"):
            self.assertEqual(_probe(self), "ran")


# ---------------------------------------------------------------------------
# PG 端到端：真实 pg_dump/pg_restore（需 TEST_POSTGRES_URL + 客户端工具）
# ---------------------------------------------------------------------------

TEST_POSTGRES_URL = os.environ.get("TEST_POSTGRES_URL")
_PG_TOOLS = ("pg_dump", "pg_restore", "createdb", "dropdb")
_PG_READY = bool(TEST_POSTGRES_URL) and all(
    shutil.which(t) for t in _PG_TOOLS)


class TestPgBackupE2E(unittest.TestCase):
    """PG 备份/恢复端到端（§4.6：fitness_test 库，RLS 表数据完整）。

    需 TEST_POSTGRES_URL 指向 _test 库 + 本机 PostgreSQL 客户端工具；
    工具缺失 skip（本地开发），TEST_BACKUP_REQUIRED=1 时 fail（CI 门禁）。
    """

    def setUp(self):
        if not _PG_READY:
            if REQUIRED:
                self.fail("TEST_BACKUP_REQUIRED 已置位但 PG 备份链路不可用"
                          f"（URL 或工具缺失: {_PG_TOOLS}）")
            self.skipTest("PG 备份端到端需 TEST_POSTGRES_URL + 客户端工具")
        self.tmp = tempfile.mkdtemp(prefix="fitness-pgbackup-test-")
        self.backup_dir = os.path.join(self.tmp, "backups")
        self.factory = EngineFactory(TEST_POSTGRES_URL)
        # G-23：settings.db_url 禁含口令——剥除后连接凭 PGPASSWORD
        # 环境（libpq 自动读取，SQLAlchemy 与 pg_dump 子进程同口径）。
        # 注意 SQLAlchemy URL.set(password=None) 不会清除口令，须按
        # 字段重建（同 settings._display_url 口径）
        u = make_url(TEST_POSTGRES_URL)
        clean_url = (f"{u.drivername}://{u.username}@{u.host}"
                     f":{u.port}/{u.database}")
        self.settings = BackupSettings(
            backup_dir=self.backup_dir,
            age_public_key=_FAKE_PUBKEY,
            age_identities=(_FAKE_IDENTITY,),
            db_url=clean_url)
        self._old_pgpassword = os.environ.get("PGPASSWORD")
        os.environ["PGPASSWORD"] = make_url(TEST_POSTGRES_URL).password or ""

    def tearDown(self):
        if self._old_pgpassword is None:
            os.environ.pop("PGPASSWORD", None)
        else:
            os.environ["PGPASSWORD"] = self._old_pgpassword
        self.factory.dispose()
        shutil.rmtree(self.tmp, ignore_errors=True)

    @_tool_gate("pg_dump", "PG 备份")
    def test_pg_dump_backup_and_restore_e2e(self):
        result = run_backup(self.settings, factory=self.factory,
                            _encrypt_file=_fake_encrypt)
        self.assertEqual(result.engine, "postgresql")
        self.assertTrue(result.artifact.endswith(".dump.age"))
        with open(result.manifest, encoding="utf-8") as f:
            m = json.load(f)
        self.assertEqual(m["engine"], "postgresql")
        self.assertEqual(m["artifact_sha256"],
                         core._sha256_file(result.artifact))
        # G-27：--no-owner/--no-privileges 恢复路径（restore_check 内部统一）
        # R-3A-01：不传 factory——按 settings.db_url（BACKUP_DB_URL）
        # 自行构造维护角色 factory 并完成整链验证
        check = run_restore_check(self.settings,
                                  _decrypt_file=_fake_decrypt)
        self.assertTrue(check.ok, check.checks)
        names = [c[0] for c in check.checks]
        for expected in ("pg_restore_list", "pg_restore_tmpdb",
                         "schema_version", "table_counts",
                         "maintenance_replay"):
            self.assertIn(expected, names)


# ---------------------------------------------------------------------------
# 真实 age 端到端（R-3A-10）：age-keygen 生成 identity → 导出公钥 → 加密 →
# 多 identity 依次尝试解密 → 内容一致 + 指纹确定性（CI 门禁事项）
# ---------------------------------------------------------------------------


class TestRealAgeRoundtrip(unittest.TestCase):
    """R-3A-10：真实 age CLI 加解密闭环（不靠注入假实现）。"""

    def setUp(self):
        missing = [t for t in ("age", "age-keygen") if not shutil.which(t)]
        if missing:
            if REQUIRED:
                self.fail("TEST_BACKUP_REQUIRED 已置位但 age 工具缺失: "
                          f"{missing}")
            self.skipTest(f"age/age-keygen 不可用（{missing}）")
        self.tmp = tempfile.mkdtemp(prefix="fitness-age-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_real_age_roundtrip_multi_identity(self):
        ident1 = os.path.join(self.tmp, "id1.txt")
        ident2 = os.path.join(self.tmp, "id2.txt")
        for p in (ident1, ident2):
            subprocess.run(["age-keygen", "-o", p], check=True,
                           capture_output=True)
        with open(ident1, encoding="utf-8") as f:
            id1_text = f.read().strip()
        with open(ident2, encoding="utf-8") as f:
            id2_text = f.read().strip()
        pub1 = subprocess.run(["age-keygen", "-y", ident1], check=True,
                              capture_output=True,
                              text=True).stdout.strip()
        plain = os.path.join(self.tmp, "secret.txt")
        artifact = os.path.join(self.tmp, "secret.txt.age")
        payload = "hello fitness 健身".encode("utf-8")
        with open(plain, "wb") as f:
            f.write(payload)
        core._age_encrypt_file(plain, artifact, pub1)
        with open(artifact, "rb") as f:
            self.assertNotEqual(f.read(), payload, "产物必须是密文")
        out = os.path.join(self.tmp, "out.txt")
        # G-22：多 identity 依次尝试——id2 不匹配自动落到 id1
        core._age_decrypt_file(artifact, out, (id2_text, id1_text))
        with open(out, "rb") as f:
            self.assertEqual(f.read(), payload)
        fp = core._age_fingerprint(pub1)
        self.assertTrue(fp)
        self.assertEqual(fp, core._age_fingerprint(pub1),
                         "同一公钥指纹必须确定")


# ---------------------------------------------------------------------------
# R-3A-05：BYPASSRLS 非 owner 维护角色端到端（G-05 守卫的实际准入者）
# ---------------------------------------------------------------------------


class TestPgBackupBypassRlsE2E(unittest.TestCase):
    """BYPASSRLS 角色备份→恢复演练全链：RLS 表（messages）数据完整。

    以 TEST_POSTGRES_URL（superuser）建一次性 LOGIN BYPASSRLS CREATEDB
    角色；run_backup 直接传该角色 factory，run_restore_check 不传
    factory（走 R-3A-01 settings.db_url 路径）；PGPASSWORD 环境透传。
    """

    ROLE_PASSWORD = "bypass-role-test-pw"

    def setUp(self):
        if not _PG_READY:
            if REQUIRED:
                self.fail("TEST_BACKUP_REQUIRED 已置位但 PG 备份链路不可用"
                          f"（URL 或工具缺失: {_PG_TOOLS}）")
            self.skipTest("PG 备份端到端需 TEST_POSTGRES_URL + 客户端工具")
        self.tmp = tempfile.mkdtemp(prefix="fitness-pg-bypass-test-")
        self.backup_dir = os.path.join(self.tmp, "backups")
        self.role = f"fitness_bypass_{os.urandom(3).hex()}_test"
        self.admin = EngineFactory(TEST_POSTGRES_URL)
        self.url = make_url(TEST_POSTGRES_URL)
        db = self.url.database
        with self.admin.engine.begin() as c:
            c.execute(text(
                f"CREATE ROLE {self.role} LOGIN BYPASSRLS CREATEDB "
                f"PASSWORD '{self.ROLE_PASSWORD}'"))
            c.execute(text(f"GRANT CONNECT ON DATABASE {db} TO {self.role}"))
            c.execute(text(f"GRANT USAGE ON SCHEMA public TO {self.role}"))
            c.execute(text(
                f"GRANT SELECT ON ALL TABLES IN SCHEMA public "
                f"TO {self.role}"))
            # pg_dump 读序列现值（如 body_records_id_seq）——表 SELECT
            # 不含序列权限，缺此授权 dump 即失败
            c.execute(text(
                f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public "
                f"TO {self.role}"))
        host = f"{self.url.host}" \
            f"{':' + str(self.url.port) if self.url.port else ''}"
        self.bypass_url = (
            f"postgresql+psycopg://{self.role}:{self.ROLE_PASSWORD}"
            f"@{host}/{db}")
        self.factory = EngineFactory(self.bypass_url)
        self.settings = BackupSettings(
            backup_dir=self.backup_dir,
            age_public_key=_FAKE_PUBKEY,
            age_identities=(_FAKE_IDENTITY,),
            db_url=f"postgresql+psycopg://{self.role}@{host}/{db}")
        self._old_pgpassword = os.environ.get("PGPASSWORD")
        os.environ["PGPASSWORD"] = self.ROLE_PASSWORD

    def tearDown(self):
        if self._old_pgpassword is None:
            os.environ.pop("PGPASSWORD", None)
        else:
            os.environ["PGPASSWORD"] = self._old_pgpassword
        self.factory.dispose()
        with self.admin.engine.begin() as c:
            c.execute(text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE usename = :r"), {"r": self.role})
            # 回收 GRANT 权限（库/模式/表/序列）后再删角色，
            # 否则 DROP ROLE 因依赖对象失败（R-4A-04 实测暴露）
            c.execute(text(
                f"REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public "
                f"FROM {self.role}"))
            c.execute(text(
                f"REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public "
                f"FROM {self.role}"))
            c.execute(text(
                f"REVOKE ALL PRIVILEGES ON SCHEMA public "
                f"FROM {self.role}"))
            c.execute(text(
                f"REVOKE ALL ON DATABASE {self.url.database} "
                f"FROM {self.role}"))
            c.execute(text(f"DROP ROLE IF EXISTS {self.role}"))
            # 清理本轮种子数据——fitness_test 是共享持久库，不清理会
            # 逐轮累积并最终干扰其他用例的行数口径
            ids = [r[0] for r in c.execute(text(
                "SELECT id FROM users WHERE username LIKE :pat"),
                {"pat": f"rls\\_%\\_{self.role[-8:]}"})]
            if ids:
                c.execute(text(
                    "DELETE FROM messages WHERE user_id = ANY(:ids)"),
                    {"ids": ids})
                c.execute(text(
                    "DELETE FROM conversation_sessions "
                    "WHERE user_id = ANY(:ids)"), {"ids": ids})
                c.execute(text(
                    "DELETE FROM users WHERE id = ANY(:ids)"), {"ids": ids})
        self.admin.dispose()
        shutil.rmtree(self.tmp, ignore_errors=True)

    @_tool_gate("pg_dump", "PG BYPASSRLS 备份")
    def test_bypassrls_role_backup_and_restore_e2e(self):
        """G-05 实际准入者：非 owner 但 BYPASSRLS——备份含 RLS 表全量，
        恢复演练（含维护重放）全绿。"""
        # 种子数据以 superuser 写入（应用视角的全量）；用户名按本
        # 轮角色名派生——fitness_test 是共享持久库，写死用户名会与
        # 历史遗留行撞唯一约束（R-4A-04 实测暴露）
        tag = self.role[-8:]
        with self.admin.engine.connect() as c:
            before_msgs = c.execute(
                text("SELECT count(*) FROM messages")).scalar_one()
        uid1 = repo.create_user(f"rls_a_{tag}", password_hash="h",
                                factory=self.admin)
        uid2 = repo.create_user(f"rls_b_{tag}", password_hash="h",
                                factory=self.admin)
        for uid in (uid1, uid2):
            sid = repo.create_session(uid, factory=self.admin)
            repo.append_message(sid, uid, "user", "hi", factory=self.admin)
            repo.append_message(sid, uid, "assistant", "hello",
                                factory=self.admin)
        with self.admin.engine.connect() as c:
            expect_messages = c.execute(
                text("SELECT count(*) FROM messages")).scalar_one()
        self.assertEqual(expect_messages, before_msgs + 4)
        result = run_backup(self.settings, factory=self.factory,
                            _encrypt_file=_fake_encrypt)
        self.assertEqual(result.engine, "postgresql")
        # R-3A-01：不传 factory——settings.db_url 无口令（G-23），
        # 子进程凭 PGPASSWORD 连接
        check = run_restore_check(self.settings,
                                  _decrypt_file=_fake_decrypt)
        self.assertTrue(check.ok, check.checks)
        with open(result.manifest, encoding="utf-8") as f:
            m = json.load(f)
        self.assertEqual(m["tables"]["messages"], expect_messages,
                         "BYPASSRLS 备份必须完整捕获 RLS 表数据")


if __name__ == "__main__":
    unittest.main()
