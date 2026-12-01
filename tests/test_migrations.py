"""Alembic 迁移测试（1A/B1-9，1B 扩展）。

覆盖路径（验收标准）：
1. 空库 upgrade head：9 表 + 索引建齐，alembic_version 盖章；
2. v0.5 旧库 upgrade head：不报错、不重复建表、数据保留。
   旧库两种等价构造：(a) 经 baseline 迁移建旧结构（TestUpgradeFromV05Db）；
   (b) 手工 DDL 精确复刻 create_all 产物（TestUpgradeFromCreateAllV05Db，
   R-1B-04——models 演进后 create_all 产物不再等价 v0.5，baseline 的
   "已有表/索引跳过"幂等分支须经手工 DDL 用例覆盖）；
3. upgrade → downgrade：表/列/索引被正确回滚；
4. 1B：脏数据清理重排、部分唯一索引生效、索引形状、alembic check 无漂移。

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
        # 10 业务表（2A 起 + exercises 目录）+ alembic_version
        expected = {"users", "user_profiles", "body_records", "workout_plans",
                    "workout_logs", "checkins", "conversation_sessions",
                    "messages", "memory_entries", "exercises",
                    "alembic_version"}
        self.assertTrue(expected.issubset(tables), f"缺表: {expected - tables}")
        # 关键约束与索引在位
        uq = {tuple(u["column_names"]) for u in insp.get_unique_constraints("checkins")}
        self.assertIn(("user_id", "checkin_date"), uq)
        # 2A/B2-1：目录 seed 9 个动作
        with engine.connect() as c:
            n = c.execute(text("SELECT COUNT(*) FROM exercises")).scalar()
        self.assertEqual(n, 9)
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


class TestUpgradeFromCreateAllV05Db(MigrationTestBase):
    """R-1B-04：真实 v0.5 旧库（create_all 产物形状）upgrade 路径。

    baseline 的"已有表/索引跳过"幂等分支面向 create_all 时代旧库；models
    演进后 create_all 产物不再等价 v0.5，故以手工 DDL 精确复刻 v0.5 九表
    结构（与 baseline 迁移建表语句同形），保住该分支覆盖：upgrade 不报错、
    不重复建表、数据保留、1B 新对象照常叠加。
    """

    # v0.5 create_all 产物（对照 baseline 迁移的建表语句逐表复刻）
    V05_DDL = (
        """CREATE TABLE users (
             id INTEGER NOT NULL PRIMARY KEY,
             username VARCHAR(64) NOT NULL,
             password_hash VARCHAR(256) NOT NULL,
             created_at DATETIME NOT NULL,
             UNIQUE (username))""",
        """CREATE TABLE body_records (
             id INTEGER NOT NULL PRIMARY KEY,
             user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
             record_date DATE NOT NULL,
             weight_kg FLOAT NOT NULL,
             body_fat_pct FLOAT,
             waist_cm FLOAT,
             created_at DATETIME NOT NULL,
             CONSTRAINT uq_body_user_date UNIQUE (user_id, record_date))""",
        "CREATE INDEX ix_body_records_user_id ON body_records (user_id)",
        """CREATE TABLE checkins (
             id INTEGER NOT NULL PRIMARY KEY,
             user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
             checkin_date DATE NOT NULL,
             workout_done BOOLEAN NOT NULL,
             diet_followed BOOLEAN NOT NULL,
             weight_kg FLOAT,
             note TEXT,
             created_at DATETIME NOT NULL,
             CONSTRAINT uq_checkin_user_date UNIQUE (user_id, checkin_date))""",
        "CREATE INDEX ix_checkins_user_id ON checkins (user_id)",
        """CREATE TABLE conversation_sessions (
             id INTEGER NOT NULL PRIMARY KEY,
             user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
             started_at DATETIME NOT NULL,
             ended_at DATETIME,
             summary TEXT)""",
        """CREATE INDEX ix_conversation_sessions_user_id
             ON conversation_sessions (user_id)""",
        """CREATE TABLE memory_entries (
             id INTEGER NOT NULL PRIMARY KEY,
             user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
             kind VARCHAR(16) NOT NULL,
             content TEXT NOT NULL,
             source VARCHAR(16) NOT NULL,
             confidence FLOAT NOT NULL,
             created_at DATETIME NOT NULL,
             updated_at DATETIME NOT NULL,
             superseded_by INTEGER REFERENCES memory_entries(id))""",
        "CREATE INDEX ix_memory_entries_user_id ON memory_entries (user_id)",
        "CREATE INDEX ix_memory_user_kind ON memory_entries (user_id, kind)",
        """CREATE TABLE user_profiles (
             id INTEGER NOT NULL PRIMARY KEY,
             user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
             profile_json JSON NOT NULL,
             schema_version INTEGER NOT NULL,
             is_current BOOLEAN NOT NULL,
             created_at DATETIME NOT NULL)""",
        """CREATE INDEX ix_profiles_user_current
             ON user_profiles (user_id, is_current)""",
        "CREATE INDEX ix_user_profiles_user_id ON user_profiles (user_id)",
        """CREATE TABLE workout_plans (
             id INTEGER NOT NULL PRIMARY KEY,
             user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
             plan_json JSON NOT NULL,
             plan_version INTEGER NOT NULL,
             status VARCHAR(16) NOT NULL,
             created_at DATETIME NOT NULL,
             activated_at DATETIME)""",
        "CREATE INDEX ix_plans_user_status ON workout_plans (user_id, status)",
        "CREATE INDEX ix_workout_plans_user_id ON workout_plans (user_id)",
        """CREATE TABLE messages (
             id INTEGER NOT NULL PRIMARY KEY,
             session_id INTEGER NOT NULL
               REFERENCES conversation_sessions(id) ON DELETE CASCADE,
             role VARCHAR(16) NOT NULL,
             content TEXT NOT NULL,
             created_at DATETIME NOT NULL)""",
        "CREATE INDEX ix_messages_session ON messages (session_id, created_at)",
        "CREATE INDEX ix_messages_session_id ON messages (session_id)",
        """CREATE TABLE workout_logs (
             id INTEGER NOT NULL PRIMARY KEY,
             user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
             plan_id INTEGER REFERENCES workout_plans(id),
             session_date DATE NOT NULL,
             exercise_name VARCHAR(64) NOT NULL,
             sets_json JSON NOT NULL,
             rpe FLOAT,
             duration_min INTEGER,
             note TEXT,
             created_at DATETIME NOT NULL)""",
        "CREATE INDEX ix_logs_user_date ON workout_logs (user_id, session_date)",
        "CREATE INDEX ix_workout_logs_user_id ON workout_logs (user_id)",
    )

    def test_create_all_shaped_db_upgrades_and_keeps_data(self):
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        with engine.connect() as c:
            for stmt in self.V05_DDL:
                c.execute(text(stmt))
            c.execute(text("INSERT INTO users (username, password_hash,"
                           " created_at)"
                           " VALUES ('alice', 'h', '2026-11-12 00:00:00')"))
            c.execute(text("INSERT INTO user_profiles (user_id, profile_json,"
                           " schema_version, is_current, created_at)"
                           " VALUES (1, '{\"goal\": \"cut\"}', 1, 1,"
                           " '2026-11-12 00:00:00')"))
            c.execute(text("INSERT INTO workout_plans (user_id, plan_json,"
                           " plan_version, status, created_at)"
                           " VALUES (1, '{\"week\": 1}', 3, 'active',"
                           " '2026-11-12 00:00:00')"))
            c.commit()
        engine.dispose()

        self.upgrade()  # baseline 幂等跳过 + 1B 叠加，均不得报错

        engine = create_engine(f"sqlite:///{self.tmp.name}")
        insp = inspect(engine)
        with engine.connect() as c:
            rows = c.execute(text("SELECT username FROM users")).fetchall()
            profs = c.execute(text("SELECT profile_json, schema_version,"
                                   " is_current FROM user_profiles")).fetchall()
            plans = c.execute(text("SELECT plan_version, status"
                                   " FROM workout_plans")).fetchall()
        self.assertEqual(rows[0][0], "alice")          # 旧数据保留
        self.assertEqual(profs[0][1:], (1, True))      # 标志不动
        self.assertEqual(plans[0], (1, "active"))      # plan_version 重排 1..N
        # 1B 新对象照常叠加：幂等键列 + 唯一索引
        cols = [c_["name"] for c_ in insp.get_columns("workout_logs")]
        self.assertIn("idempotency_key", cols)
        names = {i["name"] for i in insp.get_indexes("user_profiles")}
        self.assertIn("uq_profiles_user_current", names)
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
                       " plan_version, status, created_at, schema_version)"
                       " VALUES (1, '{}', 1, 'active',"
                       " '2026-11-12 00:00:00', 1)")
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

    def test_downgrade_to_baseline_restores_shape(self):
        """head → baseline 全量回滚：1B 与 2A 对象均撤销，单列索引恢复。"""
        self.upgrade()
        # 2A 之后 head 的前一版不再是 1B，rollback 须直达 baseline
        self.downgrade("4d821b2af0c9")
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        insp = inspect(engine)
        cols = [c["name"] for c in insp.get_columns("workout_logs")]
        self.assertNotIn("idempotency_key", cols)
        self.assertNotIn("exercise_id", cols)
        self.assertNotIn("slot_id", cols)      # 2A/R-2A-02 成对回滚
        self.assertNotIn("updated_at", cols)    # 2A/R-2A-09 成对回滚
        names = {i["name"] for t in
                 ("user_profiles", "workout_plans", "workout_logs", "messages")
                 for i in insp.get_indexes(t)}
        for restored in ("ix_workout_logs_user_id", "ix_messages_session_id",
                         "ix_user_profiles_user_id", "ix_workout_plans_user_id"):
            self.assertIn(restored, names)
        self.assertFalse(any(n.startswith("uq_") for n in names))
        # 2A 对象撤销：messages.user_id 列与索引消失、exercises 表不存在
        msg_cols = [c["name"] for c in insp.get_columns("messages")]
        self.assertNotIn("user_id", msg_cols)
        self.assertNotIn("ix_messages_user_session", names)
        self.assertNotIn("exercises", insp.get_table_names())
        # 数据保留（baseline 的表仍在）
        self.assertIn("users", insp.get_table_names())
        engine.dispose()

    def test_upgrade_downgrade_upgrade_roundtrip(self):
        """upgrade → downgrade(baseline) → upgrade head 不得报错（幂等重建）。"""
        self.upgrade()
        self.downgrade("4d821b2af0c9")
        self.upgrade()
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        self.assertIn("uq_logs_user_idemkey",
                      {i["name"] for i in
                       inspect(engine).get_indexes("workout_logs")})
        engine.dispose()


class Test1BAlembicCheck(MigrationTestBase):
    """1B/2A：upgrade 至 head 后 alembic check 无漂移（models.py 与库一致）。"""

    def test_check_no_drift_at_head(self):
        self.upgrade()
        command.check(_alembic_cfg())  # 有漂移会抛 autogenerate 差异


class Test2AMigration(MigrationTestBase):
    """2A（B2-1/B2-2/B2-5/B2-8，D4/D12）：目录 seed、messages.user_id
    回填、checkins.weight_kg 移除回填、exercise_id 回填、降级成对。"""

    def _seed_1b_shaped_db(self):
        """经 baseline+1B 建旧结构，灌 2A 之前的典型数据。"""
        self.upgrade("9e3f1b2a7c4d")
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        with engine.connect() as c:
            c.execute(text("INSERT INTO users (id, username, password_hash,"
                           " created_at) VALUES (1, 'u1', 'h',"
                           " '2026-11-01 00:00:00'),"
                           " (2, 'u2', 'h', '2026-11-01 00:00:00')"))
            # 两用户的会话与消息（B2-2 回填对象）
            c.execute(text("INSERT INTO conversation_sessions (id, user_id,"
                           " started_at) VALUES (10, 1, '2026-11-02 00:00:00'),"
                           " (20, 2, '2026-11-02 00:00:00')"))
            c.execute(text("INSERT INTO messages (session_id, role, content,"
                           " created_at) VALUES (10, 'user', 'u1的私密话',"
                           " '2026-11-02 01:00:00'),"
                           " (20, 'user', 'u2的私密话',"
                           " '2026-11-02 01:00:00')"))
            # 打卡带体重（D4 回填对象）：u1 同日已有 body 记录（保留 body 值）、
            # u2 同日无 body 记录（须回填）
            c.execute(text("INSERT INTO body_records (user_id, record_date,"
                           " weight_kg, created_at) VALUES (1, '2026-11-10',"
                           " 61.0, '2026-11-10 08:00:00')"))
            c.execute(text("INSERT INTO checkins (user_id, checkin_date,"
                           " workout_done, diet_followed, weight_kg,"
                           " created_at) VALUES (1, '2026-11-10', 1, 1, 60.0,"
                           " '2026-11-10 09:00:00'),"
                           " (2, '2026-11-10', 1, 1, 70.0,"
                           " '2026-11-10 09:00:00')"))
            # 训练日志（exercise_id 回填对象）：一名匹配目录、一名不匹配
            c.execute(text("INSERT INTO workout_logs (user_id, session_date,"
                           " exercise_name, sets_json, created_at)"
                           " VALUES (1, '2026-11-10', '深蹲', '[]',"
                           " '2026-11-10 10:00:00'),"
                           " (1, '2026-11-10', '自定义动作', '[]',"
                           " '2026-11-10 10:00:00')"))
            # 旧版计划行（plan schema_version 回填对象，baseline 形状无该列）
            c.execute(text("INSERT INTO workout_plans (user_id, plan_json,"
                           " plan_version, status, created_at)"
                           " VALUES (1, '{\"week\": 1}', 7, 'active',"
                           " '2026-11-10 00:00:00')"))
            c.commit()
        engine.dispose()

    def _rows(self, sql):
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        with engine.connect() as c:
            rows = c.execute(text(sql)).fetchall()
        engine.dispose()
        return rows

    def _exec(self, sql):
        """执行写语句（INSERT/UPDATE，无结果集）。"""
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        with engine.connect() as c:
            c.execute(text(sql))
            c.commit()
        engine.dispose()

    def test_messages_user_id_backfilled_and_not_null(self):
        self._seed_1b_shaped_db()
        self.upgrade()  # 2A 迁移：加列 → 回填 → NOT NULL + 索引

        rows = self._rows("SELECT m.id, cs.user_id, m.user_id"
                          " FROM messages m"
                          " JOIN conversation_sessions cs ON cs.id = m.session_id")
        self.assertTrue(all(sess_uid == msg_uid
                            for _, sess_uid, msg_uid in rows))
        self.assertEqual({r[2] for r in rows}, {1, 2})

        engine = create_engine(f"sqlite:///{self.tmp.name}")
        insp = inspect(engine)
        cols = {c["name"]: c for c in insp.get_columns("messages")}
        self.assertFalse(cols["user_id"]["nullable"], "user_id 必须 NOT NULL")
        names = {i["name"]: i for i in insp.get_indexes("messages")}
        self.assertEqual(names["ix_messages_user_session"]["column_names"],
                         ["user_id", "session_id", "created_at"])
        engine.dispose()

    def test_checkins_weight_backfilled_then_column_dropped(self):
        self._seed_1b_shaped_db()
        self.upgrade()

        engine = create_engine(f"sqlite:///{self.tmp.name}")
        cols = {c["name"] for c in inspect(engine).get_columns("checkins")}
        self.assertNotIn("weight_kg", cols)  # 列已移除
        engine.dispose()

        body = self._rows("SELECT user_id, record_date, weight_kg"
                          " FROM body_records ORDER BY user_id")
        # SQLite DATE 以字符串回读；u1：同日已有 body 记录（61.0）→ 打卡的
        # 60.0 不得覆盖（保留 body 值）
        self.assertIn((1, "2026-11-10", 61.0), body)
        self.assertNotIn((1, "2026-11-10", 60.0), body)
        # u2：无存量 body 记录 → 回填打卡体重 70.0
        self.assertIn((2, "2026-11-10", 70.0), body)

    def test_workout_logs_exercise_id_backfill(self):
        self._seed_1b_shaped_db()
        self.upgrade()

        rows = self._rows("SELECT exercise_name, exercise_id"
                          " FROM workout_logs ORDER BY id")
        self.assertEqual(rows[0], ("深蹲", "barbell_squat"))  # 别名命中目录
        self.assertIsNone(rows[1][1])                          # 未知动作不硬填

    def test_users_timezone_backfilled(self):
        self._seed_1b_shaped_db()
        self.upgrade()

        rows = self._rows("SELECT timezone, consent_version FROM users"
                          " ORDER BY id")
        self.assertTrue(all(tz == "Asia/Shanghai" for tz, _ in rows))
        self.assertTrue(all(cv is None for _, cv in rows))  # consent 默认空

    def test_plans_schema_version_backfilled(self):
        """R-2A-07：迁移前插入的旧 plan 行被回填 schema_version=1。"""
        self._seed_1b_shaped_db()
        self.upgrade()
        # 旧行（迁移前插入，plan_version=7）被回填为 1
        plans = self._rows("SELECT plan_version, schema_version"
                           " FROM workout_plans")
        self.assertEqual(sorted(plans), [(7, 1)])
        # 新写入可显式指定 2
        self._exec("INSERT INTO workout_plans (user_id, plan_json,"
                   " plan_version, status, created_at, schema_version)"
                   " VALUES (1, '{}', 1, 'archived', '2026-11-10 00:00:00', 2)")
        plans = self._rows("SELECT plan_version, schema_version"
                           " FROM workout_plans")
        self.assertEqual(sorted(plans), [(1, 2), (7, 1)])

    def test_workout_logs_slot_id_and_updated_at_columns(self):
        """R-2A-02/09：升级后 workout_logs 具 slot_id / updated_at 可空列。"""
        self._seed_1b_shaped_db()
        self.upgrade()
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        cols = {c["name"]: c for c in
                inspect(engine).get_columns("workout_logs")}
        self.assertIn("slot_id", cols)
        self.assertIn("updated_at", cols)
        self.assertTrue(cols["slot_id"]["nullable"])
        self.assertTrue(cols["updated_at"]["nullable"])
        engine.dispose()

    def test_2a_downgrade_restores_shape(self):
        """2A 降级成对：目录表删除、列回滚（weight_kg 以可空列恢复）。"""
        self._seed_1b_shaped_db()
        self.upgrade()
        self.downgrade("9e3f1b2a7c4d")

        engine = create_engine(f"sqlite:///{self.tmp.name}")
        insp = inspect(engine)
        self.assertNotIn("exercises", insp.get_table_names())
        cols = {c["name"] for c in insp.get_columns("checkins")}
        self.assertIn("weight_kg", cols)  # 列恢复（数据不回滚，见迁移 docstring）
        msgs = {c["name"] for c in insp.get_columns("messages")}
        self.assertNotIn("user_id", msgs)
        users = {c["name"] for c in insp.get_columns("users")}
        self.assertNotIn("timezone", users)
        logs = {c["name"] for c in insp.get_columns("workout_logs")}
        self.assertNotIn("slot_id", logs)      # R-2A-02 成对回滚
        self.assertNotIn("updated_at", logs)    # R-2A-09 成对回滚
        self.assertNotIn("exercise_id", logs)
        plans = {c["name"] for c in insp.get_columns("workout_plans")}
        self.assertNotIn("schema_version", plans)
        engine.dispose()

    def test_2a_roundtrip_idempotent(self):
        self._seed_1b_shaped_db()
        self.upgrade()
        self.downgrade("9e3f1b2a7c4d")
        self.upgrade()  # 不得报错（重复执行加列/回填/seed 幂等）
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        insp = inspect(engine)
        self.assertIn("exercises", insp.get_table_names())
        self.assertFalse({c["name"]: c for c in
                        insp.get_columns("messages")}["user_id"]["nullable"])
        engine.dispose()


class Test2BMigration(MigrationTestBase):
    """2B（B2-3/B2-4/B2-7，B2-9 item 4）：墓碑列、红线评估表、账户软删、
    令牌三表、枚举 CHECK 约束，以及 downgrade 成对。"""

    def _insp(self):
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        return inspect(engine)

    def test_upgrade_adds_columns_tables_and_checks(self):
        self.upgrade()
        insp = self._insp()

        tables = set(insp.get_table_names())
        for t in ("safety_assessments", "refresh_tokens", "revoked_tokens",
                  "password_resets"):
            self.assertIn(t, tables)

        mem_cols = {c["name"] for c in insp.get_columns("memory_entries")}
        self.assertTrue({"deleted_at", "deleted_by"}.issubset(mem_cols))
        user_cols = {c["name"] for c in insp.get_columns("users")}
        self.assertIn("deleted_at", user_cols)

        # B2-9 item 4：CHECK 约束在位（SQLite 反射自建表 SQL）
        msg_checks = [c["name"] for c in insp.get_check_constraints("messages")]
        self.assertIn("ck_messages_role", msg_checks)
        mem_checks = [c["name"]
                      for c in insp.get_check_constraints("memory_entries")]
        self.assertIn("ck_memory_kind", mem_checks)
        self.assertIn("ck_memory_source", mem_checks)
        plan_checks = [c["name"]
                       for c in insp.get_check_constraints("workout_plans")]
        self.assertIn("ck_plans_status", plan_checks)

    def test_check_constraints_enforced_on_sqlite(self):
        from sqlalchemy.exc import IntegrityError
        self.upgrade()
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        with engine.connect() as c:
            c.execute(text("INSERT INTO users (username, password_hash,"
                           " created_at, timezone) VALUES ('u1', 'h',"
                           " '2026-11-16 00:00:00', 'Asia/Shanghai')"))
            c.execute(text("INSERT INTO conversation_sessions (user_id,"
                           " started_at) VALUES (1, '2026-11-16 00:00:00')"))
            c.execute(text("INSERT INTO memory_entries (user_id, kind, content,"
                           " source, confidence, created_at, updated_at)"
                           " VALUES (1, 'fact', 'x', 'agent', 1.0,"
                           " '2026-11-16 00:00:00', '2026-11-16 00:00:00')"))
            c.commit()

            def reject(stmt: str, params: dict | None = None) -> None:
                # R-2B-32：断言 IntegrityError（非宽泛 Exception），且每次
                # 失败后回滚——否则连接进入 PendingRollback，后续断言假阳性
                with self.assertRaises(IntegrityError):
                    c.execute(text(stmt), params or {})
                    c.commit()
                c.rollback()

            for bad in ("system", "admin", ""):
                reject("INSERT INTO messages (session_id, user_id,"
                       " role, content) VALUES (1, 1, :r, 'x')", {"r": bad})
            for bad in ("note", "秘密"):
                reject("INSERT INTO memory_entries (user_id, kind,"
                       " content) VALUES (1, :k, 'x')", {"k": bad})
            reject("UPDATE memory_entries SET source = :s WHERE id = 1",
                   {"s": "hacker"})
            reject("INSERT INTO workout_plans (user_id, plan_json,"
                   " plan_version, status) VALUES (1, '{}', 1, 'hacked')")
        engine.dispose()

    def test_safety_assessment_table_shape(self):
        self.upgrade()
        insp = self._insp()
        cols = {c["name"]: c for c in insp.get_columns("safety_assessments")}
        for name in ("user_id", "assessed_at", "blocked", "reasons_json",
                     "profile_version", "source"):
            self.assertIn(name, cols)
        self.assertFalse(cols["blocked"]["nullable"])
        names = {i["name"] for i in insp.get_indexes("safety_assessments")}
        self.assertIn("ix_safety_user_assessed", names)

    def test_downgrade_2b_pairwise(self):
        self.upgrade()
        self.downgrade("3f5a2c8d9e01")  # 回到 2A head
        insp = self._insp()
        tables = set(insp.get_table_names())
        for t in ("safety_assessments", "refresh_tokens", "revoked_tokens",
                  "password_resets"):
            self.assertNotIn(t, tables)
        mem_cols = {c["name"] for c in insp.get_columns("memory_entries")}
        self.assertNotIn("deleted_at", mem_cols)
        self.assertNotIn("deleted_by", mem_cols)
        user_cols = {c["name"] for c in insp.get_columns("users")}
        self.assertNotIn("deleted_at", user_cols)
        msg_checks = [c["name"] for c in insp.get_check_constraints("messages")]
        self.assertNotIn("ck_messages_role", msg_checks)
        plan_checks = [c["name"]
                       for c in insp.get_check_constraints("workout_plans")]
        self.assertNotIn("ck_plans_status", plan_checks)

    def test_upgrade_downgrade_upgrade_roundtrip(self):
        self.upgrade()
        self.downgrade("3f5a2c8d9e01")
        self.upgrade()  # 往返不报错
        insp = self._insp()
        self.assertIn("safety_assessments", set(insp.get_table_names()))


class Test2CMigration(MigrationTestBase):
    """上线门禁第 1 批（G-02/G-11/G-19/G-28/G-31）：closed_at/archived_at
    列、refresh_tokens 自引用 FK 补 ON DELETE SET NULL（手工重建分路），
    downgrade 成对 + 往返 + alembic check 无漂移。"""

    def _insp(self):
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        return inspect(engine)

    def _self_fk(self):
        for fk in self._insp().get_foreign_keys("refresh_tokens"):
            if fk["referred_table"] == "refresh_tokens":
                return fk
        self.fail("refresh_tokens 自引用 FK 不存在")

    def test_upgrade_adds_columns_and_set_null_fk(self):
        self.upgrade()
        insp = self._insp()
        cols = {c["name"] for c in insp.get_columns("conversation_sessions")}
        self.assertTrue({"closed_at", "archived_at"}.issubset(cols))
        fk = self._self_fk()
        self.assertEqual((fk["options"] or {}).get("ondelete"), "SET NULL")
        # SET NULL 行为实测：经 EngineFactory（外键 pragma 开启）删父行
        from storage.engine import get_engine
        eng = get_engine(f"sqlite:///{self.tmp.name}")
        with eng.connect() as c:
            c.execute(text("INSERT INTO users (username, password_hash,"
                           " created_at, timezone) VALUES ('u1', 'h',"
                           " '2026-11-16 00:00:00', 'Asia/Shanghai')"))
            c.execute(text("INSERT INTO refresh_tokens (user_id, token_hash,"
                           " issued_at, expires_at)"
                           " VALUES (1, 'rh-a', '2026-11-16 00:00:00',"
                           " '2027-01-01 00:00:00')"))
            c.execute(text("INSERT INTO refresh_tokens (user_id, token_hash,"
                           " issued_at, expires_at, replaced_by)"
                           " VALUES (1, 'rh-b', '2026-11-16 00:00:00',"
                           " '2027-01-01 00:00:00', 1)"))
            c.execute(text("DELETE FROM refresh_tokens WHERE id = 1"))
            row = c.execute(text("SELECT replaced_by FROM refresh_tokens"
                                 " WHERE token_hash = 'rh-b'")).fetchone()
            c.commit()
        self.assertIsNone(row[0], "SET NULL：删父行后子行指针置空（G-11）")
        eng.dispose()
        # alembic check 无漂移（模型与迁移一致）
        command.check(_alembic_cfg())

    def test_downgrade_2c_pairwise(self):
        self.upgrade()
        self.downgrade("7a8b9c0d1e2f")  # 回到 2B head
        insp = self._insp()
        cols = {c["name"] for c in insp.get_columns("conversation_sessions")}
        self.assertNotIn("closed_at", cols)
        self.assertNotIn("archived_at", cols)
        fk = self._self_fk()
        self.assertIsNone((fk["options"] or {}).get("ondelete"))

    def test_upgrade_downgrade_upgrade_roundtrip(self):
        self.upgrade()
        self.downgrade("7a8b9c0d1e2f")
        self.upgrade()  # 往返不报错
        cols = {c["name"]
                for c in self._insp().get_columns("conversation_sessions")}
        self.assertIn("archived_at", cols)

    def test_upgrade_resumes_from_rename_interruption_window(self):
        """R-2C-11：上次中断在"旧表已删、改名未完成"窗口（DDL 非事务）——

        refresh_tokens_new 是唯一数据副本，重跑须先改名恢复再走正常
        重建流程，数据零丢失。"""
        self.upgrade("7a8b9c0d1e2f")  # 2B head：无 ondelete 的旧结构
        eng = create_engine(f"sqlite:///{self.tmp.name}")
        with eng.connect() as c:
            # 手工推进到中断窗口：新表建好、数据拷完、旧表已删，
            # RENAME 未执行（模拟掉电/被杀）
            c.execute(text(
                "CREATE TABLE refresh_tokens_new ("
                " id INTEGER NOT NULL, user_id INTEGER NOT NULL,"
                " token_hash VARCHAR(64) NOT NULL,"
                " issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL,"
                " revoked_at DATETIME, replaced_by INTEGER,"
                " user_agent VARCHAR(128), PRIMARY KEY (id),"
                " UNIQUE (token_hash))"))
            c.execute(text(
                "INSERT INTO users (username, password_hash, created_at,"
                " timezone) VALUES ('u1', 'h', '2026-11-16 00:00:00',"
                " 'Asia/Shanghai')"))
            c.execute(text(
                "INSERT INTO refresh_tokens (user_id, token_hash, issued_at,"
                " expires_at) VALUES (1, 'rh-survivor',"
                " '2026-11-16 00:00:00', '2027-01-01 00:00:00')"))
            c.execute(text(
                "INSERT INTO refresh_tokens_new (id, user_id, token_hash,"
                " issued_at, expires_at) SELECT id, user_id, token_hash,"
                " issued_at, expires_at FROM refresh_tokens"))
            c.execute(text("DROP TABLE refresh_tokens"))
            c.commit()
        eng.dispose()
        # 重跑 upgrade：先恢复唯一副本，再正常重建，数据幸存
        self.upgrade("head")
        eng = create_engine(f"sqlite:///{self.tmp.name}")
        with eng.connect() as c:
            row = c.execute(text(
                "SELECT token_hash FROM refresh_tokens WHERE id = 1"
            )).fetchone()
            c.commit()
        self.assertEqual(row[0], "rh-survivor")
        eng.dispose()
        fk = self._self_fk()
        self.assertEqual((fk["options"] or {}).get("ondelete"), "SET NULL")


class Test65DedupeKeyMigration(MigrationTestBase):
    """⑥-5：memory_entries.dedupe_key 列与部分唯一索引（双引擎同形状）。"""

    def _inspector(self):
        return inspect(create_engine(f"sqlite:///{self.tmp.name}"))

    def _insert_user(self, user_id: int, name: str) -> None:
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        with engine.connect() as c:
            c.execute(text(
                "INSERT INTO users (id, username, password_hash, created_at,"
                " timezone) VALUES (:i, :u, 'h', '2026-11-01 00:00:00',"
                " 'Asia/Shanghai')"), {"i": user_id, "u": name})
            c.commit()
        engine.dispose()

    def _insert_memory(self, user_id: int, dedupe_key: str | None) -> None:
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        try:
            with engine.connect() as c:
                c.execute(text(
                    "INSERT INTO memory_entries (user_id, kind, content,"
                    " source, confidence, created_at, updated_at, dedupe_key)"
                    " VALUES (:u, 'fact', '周报', 'tools', 1.0,"
                    " '2026-11-01 00:00:00', '2026-11-01 00:00:00',"
                    " :k)"), {"u": user_id, "k": dedupe_key})
                c.commit()
        finally:
            engine.dispose()

    def test_upgrade_adds_column_and_partial_unique_index(self):
        self.upgrade()
        insp = self._inspector()
        cols = {c["name"] for c in insp.get_columns("memory_entries")}
        self.assertIn("dedupe_key", cols)
        indexes = {i["name"]: i for i in insp.get_indexes("memory_entries")}
        self.assertIn("uq_memory_user_dedupe", indexes)
        self.assertTrue(indexes["uq_memory_user_dedupe"]["unique"])
        self.assertEqual(indexes["uq_memory_user_dedupe"]["column_names"],
                         ["user_id", "dedupe_key"])

    def test_partial_unique_index_enforced(self):
        self.upgrade()
        self._insert_user(1, "alice")
        self._insert_user(2, "bob")
        self._insert_memory(1, "weekly:2026-W49")
        # 同用户同幂等键拒绝（重复执行巩固任务的数据库兜底）
        with self.assertRaises(Exception) as ctx:
            self._insert_memory(1, "weekly:2026-W49")
        self.assertIn("unique", str(ctx.exception).lower())
        # 不同用户可各自持有同周周报
        self._insert_memory(2, "weekly:2026-W49")
        # NULL 不参与部分唯一索引：普通记忆可重复
        self._insert_memory(1, None)
        self._insert_memory(1, None)
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        with engine.connect() as c:
            count = c.execute(text(
                "SELECT COUNT(*) FROM memory_entries")).scalar()
        engine.dispose()
        self.assertEqual(count, 4)

    def test_existing_rows_backfilled_with_null_and_downgrade_pairwise(self):
        self.upgrade("e5f7a9b1c3d4")
        self._insert_user(1, "alice")
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        with engine.connect() as c:
            c.execute(text(
                "INSERT INTO memory_entries (user_id, kind, content, source,"
                " confidence, created_at, updated_at) VALUES (1, 'fact',"
                " '周报', 'tools', 1.0, '2026-11-01 00:00:00',"
                " '2026-11-01 00:00:00')"))
            c.commit()
        engine.dispose()
        self.upgrade()  # e5f7 → head：旧行保留，dedupe_key 为 NULL
        engine = create_engine(f"sqlite:///{self.tmp.name}")
        with engine.connect() as c:
            row = c.execute(text(
                "SELECT content, dedupe_key FROM memory_entries")).fetchone()
        engine.dispose()
        self.assertEqual(row, ("周报", None))

        self.downgrade("e5f7a9b1c3d4")
        insp = self._inspector()
        cols = {c["name"] for c in insp.get_columns("memory_entries")}
        self.assertNotIn("dedupe_key", cols)
        self.assertNotIn("uq_memory_user_dedupe",
                         {i["name"] for i in insp.get_indexes("memory_entries")})
        # 往返可重建
        self.upgrade()
        cols = {c["name"]
                for c in self._inspector().get_columns("memory_entries")}
        self.assertIn("dedupe_key", cols)


if __name__ == "__main__":
    unittest.main()
