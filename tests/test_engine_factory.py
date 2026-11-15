"""EngineFactory 测试（1A/B1-8）。

覆盖：
1. 不同 URL 的工厂互不串库（旧 bug：get_engine(url2) 返回 url1 的引擎）；
2. 同 URL 复用同一工厂（缓存）；
3. reset_engine（tests/_support.py）清空缓存并可重建；
4. 内存库（sqlite:// / :memory:）可建工厂（R-1A-02）；
5. repository 公开函数可注入 factory（R-1A-05）。

运行方式（在项目根目录）：
    python -m unittest tests.test_engine_factory -v
"""

import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # 支持单模块运行（R-1A-15）

from storage.engine import (
    EngineFactory, _ensure_sqlite_parent_dir, get_database_url, get_factory,
    init_db, session_scope,
)
from storage.models import Base, User
from _support import reset_engine


class EngineFactoryTestBase(unittest.TestCase):
    def setUp(self):
        self.tmps = []
        self._old_url = os.environ.get("DATABASE_URL")
        reset_engine()

    def tearDown(self):
        reset_engine()
        if self._old_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = self._old_url
        for t in self.tmps:
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(t + suffix)
                except OSError:
                    pass

    def new_url(self) -> str:
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        self.tmps.append(tmp.name)
        return f"sqlite:///{tmp.name}"


class TestFactoryIsolation(EngineFactoryTestBase):
    def test_different_urls_do_not_cross_contaminate(self):
        url1, url2 = self.new_url(), self.new_url()
        f1, f2 = get_factory(url1), get_factory(url2)
        self.assertIsNot(f1.engine, f2.engine)
        self.assertNotEqual(f1.engine.url, f2.engine.url)
        # 写操作互相隔离
        Base.metadata.create_all(f1.engine)
        insp2 = __import__("sqlalchemy").inspect(f2.engine)
        self.assertNotIn("users", insp2.get_table_names())

    def test_same_url_returns_cached_factory(self):
        url = self.new_url()
        self.assertIs(get_factory(url), get_factory(url))

    def test_concurrent_first_build_single_factory(self):
        url = self.new_url()
        results = []
        threads = [threading.Thread(
            target=lambda: results.append(get_factory(url)))
            for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertTrue(all(r is results[0] for r in results))

    def test_session_scope_with_explicit_factory(self):
        url = self.new_url()
        factory = EngineFactory(url)
        Base.metadata.create_all(factory.engine)
        with session_scope(factory=factory) as s:
            self.assertTrue(s.is_active)
        factory.dispose()


class TestMemorySqlite(EngineFactoryTestBase):
    """R-1A-02：内存库（sqlite:// / :memory:）不再因 pool 参数报错。"""

    def test_memory_factories_build_and_connect(self):
        for url in ("sqlite://", "sqlite:///:memory:"):
            factory = EngineFactory(url)
            Base.metadata.create_all(factory.engine)
            with session_scope(factory=factory) as s:
                s.add(User(username="m", password_hash="h"))
            with session_scope(factory=factory) as s:
                self.assertEqual(s.query(User).count(), 1)  # StaticPool 共享同一内存库
            factory.dispose()

    def test_memory_factory_is_not_file_sqlite(self):
        self.assertFalse(EngineFactory("sqlite://").is_file_sqlite())
        self.assertFalse(EngineFactory("sqlite:///:memory:").is_file_sqlite())
        self.assertTrue(EngineFactory(self.new_url()).is_file_sqlite())


class TestInitDbBootstrap(EngineFactoryTestBase):
    """1C/B1-6：fresh clone 启动体验（目录自动创建 + 生产配置校验）。"""

    def test_init_db_creates_missing_parent_dir(self):
        sub = os.path.join(tempfile.gettempdir(), "fitness_bootstrap_sub")
        db_path = os.path.join(sub, "fitness.db")
        self.addCleanup(self._rmtree_quiet, sub)
        engine = init_db(f"sqlite:///{db_path}")
        try:
            self.assertTrue(os.path.isdir(sub))
            inspector = __import__("sqlalchemy").inspect(engine)
            self.assertIn("users", inspector.get_table_names())
        finally:
            reset_engine()

    def test_ensure_parent_dir_skips_memory_and_postgres(self):
        """`:memory:`/无库名 SQLite 与 Postgres 不得尝试建目录（白盒 no-op）。"""
        for url in ("sqlite://", "sqlite:///:memory:",
                    "postgresql+psycopg://postgres:postgres@localhost:5432/fitness_test"):
            _ensure_sqlite_parent_dir(url)  # 不抛错即为通过

    def test_production_env_without_database_url_raises(self):
        old_env = os.environ.get("APP_ENV")
        old_url = os.environ.pop("DATABASE_URL", None)
        os.environ["APP_ENV"] = "production"
        try:
            with self.assertRaises(RuntimeError) as cm:
                get_database_url()
            self.assertIn("DATABASE_URL", str(cm.exception))
        finally:
            if old_env is None:
                os.environ.pop("APP_ENV", None)
            else:
                os.environ["APP_ENV"] = old_env
            if old_url is not None:
                os.environ["DATABASE_URL"] = old_url

    def test_production_env_with_database_url_ok(self):
        old_env = os.environ.get("APP_ENV")
        old_url = os.environ.get("DATABASE_URL")
        os.environ["APP_ENV"] = "Production "  # 大小写/空白不敏感
        os.environ["DATABASE_URL"] = "sqlite:///:memory:"
        try:
            self.assertEqual(get_database_url(), "sqlite:///:memory:")
        finally:
            if old_env is None:
                os.environ.pop("APP_ENV", None)
            else:
                os.environ["APP_ENV"] = old_env
            if old_url is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = old_url

    def _rmtree_quiet(self, path):
        import shutil
        shutil.rmtree(path, ignore_errors=True)


class TestRepositoryFactoryInjection(EngineFactoryTestBase):
    """R-1A-05：repository 公开函数可注入 factory，不经全局缓存。"""

    def test_repository_functions_accept_factory(self):
        from storage import repository as repo
        factory = EngineFactory(self.new_url())
        Base.metadata.create_all(factory.engine)
        uid = repo.create_user("alice", "h", factory=factory)
        self.assertEqual(len(repo.list_user_sessions(uid, factory=factory)), 0)
        sid = repo.create_session(uid, factory=factory)
        repo.append_message(sid, uid, "user", "hi", factory=factory)
        self.assertEqual(len(repo.list_messages(sid, uid, factory=factory)), 1)
        factory.dispose()

    def test_unique_conflict_retry_uses_injected_factory(self):
        """R-1A-14：唯一冲突重试必须写回注入的库，而非默认工厂。"""
        from datetime import date
        from sqlalchemy.exc import IntegrityError
        from storage import repository as repo
        from storage.models import Checkin
        factory = EngineFactory(self.new_url())
        Base.metadata.create_all(factory.engine)
        uid = repo.create_user("race", "h", factory=factory)
        d = date(2026, 11, 12)
        # 注入库中预置目标行（等价于并发对手已插入，主 UPDATE 才可能撞唯一约束）
        with session_scope(factory=factory) as s:
            s.add(Checkin(user_id=uid, checkin_date=d, workout_done=True,
                          diet_followed=True))
        original = IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))
        repo._retry_update_after_unique_conflict(
            Checkin, uid, "checkin_date", d, {"note": "retry"}, original,
            factory=factory)
        with session_scope(factory=factory) as s:
            self.assertEqual(s.query(Checkin).one().note, "retry")  # 写入发生在注入库
        factory.dispose()


if __name__ == "__main__":
    unittest.main()
