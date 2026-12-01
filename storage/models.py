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
    JSON, Boolean, CheckConstraint, Date, DateTime, Float, ForeignKey, Integer,
    LargeBinary, String, Text, UniqueConstraint, Index, text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _utcnow() -> datetime:
    """库内统一时间戳：UTC naive（B1-7/D3 方案 A，双引擎行为一致）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class User(Base):
    """用户账户。2A/B2-5：timezone（周复盘/日期校验基准）、consent 记录。"""
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    timezone: Mapped[str] = mapped_column(
        String(64), nullable=False, default="Asia/Shanghai")  # B2-5/D11
    consent_version: Mapped[str | None] = mapped_column(String(16))  # B2-5
    consent_at: Mapped[datetime | None] = mapped_column(DateTime)     # B2-5
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    # 2B/B2-7：账号软删标记（软删 → 30 天后硬删，期间可撤销）
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)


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
    """身体指标时序（体重/体脂/腰围）。同日重复提交 = 更新（幂等）。

    2A/B2-8：updated_at 记录最后一次修正时间（保留修正历史审计）。
    """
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
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow)  # B2-8


class WorkoutPlan(Base):
    """训练计划版本。2A/B2-1/B2-8：schema_version 为 plan_json 契约版本。"""
    __tablename__ = "workout_plans"
    __table_args__ = (
        Index("ix_plans_user_status", "user_id", "status"),
        # B1-3 部分唯一索引：每用户至多一个 active 计划
        Index("uq_plans_user_active", "user_id", unique=True,
              sqlite_where=text("status = 'active'"),
              postgresql_where=text("status = 'active'")),
        # B1-3：plan_version 每用户唯一（并发 max+1 的兜底约束）
        Index("uq_plans_user_version", "user_id", "plan_version", unique=True),
        # 2B/B2-9 item 4：状态枚举白名单落库约束（存量数据已核对符合）
        CheckConstraint("status IN ('active', 'completed', 'archived')",
                        name="ck_plans_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    plan_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    plan_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1)  # B2-1/B2-8：plan_json 契约版本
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
    # B2-1/D12：目录外键（可空，自定义动作不写）；exercise_name 保留作展示快照
    exercise_id: Mapped[str | None] = mapped_column(
        ForeignKey("exercises.id"), nullable=True)
    # B2-8/R-2A-02：日志定位计划槽位（plan_json weeks[].days[].slots[].slot_id），
    # 可空（自由训练无槽位）；slot 归属校验随 2B 计划写路径
    slot_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sets_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    rpe: Mapped[float | None] = mapped_column(Float)
    duration_min: Mapped[int | None] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    # B2-8/R-2A-09：mutable 面审计字段（幂等命中整单更新时刷新）
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow)


class Checkin(Base):
    """每日打卡（训练/饮食入口）。同日重复 = 更新（幂等）。

    2A/D4：weight_kg 列已移除（体重统一走 body_records，迁移时 backfill）；
    2A/B2-8：updated_at 记录最后一次修正时间。
    """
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
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow)  # B2-8


class ConversationSession(Base):
    """对话会话（短期记忆的持久化载体）。"""
    __tablename__ = "conversation_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime)  # 上线门禁 G-02：会话真正关闭时间（用户显式关闭）
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime)  # 上线门禁 G-31：归档完成标记（幂等性前提）
    summary: Mapped[str | None] = mapped_column(Text)


class Exercise(Base):
    """动作目录（2A/B2-1/D12/E1：全局只读共享目录，无 user_id 维度）。

    - seed 只走迁移，运行期不提供公开写接口；
    - id 为稳定 slug，与 knowledge/exercises/*.md 的 frontmatter exercise_id 对应。
    """
    __tablename__ = "exercises"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    pattern: Mapped[str] = mapped_column(String(32), nullable=False)
    primary_muscles: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    equipment: Mapped[str] = mapped_column(String(32), nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    contraindications: Mapped[list] = mapped_column(
        JSON, nullable=False, default=list)
    aliases: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    source_ref: Mapped[str | None] = mapped_column(String(128))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow)


class Message(Base):
    """消息明细。2A/B2-2：冗余 user_id（RLS 隔离键 + 审计直查维度）。"""
    __tablename__ = "messages"
    __table_args__ = (
        Index("ix_messages_session", "session_id", "created_at"),
        Index("ix_messages_user_session", "user_id", "session_id", "created_at"),
        # 2B/B2-9 item 4：消息角色白名单落库约束
        CheckConstraint("role IN ('user', 'assistant')", name="ck_messages_role"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(
        ForeignKey("conversation_sessions.id", ondelete="CASCADE"),
        nullable=False)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False)  # B2-2
    role: Mapped[str] = mapped_column(String(16), nullable=False)  # user/assistant
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class MemoryEntry(Base):
    """长期记忆条目（可作废留痕；2B/B2-4：可墓碑删除，均不物理删除）。"""
    __tablename__ = "memory_entries"
    __table_args__ = (
        Index("ix_memory_user_kind", "user_id", "kind"),
        # 2B/B2-9 item 4：kind/source 枚举白名单落库约束（存量数据已核对符合）
        CheckConstraint("kind IN ('profile', 'fact', 'preference')",
                        name="ck_memory_kind"),
        CheckConstraint("source IN ('tools', 'agent', 'user')",
                        name="ck_memory_source"),
        # ⑥-5/存储 §4.2：巩固任务幂等键（如 weekly:2026-W49）——
        # 部分唯一索引（仅非 NULL 参与），重复执行不产生重复周报；
        # 双引擎同形状（SQLite/PostgreSQL 均支持 partial index）。
        Index("uq_memory_user_dedupe", "user_id", "dedupe_key", unique=True,
              sqlite_where=text("dedupe_key IS NOT NULL"),
              postgresql_where=text("dedupe_key IS NOT NULL")),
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
    # 2B/B2-4：墓碑列——删除时 content 置空、行与 superseded_by 链保留（可审计）
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    deleted_by: Mapped[str | None] = mapped_column(String(16))  # user/agent/system
    # ⑥-5：巩固任务幂等键（weekly:<ISO 周>）；普通记忆为 NULL，
    # 不参与部分唯一索引。
    dedupe_key: Mapped[str | None] = mapped_column(String(64))


class MemoryEmbedding(Base):
    """⑥-4：记忆向量（一条 active 记忆一份当前模型向量）。

    - `entry_id` 主键 + `ON DELETE CASCADE`（账号硬删/条目物理删同步清理）；
    - `user_id` 冗余自 `memory_entries`，作为 PG RLS 隔离键；写入时由仓储
      从条目行取值，不接受调用方分别传入；
    - `vector` 为 float32 小端字节串，进程内解码后算余弦；可随时重建。
    """
    __tablename__ = "memory_embeddings"
    __table_args__ = (
        Index("ix_mememb_user", "user_id"),
        CheckConstraint("dim > 0", name="ck_mememb_dim"),
    )

    entry_id: Mapped[int] = mapped_column(
        ForeignKey("memory_entries.id", ondelete="CASCADE"),
        primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    dim: Mapped[int] = mapped_column(Integer, nullable=False)
    vector: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow)


class MemoryCandidate(Base):
    """④ 记忆写入 B：Agent 从对话提取的记忆候选（待用户确认）。

    与 memory_entries 分离的原因：候选不是记忆——未经用户确认不得
    注入上下文/召回；确认后经 accept 端点以 source='agent' 写入
    memory_entries 并回填 entry_id，拒绝/超时留痕可审计。status 状态机
    pending → accepted|declined（一次性，decide 端点校验当前状态）。
    """
    __tablename__ = "memory_candidates"
    __table_args__ = (
        Index("ix_memcand_user_status", "user_id", "status"),
        # R-M2-07：pending 部分唯一索引（与迁移 d4e6f8a0b2c3 一致）
        Index("uq_memcand_pending_content", "user_id", "kind", "content",
              unique=True, sqlite_where=text("status = 'pending'"),
              postgresql_where=text("status = 'pending'")),
        CheckConstraint("kind IN ('profile', 'fact', 'preference')",
                        name="ck_memcand_kind"),
        CheckConstraint("status IN ('pending', 'accepted', 'declined')",
                        name="ck_memcand_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    session_id: Mapped[int] = mapped_column(
        ForeignKey("conversation_sessions.id", ondelete="CASCADE"),
        nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.7)   # Agent 提取，低于用户显式保存
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending")
    entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("memory_entries.id"))      # accepted 时回填
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    decided_by: Mapped[str | None] = mapped_column(String(16))  # user


class SafetyAssessment(Base):
    """健康红线评估记录（2B/B2-3）：评估落库，生成计划前硬查询。

    profile_version 绑定评估时档案行的 revision（UserProfile 的
    schema_version 列——逐次 +1 的行版本，非载荷契约版本；
    R-2B-05）。档案任何变更都会使行版本 +1，生成计划前比对该
    revision：不一致即视为"档案变更后旧评估失效"，须重新评估。
    """
    __tablename__ = "safety_assessments"
    __table_args__ = (
        Index("ix_safety_user_assessed", "user_id", "assessed_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    assessed_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    blocked: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reasons_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    profile_version: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(
        String(32), nullable=False, default="agent")  # agent/intake/api


class RefreshToken(Base):
    """refresh 令牌持久化（2B/B2-7）：轮换滑动续期、重用检测、吊销。

    存 token 的 SHA-256（令牌本体只出现在 Cookie/响应中，不落库）；
    revoked_at 非空即吊销；replaced_by 指向轮换后的新行（留痕链）。
    """
    __tablename__ = "refresh_tokens"
    __table_args__ = (
        Index("ix_refresh_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True,
                                            nullable=False)
    issued_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)
    replaced_by: Mapped[int | None] = mapped_column(
        # 上线门禁 G-11：ON DELETE SET NULL——链式物理删除不再 FK 冲突
        ForeignKey("refresh_tokens.id", ondelete="SET NULL"))
    user_agent: Mapped[str | None] = mapped_column(String(128))


class RevokedToken(Base):
    """access 令牌吊销表（2B/B2-7）：按 jti 黑名单，过期后可清理。"""
    __tablename__ = "revoked_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    jti: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    token_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="access")  # access
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class PasswordReset(Base):
    """找回密码一次性令牌（2B/B2-7）：存 SHA-256，使用后 used_at 作废。"""
    __tablename__ = "password_resets"
    __table_args__ = (
        Index("ix_pwd_reset_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True,
                                            nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
