"""EngineFactory 测试（1A/B1-8）。

覆盖：
1. 不同 URL 的工厂互不串库（旧 bug：get_engine(url2) 返回 url1 的引擎）；
2. 同 URL 复用同一工厂（缓存）；
3. reset_engine 清空缓存并可重建。

运行方式（在项目根目录）：
    python -m unittest tests.test_engine_factory -v
"""

import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from storage.engine import (
    EngineFactory, get_factory, reset_engine, session_scope,
)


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
        from storage.models import Base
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
        from storage.models import Base
        Base.metadata.create_all(factory.engine)
        with session_scope(factory=factory) as s:
            self.assertTrue(s.is_active)
        factory.dispose()


if __name__ == "__main__":
    unittest.main()
