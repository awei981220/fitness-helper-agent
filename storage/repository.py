"""storage/repository.py —— 数据访问层（第二道隔离防线：接口强制 user_id）

设计约束（docs/存储与记忆模块设计文档.md §5、整改方案 v1.3.2）：
- 每个方法强制 user_id 参数；本类不提供任何"不带用户维度"的查询
  （全局只读目录的审计豁免见 2A/B2-1，届时加入白名单）；
- 按主键 id 访问的会话/记忆条目：不存在与他人统一抛 NotFoundError（同文案），
  防止通过异常类型枚举资源是否存在（B1-2）；显式引用他人资源（plan_id）抛
  PermissionDeniedError；
- 写操作全部走 session_scope 短事务；upsert 为 PATCH 语义（B1-1）：只更新显式传入字段，
  未传字段保持原值，全空 values 为 no-op；必填字段显式 None 前置抛 DomainError（R-1A-08）；
- 引用型外键（plan_id）同事务校验归属（B1-2），消除 TOCTOU；
- 记忆作废只有唯一入口 supersede_memory（单事务原子，B1-4/E2）；
- 所有公开函数接受可选 factory 参数（测试/FastAPI 依赖注入，R-1A-05）；
- 本文件不 import langchain 等任何框架。
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from storage.engine import EngineFactory, session_scope
from storage.errors import (
    ConflictError, DomainError, NotFoundError, PermissionDeniedError,
)
from storage.models import (
    BodyRecord, Checkin, ConversationSession, MemoryEntry, Message,
    User, UserProfile, WorkoutLog, WorkoutPlan,
)

_UNSET = object()  # B1-1：区分"未传"与"显式传 None"的哨兵


def _is_unique_conflict(e: IntegrityError) -> bool:
    """是否唯一约束冲突（SQLite "UNIQUE constraint" / Postgres 23505）。

    R-1A-01：仅唯一约束冲突允许走 UPDATE 重试；外键等其他完整性错误原样上抛，
    不得吞掉。
    """
    orig = getattr(e, "orig", None)
    if getattr(orig, "pgcode", None) == "23505":
        return True
    return "unique constraint" in str(orig or e).lower() \
        or "duplicate key" in str(orig or e).lower()


def _retry_update_after_unique_conflict(model, user_id: int, date_field: str,
                                        date_value: date, values: dict,
                                        original: IntegrityError,
                                        factory: EngineFactory | None = None
                                        ) -> None:
    """并发撞唯一约束后的重试 UPDATE；命中 0 行说明目标行不存在（如外键指向的
    用户不存在、或行已被并发删除），抛 DomainError 而非静默丢写（R-1A-01）。

    factory 必须与 _idempotent_upsert 使用同一个（R-1A-14），否则重试会写到
    默认工厂的数据库，注入失效。
    """
    with session_scope(factory=factory) as s:
        result = s.execute(
            update(model)
            .where(getattr(model, "user_id") == user_id,
                   getattr(model, date_field) == date_value)
            .values(**values))
        if result.rowcount == 0:
            raise DomainError(
                "并发重试未命中目标行，写入未生效（目标记录可能已被删除）"
            ) from original


# ---------------------------------------------------------------------------
# 用户
# ---------------------------------------------------------------------------

def create_user(username: str, password_hash: str,
                factory: EngineFactory | None = None) -> int:
    with session_scope(factory=factory) as s:
        user = User(username=username, password_hash=password_hash)
        s.add(user)
        s.flush()
        return user.id


def get_user_by_username(username: str,
                         factory: EngineFactory | None = None) -> User | None:
    with session_scope(factory=factory) as s:
        return s.execute(
            select(User).where(User.username == username)).scalar_one_or_none()


def get_user(user_id: int, factory: EngineFactory | None = None) -> User | None:
    with session_scope(factory=factory) as s:
        return s.get(User, user_id)


# ---------------------------------------------------------------------------
# 档案（版本化：更新=插新行+切换 is_current；乐观锁 1B/B1-3）
# ---------------------------------------------------------------------------

def save_profile(user_id: int, profile: dict, schema_version: int = 1,
                 factory: EngineFactory | None = None) -> int:
    """保存档案新版本，自动切换 is_current。"""
    with session_scope(factory=factory) as s:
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


def get_current_profile(user_id: int,
                        factory: EngineFactory | None = None) -> dict | None:
    with session_scope(factory=factory) as s:
        row = s.execute(
            select(UserProfile)
            .where(UserProfile.user_id == user_id, UserProfile.is_current.is_(True))
            .order_by(UserProfile.id.desc())  # 主键单调，避免同秒时间戳排序歧义
        ).scalars().first()
        return row.profile_json if row else None


def list_profile_history(user_id: int,
                         factory: EngineFactory | None = None) -> list[dict]:
    with session_scope(factory=factory) as s:
        rows = s.execute(
            select(UserProfile)
            .where(UserProfile.user_id == user_id)
            .order_by(UserProfile.id.desc())  # 主键单调，避免同秒时间戳排序歧义
        ).scalars().all()
        return [{"version": r.schema_version, "is_current": r.is_current,
                 "created_at": r.created_at, "profile": r.profile_json}
                for r in rows]


# ---------------------------------------------------------------------------
# 身体指标（PATCH 语义幂等 upsert，B1-1）
# ---------------------------------------------------------------------------

def _idempotent_upsert(model, user_id: int, date_field: str,
                       date_value: date, values: dict,
                       required_keys: tuple = (),
                       factory: EngineFactory | None = None) -> None:
    """按 (user_id, date) 幂等写入（PATCH 语义）：

    - 只更新 values 中显式给出的字段；必填字段显式 None 前置抛 DomainError（R-1A-08）；
    - 行不存在则插入；并发下两个线程同时"无行→插入"撞唯一约束（IntegrityError），
      由调用方捕获后改为重试 UPDATE——保证不丢不重；
    - 行不存在且缺必填字段（required_keys）时抛 DomainError，不生成非法行。
    """
    if not values:
        return  # B1-1：全空 no-op，不生成 "UPDATE ... SET" 非法 SQL
    none_required = [k for k in required_keys
                     if k in values and values[k] is None]
    if none_required:
        raise DomainError(f"必填字段不能显式置空: {none_required}")
    with session_scope(factory=factory) as s:
        result = s.execute(
            update(model)
            .where(getattr(model, "user_id") == user_id,
                   getattr(model, date_field) == date_value)
            .values(**values))
        if result.rowcount == 0:
            if s.get(User, user_id) is None:
                raise DomainError(f"用户 {user_id} 不存在，写入被拒绝")  # R-1A-01
            missing = [k for k in required_keys if k not in values]
            if missing:
                raise DomainError(f"首次写入缺少必填字段: {missing}")
            s.add(model(user_id=user_id, **{date_field: date_value}, **values))
            s.flush()


def upsert_body_record(user_id: int, record_date: date,
                       weight_kg=_UNSET, body_fat_pct=_UNSET,
                       waist_cm=_UNSET,
                       factory: EngineFactory | None = None) -> None:
    """PATCH 语义：只更新显式传入的字段；weight_kg 为首次写入必填。"""
    pairs = (("weight_kg", weight_kg),
             ("body_fat_pct", body_fat_pct), ("waist_cm", waist_cm))
    values = {k: v for k, v in pairs if v is not _UNSET}
    try:
        _idempotent_upsert(BodyRecord, user_id, "record_date",
                           record_date, values, required_keys=("weight_kg",),
                           factory=factory)
    except IntegrityError as e:
        if not _is_unique_conflict(e):
            raise  # R-1A-01：外键等非唯一完整性错误原样上抛，不吞
        _retry_update_after_unique_conflict(
            BodyRecord, user_id, "record_date", record_date, values, e,
            factory=factory)


def list_body_records(user_id: int, days: int | None = None,
                      factory: EngineFactory | None = None) -> list[dict]:
    with session_scope(factory=factory) as s:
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
# 训练计划（版本化；并发唯一 active 在 1B/B1-3 加部分唯一索引）
# ---------------------------------------------------------------------------

def create_plan(user_id: int, plan: dict,
                factory: EngineFactory | None = None) -> int:
    """创建新计划（版本 1，active）。已有 active 计划时自动归档。"""
    with session_scope(factory=factory) as s:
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


def get_active_plan(user_id: int,
                    factory: EngineFactory | None = None) -> dict | None:
    with session_scope(factory=factory) as s:
        row = s.execute(
            select(WorkoutPlan)
            .where(WorkoutPlan.user_id == user_id,
                   WorkoutPlan.status == "active")).scalars().first()
        return row.plan_json if row else None


def add_workout_log(user_id: int, session_date: date, exercise_name: str,
                    sets: list, plan_id: int | None = None,
                    rpe: float | None = None,
                    duration_min: int | None = None,
                    note: str | None = None,
                    factory: EngineFactory | None = None) -> int:
    """写训练日志；plan_id 非空时同事务校验归属（B1-2）。"""
    with session_scope(factory=factory) as s:
        if plan_id is not None:
            plan = s.get(WorkoutPlan, plan_id)
            if plan is None:
                raise NotFoundError(f"计划 {plan_id} 不存在")
            if plan.user_id != user_id:
                raise PermissionDeniedError("无权引用其他用户的计划")
        row = WorkoutLog(user_id=user_id, plan_id=plan_id,
                         session_date=session_date, exercise_name=exercise_name,
                         sets_json=sets, rpe=rpe, duration_min=duration_min,
                         note=note)
        s.add(row)
        s.flush()
        return row.id


# ---------------------------------------------------------------------------
# 打卡（PATCH 语义幂等 upsert，B1-1）
# ---------------------------------------------------------------------------

def upsert_checkin(user_id: int, checkin_date: date,
                   workout_done=_UNSET, diet_followed=_UNSET, *,
                   weight_kg=_UNSET, note=_UNSET,
                   factory: EngineFactory | None = None) -> None:
    """PATCH 语义：只更新显式传入字段；首次写入必填两个布尔。

    位置参数保持兼容：既有 `upsert_checkin(uid, d, True, True)` 调用不变。
    """
    pairs = (("workout_done", workout_done),
             ("diet_followed", diet_followed),
             ("weight_kg", weight_kg), ("note", note))
    values = {k: v for k, v in pairs if v is not _UNSET}
    try:
        _idempotent_upsert(Checkin, user_id, "checkin_date",
                           checkin_date, values,
                           required_keys=("workout_done", "diet_followed"),
                           factory=factory)
    except IntegrityError as e:
        if not _is_unique_conflict(e):
            raise  # R-1A-01：外键等非唯一完整性错误原样上抛，不吞
        _retry_update_after_unique_conflict(
            Checkin, user_id, "checkin_date", checkin_date, values, e,
            factory=factory)


def list_checkins(user_id: int, days: int | None = None,
                  factory: EngineFactory | None = None) -> list[dict]:
    with session_scope(factory=factory) as s:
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

def create_session(user_id: int,
                   factory: EngineFactory | None = None) -> int:
    with session_scope(factory=factory) as s:
        row = ConversationSession(user_id=user_id)
        s.add(row)
        s.flush()
        return row.id


def _owned_session(s, session_id: int, user_id: int) -> ConversationSession:
    """归属校验：会话必须属于该用户，否则拒绝访问。

    B1-2：不存在与他人统一抛 NotFoundError（同文案），防止通过异常类型
    枚举会话是否存在。
    """
    sess = s.get(ConversationSession, session_id)
    if sess is None or sess.user_id != user_id:
        raise NotFoundError("会话不存在")
    return sess


def append_message(session_id: int, user_id: int, role: str,
                   content: str,
                   factory: EngineFactory | None = None) -> int:
    with session_scope(factory=factory) as s:
        _owned_session(s, session_id, user_id)
        row = Message(session_id=session_id, role=role, content=content)
        s.add(row)
        s.flush()
        return row.id


def list_messages(session_id: int, user_id: int,
                  factory: EngineFactory | None = None) -> list[dict]:
    with session_scope(factory=factory) as s:
        _owned_session(s, session_id, user_id)
        rows = s.execute(
            select(Message)
            .where(Message.session_id == session_id)
            .order_by(Message.created_at, Message.id)).scalars().all()
        return [{"role": r.role, "content": r.content} for r in rows]


def list_user_sessions(user_id: int,
                       factory: EngineFactory | None = None) -> list[dict]:
    with session_scope(factory=factory) as s:
        rows = s.execute(
            select(ConversationSession)
            .where(ConversationSession.user_id == user_id)
            .order_by(ConversationSession.id.desc())).scalars().all()  # 主键排序，避免同秒歧义
        return [{"session_id": r.id, "started_at": r.started_at,
                 "ended_at": r.ended_at, "summary": r.summary} for r in rows]


# ---------------------------------------------------------------------------
# 长期记忆条目（分层逻辑在 memory/ 模块；原子作废见 B1-4）
# ---------------------------------------------------------------------------

def add_memory_entry(user_id: int, kind: str, content: str,
                     source: str = "agent", confidence: float = 1.0,
                     factory: EngineFactory | None = None) -> int:
    with session_scope(factory=factory) as s:
        row = MemoryEntry(user_id=user_id, kind=kind, content=content,
                          source=source, confidence=confidence)
        s.add(row)
        s.flush()
        return row.id


def list_memory_entries(user_id: int, kind: str | None = None,
                        include_superseded: bool = False,
                        factory: EngineFactory | None = None) -> list[dict]:
    with session_scope(factory=factory) as s:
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


def supersede_memory(user_id: int, old_entry_id: int, new_content: str,
                     source: str = "agent",
                     factory: EngineFactory | None = None) -> int:
    """原子作废并替代（B1-4/E2，唯一对外作废入口）：锁定旧行 → 校验有效
    → 插新条目（继承 kind）→ 条件更新旧行；单事务完成，崩溃/并发不留双有效、不断链。

    - 旧条目不存在 → NotFoundError（与他人同文案，不暴露存在性）；已作废 → ConflictError；
    - 并发竞争时条件更新 rowcount=0 → ConflictError；
    - SQLite 无 FOR UPDATE（方言自动忽略），靠写锁 + 条件更新兜底；Postgres 走行锁。
    """
    with session_scope(factory=factory) as s:
        old = s.execute(
            select(MemoryEntry)
            .where(MemoryEntry.id == old_entry_id,
                   MemoryEntry.user_id == user_id)
            .with_for_update()).scalar_one_or_none()
        if old is None:
            raise NotFoundError("记忆条目不存在")
        if old.superseded_by is not None:
            raise ConflictError("该记忆已被作废")
        new = MemoryEntry(user_id=user_id, kind=old.kind,
                          content=new_content, source=source)
        s.add(new)
        s.flush()
        res = s.execute(
            update(MemoryEntry)
            .where(MemoryEntry.id == old_entry_id,
                   MemoryEntry.superseded_by.is_(None))
            .values(superseded_by=new.id))
        if res.rowcount == 0:
            raise ConflictError("并发作废冲突，请重试")
        return new.id
