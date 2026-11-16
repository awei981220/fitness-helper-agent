"""
storage/models.py + engine.py 测试（1B）

运行方式（在项目根目录）：
    python -m unittest tests.test_storage_models -v
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # 支持单模块运行（R-1A-15）

from sqlalchemy import inspect

from storage.engine import get_engine, init_db, session_scope
from storage.models import (
    Base, User, UserProfile, BodyRecord, WorkoutPlan, WorkoutLog,
    Checkin, ConversationSession, Message, MemoryEntry,
)
from _support import reset_engine

ALL_TABLES = {
    "users", "user_profiles", "body_records", "workout_plans",
    "workout_logs", "checkins", "conversation_sessions", "messages",
    "memory_entries", "exercises",  # 2A/B2-1/D12：动作目录
}


class StorageTestBase(unittest.TestCase):
    """每个用例使用独立的临时 SQLite 文件库（WAL 需要文件库）。"""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.url = f"sqlite:///{self.tmp.name}"
        init_db(self.url)

    def tearDown(self):
        reset_engine()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.tmp.name + suffix)
            except OSError:
                pass


class TestSchema(StorageTestBase):
    def test_all_tables_created(self):
        engine = get_engine(self.url)
        existing = set(inspect(engine).get_table_names())
        self.assertEqual(ALL_TABLES, ALL_TABLES & existing)

    def test_all_business_tables_have_user_id(self):
        # 2A/B2-2：messages 已冗余 user_id（RLS 隔离键），不再豁免；
        # exercises 是全局只读目录（E1）、users 是根表——两者豁免
        business_tables = ALL_TABLES - {"exercises", "users"}
        engine = get_engine(self.url)
        insp = inspect(engine)
        for table in business_tables:
            cols = {c["name"] for c in insp.get_columns(table)}
            self.assertIn("user_id", cols, f"{table} 缺少 user_id 列")

    def test_messages_user_id_not_null_2a(self):
        """2A/B2-2：messages.user_id 非空（RLS 隔离键）。"""
        engine = get_engine(self.url)
        cols = {c["name"]: c for c in inspect(engine).get_columns("messages")}
        self.assertIn("user_id", cols)
        self.assertFalse(cols["user_id"]["nullable"])

    def test_checkins_weight_column_removed_d4(self):
        """2A/D4：checkins.weight_kg 列已移除（体重统一走 body_records）。"""
        engine = get_engine(self.url)
        cols = {c["name"] for c in inspect(engine).get_columns("checkins")}
        self.assertNotIn("weight_kg", cols)

    def test_audit_timestamp_columns_2a(self):
        """2A/B2-8：mutable 表（checkins/body_records）带 updated_at 审计列。"""
        engine = get_engine(self.url)
        for table in ("checkins", "body_records"):
            cols = {c["name"] for c in inspect(engine).get_columns(table)}
            self.assertIn("updated_at", cols, f"{table} 缺少 updated_at")

    def test_idempotency_unique_constraints(self):
        engine = get_engine(self.url)
        insp = inspect(engine)
        constraints = {
            tuple(c["column_names"])
            for c in insp.get_unique_constraints("body_records")
        } | {
            tuple(c["column_names"])
            for c in insp.get_unique_constraints("checkins")
        }
        self.assertIn(("user_id", "record_date"), constraints)
        self.assertIn(("user_id", "checkin_date"), constraints)


class TestEngine(StorageTestBase):
    def test_sqlite_wal_and_foreign_keys_enabled(self):
        with session_scope(self.url) as s:
            text = __import__("sqlalchemy").text
            mode = s.execute(text("PRAGMA journal_mode")).scalar()
            fk = s.execute(text("PRAGMA foreign_keys")).scalar()
            busy = s.execute(text("PRAGMA busy_timeout")).scalar()
        self.assertEqual(mode.lower(), "wal")
        self.assertEqual(fk, 1)
        self.assertEqual(busy, 5000)  # R-1A-07：busy_timeout 显式断言

    def test_session_scope_commit_and_rollback(self):
        with session_scope(self.url) as s:
            s.add(User(username="alice", password_hash="x"))
        with session_scope(self.url) as s:
            self.assertEqual(s.query(User).count(), 1)

        try:
            with session_scope(self.url) as s:
                s.add(User(username="bob", password_hash="y"))
                raise RuntimeError("强制失败")
        except RuntimeError:
            pass
        with session_scope(self.url) as s:
            self.assertEqual(s.query(User).count(), 1)  # 回滚成功

    def test_json_columns_roundtrip(self):
        profile_data = {"sex": "male", "age": 30, "目标": "减脂"}
        with session_scope(self.url) as s:
            u = User(username="u1", password_hash="x")
            s.add(u)
            s.flush()
            s.add(UserProfile(user_id=u.id, profile_json=profile_data))
        with session_scope(self.url) as s:
            loaded = s.query(UserProfile).one()
            self.assertEqual(loaded.profile_json["目标"], "减脂")


if __name__ == "__main__":
    unittest.main()
