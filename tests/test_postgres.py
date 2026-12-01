"""1A-PG / 1B-PG：PostgreSQL 跨引擎、迁移与并发用例（整改方案 §9.1）。

覆盖：
1. B1-9 Postgres 迁移：空 schema upgrade head 建齐 9 表、alembic check 无漂移、
   downgrade base 回滚（仅对全新测试库，不涉及旧库数据）；
2. B1-4 Postgres 并发作废：多线程竞争同一记忆条目 → 恰好一个胜出，
   其余 ConflictError，无双有效、留痕链完整（Postgres 行锁路径）；
3. B1-1 Postgres 真并行首写：多连接同时"无行→插入"撞唯一约束 → 重试 UPDATE
   收敛为一行，且断言重试真实发生（R-1A-17：预热池 + Barrier 起跑）；
4. 多进程并发（§3 B1-9.5）：ProcessPoolExecutor + 模块级 worker，每进程独立
   engine，覆盖首写与作废两个面（R-1A-18）；
5. 1B/B1-3：脏数据旧库迁移清理（双 current/active + 乱 plan_version）、
   save_profile 乐观锁竞争（恰好一胜 / 行锁串行单调）、create_plan 唯一
   active 竞争（撞部分唯一索引恰好一胜 / 行锁串行单调）；
6. 1B/B1-11：同幂等键多线程/多进程并发写收敛为一行（新事务重查再更新）。

运行前提：环境变量 TEST_POSTGRES_URL 存在（见 tests/docker-compose.postgres.yml），
否则全部 skip 并明确标记"1A-PG pending（不得算绿）"；置 TEST_POSTGRES_REQUIRED=1
时不可用则直接 fail 而非 skip（R-1A-20，供 CI 门禁使用）。

运行方式（在项目根目录）：
    set TEST_POSTGRES_URL=postgresql+psycopg://postgres:postgres@localhost:5432/fitness_test
    .venv/Scripts/python.exe -m unittest tests.test_postgres -v

注意（R-1A-24）：多进程用例（TestPgMultiprocessRace / TestPgMultiprocessRace1B）
依赖 multiprocessing 命名管道，受限沙箱（只读/workspace-write）下会报
PermissionError [WinError 5]；审查会话需全权限运行才能得到本文件全绿
（其余用例不受限）。
"""

import os
import sys
import threading
import time
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import psycopg  # noqa: E402

from storage import repository as repo  # noqa: E402
from storage.engine import EngineFactory  # noqa: E402
from storage.errors import ConflictError  # noqa: E402
from storage.models import Base, Checkin  # noqa: E402
from sqlalchemy.engine.url import make_url  # noqa: E402

TEST_POSTGRES_URL = os.environ.get("TEST_POSTGRES_URL")

# psycopg 原生连接串不接受 SQLAlchemy 方言后缀（+psycopg），裸连时剥掉
PSYCOPG_URL = (TEST_POSTGRES_URL or "").replace(
    "postgresql+psycopg://", "postgresql://", 1)

# R-1A-20：置位时 PG 不可用必须 fail（CI 门禁），否则 skip（本地开发）
REQUIRED = os.environ.get("TEST_POSTGRES_REQUIRED", "").lower() in ("1", "true", "yes")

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
    """每个用例前重建 public schema，保证隔离（全新测试库，无旧数据）。

    安全防护（R-1A-19）：只允许操作库名以 "_test" 结尾的库，防止
    TEST_POSTGRES_URL 误配时清空正式库；多会话并行请使用各自 <name>_<pid> 库。
    """
    db = make_url(url).database or ""
    if not db.endswith("_test"):
        raise RuntimeError(f"拒绝操作非测试库（库名须以 _test 结尾）: {db!r}")
    with psycopg.connect(url.replace("postgresql+psycopg://", "postgresql://", 1),
                         autocommit=True) as c:
        c.execute("DROP SCHEMA public CASCADE")
        c.execute("CREATE SCHEMA public")


# ---------------------------------------------------------------------------
# 多进程 worker（§3 B1-9.5/R-1A-18）：模块级函数，每进程独立 engine
# ---------------------------------------------------------------------------

_worker_factory: EngineFactory | None = None


def _mp_init(url: str) -> None:
    """子进程初始化：各自建独立 EngineFactory（不经父进程全局缓存）。"""
    global _worker_factory
    _worker_factory = EngineFactory(url)


def _mp_upsert(args):
    """worker：并发首写打卡。返回 (pid, 重试次数, None 或 "异常类型: 信息")。"""
    i, uid = args
    with mock.patch.object(repo, "_retry_update_after_unique_conflict",
                           wraps=repo._retry_update_after_unique_conflict
                           ) as retry_spy:
        try:
            repo.upsert_checkin(uid, date.today(), True, True,
                                note=f"mp-{i}", factory=_worker_factory)
            return (os.getpid(), retry_spy.call_count, None)
        except Exception as e:  # noqa: BLE001 —— 跨进程回传错误描述
            return (os.getpid(), retry_spy.call_count,
                    f"{type(e).__name__}: {e}")


def _mp_supersede(args):
    """worker：并发作废同一记忆条目。返回 (pid, None 或 "异常类型: 信息")。"""
    i, uid, old_id = args
    # R-1A-25：先让全部 worker 起来再抢锁——否则任务可能在 Windows
    # spawn 期间被单进程串行执行，pids 断言偶发不足 2。
    time.sleep(0.5)
    try:
        repo.supersede_memory(uid, old_id, f"mp-v2-{i}",
                              factory=_worker_factory)
        return (os.getpid(), None)
    except Exception as e:  # noqa: BLE001
        return (os.getpid(), f"{type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# Alembic 助手（模块级）：迁移用例共用，经 env.py 读 DATABASE_URL
# ---------------------------------------------------------------------------

def _alembic_cfg():
    from alembic.config import Config
    ini = os.path.join(os.path.dirname(__file__), "..",
                       "storage", "migrations", "alembic.ini")
    cfg = Config(os.path.abspath(ini))
    cfg.set_main_option("script_location",
                        os.path.dirname(os.path.abspath(ini)))
    return cfg


def _run_with_db_url(action):
    """迁移用例临时把 DATABASE_URL 指向 PG，finally 恢复（防环境污染）。"""
    old = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = TEST_POSTGRES_URL
    try:
        action()
    finally:
        if old is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = old


def _mp_create_plan(args):
    """worker（1B/B1-3）：并发 create_plan。返回 (pid, 新计划 id 或 None, 错误)。"""
    i, uid = args
    try:
        new_id = repo.create_plan(uid, {"week": i}, factory=_worker_factory)
        return (os.getpid(), new_id, None)
    except Exception as e:  # noqa: BLE001 —— 跨进程回传错误描述
        return (os.getpid(), None, f"{type(e).__name__}: {e}")


def _mp_add_log_key(args):
    """worker（1B/B1-11）：同幂等键并发写日志。返回 (pid, log_id 或 None, 错误)。"""
    i, uid, key = args
    try:
        lid = repo.add_workout_log(
            uid, date.today(), "深蹲", sets=[{"reps": 5 + i}],
            note=f"mp-{i}", idempotency_key=key, factory=_worker_factory)
        return (os.getpid(), lid, None)
    except Exception as e:  # noqa: BLE001
        return (os.getpid(), None, f"{type(e).__name__}: {e}")


def _mp_save_profile(args):
    """worker（1B/B1-3，R-1B-02）：expected_version 竞争写档案。

    返回 (pid, None 或 "异常类型: 信息")。
    """
    i, uid = args
    try:
        repo.save_profile(uid, {"v": i}, expected_version=1,
                          factory=_worker_factory)
        return (os.getpid(), None)
    except Exception as e:  # noqa: BLE001 —— 跨进程回传错误描述
        return (os.getpid(), f"{type(e).__name__}: {e}")


@unittest.skipUnless(PG_AVAILABLE or REQUIRED, PG_SKIP_REASON)
class PostgresTestBase(unittest.TestCase):
    """注入独立 EngineFactory（不经全局缓存），每个用例重置 schema。"""

    THREADS = 4

    # 迁移用例（TestPgMigration/TestPg1BMigration）从空 schema 走 Alembic
    # 建表，禁止基类 create_all（新模型产物会让迁移 ADD COLUMN 撞重复列）
    ALEMBIC_MANAGED = False

    def setUp(self):
        if not PG_AVAILABLE:
            self.fail(f"TEST_POSTGRES_REQUIRED 已置位但 Postgres 不可用：{PG_SKIP_REASON}")
        _reset_schema(TEST_POSTGRES_URL)
        self.factory = EngineFactory(TEST_POSTGRES_URL)
        # repository 用例依赖表结构（迁移用例除外，它们走 Alembic 建表）
        if not self.ALEMBIC_MANAGED:
            Base.metadata.create_all(self.factory.engine)
            # R-1A-17/23：预热 THREADS 条热连接。必须"同时持有再统一 close"——
            # 顺序 connect().close() 不会积连接（实测池中仅 0~1 条），其余线程
            # 在竞争窗口内现建连、起跑落后，SQL 层仍串行。
            conns = [self.factory.engine.connect()
                     for _ in range(self.THREADS)]
            for c in conns:
                c.close()
            # 池深度自检：预热必须真实达成 THREADS 条热连接
            self.assertGreaterEqual(
                self.factory.engine.pool.checkedin(), self.THREADS,
                "预热未达成 THREADS 条热连接（池深度自检失败）")

    def tearDown(self):
        if PG_AVAILABLE:
            self.factory.dispose()

    def make_user(self, username="alice") -> int:
        return repo.create_user(username, password_hash="h",
                                factory=self.factory)

    def run_threads(self, fn):
        """Barrier 起跑（R-1A-17）并行执行 fn(i)，收集异常；任何异常即测试失败。"""
        results = [None] * self.THREADS
        barrier = threading.Barrier(self.THREADS)

        def guard(i):
            try:
                barrier.wait(timeout=10)
                fn(i)
            except Exception as e:  # noqa: BLE001 —— 测试需要收集一切异常
                results[i] = e

        threads = [threading.Thread(target=guard, args=(i,))
                   for i in range(self.THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for e in results:
            self.assertIsNone(e, f"并发执行出现异常: {e!r}")


class TestPgMigration(PostgresTestBase):
    """B1-9：Postgres 迁移三路径（空 schema 建表 / 无漂移 / 回滚）。"""

    ALEMBIC_MANAGED = True

    def _upgrade(self, revision="head"):
        from alembic import command
        command.upgrade(_alembic_cfg(), revision)

    def _downgrade(self, revision):
        from alembic import command
        command.downgrade(_alembic_cfg(), revision)

    def test_fresh_schema_upgrade_creates_all_tables(self):
        from sqlalchemy import create_engine, inspect
        _run_with_db_url(lambda: self._upgrade())
        engine = create_engine(TEST_POSTGRES_URL)
        tables = set(inspect(engine).get_table_names())
        expected = {"users", "user_profiles", "body_records", "workout_plans",
                    "workout_logs", "checkins", "conversation_sessions",
                    "messages", "memory_entries", "exercises",
                    "alembic_version"}
        self.assertTrue(expected.issubset(tables), f"缺表: {expected - tables}")
        engine.dispose()

    def test_upgrade_then_check_no_drift(self):
        from alembic import command
        _run_with_db_url(lambda: (self._upgrade(),
                                  command.check(_alembic_cfg())))

    def test_downgrade_base_drops_all_business_tables(self):
        """R-1A-22：回滚须删全部 9 张业务表，alembic_version 保留。"""
        from sqlalchemy import create_engine, inspect
        def action():
            self._upgrade()
            self._downgrade("base")
        _run_with_db_url(action)
        engine = create_engine(TEST_POSTGRES_URL)
        tables = set(inspect(engine).get_table_names())
        self.assertEqual(tables, {"alembic_version"},
                         f"downgrade 后应仅剩 alembic_version，实际: {tables}")
        engine.dispose()


class TestPgSupersedeRace(PostgresTestBase):
    """B1-4：Postgres 行锁下并发作废收敛——恰好一个胜出，无双有效、不断链。"""

    def test_concurrent_supersede_single_winner(self):
        uid = self.make_user()
        old_id = repo.add_memory_entry(uid, kind="fact", content="v1",
                                       factory=self.factory)

        errors = [None] * self.THREADS
        barrier = threading.Barrier(self.THREADS)

        def attempt(i):
            try:
                barrier.wait(timeout=10)
                repo.supersede_memory(uid, old_id, f"v2-by-{i}",
                                      factory=self.factory)
            except Exception as e:  # noqa: BLE001
                errors[i] = e

        threads = [threading.Thread(target=attempt, args=(i,))
                   for i in range(self.THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        winners = [i for i, e in enumerate(errors) if e is None]
        conflicts = [e for e in errors if isinstance(e, ConflictError)]
        self.assertEqual(len(winners), 1, "并发作废必须恰好一个胜出")
        self.assertEqual(len(conflicts), self.THREADS - 1,
                         "败者必须收到 ConflictError 而非其他异常")
        for e in errors:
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
        """R-1A-17：确定性触发"撞唯一约束→重试"。

        占用者会话先插入首写但不提交；竞争者首写的 INSERT 撞未提交行阻塞，
        占用者提交后竞争者全部落入 IntegrityError → 重试 UPDATE 收敛一行。
        朴素实现（不重试）会直接上抛 IntegrityError 使本用例失败。
        """
        uid = self.make_user()
        d = date.today()
        blocker = self.factory.sessionmaker()  # 占用者：持有未提交的首写
        blocker.add(Checkin(user_id=uid, checkin_date=d, workout_done=True,
                            diet_followed=True))
        blocker.flush()
        try:
            with mock.patch.object(
                    repo, "_retry_update_after_unique_conflict",
                    wraps=repo._retry_update_after_unique_conflict) as retry_spy:
                results = [None] * self.THREADS
                barrier = threading.Barrier(self.THREADS)

                def attempt(i):
                    try:
                        barrier.wait(timeout=10)
                        repo.upsert_checkin(uid, d, workout_done=bool(i % 2),
                                            diet_followed=True,
                                            note=f"write-{i}",
                                            factory=self.factory)
                    except Exception as e:  # noqa: BLE001
                        results[i] = e

                threads = [threading.Thread(target=attempt, args=(i,))
                           for i in range(self.THREADS)]
                for t in threads:
                    t.start()
                time.sleep(0.5)  # 等竞争者全部撞上未提交行
                blocker.commit()
                for t in threads:
                    t.join()
            self.assertEqual([e for e in results if e], [],
                             f"并发首写必须全部成功（重试收敛）: {results}")
            self.assertGreaterEqual(
                retry_spy.call_count, 1,
                "必须真实触发唯一冲突重试（确定性持锁竞争）")
        finally:
            blocker.close()
        rows = repo.list_checkins(uid, factory=self.factory)
        self.assertEqual(len(rows), 1, "重复首写必须收敛为一行")
        valid = {f"write-{i}" for i in range(self.THREADS)}
        self.assertIn(rows[0]["note"], valid, "值必须来自某次合法写入")

    def test_body_record_concurrent_first_write(self):
        uid = self.make_user()
        d = date.today()
        self.run_threads(lambda i: repo.upsert_body_record(
            uid, d, weight_kg=round(70.0 - i * 0.1, 1), factory=self.factory))
        rows = repo.list_body_records(uid, factory=self.factory)
        self.assertEqual(len(rows), 1)
        self.assertTrue(any(abs(rows[0]["weight_kg"] - (70.0 - i * 0.1)) < 1e-6
                            for i in range(self.THREADS)))


class TestPgMultiprocessRace(PostgresTestBase):
    """R-1A-18/§3 B1-9.5：多进程 + 每进程独立 engine 的真实竞争。"""

    def test_mp_first_write_converges_to_one_row(self):
        from concurrent.futures import ProcessPoolExecutor
        uid = self.make_user()
        d = date.today()
        # 确定性竞争（R-1A-25）：父进程占用者先插入未提交首写，子进程 INSERT 全部
        # 阻塞；提交后落入唯一冲突重试——重试计数断言因此确定而非概率性
        blocker = self.factory.sessionmaker()
        blocker.add(Checkin(user_id=uid, checkin_date=d, workout_done=True,
                            diet_followed=True))
        blocker.flush()
        try:
            with ProcessPoolExecutor(max_workers=self.THREADS,
                                     initializer=_mp_init,
                                     initargs=(TEST_POSTGRES_URL,)) as ex:
                futures = [ex.submit(_mp_upsert, (i, uid))
                           for i in range(self.THREADS)]
                time.sleep(2.5)  # 等子进程全部撞上未提交行
                blocker.commit()
                results = [f.result() for f in futures]
        finally:
            blocker.close()
        pids = {r[0] for r in results}
        retries = sum(r[1] for r in results)
        errors = [r[2] for r in results if r[2]]
        self.assertGreaterEqual(len(pids), 2,  # R-1A-25：进程多样性防退化
                                f"多进程用例必须真实多进程: {results}")
        self.assertEqual(errors, [], f"多进程首写必须全部成功: {results}")
        self.assertGreaterEqual(retries, 1,  # R-1A-25：重试路径确实发生
                                "多进程首写必须真实触发唯一冲突重试")
        rows = repo.list_checkins(uid, factory=self.factory)
        self.assertEqual(len(rows), 1, "多进程首写必须收敛为一行")
        self.assertIn(rows[0]["note"],
                      {f"mp-{i}" for i in range(self.THREADS)})

    def test_mp_supersede_single_winner(self):
        from concurrent.futures import ProcessPoolExecutor
        uid = self.make_user()
        old_id = repo.add_memory_entry(uid, kind="fact", content="v1",
                                       factory=self.factory)
        with ProcessPoolExecutor(max_workers=self.THREADS,
                                 initializer=_mp_init,
                                 initargs=(TEST_POSTGRES_URL,)) as ex:
            results = list(ex.map(
                _mp_supersede, [(i, uid, old_id) for i in range(self.THREADS)]))
        pids = {r[0] for r in results}
        self.assertGreaterEqual(len(pids), 2,  # R-1A-25：进程多样性防退化
                                f"多进程用例必须真实多进程: {results}")
        winners = [r for r in results if r[1] is None]
        conflicts = [r for r in results
                     if r[1] and r[1].startswith("ConflictError")]
        self.assertEqual(len(winners), 1, f"多进程作废必须恰好一个胜出: {results}")
        self.assertEqual(len(conflicts), self.THREADS - 1)
        active = repo.list_memory_entries(uid, factory=self.factory)
        self.assertEqual(len(active), 1)  # 无双有效
        full = repo.list_memory_entries(uid, include_superseded=True,
                                        factory=self.factory)
        self.assertEqual(len(full), 2)    # 留痕完整、无回滚孤儿


class TestPg1BMigration(PostgresTestBase):
    """1B/B1-3：Postgres 脏数据旧库迁移（双 current/active + 乱 plan_version）。

    与 SQLite 侧 tests/test_migrations.py::Test1BDataCleanup 成对，
    重点验证方言分支（布尔谓词 IS TRUE / = 1）与部分唯一索引在 PG 生效。
    ALEMBIC_MANAGED 置位使基类豁免 create_all（迁移用例须从空 schema 走
    Alembic 建表，create_all 的新模型产物会让迁移 ADD COLUMN 撞重复列）。
    """

    ALEMBIC_MANAGED = True

    def _seed_dirty(self):
        """baseline 建旧结构 + 脏数据（psycopg 裸连，不经 SQLAlchemy）。"""
        from alembic import command
        # alembic 经 env.py 读 DATABASE_URL，须包 _run_with_db_url
        _run_with_db_url(
            lambda: command.upgrade(_alembic_cfg(), "4d821b2af0c9"))
        with psycopg.connect(PSYCOPG_URL, autocommit=True) as c:
            c.execute("INSERT INTO users (id, username, password_hash,"
                      " created_at) VALUES (1, 'u1', 'h',"
                      " '2026-11-12 00:00:00'), (2, 'u2', 'h',"
                      " '2026-11-12 00:00:00')")
            for i, sv in [(1, 5), (2, 2), (3, 9)]:
                c.execute("INSERT INTO user_profiles (user_id, profile_json,"
                          " schema_version, is_current, created_at)"
                          " VALUES (1, %s, %s, TRUE, '2026-11-12 00:00:00')",
                          (f'{{"v":{i}}}', sv))
            c.execute("INSERT INTO user_profiles (user_id, profile_json,"
                      " schema_version, is_current, created_at)"
                      " VALUES (2, '{}', 1, TRUE, '2026-11-12 00:00:00')")
            c.execute("INSERT INTO workout_plans (user_id, plan_json,"
                      " plan_version, status, created_at) VALUES"
                      " (1, '{}', 7, 'active', '2026-11-12 00:00:00'),"
                      " (1, '{}', 3, 'archived', '2026-11-12 00:00:00'),"
                      " (1, '{}', 5, 'active', '2026-11-12 00:00:00'),"
                      " (2, '{}', 4, 'archived', '2026-11-12 00:00:00')")

    def test_dirty_db_dedup_renumber_and_partial_unique(self):
        self._seed_dirty()
        from alembic import command
        _run_with_db_url(lambda: command.upgrade(_alembic_cfg(), "head"))
        with psycopg.connect(PSYCOPG_URL) as c:
            profs = c.execute("SELECT id, user_id, schema_version, is_current"
                              " FROM user_profiles ORDER BY id").fetchall()
            plans = c.execute("SELECT id, user_id, plan_version, status"
                              " FROM workout_plans ORDER BY id").fetchall()
            # 部分唯一索引真实生效
            with self.assertRaises(psycopg.errors.UniqueViolation):
                c.execute("INSERT INTO user_profiles (user_id, profile_json,"
                          " schema_version, is_current, created_at)"
                          " VALUES (2, '{}', 2, TRUE, '2026-11-12 00:00:00')")
                c.commit()
            c.rollback()
            with self.assertRaises(psycopg.errors.UniqueViolation):
                c.execute("INSERT INTO workout_plans (user_id, plan_json,"
                          " plan_version, status, schema_version, created_at)"
                          " VALUES (1, '{}', 1, 'active', 1,"
                          " '2026-11-12 00:00:00')")
                c.commit()
            c.rollback()
        currents_u1 = [p for p in profs if p[1] == 1 and p[3]]
        self.assertEqual(len(currents_u1), 1)
        self.assertEqual((currents_u1[0][0], currents_u1[0][2]), (3, 9),
                         "id 最大者保留 current，schema_version 不动")
        active_u1 = [p for p in plans if p[1] == 1 and p[3] == "active"]
        self.assertEqual(active_u1, [(3, 1, 3, "active")],
                         "id 最大者保留 active，plan_version 重排 1..N")
        self.assertEqual([p[2] for p in plans if p[1] == 1], [1, 2, 3])
        self.assertEqual([p[2] for p in plans if p[1] == 2], [1])

    def test_1b_downgrade_restores_shape(self):
        """2A 后 head 的前一版不再是 1B：回滚须直达 baseline 且 1B/2A
        对象（幂等键列、唯一索引、messages.user_id、exercises 表）均撤销。"""
        from alembic import command
        def action():
            command.upgrade(_alembic_cfg(), "head")
            command.downgrade(_alembic_cfg(), "4d821b2af0c9")
        _run_with_db_url(action)
        from sqlalchemy import create_engine, inspect
        engine = create_engine(TEST_POSTGRES_URL)
        insp = inspect(engine)
        cols = [c["name"] for c in insp.get_columns("workout_logs")]
        self.assertNotIn("idempotency_key", cols)
        self.assertNotIn("exercise_id", cols)
        self.assertNotIn("slot_id", cols)      # 2A/R-2A-02 成对回滚
        self.assertNotIn("updated_at", cols)   # 2A/R-2A-09 成对回滚
        self.assertNotIn("user_id", [c["name"]
                                     for c in insp.get_columns("messages")])
        self.assertNotIn("exercises", insp.get_table_names())
        names = {i["name"] for t in
                 ("user_profiles", "workout_plans", "workout_logs", "messages")
                 for i in insp.get_indexes(t)}
        self.assertIn("ix_workout_logs_user_id", names)
        self.assertIn("ix_messages_session_id", names)
        self.assertNotIn("ix_messages_user_session", names)
        self.assertFalse(any(n.startswith("uq_") for n in names))
        engine.dispose()


class TestPgSaveProfileRace(PostgresTestBase):
    """1B/B1-3：Postgres 行锁下并发 save_profile 收敛。"""

    THREADS = 4

    def test_expected_version_conflict_single_winner(self):
        """四线程持同一 expected_version 竞争：恰好一个胜出，败者 ConflictError。"""
        uid = self.make_user()
        repo.save_profile(uid, {"v": 1}, factory=self.factory)  # schema_version=1

        results = [None] * self.THREADS
        barrier = threading.Barrier(self.THREADS)

        def attempt(i):
            try:
                barrier.wait(timeout=10)
                repo.save_profile(uid, {"v": 2 + i}, expected_version=1,
                                  factory=self.factory)
                results[i] = ("ok", None)
            except Exception as e:  # noqa: BLE001
                results[i] = ("err", e)

        threads = [threading.Thread(target=attempt, args=(i,))
                   for i in range(self.THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        winners = [i for i, r in enumerate(results) if r[0] == "ok"]
        errors = [r[1] for r in results if r[0] == "err"]
        self.assertEqual(len(winners), 1, "乐观锁竞争必须恰好一个胜出")
        self.assertEqual(len(errors), self.THREADS - 1)
        for e in errors:
            self.assertIsInstance(e, ConflictError, f"败者必须收 ConflictError: {e!r}")
        # 无双 current：最终 current 为胜者版本 2
        profile = repo.get_current_profile(uid, factory=self.factory)
        self.assertEqual(profile, {"v": 2 + winners[0]})
        history = repo.list_profile_history(uid, factory=self.factory)
        self.assertEqual(len([h for h in history if h["is_current"]]), 1)
        self.assertEqual(sorted(h["version"] for h in history), [1, 2])

    def test_concurrent_save_profile_serializes_monotonic(self):
        """无乐观锁参数：行锁串行化，全部成功，schema_version 单调。"""
        uid = self.make_user()
        repo.save_profile(uid, {"v": 0}, factory=self.factory)
        self.run_threads(lambda i: repo.save_profile(uid, {"v": i + 1},
                                                     factory=self.factory))
        history = repo.list_profile_history(uid, factory=self.factory)
        self.assertEqual(len(history), self.THREADS + 1)
        self.assertEqual(sorted(h["version"] for h in history),
                         list(range(1, self.THREADS + 2)),
                         "schema_version 必须单调不重不漏")
        self.assertEqual(len([h for h in history if h["is_current"]]), 1)

    def test_concurrent_first_write_single_winner(self):
        """R-1B-03：空档案并发首写撞部分唯一索引——恰好一个胜出。

        无存量 current 行：四线程同时"无行→插入"，先提交者胜出，
        其余撞 uq_profiles_user_current 收 ConflictError。
        """
        uid = self.make_user()

        results = [None] * self.THREADS
        barrier = threading.Barrier(self.THREADS)

        def attempt(i):
            try:
                barrier.wait(timeout=10)
                repo.save_profile(uid, {"v": i}, factory=self.factory)
                results[i] = ("ok", None)
            except Exception as e:  # noqa: BLE001
                results[i] = ("err", e)

        threads = [threading.Thread(target=attempt, args=(i,))
                   for i in range(self.THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        winners = [i for i, r in enumerate(results) if r[0] == "ok"]
        errors = [r[1] for r in results if r[0] == "err"]
        self.assertEqual(len(winners), 1, "首写撞唯一索引必须恰好一个胜出")
        self.assertEqual(len(errors), self.THREADS - 1)
        for e in errors:
            self.assertIsInstance(e, ConflictError, f"败者必须收 ConflictError: {e!r}")
        profile = repo.get_current_profile(uid, factory=self.factory)
        self.assertEqual(profile, {"v": winners[0]})
        history = repo.list_profile_history(uid, factory=self.factory)
        self.assertEqual([h["version"] for h in history], [1])
        self.assertEqual(len([h for h in history if h["is_current"]]), 1)


class TestPgCreatePlanRace(PostgresTestBase):
    """1B/B1-3：Postgres 行锁 + 部分唯一索引下并发 create_plan 收敛。"""

    THREADS = 4

    def test_no_initial_plan_single_winner(self):
        """无存量 active：并发插入撞部分唯一索引，恰好一个胜出。"""
        uid = self.make_user()

        results = [None] * self.THREADS
        barrier = threading.Barrier(self.THREADS)

        def attempt(i):
            try:
                barrier.wait(timeout=10)
                repo.create_plan(uid, {"week": i}, factory=self.factory)
                results[i] = ("ok", None)
            except Exception as e:  # noqa: BLE001
                results[i] = ("err", e)

        threads = [threading.Thread(target=attempt, args=(i,))
                   for i in range(self.THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        winners = [i for i, r in enumerate(results) if r[0] == "ok"]
        errors = [r[1] for r in results if r[0] == "err"]
        self.assertEqual(len(winners), 1, "唯一 active 竞争必须恰好一个胜出")
        for e in errors:
            self.assertIsInstance(e, ConflictError, f"败者必须收 ConflictError: {e!r}")
        # R-2A-01：读取侧经 upcast_plan，输出归一化带 schema_version=1
        self.assertEqual(repo.get_active_plan(uid, factory=self.factory),
                         {"week": winners[0], "schema_version": 1})
        self.assertEqual(len(self._plan_versions(uid)), 1)

    def test_with_initial_plan_serializes_monotonic(self):
        """有存量 active：行锁串行化，全部成功且版本单调。"""
        uid = self.make_user()
        repo.create_plan(uid, {"week": 0}, factory=self.factory)
        self.run_threads(lambda i: repo.create_plan(uid, {"week": i + 1},
                                                    factory=self.factory))
        versions = self._plan_versions(uid)
        self.assertEqual(sorted(v for v, _ in versions),
                         list(range(1, self.THREADS + 2)),
                         "plan_version 必须单调不重不漏")
        self.assertEqual([s for _, s in versions].count("active"), 1,
                         "并发建计划必须收敛唯一 active")

    def _plan_versions(self, uid):
        from sqlalchemy import select as _select
        from storage.models import WorkoutPlan as _Plan
        with self.factory.sessionmaker() as s:
            rows = s.execute(_select(_Plan).where(
                _Plan.user_id == uid)).scalars().all()
            return sorted((r.plan_version, r.status) for r in rows)


class TestPgWorkoutLogIdempotencyRace(PostgresTestBase):
    """1B/B1-11：Postgres 下同幂等键并发写收敛为一行（新事务重查再更新）。"""

    THREADS = 4

    def test_concurrent_same_key_converges_to_one_row(self):
        uid = self.make_user()
        d = date.today()
        self.run_threads(lambda i: repo.add_workout_log(
            uid, d, "深蹲", sets=[{"reps": 5 + i}], note=f"write-{i}",
            idempotency_key="race-key", factory=self.factory))
        rows = self._logs(uid)
        self.assertEqual(len(rows), 1, "并发同 key 必须收敛为一行")
        self.assertIn(rows[0].note, {f"write-{i}" for i in range(self.THREADS)},
                      "行内容必须来自某次合法写入")
        self.assertEqual(rows[0].idempotency_key, "race-key")

    def _logs(self, uid):
        from sqlalchemy import select as _select
        from storage.models import WorkoutLog as _Log
        with self.factory.sessionmaker() as s:
            return s.execute(_select(_Log).where(
                _Log.user_id == uid)).scalars().all()


class TestPgMultiprocessRace1B(PostgresTestBase):
    """1B（§3 B1-9.5 模式）：多进程 + 每进程独立 engine 的真实竞争。

    与 1A 用例同样依赖命名管道，受限沙箱下 WinError 5（R-1A-24）。
    """

    THREADS = 4

    def test_mp_create_plan_serializes_monotonic(self):
        """父进程持锁竞争（确定性）：未提交 active 行阻塞子进程归档，
        提交后子进程串行成功——恰好一个 active、版本 2..5 单调。"""
        from concurrent.futures import ProcessPoolExecutor
        from sqlalchemy import select as _select
        from storage.models import WorkoutPlan as _Plan
        uid = self.make_user()
        repo.create_plan(uid, {"week": 0}, factory=self.factory)  # v1
        blocker = self.factory.sessionmaker()
        # 持有未提交的 active 行行锁：子进程归档 UPDATE 全部阻塞（确定性竞争）
        blocker.execute(_select(_Plan).where(
            _Plan.user_id == uid, _Plan.status == "active").with_for_update())
        blocker.flush()
        try:
            with ProcessPoolExecutor(max_workers=self.THREADS,
                                     initializer=_mp_init,
                                     initargs=(TEST_POSTGRES_URL,)) as ex:
                futures = [ex.submit(_mp_create_plan, (i, uid))
                           for i in range(self.THREADS)]
                time.sleep(2.5)  # 等子进程全部撞上持锁行
                blocker.commit()
                results = [f.result() for f in futures]
        finally:
            blocker.close()
        pids = {r[0] for r in results}
        errors = [r[2] for r in results if r[2]]
        self.assertGreaterEqual(len(pids), 2,  # R-1A-25：进程多样性防退化
                                f"多进程用例必须真实多进程: {results}")
        self.assertEqual(errors, [], f"多进程建计划必须全部成功: {results}")
        with self.factory.sessionmaker() as s:
            rows = s.execute(_select(_Plan).where(
                _Plan.user_id == uid)).scalars().all()
        actives = [r for r in rows if r.status == "active"]
        self.assertEqual(len(actives), 1, "多进程建计划必须收敛唯一 active")
        self.assertEqual(sorted(r.plan_version for r in rows),
                         [1, 2, 3, 4, 5], "plan_version 必须单调不重不漏")

    def test_mp_workout_log_same_key_converges(self):
        """父进程持锁竞争：子进程同 key 首写全部撞唯一索引后在新事务
        重查再更新——全部成功且收敛为一行（B 组决策 5 多进程路径）。"""
        from concurrent.futures import ProcessPoolExecutor
        from sqlalchemy import select as _select, func as _func
        from storage.models import WorkoutLog as _Log
        uid = self.make_user()
        blocker = self.factory.sessionmaker()
        blocker.add(_Log(user_id=uid, session_date=date.today(),
                         exercise_name="占位", sets_json=[],
                         idempotency_key="mp-key"))
        blocker.flush()
        try:
            with ProcessPoolExecutor(max_workers=self.THREADS,
                                     initializer=_mp_init,
                                     initargs=(TEST_POSTGRES_URL,)) as ex:
                futures = [ex.submit(_mp_add_log_key, (i, uid, "mp-key"))
                           for i in range(self.THREADS)]
                time.sleep(2.5)  # 等子进程全部撞上未提交行
                blocker.commit()
                results = [f.result() for f in futures]
        finally:
            blocker.close()
        pids = {r[0] for r in results}
        errors = [r[2] for r in results if r[2]]
        self.assertGreaterEqual(len(pids), 2,
                                f"多进程用例必须真实多进程: {results}")
        self.assertEqual(errors, [], f"多进程同 key 必须全部成功: {results}")
        with self.factory.sessionmaker() as s:
            n = s.execute(_select(_func.count()).select_from(_Log).where(
                _Log.user_id == uid, _Log.idempotency_key == "mp-key")
            ).scalar()
            note = s.execute(_select(_Log.note).where(
                _Log.user_id == uid, _Log.idempotency_key == "mp-key")
            ).scalar()
        self.assertEqual(n, 1, "多进程同 key 必须收敛为一行")
        self.assertIn(note, {f"mp-{i}" for i in range(self.THREADS)})

    def test_mp_save_profile_expected_version_single_winner(self):
        """R-1B-02：多进程 expected_version 竞争——父进程持有 current 行行锁，
        子进程全部阻塞；放锁后恰好一个胜出，其余 EPQ 跳过路径收 ConflictError。"""
        from concurrent.futures import ProcessPoolExecutor
        from sqlalchemy import select as _select
        from storage.models import UserProfile as _Profile
        uid = self.make_user()
        repo.save_profile(uid, {"v": 0}, factory=self.factory)  # schema_version=1
        blocker = self.factory.sessionmaker()
        # 持有 current 行行锁：子进程的 FOR UPDATE 全部阻塞（确定性竞争）
        blocker.execute(_select(_Profile).where(
            _Profile.user_id == uid,
            _Profile.is_current.is_(True)).with_for_update())
        blocker.flush()
        try:
            with ProcessPoolExecutor(max_workers=self.THREADS,
                                     initializer=_mp_init,
                                     initargs=(TEST_POSTGRES_URL,)) as ex:
                futures = [ex.submit(_mp_save_profile, (i, uid))
                           for i in range(self.THREADS)]
                time.sleep(2.5)  # 等子进程全部撞上持锁行
                blocker.commit()
                results = [f.result() for f in futures]
        finally:
            blocker.close()
        pids = {r[0] for r in results}
        self.assertGreaterEqual(len(pids), 2,  # R-1A-25：进程多样性防退化
                                f"多进程用例必须真实多进程: {results}")
        winners = [r for r in results if r[1] is None]
        conflicts = [r for r in results
                     if r[1] and r[1].startswith("ConflictError")]
        self.assertEqual(len(winners), 1, f"乐观锁竞争必须恰好一个胜出: {results}")
        self.assertEqual(len(conflicts), self.THREADS - 1)
        profile = repo.get_current_profile(uid, factory=self.factory)
        self.assertIsNotNone(profile)
        history = repo.list_profile_history(uid, factory=self.factory)
        self.assertEqual(sorted(h["version"] for h in history), [1, 2])
        self.assertEqual(len([h for h in history if h["is_current"]]), 1)


class TestPgRLS(PostgresTestBase):
    """2A/B2-2：messages 表 RLS 策略在真实 Postgres 上生效（fail-closed）。

    应用角色为非 owner 普通角色（无 BYPASSRLS），经
    SELECT set_config('app.user_id', ...) 注入隔离键；superuser 连接
    恒绕过 RLS，故现有用例不受影响。本类用例从空 schema 走 Alembic
    建表（含 2A 策略），造数经 superuser 连接 + repository 接口。
    """

    ALEMBIC_MANAGED = True
    ROLE = "app_rls_test"

    def setUp(self):
        super().setUp()
        dbname = make_url(TEST_POSTGRES_URL).database
        # 每个用例前重建角色（库级 CONNECT 授权不随 schema 清理，
        # 须先 REVOKE 才能 DROP；角色不存在时静默跳过）
        with psycopg.connect(PSYCOPG_URL, autocommit=True) as c:
            try:
                c.execute(f"REVOKE CONNECT ON DATABASE {dbname}"
                          f" FROM {self.ROLE}")
            except psycopg.errors.UndefinedObject:
                pass
            c.execute(f"DROP ROLE IF EXISTS {self.ROLE}")
            c.execute(f"CREATE ROLE {self.ROLE} LOGIN PASSWORD 'rls-test'")
            c.execute(f"GRANT CONNECT ON DATABASE {dbname} TO {self.ROLE}")
            c.execute("GRANT USAGE ON SCHEMA public TO {0}".format(self.ROLE))

    def _upgrade_and_grant(self):
        """空 schema 走 Alembic 建表（含 2A RLS 策略）后向应用角色授权。

        表级授权须在 upgrade 之后：基类 setUp 重置 schema 时表尚不存在。
        """
        from alembic import command
        def action():
            command.upgrade(_alembic_cfg(), "head")
            with psycopg.connect(PSYCOPG_URL, autocommit=True) as c:
                for tbl in ("conversation_sessions", "messages"):
                    c.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE"
                              f" ON {tbl} TO {self.ROLE}")
                c.execute(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public"
                          f" TO {self.ROLE}")
        _run_with_db_url(action)

    def tearDown(self):
        if PG_AVAILABLE:
            dbname = make_url(TEST_POSTGRES_URL).database
            with psycopg.connect(PSYCOPG_URL, autocommit=True) as c:
                try:
                    c.execute(f"REVOKE CONNECT ON DATABASE {dbname}"
                              f" FROM {self.ROLE}")
                    c.execute(f"REVOKE ALL PRIVILEGES ON SCHEMA public"
                              f" FROM {self.ROLE}")
                    c.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA public"
                              f" FROM {self.ROLE}")
                    c.execute(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public"
                              f" FROM {self.ROLE}")
                except psycopg.errors.UndefinedObject:
                    pass
                c.execute(f"DROP ROLE IF EXISTS {self.ROLE}")
        super().tearDown()

    def _rls_connect(self, user_id: int):
        """以应用角色连接并注入隔离键（模拟应用层每事务 set_config）。"""
        c = psycopg.connect(PSYCOPG_URL.replace(
            "postgres:postgres@", f"{self.ROLE}:rls-test@", 1))
        c.execute("SELECT set_config('app.user_id', %s, true)",
                  (str(user_id),))
        return c

    def _seed_two_users_with_messages(self):
        """经 superuser + repository 造两个用户各一条消息。"""
        uid1 = self.make_user("rls-a")
        uid2 = self.make_user("rls-b")
        sid1 = repo.create_session(uid1, factory=self.factory)
        sid2 = repo.create_session(uid2, factory=self.factory)
        repo.append_message(sid1, uid1, "user", "m-a",
                           factory=self.factory)
        repo.append_message(sid2, uid2, "user", "m-b",
                           factory=self.factory)
        return uid1, uid2

    def test_select_isolated_to_own_user(self):
        self._upgrade_and_grant()
        uid1, uid2 = self._seed_two_users_with_messages()
        with self._rls_connect(uid1) as c:
            rows = c.execute("SELECT content FROM messages"
                             " ORDER BY id").fetchall()
        self.assertEqual([r[0] for r in rows], ["m-a"],
                         "应用角色只能看到自己 user_id 的消息")

    def test_insert_other_user_rejected_by_with_check(self):
        self._upgrade_and_grant()
        uid1, uid2 = self._seed_two_users_with_messages()
        sid2 = repo.list_user_sessions(uid2,
                                       factory=self.factory)[0]["session_id"]
        with self._rls_connect(uid1) as c:
            # WITH CHECK 拒绝 → 42501 InsufficientPrivilege（fail-closed）
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                c.execute("INSERT INTO messages (session_id, user_id, role,"
                          " content) VALUES (%s, %s, 'user', 'cross')",
                          (sid2, uid2))
                c.commit()
            c.rollback()

    def test_update_delete_other_user_affects_zero_rows(self):
        self._upgrade_and_grant()
        uid1, uid2 = self._seed_two_users_with_messages()
        with self._rls_connect(uid1) as c:
            n_upd = c.execute("UPDATE messages SET content='tampered'"
                              " WHERE user_id = %s", (uid2,)).rowcount
            n_del = c.execute("DELETE FROM messages"
                              " WHERE user_id = %s", (uid2,)).rowcount
            c.commit()
        self.assertEqual((n_upd, n_del), (0, 0),
                         "USING 不可见 → 跨用户 UPDATE/DELETE 必须零行")

    def test_storage_engine_injection_helper(self):
        """R-2A-08：storage.engine.set_rls_context 为应用层唯一注入入口。

        经 EngineFactory（应用角色连接串）+ SQLAlchemy 会话调用 helper，
        RLS 策略即按注入键隔离——不依赖裸 psycopg。
        """
        from sqlalchemy import create_engine as _ce, text as _text
        self._upgrade_and_grant()
        uid1, uid2 = self._seed_two_users_with_messages()
        app_url = TEST_POSTGRES_URL.replace(
            "postgres:postgres@", f"{self.ROLE}:rls-test@", 1)
        engine = _ce(app_url)
        try:
            with engine.connect() as conn:
                from storage.engine import set_rls_context
                set_rls_context(conn, uid1)
                rows = conn.execute(_text(
                    "SELECT content FROM messages ORDER BY id")).fetchall()
                self.assertEqual([r[0] for r in rows], ["m-a"])
        finally:
            engine.dispose()

    def test_contextvar_hook_injects_via_session_scope(self):
        """R-2A-08 收口：API 每请求钩子（contextvar）经 session_scope
        自动注入——仓储层全程只传 factory，不感知 RLS。

        覆盖三点：
        1. 钩子设置后经 session_scope 读取 `current_setting` 为本人 id；
        2. 同一会话内 RLS 策略按注入键隔离（只见自己消息）；
        3. 钩子复位（请求结束）后新会话 fail-closed（空结果）。
        """
        from sqlalchemy import text as _text
        from storage.engine import (
            EngineFactory, reset_rls_request, rls_request_context,
            session_scope,
        )
        self._upgrade_and_grant()
        uid1, uid2 = self._seed_two_users_with_messages()
        app_url = TEST_POSTGRES_URL.replace(
            "postgres:postgres@", f"{self.ROLE}:rls-test@", 1)
        factory = EngineFactory(app_url)
        try:
            token = rls_request_context(uid1)      # 模拟 API 依赖进入
            try:
                with session_scope(factory=factory) as s:
                    got = s.execute(_text(
                        "SELECT current_setting('app.user_id')")).scalar()
                    self.assertEqual(got, str(uid1))
                    rows = s.execute(_text(
                        "SELECT content FROM messages ORDER BY id"
                    )).fetchall()
                    self.assertEqual([r[0] for r in rows], ["m-a"])
            finally:
                reset_rls_request(token)            # 模拟请求结束复位
            # 复位后：新会话不注入，策略 fail-closed（空结果集）
            with session_scope(factory=factory) as s:
                rows = s.execute(_text(
                    "SELECT content FROM messages ORDER BY id")).fetchall()
            self.assertEqual(rows, [])
        finally:
            factory.dispose()

    def test_unset_user_id_is_fail_closed(self):
        self._upgrade_and_grant()
        self._seed_two_users_with_messages()
        c = psycopg.connect(PSYCOPG_URL.replace(
            "postgres:postgres@", f"{self.ROLE}:rls-test@", 1))
        try:
            rows = c.execute("SELECT id FROM messages").fetchall()
            self.assertEqual(rows, [],
                             "未注入 app.user_id 时必须零可见（fail-closed）")
        finally:
            c.close()


    def test_memory_embeddings_rls_and_blob(self):
        """⑥-4：memory_embeddings 启用 FORCE RLS；BLOB 向量往返一致。"""
        self._upgrade_and_grant()
        with psycopg.connect(PSYCOPG_URL, autocommit=True) as c:
            c.execute("GRANT SELECT ON memory_entries, memory_embeddings"
                      f" TO {self.ROLE}")
            forced = c.execute(
                "SELECT relforcerowsecurity FROM pg_class"
                " WHERE relname = 'memory_embeddings'").fetchone()[0]
        self.assertTrue(forced, "memory_embeddings 必须 FORCE RLS")
        uid1 = self.make_user("emb-a")
        uid2 = self.make_user("emb-b")
        e1 = repo.add_memory_entry(uid1, "fact", "左膝旧伤", factory=self.factory)
        e2 = repo.add_memory_entry(uid2, "fact", "右肩旧伤", factory=self.factory)
        from memory.embeddings import encode_vector
        blob = encode_vector([0.1, 0.2])
        repo.save_memory_embedding(e1, "test-emb", 2, blob,
                                   factory=self.factory)
        repo.save_memory_embedding(e2, "test-emb", 2, blob,
                                   factory=self.factory)
        c1 = self._rls_connect(uid1)
        try:
            rows = c1.execute(
                "SELECT entry_id, vector FROM memory_embeddings").fetchall()
            self.assertEqual([(row[0], bytes(row[1])) for row in rows],
                             [(e1, blob)])
        finally:
            c1.close()
        c2 = self._rls_connect(uid2)
        try:
            rows = c2.execute(
                "SELECT entry_id FROM memory_embeddings").fetchall()
            self.assertEqual([row[0] for row in rows], [e2])
        finally:
            c2.close()


class TestPg2AMigration(PostgresTestBase):
    """2A/R-2A-07：PG 侧脏旧库（1B 形状）升级的数据回填验证。

    与 SQLite 侧 tests/test_migrations.py::Test2AMigration 成对，
    重点验证方言分支：messages.user_id 回填、D4 打卡体重回填、
    exercise_id 按 name/aliases 回填、plans schema_version 回填。
    """

    ALEMBIC_MANAGED = True

    def _seed_1b_shaped(self):
        """baseline 建旧结构 + 2A 之前的典型数据（psycopg 裸连）。"""
        from alembic import command
        _run_with_db_url(
            lambda: command.upgrade(_alembic_cfg(), "4d821b2af0c9"))
        with psycopg.connect(PSYCOPG_URL, autocommit=True) as c:
            c.execute("INSERT INTO users (id, username, password_hash,"
                      " created_at) VALUES (1, 'u1', 'h',"
                      " '2026-11-01 00:00:00'), (2, 'u2', 'h',"
                      " '2026-11-01 00:00:00')")
            c.execute("INSERT INTO conversation_sessions (id, user_id,"
                      " started_at) VALUES (10, 1, '2026-11-02 00:00:00'),"
                      " (20, 2, '2026-11-02 00:00:00')")
            c.execute("INSERT INTO messages (session_id, role, content,"
                      " created_at) VALUES (10, 'user', 'u1私密',"
                      " '2026-11-02 01:00:00'),"
                      " (20, 'user', 'u2私密', '2026-11-02 01:00:00')")
            # D4：u1 同日已有 body 记录（保留 61.0，不覆盖打卡的 60.0）；
            # u2 无存量 body（回填 70.0）
            c.execute("INSERT INTO body_records (user_id, record_date,"
                      " weight_kg, created_at) VALUES (1, '2026-11-10',"
                      " 61.0, '2026-11-10 08:00:00')")
            c.execute("INSERT INTO checkins (user_id, checkin_date,"
                      " workout_done, diet_followed, weight_kg, created_at)"
                      " VALUES (1, '2026-11-10', TRUE, TRUE, 60.0,"
                      " '2026-11-10 09:00:00'),"
                      " (2, '2026-11-10', TRUE, TRUE, 70.0,"
                      " '2026-11-10 09:00:00')")
            c.execute("INSERT INTO workout_logs (user_id, session_date,"
                      " exercise_name, sets_json, created_at)"
                      " VALUES (1, '2026-11-10', '深蹲', '[]',"
                      " '2026-11-10 10:00:00'),"
                      " (2, '2026-11-10', '自定义动作', '[]',"
                      " '2026-11-10 10:00:00')")
            c.execute("INSERT INTO workout_plans (user_id, plan_json,"
                      " plan_version, status, created_at)"
                      " VALUES (1, '{\"week\": 1}', 7, 'active',"
                      " '2026-11-10 00:00:00')")

    def test_dirty_1b_db_backfills(self):
        from alembic import command
        self._seed_1b_shaped()
        _run_with_db_url(lambda: command.upgrade(_alembic_cfg(), "head"))
        with psycopg.connect(PSYCOPG_URL) as c:
            msgs = c.execute("SELECT cs.user_id, m.user_id FROM messages m"
                             " JOIN conversation_sessions cs"
                             " ON cs.id = m.session_id").fetchall()
            self.assertTrue(all(a == b for a, b in msgs))
            cols = {r[0] for r in c.execute(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_name = 'checkins'").fetchall()}
            self.assertNotIn("weight_kg", cols)  # D4 列已移除
            body = c.execute("SELECT user_id, record_date, weight_kg"
                             " FROM body_records ORDER BY user_id").fetchall()
            self.assertIn((1, date(2026, 11, 10), 61.0), body)
            self.assertNotIn((1, date(2026, 11, 10), 60.0), body)
            self.assertIn((2, date(2026, 11, 10), 70.0), body)
            logs = c.execute("SELECT exercise_name, exercise_id"
                             " FROM workout_logs ORDER BY user_id").fetchall()
            self.assertEqual(logs, [("深蹲", "barbell_squat"),
                                    ("自定义动作", None)])
            plans = c.execute("SELECT plan_version, schema_version"
                              " FROM workout_plans").fetchall()
            # schema_version 回填为 1；plan_version 经 1B 重排为 1..N（此处仅一行）
            self.assertEqual(plans, [(1, 1)])
            c.commit()


class TestPg2BMigration(PostgresTestBase):
    """R-2B-21：2B 迁移 PG 侧验证，与 SQLite 侧 Test2BMigration 成对。

    重点验证方言分支：墓碑列/红线评估表/令牌三表/软删列建齐，
    枚举 CHECK 约束在 PG 真实生效（拒写），downgrade 成对 + 往返。
    """

    ALEMBIC_MANAGED = True

    def _upgrade(self, revision="head"):
        from alembic import command
        command.upgrade(_alembic_cfg(), revision)

    def _downgrade(self, revision):
        from alembic import command
        command.downgrade(_alembic_cfg(), revision)

    def test_2b_upgrade_adds_objects_and_enforces_checks(self):
        def action():
            self._upgrade("3f5a2c8d9e01")  # 2A head 形状
            with psycopg.connect(PSYCOPG_URL, autocommit=True) as c:
                c.execute("INSERT INTO users (username, password_hash,"
                          " created_at, timezone)"
                          " VALUES ('u1', 'h', '2026-11-16 00:00:00',"
                          " 'Asia/Shanghai')")
            self._upgrade()  # 2B：加表/加列/加 CHECK
        _run_with_db_url(action)
        with psycopg.connect(PSYCOPG_URL) as c:
            tables = {r[0] for r in c.execute(
                "SELECT table_name FROM information_schema.tables"
                " WHERE table_schema = 'public'")}
            for t in ("safety_assessments", "refresh_tokens", "revoked_tokens",
                      "password_resets"):
                self.assertIn(t, tables)
            mem_cols = {r[0] for r in c.execute(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_name = 'memory_entries'")}
            self.assertTrue({"deleted_at", "deleted_by"}.issubset(mem_cols))
            user_cols = {r[0] for r in c.execute(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_name = 'users'")}
            self.assertIn("deleted_at", user_cols)
            # 枚举 CHECK 约束在 PG 真实生效（拒写），事务中止后回滚续测
            with self.assertRaises(psycopg.errors.CheckViolation):
                c.execute("INSERT INTO workout_plans (user_id, plan_json,"
                          " plan_version, status, created_at,"
                          " schema_version) VALUES (1, '{}', 1, 'hacked',"
                          " '2026-11-16 00:00:00', 1)")
            c.rollback()
            c.execute("INSERT INTO conversation_sessions (user_id,"
                      " started_at) VALUES (1, '2026-11-16 00:00:00')")
            with self.assertRaises(psycopg.errors.CheckViolation):
                c.execute("INSERT INTO messages (session_id, user_id, role,"
                          " content, created_at) VALUES (1, 1, 'admin', 'x',"
                          " '2026-11-16 00:00:00')")
            c.rollback()

    def test_2b_downgrade_pairwise(self):
        def action():
            self._upgrade()
            self._downgrade("3f5a2c8d9e01")  # 回到 2A head
        _run_with_db_url(action)
        with psycopg.connect(PSYCOPG_URL) as c:
            tables = {r[0] for r in c.execute(
                "SELECT table_name FROM information_schema.tables"
                " WHERE table_schema = 'public'")}
            for t in ("safety_assessments", "refresh_tokens", "revoked_tokens",
                      "password_resets"):
                self.assertNotIn(t, tables)
            mem_cols = {r[0] for r in c.execute(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_name = 'memory_entries'")}
            self.assertNotIn("deleted_at", mem_cols)
            self.assertNotIn("deleted_by", mem_cols)

    def test_2b_upgrade_downgrade_upgrade_roundtrip(self):
        def action():
            self._upgrade()
            self._downgrade("3f5a2c8d9e01")
            self._upgrade()
        _run_with_db_url(action)
        with psycopg.connect(PSYCOPG_URL) as c:
            n = c.execute("SELECT COUNT(*) FROM information_schema.tables"
                          " WHERE table_schema = 'public' AND table_name"
                          " = 'safety_assessments'").fetchone()[0]
            self.assertEqual(n, 1)

class TestPg2CMigration(PostgresTestBase):
    """上线门禁第 1 批迁移（c3d5e7f9a1b2）PG 侧验证，与 SQLite 侧成对。

    重点：closed_at/archived_at 列建齐；refresh_tokens 自引用 FK
    confdeltype = 'n'（SET NULL）真实生效（删父行子行置空）；downgrade
    成对恢复 NO ACTION；alembic check 无漂移。
    """

    ALEMBIC_MANAGED = True

    def _upgrade(self, revision="head"):
        from alembic import command
        command.upgrade(_alembic_cfg(), revision)

    def _downgrade(self, revision):
        from alembic import command
        command.downgrade(_alembic_cfg(), revision)

    def _self_fk_confdeltype(self):
        with psycopg.connect(PSYCOPG_URL) as c:
            return c.execute(
                "SELECT confdeltype FROM pg_constraint"
                " WHERE conrelid = 'refresh_tokens'::regclass"
                " AND contype = 'f'"
                " AND confrelid = 'refresh_tokens'::regclass"
            ).fetchone()[0]

    def test_2c_upgrade_set_null_columns_and_no_drift(self):
        def action():
            self._upgrade("7a8b9c0d1e2f")  # 2B head 形状
            self._upgrade()  # 第 1 批迁移
        _run_with_db_url(action)
        self.assertEqual(self._self_fk_confdeltype(), "n")  # SET NULL
        with psycopg.connect(PSYCOPG_URL, autocommit=True) as c:
            cols = {r[0] for r in c.execute(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_name = 'conversation_sessions'")}
            self.assertTrue({"closed_at", "archived_at"}.issubset(cols))
            # SET NULL 行为实测：删链上父行，子行 replaced_by 置空
            c.execute("INSERT INTO users (username, password_hash,"
                      " created_at, timezone)"
                      " VALUES ('u1', 'h', '2026-11-16 00:00:00',"
                      " 'Asia/Shanghai')")
            c.execute("INSERT INTO refresh_tokens (user_id, token_hash,"
                      " issued_at, expires_at)"
                      " VALUES (1, 'rh-a', '2026-11-16 00:00:00',"
                      " '2027-01-01 00:00:00')")
            c.execute("INSERT INTO refresh_tokens (user_id, token_hash,"
                      " issued_at, expires_at, replaced_by)"
                      " VALUES (1, 'rh-b', '2026-11-16 00:00:00',"
                      " '2027-01-01 00:00:00', 1)")
            c.execute("DELETE FROM refresh_tokens WHERE id = 1")
            row = c.execute("SELECT replaced_by FROM refresh_tokens"
                            " WHERE token_hash = 'rh-b'").fetchone()
            self.assertIsNone(row[0], "SET NULL：删父行后子行指针置空（G-11）")
        # alembic check 无漂移（模型与迁移一致）
        def check():
            from alembic import command
            command.check(_alembic_cfg())
        _run_with_db_url(check)

    def test_2c_downgrade_pairwise(self):
        def action():
            self._upgrade()
            self._downgrade("7a8b9c0d1e2f")  # 回到 2B head
        _run_with_db_url(action)
        self.assertEqual(self._self_fk_confdeltype(), "a")  # NO ACTION
        with psycopg.connect(PSYCOPG_URL, autocommit=True) as c:
            cols = {r[0] for r in c.execute(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_name = 'conversation_sessions'")}
            self.assertNotIn("closed_at", cols)
            self.assertNotIn("archived_at", cols)


class TestPgMaintenance(TestPgRLS):
    """上线门禁 G-05/G-19/G-21：维护角色与应用角色在真实 PG 的行为分界。

    - 维护角色（superuser/owner 连接，相当于 BACKUP_DB_URL 专用角色）：
      run_maintenance 归档成功且幂等可重入；
    - 应用角色（无 BYPASSRLS）：run_maintenance 被 G-05 守卫 fail-loud
      拒绝（MaintenanceRoleError）——避免 RLS 零可见造成的假成功归档；
    - close_session 归属校验：应用角色下他人会话与不存在统一 NotFoundError
      （防枚举，G-19）；
    - pg_try_advisory_xact_lock 事务级互斥：持锁事务未提交时，归档任务
      lock_conflict（exit code 2，G-21），持锁事务释放后恢复。
    """

    NOW = datetime(2026, 11, 17, 8, 0, 0)

    def _closed_overdue_session(self, username="mt-a"):
        uid = self.make_user(username)
        sid = repo.create_session(uid, factory=self.factory)
        repo.append_message(sid, uid, "user", "旧消息",
                            factory=self.factory)
        repo.close_session(sid, uid,
                           now=self.NOW - timedelta(days=200),
                           factory=self.factory)
        return uid, sid

    def test_maintenance_role_archives_and_reruns_cleanly(self):
        from maintenance import run_maintenance
        self._upgrade_and_grant()
        uid, sid = self._closed_overdue_session()
        report = run_maintenance(now=self.NOW, factory=self.factory)
        by_name = {t.name: t for t in report.tasks}
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(by_name["archive_stale_sessions"].status, "ok")
        self.assertEqual(by_name["archive_stale_sessions"].rows, 1)
        self.assertEqual(by_name["archive_stale_sessions"].detail
                         ["archived_sessions"], 1)
        self.assertEqual(repo.list_messages(sid, uid, factory=self.factory),
                         [])
        self.assertIsNotNone(repo.get_session_summary(sid, uid,
                                                      factory=self.factory))
        # 幂等重跑：零追加零计数（G-31）；⑥-5 后任务清单末尾为
        # consolidate_memories（无体检数据 → rows 0），归档按名取。
        rerun = run_maintenance(now=self.NOW, factory=self.factory)
        rerun_by_name = {t.name: t for t in rerun.tasks}
        self.assertEqual(rerun_by_name["archive_stale_sessions"].rows, 0)

    def test_app_role_rejected_by_maintenance_guard(self):
        """G-05：应用角色跑维护任务被 fail-loud 拒绝（不假成功）。"""
        from maintenance import MaintenanceRoleError, run_maintenance
        self._upgrade_and_grant()
        self._closed_overdue_session("mt-b")
        app_url = TEST_POSTGRES_URL.replace(
            "postgres:postgres@", f"{self.ROLE}:rls-test@", 1)
        app_factory = EngineFactory(app_url)
        try:
            with self.assertRaises(MaintenanceRoleError):
                run_maintenance(now=self.NOW, factory=app_factory)
        finally:
            app_factory.dispose()

    def test_app_role_direct_archive_call_rejected(self):
        """R-2C-10：绕过 run_maintenance 直接调 repository 归档函数，

        入口守卫同样 fail-loud——应用角色不得"归档完成但消息未删"。"""
        from maintenance import MaintenanceRoleError
        from unittest import mock
        self._upgrade_and_grant()
        uid, sid = self._closed_overdue_session("mt-g")
        app_url = TEST_POSTGRES_URL.replace(
            "postgres:postgres@", f"{self.ROLE}:rls-test@", 1)
        app_factory = EngineFactory(app_url)
        try:
            with self.assertRaises(MaintenanceRoleError):
                repo.archive_stale_sessions(now=self.NOW,
                                            factory=app_factory)
            # 拒绝路径零副作用：消息未删、未归档
            self.assertEqual(len(repo.list_messages(sid, uid,
                                                    factory=self.factory)),
                             1)
            self.assertIsNone(repo.get_session_summary(sid, uid,
                                                       factory=self.factory))
        finally:
            app_factory.dispose()

    def test_candidate_to_watermark_window_new_message_skipped_pg(self):
        """R-2C-09（P0）：候选选出后、水位线事务前的新消息（PG 复现

        探针同款窗口）——水位线事务内重校验，本轮不删不置位。"""
        from unittest import mock
        self._upgrade_and_grant()
        uid, sid = self._closed_overdue_session("mt-f")
        real_archive = repo._archive_session_messages
        calls = {"n": 0}

        def archive_with_late_append(session_id, now, factory, page_size):
            calls["n"] += 1
            if calls["n"] == 1:
                repo.append_message(sid, uid, "user", "候选后新消息",
                                    factory=self.factory)
            return real_archive(session_id, now, factory, page_size)

        with mock.patch.object(repo, "_archive_session_messages",
                               side_effect=archive_with_late_append):
            result = repo.archive_stale_sessions(now=self.NOW,
                                                 factory=self.factory)
        self.assertEqual(result["archived_sessions"], 0)
        self.assertEqual(result["deleted_messages"], 0)
        self.assertEqual([m["content"] for m in repo.list_messages(
            sid, uid, factory=self.factory)],
            ["旧消息", "候选后新消息"])
        sessions = repo.list_user_sessions(uid, factory=self.factory)
        self.assertIsNone(sessions[0]["archived_at"])

    def test_close_session_ownership_under_app_role(self):
        """G-19：应用角色 + 会话归属校验——他人会话与不存在统一文案。

        R-2C-07：本用例实际在应用角色（RLS 生效）下执行 close_session，
        而非 superuser；他人会话在 RLS 下不可见，与不存在会话统一报
        NotFoundError（不枚举归属）；属主本人在注入上下文下关闭成功。
        """
        from storage.engine import (
            EngineFactory, reset_rls_request, rls_request_context,
        )
        from storage.errors import NotFoundError
        self._upgrade_and_grant()
        uid, sid = self._closed_overdue_session("mt-c")
        uid2 = self.make_user("mt-d")
        app_url = TEST_POSTGRES_URL.replace(
            "postgres:postgres@", f"{self.ROLE}:rls-test@", 1)
        app_factory = EngineFactory(app_url)
        try:
            token = rls_request_context(uid2)   # 以他人身份注入
            try:
                with self.assertRaises(NotFoundError) as ctx_other:
                    repo.close_session(sid, uid2, factory=app_factory)
                with self.assertRaises(NotFoundError) as ctx_none:
                    repo.close_session(999999, uid2, factory=app_factory)
            finally:
                reset_rls_request(token)
            self.assertEqual(str(ctx_other.exception),
                             str(ctx_none.exception))
            # 属主本人关闭成功（closed_at 落库；superuser 视角核验）
            token = rls_request_context(uid)
            try:
                repo.close_session(sid, uid, now=self.NOW,
                                   factory=app_factory)
            finally:
                reset_rls_request(token)
            sessions = repo.list_user_sessions(uid, factory=self.factory)
            self.assertIsNotNone(sessions[0]["closed_at"])
        finally:
            app_factory.dispose()

    def test_pg_advisory_lock_conflict_and_release(self):
        """G-21：pg_try_advisory_xact_lock 事务级互斥——持锁事务阻塞期间
        归档任务返回 lock_conflict（exit 2），释放后恢复 ok。"""
        from maintenance import run_maintenance
        self._upgrade_and_grant()
        uid, sid = self._closed_overdue_session("mt-e")
        holder = psycopg.connect(PSYCOPG_URL)  # 非 autocommit：锁随事务持有
        holder.execute("SELECT pg_advisory_xact_lock("
                       "hashtext('archive_stale_sessions'))")
        try:
            report = run_maintenance(now=self.NOW, factory=self.factory)
            by_name = {t.name: t for t in report.tasks}
            self.assertEqual(by_name["archive_stale_sessions"].status,
                             "lock_conflict")
            self.assertEqual(report.exit_code, 2)
            # 锁冲突期间消息未被清理
            self.assertEqual(len(repo.list_messages(sid, uid,
                                                    factory=self.factory)),
                             1)
        finally:
            holder.close()
        rerun = run_maintenance(now=self.NOW, factory=self.factory)
        self.assertEqual(rerun.exit_code, 0)
        # TASKS 末尾在 R-M2-08 后是 purge_decided_memory_candidates；
        # 归档结果按任务名取，不能依赖“最后一项”位置。
        by_name = {t.name: t for t in rerun.tasks}
        self.assertEqual(by_name["archive_stale_sessions"].rows, 1)
        self.assertEqual(repo.list_messages(sid, uid, factory=self.factory),
                         [])


class TestPgMemoryDedup(PostgresTestBase):
    """① 记忆写入批：find_active_memory_by_content 的 PG 语义——
    命中未作废未删除条目；作废/删除后让位（与 SQLite 行为一致）。"""

    def test_find_active_by_content_pg(self):
        uid = self.make_user("alice")
        other = self.make_user("bob")
        entry_id = repo.add_memory_entry(
            uid, kind="fact", content="每周三练", source="user",
            factory=self.factory)
        self.assertEqual(repo.find_active_memory_by_content(
            uid, "fact", "每周三练", factory=self.factory), entry_id)
        # 他人同内容不串
        self.assertIsNone(repo.find_active_memory_by_content(
            other, "fact", "每周三练", factory=self.factory))
        # 作废后让位
        repo.supersede_memory(uid, entry_id, "隔天训练",
                              factory=self.factory)
        self.assertIsNone(repo.find_active_memory_by_content(
            uid, "fact", "每周三练", factory=self.factory))
        # 删除后让位
        second = repo.add_memory_entry(
            uid, kind="fact", content="临时笔记", source="user",
            factory=self.factory)
        repo.delete_memory(uid, second, factory=self.factory)
        self.assertIsNone(repo.find_active_memory_by_content(
            uid, "fact", "临时笔记", factory=self.factory))


class TestPgMemoryConsolidation(PostgresTestBase):
    """⑥-5：dedupe_key 部分唯一索引 + 周报巩固幂等/并发（真实 PG）。"""

    def test_dedupe_key_partial_unique_and_cross_user(self):
        alice = self.make_user("alice")
        bob = self.make_user("bob")
        repo.add_memory_entry(alice, kind="fact", content="第 49 周周报",
                              source="tools", dedupe_key="weekly:2026-W49",
                              factory=self.factory)
        with self.assertRaises(ConflictError):
            repo.add_memory_entry(alice, kind="fact", content="重复周报",
                                  source="tools",
                                  dedupe_key="weekly:2026-W49",
                                  factory=self.factory)
        # 不同用户可各自持有同周周报
        repo.add_memory_entry(bob, kind="fact", content="第 49 周周报",
                              source="tools", dedupe_key="weekly:2026-W49",
                              factory=self.factory)
        # NULL 不参与部分唯一索引：普通记忆可重复
        repo.add_memory_entry(alice, kind="fact", content="普通记忆一",
                              factory=self.factory)
        repo.add_memory_entry(alice, kind="fact", content="普通记忆二",
                              factory=self.factory)
        entries = repo.list_memory_entries(alice, factory=self.factory)
        self.assertEqual(len([e for e in entries if e["dedupe_key"]]), 1)

    def test_consolidation_idempotent_and_concurrent(self):
        from datetime import date, datetime, time, timedelta
        from memory.consolidation import consolidate_memories
        from _support import create_backdated_user

        uid = create_backdated_user("consolidate", 60, factory=self.factory)
        start = self._last_completed_week_start()
        repo.upsert_body_record(uid, start + timedelta(days=1),
                                weight_kg=70.0, factory=self.factory)
        now = datetime.combine(date.today(), time(3, 0))
        first = consolidate_memories(now=now, factory=self.factory)
        self.assertEqual(first["created"], 1, first)
        second = consolidate_memories(now=now, factory=self.factory)
        self.assertEqual(second["created"], 0, second)
        self.assertEqual(len(self._weekly_reports(uid)), 1)

        # 并发巩固：部分唯一索引兜底，恰好落一条、无异常上抛
        results: list[dict] = []
        self.run_threads(lambda i: results.append(
            consolidate_memories(now=now, factory=self.factory)))
        self.assertEqual(len(results), self.THREADS)
        self.assertTrue(all(item["errors"] == 0 for item in results))
        self.assertEqual(len(self._weekly_reports(uid)), 1)

    @staticmethod
    def _last_completed_week_start() -> "date":
        from datetime import date, timedelta
        today = date.today()
        monday = today - timedelta(days=today.isoweekday() - 1)
        return monday - timedelta(weeks=1)

    def _weekly_reports(self, user_id: int) -> list[dict]:
        return [entry for entry in repo.list_memory_entries(
            user_id, factory=self.factory) if entry.get("dedupe_key")]


class TestPgLongUserAgent(PostgresTestBase):
    """user_agent 截断修复（⑤ 批走查实证，R-UA-01）：PG 端 varchar(128)
    是真实长度约束（SQLite 不强制，锁不住该回归）——长尾 UA 建 refresh
    token 不得抛 StringDataRightTruncation，落库恰为 128 字符前缀。"""

    def test_long_user_agent_truncated_on_pg(self):
        uid = self.make_user("alice")
        exp = repo._utcnow() + timedelta(days=30)
        long_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) " \
            "AppleWebKit/537.36 (KHTML, like Gecko) " \
            "HeadlessChrome/157.0.0.0 Safari/537.36 Edg/157.0.0.0 EXTRA"
        self.assertGreater(len(long_ua), 128)
        # 修复前此处抛 psycopg.errors.StringDataRightTruncation（登录 500）
        token_id = repo.create_refresh_token(
            uid, "h-long-ua", exp, user_agent=long_ua, factory=self.factory)
        from sqlalchemy import text
        with self.factory.engine.connect() as conn:
            stored_len, stored_tail = conn.execute(text(
                "SELECT length(user_agent), right(user_agent, 12) "
                "FROM refresh_tokens WHERE id = :i"), {"i": token_id}).one()
        self.assertEqual(stored_len, 128)
        self.assertEqual(stored_tail, long_ua[:128][-12:])


if __name__ == "__main__":
    unittest.main()
