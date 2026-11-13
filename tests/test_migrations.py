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
        # 构造 v0.5 旧库（等价于既有 create_all 的结果，含数据）
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        Base.metadata.create_all(engine)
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


if __name__ == "__main__":
    unittest.main()
