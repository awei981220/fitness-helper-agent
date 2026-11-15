"""Alembic 迁移测试（1A/B1-9）。

覆盖三条路径（验收标准）：
1. 空库 upgrade head：9 表 + 索引建齐，alembic_version 盖章；
2. v0.5 旧库（create_all 构造）upgrade head：不报错、不重复建表、数据保留；
3. upgrade → downgrade -1：表被正确回滚。

运行方式（在项目根目录）：
    python -m unittest tests.test_migrations -v
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from alembic import command
from alembic.config import Config

from sqlalchemy import create_engine, inspect, text

from storage.engine import get_database_url
from storage.models import Base

MIGRATIONS_INI = os.path.join(
    os.path.dirname(__file__), "..", "storage", "migrations", "alembic.ini")


def _alembic_cfg() -> Config:
    cfg = Config(os.path.abspath(MIGRATIONS_INI))
    cfg.set_main_option("script_location", os.path.join(
        os.path.dirname(os.path.abspath(MIGRATIONS_INI))))
    return cfg


class MigrationTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self._old_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = f"sqlite:///{self.tmp.name}"

    def tearDown(self):
        if self._old_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = self._old_url
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.tmp.name + suffix)
            except OSError:
                pass

    def upgrade(self, revision: str = "head") -> None:
        command.upgrade(_alembic_cfg(), revision)

    def downgrade(self, revision: str) -> None:
        command.downgrade(_alembic_cfg(), revision)


class TestUpgradeOnEmptyDb(MigrationTestBase):
    def test_empty_db_upgrade_creates_all_tables(self):
        self.upgrade()
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        insp = inspect(engine)
        tables = set(insp.get_table_names())
        # 9 业务表 + alembic_version
        expected = {"users", "user_profiles", "body_records", "workout_plans",
                    "workout_logs", "checkins", "conversation_sessions",
                    "messages", "memory_entries", "alembic_version"}
        self.assertTrue(expected.issubset(tables), f"缺表: {expected - tables}")
        # 关键约束与索引在位
        uq = {tuple(u["column_names"]) for u in insp.get_unique_constraints("checkins")}
        self.assertIn(("user_id", "checkin_date"), uq)
        engine.dispose()


class TestUpgradeFromV05Db(MigrationTestBase):
    def test_create_all_db_upgrades_cleanly_and_keeps_data(self):
        # 构造 v0.5 旧库：经 baseline 迁移建出旧结构（等价 create_all 时代产物）
        self.upgrade("4d821b2af0c9")
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        with engine.connect() as c:
            c.execute(text("INSERT INTO users (username, password_hash, created_at)"
                           " VALUES ('alice', 'h', '2026-11-12 00:00:00')"))
            c.commit()
        engine.dispose()

        self.upgrade()  # 不得报错、不得重复建表

        engine = create_engine(f"sqlite:///{self.tmp.name}")
        with engine.connect() as c:
            rows = c.execute(text("SELECT username FROM users")).fetchall()
        self.assertEqual(rows[0][0], "alice")  # 旧数据保留
        engine.dispose()


class TestDowngrade(MigrationTestBase):
    def test_upgrade_then_downgrade_drops_tables(self):
        self.upgrade()
        self.downgrade("base")
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        insp = inspect(engine)
        self.assertNotIn("checkins", insp.get_table_names())
        engine.dispose()


class TestPercentEncodedUrl(MigrationTestBase):
    def test_percent_in_database_url_migrates(self):
        """R-1A-03：DATABASE_URL 含百分号编码（如密码 %40）时迁移可执行。

        回归点：env.py 经 ConfigParser 写 ini，未转义的 % 会抛插值 ValueError。
        """
        raw = os.path.join(os.path.dirname(self.tmp.name), "p%40ss.db")
        os.environ["DATABASE_URL"] = f"sqlite:///{raw}"
        self.upgrade()
        decoded = raw.replace("%40", "@")  # URL 解码后的真实文件
        engine = create_engine(f"sqlite:///{decoded}")
        self.assertIn("users", inspect(engine).get_table_names())
        engine.dispose()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(decoded + suffix)
            except OSError:
                pass


class Test1BDataCleanup(MigrationTestBase):
    """1B/B1-3：脏数据旧库（双 current/active + 乱 plan_version）迁移。

    验收（整改方案 B1-3）：每用户按 id 最大保留唯一 is_current/active
    （只翻标记不删历史行）；plan_version 按 id 顺序重排 1..N；
    部分唯一索引与 UNIQUE(user_id, plan_version) 建齐且真实生效。
    """

    def _seed_dirty_v05(self):
        """经 baseline 建 v0.5 旧结构，再灌脏数据（等价 1A-PG 实测缺陷现场）。"""
        self.upgrade("4d821b2af0c9")
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        with engine.connect() as c:
            c.execute(text("INSERT INTO users (id, username, password_hash,"
                           " created_at) VALUES (1, 'u1', 'h',"
                           " '2026-11-12 00:00:00'),"
                           " (2, 'u2', 'h', '2026-11-12 00:00:00')"))
            for i, sv in [(1, 5), (2, 2), (3, 9)]:
                c.execute(text("INSERT INTO user_profiles (user_id, profile_json,"
                               " schema_version, is_current, created_at)"
                               " VALUES (1, :pj, :sv, 1, '2026-11-12 00:00:00')"),
                          {"pj": f'{{"v":{i}}}', "sv": sv})
            c.execute(text("INSERT INTO user_profiles (user_id, profile_json,"
                           " schema_version, is_current, created_at)"
                           " VALUES (2, '{}', 1, 1, '2026-11-12 00:00:00')"))
            c.execute(text("INSERT INTO workout_plans (user_id, plan_json,"
                           " plan_version, status, created_at) VALUES"
                           " (1, '{}', 7, 'active', '2026-11-12 00:00:00'),"
                           " (1, '{}', 3, 'archived', '2026-11-12 00:00:00'),"
                           " (1, '{}', 5, 'active', '2026-11-12 00:00:00'),"
                           " (2, '{}', 4, 'archived', '2026-11-12 00:00:00')"))
            c.commit()
        engine.dispose()

    def _rows(self, sql):
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        with engine.connect() as c:
            rows = c.execute(text(sql)).fetchall()
        engine.dispose()
        return rows

    def test_dirty_db_dedup_and_renumber(self):
        self._seed_dirty_v05()
        self.upgrade()  # 1B 迁移：清理 + 重排 + 建唯一索引，不得报错

        profs = self._rows("SELECT id, user_id, schema_version, is_current"
                           " FROM user_profiles ORDER BY id")
        currents_u1 = [p for p in profs if p[1] == 1 and p[3] == 1]
        self.assertEqual(len(currents_u1), 1)
        self.assertEqual(currents_u1[0][0], 3, "必须保留主键 id 最大者")
        self.assertEqual(currents_u1[0][2], 9, "只翻标记，schema_version 不动")
        self.assertEqual(sum(1 for p in profs if p[1] == 1 and p[3] == 0), 2,
                         "历史行保留（不删除）")

        plans = self._rows("SELECT id, user_id, plan_version, status"
                           " FROM workout_plans ORDER BY id")
        active_u1 = [p for p in plans if p[1] == 1 and p[3] == "active"]
        self.assertEqual(active_u1, [(3, 1, 3, "active")],
                         "id 最大者保留 active，且 plan_version 重排为 1..N")
        self.assertEqual([p[2] for p in plans if p[1] == 1], [1, 2, 3])
        self.assertEqual([p[2] for p in plans if p[1] == 2], [1])

    def test_partial_unique_indexes_enforced(self):
        self._seed_dirty_v05()
        self.upgrade()
        # 部分唯一索引真实生效：第二行 is_current / active / 重复版本被拒
        with self.assertRaises(Exception) as cm:
            self._rows("INSERT INTO user_profiles (user_id, profile_json,"
                       " schema_version, is_current, created_at)"
                       " VALUES (2, '{}', 2, 1, '2026-11-12 00:00:00')")
        self.assertIn("unique", str(cm.exception).lower())
        with self.assertRaises(Exception) as cm:
            self._rows("INSERT INTO workout_plans (user_id, plan_json,"
                       " plan_version, status, created_at)"
                       " VALUES (1, '{}', 1, 'active', '2026-11-12 00:00:00')")
        self.assertIn("unique", str(cm.exception).lower())

    def test_index_shape_after_1b(self):
        self._seed_dirty_v05()
        self.upgrade()
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        insp = inspect(engine)
        names = {i["name"]: i for t in
                 ("user_profiles", "workout_plans", "workout_logs", "messages",
                  "checkins", "body_records", "memory_entries",
                  "conversation_sessions")
                 for i in insp.get_indexes(t)}
        # 新唯一索引建齐
        self.assertTrue(names["uq_profiles_user_current"]["unique"])
        self.assertEqual(names["uq_profiles_user_current"]["column_names"],
                         ["user_id"])
        self.assertTrue(names["uq_plans_user_active"]["unique"])
        self.assertEqual(names["uq_plans_user_version"]["column_names"],
                         ["user_id", "plan_version"])
        self.assertTrue(names["uq_logs_user_idemkey"]["unique"])
        # B1-7 冗余单列索引已删；conversation_sessions.user_id 保留
        for gone in ("ix_body_records_user_id", "ix_checkins_user_id",
                     "ix_memory_entries_user_id", "ix_user_profiles_user_id",
                     "ix_workout_plans_user_id", "ix_workout_logs_user_id",
                     "ix_messages_session_id"):
            self.assertNotIn(gone, names)
        self.assertIn("ix_conversation_sessions_user_id", names)
        # 幂等键列存在
        cols = [c["name"] for c in insp.get_columns("workout_logs")]
        self.assertIn("idempotency_key", cols)
        engine.dispose()


class Test1BDowngrade(MigrationTestBase):
    """1B：downgrade 成对——删列（batch）+ 恢复单列索引 + 去唯一索引。"""

    def test_downgrade_minus_one_restores_shape(self):
        self.upgrade()
        self.downgrade("-1")
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        insp = inspect(engine)
        cols = [c["name"] for c in insp.get_columns("workout_logs")]
        self.assertNotIn("idempotency_key", cols)
        names = {i["name"] for t in
                 ("user_profiles", "workout_plans", "workout_logs", "messages")
                 for i in insp.get_indexes(t)}
        for restored in ("ix_workout_logs_user_id", "ix_messages_session_id",
                         "ix_user_profiles_user_id", "ix_workout_plans_user_id"):
            self.assertIn(restored, names)
        self.assertFalse(any(n.startswith("uq_") for n in names))
        # 数据保留（baseline 的表仍在）
        self.assertIn("users", insp.get_table_names())
        engine.dispose()

    def test_upgrade_downgrade_upgrade_roundtrip(self):
        """upgrade → downgrade -1 → upgrade head 不得报错（幂等重建）。"""
        self.upgrade()
        self.downgrade("-1")
        self.upgrade()
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        self.assertIn("uq_logs_user_idemkey",
                      {i["name"] for i in
                       inspect(engine).get_indexes("workout_logs")})
        engine.dispose()


class Test1BAlembicCheck(MigrationTestBase):
    """1B：upgrade 至 head 后 alembic check 无漂移（models.py 与库一致）。"""

    def test_check_no_drift_at_head(self):
        self.upgrade()
        command.check(_alembic_cfg())  # 有漂移会抛 autogenerate 差异


if __name__ == "__main__":
    unittest.main()
