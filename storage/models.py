"""
storage/models.py —— 数据模型（SQLAlchemy 2.0 风格，双引擎共用）

设计依据：docs/存储与记忆模块设计文档.md §4
- 所有业务表带 user_id 并建索引（隔离第一道防线）；
- 打卡/体重按 (user_id, date) 唯一约束（幂等，重复提交=更新）；
- 档案与计划版本化（is_current / plan_version）；
- 明细用 JSON 列，可查询维度用独立列。

本文件不 import langchain 等任何框架。
"""

from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import (
    JSON, Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text,
    UniqueConstraint, Index, text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _utcnow() -> datetime:
    """库内统一时间戳：UTC naive（B1-7/D3 方案 A，双引擎行为一致）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class User(Base):
    """用户账户。"""
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class UserProfile(Base):
    """用户档案（版本化：更新=插入新行并切换 is_current，可回溯）。"""
    __tablename__ = "user_profiles"
    __table_args__ = (
        Index("ix_profiles_user_current", "user_id", "is_current"),
        # B1-3 部分唯一索引：每用户至多一个 current（双引擎行为一致）
        Index("uq_profiles_user_current", "user_id", unique=True,
              sqlite_where=text("is_current = 1"),
              postgresql_where=text("is_current IS TRUE")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    profile_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class BodyRecord(Base):
    """身体指标时序（体重/体脂/腰围）。同日重复提交 = 更新（幂等）。"""
    __tablename__ = "body_records"
    __table_args__ = (
        UniqueConstraint("user_id", "record_date", name="uq_body_user_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    record_date: Mapped[date] = mapped_column(Date, nullable=False)
    weight_kg: Mapped[float] = mapped_column(Float, nullable=False)
    body_fat_pct: Mapped[float | None] = mapped_column(Float)
    waist_cm: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class WorkoutPlan(Base):
    """训练计划版本。"""
    __tablename__ = "workout_plans"
    __table_args__ = (
        Index("ix_plans_user_status", "user_id", "status"),
        # B1-3 部分唯一索引：每用户至多一个 active 计划
        Index("uq_plans_user_active", "user_id", unique=True,
              sqlite_where=text("status = 'active'"),
              postgresql_where=text("status = 'active'")),
        # B1-3：plan_version 每用户唯一（并发 max+1 的兜底约束）
        Index("uq_plans_user_version", "user_id", "plan_version", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    plan_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    plan_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active")  # active/completed/archived
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime)


class WorkoutLog(Base):
    """训练打卡明细。"""
    __tablename__ = "workout_logs"
    __table_args__ = (
        Index("ix_logs_user_date", "user_id", "session_date"),
        # B1-11：幂等键每用户唯一（多 NULL 可共存，双引擎一致）
        Index("uq_logs_user_idemkey", "user_id", "idempotency_key", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("workout_plans.id"))
    session_date: Mapped[date] = mapped_column(Date, nullable=False)
    exercise_name: Mapped[str] = mapped_column(String(64), nullable=False)
    sets_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    rpe: Mapped[float | None] = mapped_column(Float)
    duration_min: Mapped[int | None] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class Checkin(Base):
    """每日打卡（训练/饮食/体重三合一入口）。同日重复 = 更新（幂等）。"""
    __tablename__ = "checkins"
    __table_args__ = (
        UniqueConstraint("user_id", "checkin_date", name="uq_checkin_user_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    checkin_date: Mapped[date] = mapped_column(Date, nullable=False)
    workout_done: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    diet_followed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    weight_kg: Mapped[float | None] = mapped_column(Float)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class ConversationSession(Base):
    """对话会话（短期记忆的持久化载体）。"""
    __tablename__ = "conversation_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    summary: Mapped[str | None] = mapped_column(Text)


class Message(Base):
    """消息明细。"""
    __tablename__ = "messages"
    __table_args__ = (
        Index("ix_messages_session", "session_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(
        ForeignKey("conversation_sessions.id", ondelete="CASCADE"),
        nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)  # user/assistant
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class MemoryEntry(Base):
    """长期记忆条目（可作废留痕，不物理删除）。"""
    __tablename__ = "memory_entries"
    __table_args__ = (
        Index("ix_memory_user_kind", "user_id", "kind"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(
        String(16), nullable=False)  # profile/fact/preference
    content: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(
        String(16), nullable=False, default="agent")  # tools/agent/user
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow)
    superseded_by: Mapped[int | None] = mapped_column(
        ForeignKey("memory_entries.id"))
