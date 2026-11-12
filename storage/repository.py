"""
storage/repository.py —— 数据访问层（第二道隔离防线：接口强制 user_id）

设计约束（docs/存储与记忆模块设计文档.md §5）：
- 每个方法强制 user_id 参数；本类不提供任何"不带用户维度"的查询；
- 按主键 id 访问前必须校验归属（ownership check），跨用户访问抛 PermissionError；
- 写操作全部走 session_scope 短事务；upsert 幂等（用户+日期唯一约束），
  并发下"先更新、撞约束则改更新"重试策略保证不丢不重；
- 本文件不 import langchain 等任何框架。
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from storage.engine import session_scope
from storage.models import (
    BodyRecord, Checkin, ConversationSession, MemoryEntry, Message,
    User, UserProfile, WorkoutLog, WorkoutPlan,
)


class PermissionError_(PermissionError):
    """跨用户访问尝试。"""


# ---------------------------------------------------------------------------
# 用户
# ---------------------------------------------------------------------------

def create_user(username: str, password_hash: str) -> int:
    with session_scope() as s:
        user = User(username=username, password_hash=password_hash)
        s.add(user)
        s.flush()
        return user.id


def get_user_by_username(username: str) -> User | None:
    with session_scope() as s:
        return s.execute(
            select(User).where(User.username == username)).scalar_one_or_none()


def get_user(user_id: int) -> User | None:
    with session_scope() as s:
        return s.get(User, user_id)


# ---------------------------------------------------------------------------
# 档案（版本化：更新=插新行+切换 is_current）
# ---------------------------------------------------------------------------

def save_profile(user_id: int, profile: dict, schema_version: int = 1) -> int:
    """保存档案新版本，自动切换 is_current。"""
    with session_scope() as s:
        # 旧当前版本置否
        s.execute(
            update(UserProfile)
            .where(UserProfile.user_id == user_id, UserProfile.is_current.is_(True))
            .values(is_current=False))
        row = UserProfile(user_id=user_id, profile_json=profile,
                          schema_version=schema_version, is_current=True)
        s.add(row)
        s.flush()
        return row.id


def get_current_profile(user_id: int) -> dict | None:
    with session_scope() as s:
        row = s.execute(
            select(UserProfile)
            .where(UserProfile.user_id == user_id, UserProfile.is_current.is_(True))
            .order_by(UserProfile.id.desc())  # 主键单调，避免同秒时间戳排序歧义
        ).scalars().first()
        return row.profile_json if row else None


def list_profile_history(user_id: int) -> list[dict]:
    with session_scope() as s:
        rows = s.execute(
            select(UserProfile)
            .where(UserProfile.user_id == user_id)
            .order_by(UserProfile.id.desc())  # 主键单调，避免同秒时间戳排序歧义
        ).scalars().all()
        return [{"version": r.schema_version, "is_current": r.is_current,
                 "created_at": r.created_at, "profile": r.profile_json}
                for r in rows]


# ---------------------------------------------------------------------------
# 身体指标（幂等 upsert）
# ---------------------------------------------------------------------------

def _idempotent_upsert(model, user_id: int, date_field: str,
                       date_value: date, values: dict) -> None:
    """按 (user_id, date) 幂等写入：先更新；无行则插入；
    并发下两个线程同时"无行→插入"会撞唯一约束（IntegrityError），
    此时回滚并改为更新——保证不丢不重、调用方无感知。"""
    with session_scope() as s:
        result = s.execute(
            update(model)
            .where(getattr(model, "user_id") == user_id,
                   getattr(model, date_field) == date_value)
            .values(**values))
        if result.rowcount == 0:
            s.add(model(user_id=user_id, **{date_field: date_value}, **values))
            s.flush()


def upsert_body_record(user_id: int, record_date: date, weight_kg: float,
                       body_fat_pct: float | None = None,
                       waist_cm: float | None = None) -> None:
    values = {"weight_kg": weight_kg, "body_fat_pct": body_fat_pct,
              "waist_cm": waist_cm}
    try:
        _idempotent_upsert(BodyRecord, user_id, "record_date",
                           record_date, values)
    except IntegrityError:
        with session_scope() as s:
            s.execute(
                update(BodyRecord)
                .where(BodyRecord.user_id == user_id,
                       BodyRecord.record_date == record_date)
                .values(**values))


def list_body_records(user_id: int, days: int | None = None) -> list[dict]:
    with session_scope() as s:
        q = select(BodyRecord).where(BodyRecord.user_id == user_id)
        if days:
            q = q.order_by(BodyRecord.record_date.desc()).limit(days)
        else:
            q = q.order_by(BodyRecord.record_date)
        rows = s.execute(q).scalars().all()
        return [{"date": r.record_date, "weight_kg": r.weight_kg,
                 "body_fat_pct": r.body_fat_pct, "waist_cm": r.waist_cm}
                for r in rows]


# ---------------------------------------------------------------------------
# 训练计划（版本化）
# ---------------------------------------------------------------------------

def create_plan(user_id: int, plan: dict) -> int:
    """创建新计划（版本 1，active）。已有 active 计划时自动归档。"""
    with session_scope() as s:
        s.execute(
            update(WorkoutPlan)
            .where(WorkoutPlan.user_id == user_id,
                   WorkoutPlan.status == "active")
            .values(status="archived"))
        row = WorkoutPlan(user_id=user_id, plan_json=plan,
                          plan_version=1, status="active",
                          activated_at=datetime.utcnow())
        s.add(row)
        s.flush()
        return row.id


def get_active_plan(user_id: int) -> dict | None:
    with session_scope() as s:
        row = s.execute(
            select(WorkoutPlan)
            .where(WorkoutPlan.user_id == user_id,
                   WorkoutPlan.status == "active")).scalars().first()
        return row.plan_json if row else None


def add_workout_log(user_id: int, session_date: date, exercise_name: str,
                    sets: list, plan_id: int | None = None,
                    rpe: float | None = None,
                    duration_min: int | None = None,
                    note: str | None = None) -> int:
    with session_scope() as s:
        row = WorkoutLog(user_id=user_id, plan_id=plan_id,
                         session_date=session_date, exercise_name=exercise_name,
                         sets_json=sets, rpe=rpe, duration_min=duration_min,
                         note=note)
        s.add(row)
        s.flush()
        return row.id


# ---------------------------------------------------------------------------
# 打卡（幂等 upsert）
# ---------------------------------------------------------------------------

def upsert_checkin(user_id: int, checkin_date: date, workout_done: bool,
                   diet_followed: bool, weight_kg: float | None = None,
                   note: str | None = None) -> None:
    values = {"workout_done": workout_done, "diet_followed": diet_followed,
              "weight_kg": weight_kg, "note": note}
    try:
        _idempotent_upsert(Checkin, user_id, "checkin_date",
                           checkin_date, values)
    except IntegrityError:
        with session_scope() as s:
            s.execute(
                update(Checkin)
                .where(Checkin.user_id == user_id,
                       Checkin.checkin_date == checkin_date)
                .values(**values))


def list_checkins(user_id: int, days: int | None = None) -> list[dict]:
    with session_scope() as s:
        q = select(Checkin).where(Checkin.user_id == user_id)
        q = q.order_by(Checkin.checkin_date.desc())
        if days:
            q = q.limit(days)
        rows = s.execute(q).scalars().all()
        return [{"date": r.checkin_date, "workout_done": r.workout_done,
                 "diet_followed": r.diet_followed, "weight_kg": r.weight_kg,
                 "note": r.note} for r in rows]


# ---------------------------------------------------------------------------
# 会话与消息（短期记忆持久化）
# ---------------------------------------------------------------------------

def create_session(user_id: int) -> int:
    with session_scope() as s:
        row = ConversationSession(user_id=user_id)
        s.add(row)
        s.flush()
        return row.id


def _owned_session(s, session_id: int, user_id: int) -> ConversationSession:
    """归属校验：会话必须属于该用户，否则拒绝访问。"""
    sess = s.get(ConversationSession, session_id)
    if sess is None:
        raise ValueError(f"会话 {session_id} 不存在")
    if sess.user_id != user_id:
        raise PermissionError_("无权访问其他用户的会话")
    return sess


def append_message(session_id: int, user_id: int, role: str,
                   content: str) -> int:
    with session_scope() as s:
        _owned_session(s, session_id, user_id)
        row = Message(session_id=session_id, role=role, content=content)
        s.add(row)
        s.flush()
        return row.id


def list_messages(session_id: int, user_id: int) -> list[dict]:
    with session_scope() as s:
        _owned_session(s, session_id, user_id)
        rows = s.execute(
            select(Message)
            .where(Message.session_id == session_id)
            .order_by(Message.created_at, Message.id)).scalars().all()
        return [{"role": r.role, "content": r.content} for r in rows]


def list_user_sessions(user_id: int) -> list[dict]:
    with session_scope() as s:
        rows = s.execute(
            select(ConversationSession)
            .where(ConversationSession.user_id == user_id)
            .order_by(ConversationSession.id.desc())).scalars().all()  # 主键排序，避免同秒歧义
        return [{"session_id": r.id, "started_at": r.started_at,
                 "ended_at": r.ended_at, "summary": r.summary} for r in rows]


# ---------------------------------------------------------------------------
# 长期记忆条目（原始 CRUD；分层逻辑在 memory/ 模块）
# ---------------------------------------------------------------------------

def add_memory_entry(user_id: int, kind: str, content: str,
                     source: str = "agent", confidence: float = 1.0) -> int:
    with session_scope() as s:
        row = MemoryEntry(user_id=user_id, kind=kind, content=content,
                          source=source, confidence=confidence)
        s.add(row)
        s.flush()
        return row.id


def list_memory_entries(user_id: int, kind: str | None = None,
                        include_superseded: bool = False) -> list[dict]:
    with session_scope() as s:
        q = select(MemoryEntry).where(MemoryEntry.user_id == user_id)
        if kind:
            q = q.where(MemoryEntry.kind == kind)
        if not include_superseded:
            # superseded_by IS NULL 表示仍有效；被作废的条目通过 superseded_by 链可溯
            q = q.where(MemoryEntry.superseded_by.is_(None))
        rows = s.execute(q.order_by(MemoryEntry.id.desc())).scalars().all()  # 主键排序，避免同秒歧义
        return [{"id": r.id, "kind": r.kind, "content": r.content,
                 "source": r.source, "confidence": r.confidence,
                 "superseded_by": r.superseded_by,
                 "updated_at": r.updated_at} for r in rows]


def mark_superseded(user_id: int, old_entry_id: int,
                    new_entry_id: int) -> None:
    """旧条目作废：标记替代关系（留痕，不物理删除）。"""
    with session_scope() as s:
        row = s.get(MemoryEntry, old_entry_id)
        if row is None or row.user_id != user_id:
            raise PermissionError_("无权操作其他用户的记忆")
        row.superseded_by = new_entry_id
