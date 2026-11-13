"""1A-PG：PostgreSQL 跨引擎与并发用例（整改方案 §9.1，B1-4/B1-9）。

覆盖：
1. B1-9 Postgres 迁移：空 schema upgrade head 建齐 9 表、alembic check 无漂移、
   downgrade base 回滚（仅对全新测试库，不涉及旧库数据）；
2. B1-4 Postgres 并发作废：多线程竞争同一记忆条目 → 恰好一个胜出，
   其余 ConflictError，无双有效、留痕链完整（Postgres 行锁路径）；
3. B1-1 Postgres 真并行首写：多连接同时"无行→插入"撞唯一约束 → 重试 UPDATE
   收敛为一行（真实并发连接，非 SQLite 串行化）。

说明：save_profile/create_plan 的并发唯一约束（is_current/active 各至多一行）
归 1B/B1-3（部分唯一索引 + 乐观锁），不在本批；该缺陷已实测确认并记入进展记录。

运行前提：环境变量 TEST_POSTGRES_URL 存在（见 tests/docker-compose.postgres.yml），
否则全部 skip 并明确标记"1A-PG pending（不得算绿）"。

运行方式（在项目根目录）：
    set TEST_POSTGRES_URL=postgresql+psycopg://postgres:postgres@localhost:5432/fitness_test
    .venv/Scripts/python.exe -m unittest tests.test_postgres -v
"""

import os
import sys
import threading
import unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import psycopg  # noqa: E402

from storage import repository as repo  # noqa: E402
from storage.engine import EngineFactory  # noqa: E402
from storage.errors import ConflictError  # noqa: E402

TEST_POSTGRES_URL = os.environ.get("TEST_POSTGRES_URL")

# psycopg 原生连接串不接受 SQLAlchemy 方言后缀（+psycopg），探测/重置时剥掉
PSYCOPG_URL = (TEST_POSTGRES_URL or "").replace(
    "postgresql+psycopg://", "postgresql://", 1)

PG_AVAILABLE = False
PG_SKIP_REASON = "1A-PG pending：未设置 TEST_POSTGRES_URL（不得算绿）"
if TEST_POSTGRES_URL:
    try:
        with psycopg.connect(PSYCOPG_URL, connect_timeout=3):
            pass
        PG_AVAILABLE = True
    except Exception as e:  # noqa: BLE001 —— 连接失败需报告真实原因
        PG_SKIP_REASON = f"1A-PG pending：TEST_POSTGRES_URL 连接失败：{e}"


def _reset_schema(url: str) -> None:
    """每个用例前重建 public schema，保证隔离（全新测试库，无旧数据）。"""
    with psycopg.connect(PSYCOPG_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA public CASCADE")
        c.execute("CREATE SCHEMA public")


@unittest.skipUnless(PG_AVAILABLE, PG_SKIP_REASON)
class PostgresTestBase(unittest.TestCase):
    """注入独立 EngineFactory（不经全局缓存），每个用例重置 schema。"""

    THREADS = 4

    def setUp(self):
        _reset_schema(TEST_POSTGRES_URL)
        self.factory = EngineFactory(TEST_POSTGRES_URL)
        # repository 用例依赖表结构（迁移用例除外，它们走 Alembic 建表）
        if not isinstance(self, TestPgMigration):
            from storage.models import Base
            Base.metadata.create_all(self.factory.engine)

    def tearDown(self):
        self.factory.dispose()

    def make_user(self, username="alice") -> int:
        return repo.create_user(username, password_hash="h",
                                factory=self.factory)

    def run_threads(self, fn):
        """并行执行 fn(i)，收集 (异常类型, 异常) 元组；返回按线程顺序的结果。"""
        results = [None] * self.THREADS

        def guard(i):
            try:
                fn(i)
            except Exception as e:  # noqa: BLE001 —— 测试需要收集一切异常
                results[i] = e

        threads = [threading.Thread(target=guard, args=(i,))
                   for i in range(self.THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return results


class TestPgMigration(PostgresTestBase):
    """B1-9：Postgres 迁移三路径（空 schema 建表 / 无漂移 / 回滚）。"""

    def _alembic_cfg(self):
        from alembic.config import Config
        ini = os.path.join(os.path.dirname(__file__), "..",
                           "storage", "migrations", "alembic.ini")
        cfg = Config(os.path.abspath(ini))
        cfg.set_main_option("script_location",
                            os.path.dirname(os.path.abspath(ini)))
        return cfg

    def _upgrade(self, revision="head"):
        from alembic import command
        command.upgrade(self._alembic_cfg(), revision)

    def _downgrade(self, revision):
        from alembic import command
        command.downgrade(self._alembic_cfg(), revision)

    def test_fresh_schema_upgrade_creates_all_tables(self):
        from sqlalchemy import create_engine, inspect
        old = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = TEST_POSTGRES_URL  # env.py 经 get_database_url 读取
        try:
            self._upgrade()
        finally:
            if old is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = old
        engine = create_engine(TEST_POSTGRES_URL)
        tables = set(inspect(engine).get_table_names())
        expected = {"users", "user_profiles", "body_records", "workout_plans",
                    "workout_logs", "checkins", "conversation_sessions",
                    "messages", "memory_entries", "alembic_version"}
        self.assertTrue(expected.issubset(tables), f"缺表: {expected - tables}")
        engine.dispose()

    def test_upgrade_then_check_no_drift(self):
        from alembic import command
        old = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = TEST_POSTGRES_URL
        try:
            self._upgrade()
            command.check(self._alembic_cfg())  # 无漂移则不抛异常
        finally:
            if old is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = old

    def test_downgrade_base_drops_tables(self):
        from sqlalchemy import create_engine, inspect
        old = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = TEST_POSTGRES_URL
        try:
            self._upgrade()
            self._downgrade("base")
        finally:
            if old is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = old
        engine = create_engine(TEST_POSTGRES_URL)
        self.assertNotIn("checkins", inspect(engine).get_table_names())
        engine.dispose()


class TestPgSupersedeRace(PostgresTestBase):
    """B1-4：Postgres 行锁下并发作废收敛——恰好一个胜出，无双有效、不断链。"""

    def test_concurrent_supersede_single_winner(self):
        uid = self.make_user()
        old_id = repo.add_memory_entry(uid, kind="fact", content="v1",
                                       factory=self.factory)

        results = self.run_threads(lambda i: repo.supersede_memory(
            uid, old_id, f"v2-by-{i}", factory=self.factory))
        winners = [i for i, e in enumerate(results) if e is None]
        conflicts = [e for e in results if isinstance(e, ConflictError)]
        self.assertEqual(len(winners), 1, "并发作废必须恰好一个胜出")
        self.assertEqual(len(conflicts), self.THREADS - 1,
                         "败者必须收到 ConflictError 而非其他异常")
        for e in results:
            if e is not None:
                self.assertIsInstance(e, ConflictError, f"非法异常: {e!r}")

        # 无双有效：活跃条目恰好是胜者的替代条目
        active = repo.list_memory_entries(uid, factory=self.factory)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["content"], f"v2-by-{winners[0]}")
        # 留痕链完整：旧条目指向胜者的新条目
        full = repo.list_memory_entries(uid, include_superseded=True,
                                        factory=self.factory)
        self.assertEqual(len(full), 2)
        old = [e for e in full if e["id"] == old_id][0]
        self.assertEqual(old["superseded_by"], active[0]["id"])
        # 失败者的新条目已随事务回滚，不产生孤儿
        self.assertEqual(len(full), 2, "不得存在第三条（回滚残留）条目")


class TestPgUpsertRace(PostgresTestBase):
    """B1-1/B1-9：真并行连接下首写撞唯一约束 → 重试收敛为一行。"""

    def test_concurrent_first_write_converges_to_one_row(self):
        uid = self.make_user()
        d = date(2026, 11, 12)
        results = self.run_threads(lambda i: repo.upsert_checkin(
            uid, d, workout_done=bool(i % 2), diet_followed=True,
            note=f"write-{i}", factory=self.factory))
        for e in results:
            self.assertIsNone(e, f"并发首写必须全部成功（重试收敛）: {e!r}")
        rows = repo.list_checkins(uid, factory=self.factory)
        self.assertEqual(len(rows), 1, "重复首写必须收敛为一行")
        valid = {f"write-{i}" for i in range(self.THREADS)}
        self.assertIn(rows[0]["note"], valid, "值必须来自某次合法写入")

    def test_body_record_concurrent_first_write(self):
        uid = self.make_user()
        d = date(2026, 11, 12)
        results = self.run_threads(lambda i: repo.upsert_body_record(
            uid, d, weight_kg=round(70.0 - i * 0.1, 1), factory=self.factory))
        for e in results:
            self.assertIsNone(e, f"并发首写必须全部成功: {e!r}")
        rows = repo.list_body_records(uid, factory=self.factory)
        self.assertEqual(len(rows), 1)
        self.assertTrue(any(abs(rows[0]["weight_kg"] - (70.0 - i * 0.1)) < 1e-6
                            for i in range(self.THREADS)))


if __name__ == "__main__":
    unittest.main()
