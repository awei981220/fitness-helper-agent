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
- B1-3：save_profile/create_plan 先锁后算（with_for_update + 同事务），
  部分唯一索引收口并发唯一 current/active；版本冲突与唯一索引竞争统一
  抛 ConflictError（API 409，调用方显式重试）；
- B1-11：训练日志支持 (user_id, idempotency_key) 幂等（专用 helper，
  不按 session_date 更新；并发撞唯一索引在新事务重查再更新）；
- B1-7：get_user 返回 UserPublic（不含 password_hash），
  get_user_by_username 返回 UserAuthDTO（仅 auth 层用）；
- 所有公开函数接受可选 factory 参数（测试/FastAPI 依赖注入，R-1A-05）；
- 本文件不 import langchain 等任何框架。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, OperationalError

from storage.engine import EngineFactory, session_scope
from storage.errors import (
    ConflictError, DomainError, NotFoundError, PermissionDeniedError,
)
from storage.models import (
    BodyRecord, Checkin, ConversationSession, MemoryEntry, Message,
    User, UserProfile, WorkoutLog, WorkoutPlan, _utcnow,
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

@dataclass(frozen=True)
class UserPublic:
    """对外公开的用户信息（B1-7 DTO）：不含 password_hash，可安全进 API 响应。"""
    id: int
    username: str
    created_at: datetime


@dataclass(frozen=True)
class UserAuthDTO:
    """认证专用 DTO（B1-7）：含 password_hash，仅 auth 层使用，禁止外泄。"""
    id: int
    username: str
    password_hash: str
    created_at: datetime


def create_user(username: str, password_hash: str,
                factory: EngineFactory | None = None) -> int:
    with session_scope(factory=factory) as s:
        user = User(username=username, password_hash=password_hash)
        s.add(user)
        s.flush()
        return user.id


def get_user_by_username(username: str,
                         factory: EngineFactory | None = None
                         ) -> UserAuthDTO | None:
    """按用户名查用户（认证流程用，登录前不知道 user_id）。

    返回认证专用 DTO（含 password_hash，B1-7）；不返回 ORM 实体，
    防止 password_hash 随实体泄漏到非 auth 层。
    """
    with session_scope(factory=factory) as s:
        u = s.execute(
            select(User).where(User.username == username)).scalar_one_or_none()
        if u is None:
            return None
        return UserAuthDTO(id=u.id, username=u.username,
                           password_hash=u.password_hash,
                           created_at=u.created_at)


def get_user(user_id: int, factory: EngineFactory | None = None
             ) -> UserPublic | None:
    """按 id 查用户，返回公开 DTO（不含 password_hash，B1-7）。"""
    with session_scope(factory=factory) as s:
        u = s.get(User, user_id)
        if u is None:
            return None
        return UserPublic(id=u.id, username=u.username, created_at=u.created_at)


# ---------------------------------------------------------------------------
# 档案（版本化：更新=插新行+切换 is_current；乐观锁 1B/B1-3）
# ---------------------------------------------------------------------------

def save_profile(user_id: int, profile: dict, schema_version: int | None = None,
                 expected_version: int | None = None,
                 factory: EngineFactory | None = None) -> int:
    """保存档案新版本，自动切换 is_current（B1-3：乐观锁 + 部分唯一索引收口）。

    - schema_version=None（默认）：取当前行 schema_version + 1（无当前行则为 1），
      保证单调；非 None 时按调用方显式传入值写入（供迁移/测试等特殊场景）；
    - expected_version = 调用方上次读到的 schema_version；None 跳过校验
      （兼容旧调用）；与当前行不符抛 ConflictError（乐观锁，API 409 语义，
      调用方显式重试）；
    - 并发收口：先 with_for_update 锁当前行再读版本（同事务，消除 TOCTOU）；
      并发撞部分唯一索引的 IntegrityError 统一映射 ConflictError；
      用户不存在前置抛 DomainError（与 upsert 系列一致，R-1A-01）。
    """
    try:
        with session_scope(factory=factory) as s:
            if s.get(User, user_id) is None:
                raise DomainError(f"用户 {user_id} 不存在，写入被拒绝")
            # 先锁后读：锁当前行，消除读版本与翻标记之间的 TOCTOU 窗口
            current = s.execute(
                select(UserProfile)
                .where(UserProfile.user_id == user_id,
                       UserProfile.is_current.is_(True))
                .order_by(UserProfile.id.desc())
                .with_for_update()).scalars().first()
            if expected_version is not None:
                current_version = current.schema_version if current else 0
                if current_version != expected_version:
                    raise ConflictError(
                        f"档案版本冲突：期望 schema_version={expected_version}，"
                        f"实际={current_version}")
            # 条件 UPDATE 翻转（非 ORM 属性赋值）：PG READ COMMITTED 下
            # FOR UPDATE 阻塞期间若胜出者已提交，被锁行经 EPQ 重估不再匹配
            # is_current 时查询返回 None（已知限制）；条件 UPDATE 会重新扫描
            # 并捕获胜者已提交的当前行，保证翻转与后续插入基于最新已提交态
            s.execute(
                update(UserProfile)
                .where(UserProfile.user_id == user_id,
                       UserProfile.is_current.is_(True))
                .values(is_current=False))
            if current is None:  # EPQ 跳过路径：重读胜者版本用于自增
                current = s.execute(
                    select(UserProfile)
                    .where(UserProfile.user_id == user_id)
                    .order_by(UserProfile.id.desc())).scalars().first()
            new_version = (schema_version if schema_version is not None
                           else (current.schema_version + 1 if current else 1))
            row = UserProfile(user_id=user_id, profile_json=profile,
                              schema_version=new_version, is_current=True)
            s.add(row)
            s.flush()
            return row.id
    except IntegrityError as e:
        if not _is_unique_conflict(e):
            raise  # R-1A-01：非唯一完整性错误（外键等）原样上抛，不吞
        raise ConflictError("并发写档案冲突（唯一 current 竞争），请重试") from e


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


def list_body_records(user_id: int, order: str | None = None,
                      limit: int | None = None, *, days: int | None = None,
                      factory: EngineFactory | None = None) -> list[dict]:
    """按日期读取体重趋势（B1-6：`order`/`limit` 语义化）。

    - `order`："asc"（默认，旧的无参行为）或 "desc"；非法值抛 DomainError；
    - `limit`：最多返回条数，须为正整数；
    - `days`：**废弃别名，保留一个版本**。等价旧行为：`days=N` = `limit=N`
      且倒序（未显式传 `order` 时）；若显式传 `order` 则以 `order` 为准。
      新代码请改用 `order`/`limit`。

    兼容性说明（R-1C-01）：旧签名 `days` 是第 2 个位置参数，本签名的第 2
    位置参数是 `order`——旧位置调用 `list_body_records(uid, 7)` 会 bind 到
    `order` 并抛 DomainError（响亮失败，不静默误绑定）。迁移方式：改关键字
    `days=7`（临时）或直接迁到 `order=`/`limit=`（推荐）。
    """
    if order is None:
        order = "desc" if days is not None else "asc"
    if order not in ("asc", "desc"):
        raise DomainError(f"order 必须是 'asc' 或 'desc'，实际: {order!r}")
    if days is not None and limit is None:
        limit = days
    if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int)
            or limit < 1):
        raise DomainError(f"limit 必须是正整数，实际: {limit!r}")
    with session_scope(factory=factory) as s:
        q = select(BodyRecord).where(BodyRecord.user_id == user_id)
        direction = (BodyRecord.record_date.asc() if order == "asc"
                     else BodyRecord.record_date.desc())
        q = q.order_by(direction)
        if limit is not None:
            q = q.limit(limit)
        rows = s.execute(q).scalars().all()
        return [{"date": r.record_date, "weight_kg": r.weight_kg,
                 "body_fat_pct": r.body_fat_pct, "waist_cm": r.waist_cm}
                for r in rows]


# ---------------------------------------------------------------------------
# 训练计划（版本化；B1-3：max+1 + 部分唯一索引收口并发唯一 active）
# ---------------------------------------------------------------------------

def create_plan(user_id: int, plan: dict,
                factory: EngineFactory | None = None) -> int:
    """创建新计划（版本 max+1，active），已有 active 自动归档（B1-3）。

    并发收口：锁现有 active 行 → 归档 → max+1 插入，同事务（先锁后算）；
    撞唯一索引（唯一 active / 唯一版本）或死锁（PG 40P01）统一映射
    ConflictError（API 409 语义，调用方显式重试）；用户不存在前置抛
    DomainError（与 upsert 系列一致，R-1A-01）。
    """
    try:
        with session_scope(factory=factory) as s:
            if s.get(User, user_id) is None:
                raise DomainError(f"用户 {user_id} 不存在，写入被拒绝")
            # 先锁后算：锁当前 active 行（无则空锁），串行化并发 create_plan
            s.execute(
                select(WorkoutPlan)
                .where(WorkoutPlan.user_id == user_id,
                       WorkoutPlan.status == "active")
                .with_for_update())
            s.execute(
                update(WorkoutPlan)
                .where(WorkoutPlan.user_id == user_id,
                       WorkoutPlan.status == "active")
                .values(status="archived"))
            max_version = s.execute(
                select(func.coalesce(func.max(WorkoutPlan.plan_version), 0))
                .where(WorkoutPlan.user_id == user_id)).scalar_one()
            row = WorkoutPlan(user_id=user_id, plan_json=plan,
                              plan_version=max_version + 1, status="active",
                              activated_at=_utcnow())
            s.add(row)
            s.flush()
            return row.id
    except IntegrityError as e:
        if not _is_unique_conflict(e):
            raise  # R-1A-01：非唯一完整性错误原样上抛，不吞
        raise ConflictError("并发创建计划冲突（唯一 active 竞争），请重试") from e
    except OperationalError as e:
        # B 组决策 4：PG 死锁（40P01）与唯一冲突同语义，调用方显式重试
        if getattr(getattr(e, "orig", None), "pgcode", None) == "40P01":
            raise ConflictError("并发创建计划死锁，请重试") from e
        raise


def get_active_plan(user_id: int,
                    factory: EngineFactory | None = None) -> dict | None:
    with session_scope(factory=factory) as s:
        row = s.execute(
            select(WorkoutPlan)
            .where(WorkoutPlan.user_id == user_id,
                   WorkoutPlan.status == "active")).scalars().first()
        return row.plan_json if row else None


def _validate_plan_ownership(s, plan_id: int | None, user_id: int) -> None:
    """plan_id 归属校验（B1-2）：不存在与他人统一抛 NotFoundError。"""
    if plan_id is None:
        return
    plan = s.get(WorkoutPlan, plan_id)
    if plan is None:
        raise NotFoundError(f"计划 {plan_id} 不存在")
    if plan.user_id != user_id:
        raise PermissionDeniedError("无权引用其他用户的计划")


def _insert_workout_log(s, user_id: int, session_date: date,
                        exercise_name: str, sets: list,
                        plan_id: int | None, rpe: float | None,
                        duration_min: int | None, note: str | None,
                        idempotency_key: str | None) -> int:
    _validate_plan_ownership(s, plan_id, user_id)
    row = WorkoutLog(user_id=user_id, plan_id=plan_id,
                     session_date=session_date, exercise_name=exercise_name,
                     sets_json=sets, rpe=rpe, duration_min=duration_min,
                     note=note, idempotency_key=idempotency_key)
    s.add(row)
    s.flush()
    return row.id


def _apply_workout_log_payload(s, row: WorkoutLog, *, session_date: date,
                               exercise_name: str, sets: list,
                               plan_id: int | None, rpe: float | None,
                               duration_min: int | None,
                               note: str | None) -> None:
    """幂等重试的载荷更新：整单替换业务字段（调用方重试须发完整载荷）。"""
    _validate_plan_ownership(s, plan_id, row.user_id)
    row.session_date = session_date
    row.exercise_name = exercise_name
    row.sets_json = sets
    row.plan_id = plan_id
    row.rpe = rpe
    row.duration_min = duration_min
    row.note = note


def upsert_workout_log_by_key(user_id: int, key: str | None,
                              session_date: date, exercise_name: str,
                              sets: list, plan_id: int | None = None,
                              rpe: float | None = None,
                              duration_min: int | None = None,
                              note: str | None = None,
                              factory: EngineFactory | None = None) -> int:
    """按 (user_id, idempotency_key) 幂等写训练日志（B1-11，专用 helper）。

    - key=None → 普通 insert（同日多条原样插入，V2 决策）；
    - key 非空 → 命中则整单替换业务字段，未命中则 insert；不按 session_date 更新；
    - 并发撞唯一索引 → 在**新 session_scope** 重查再更新（不在失败事务内，
      B 组决策 5）；重查未命中抛 DomainError（R-1A-01 纪律）；
    - plan_id 归属校验 insert / update 两路都保留（B1-2）。
    """
    if key is None:
        with session_scope(factory=factory) as s:
            return _insert_workout_log(s, user_id, session_date,
                                       exercise_name, sets, plan_id, rpe,
                                       duration_min, note, None)
    try:
        with session_scope(factory=factory) as s:
            existing = s.execute(
                select(WorkoutLog)
                .where(WorkoutLog.user_id == user_id,
                       WorkoutLog.idempotency_key == key)
                .with_for_update()).scalars().first()
            if existing is None:
                return _insert_workout_log(s, user_id, session_date,
                                           exercise_name, sets, plan_id, rpe,
                                           duration_min, note, key)
            _apply_workout_log_payload(
                s, existing, session_date=session_date,
                exercise_name=exercise_name, sets=sets, plan_id=plan_id,
                rpe=rpe, duration_min=duration_min, note=note)
            return existing.id
    except IntegrityError as e:
        if not _is_unique_conflict(e):
            raise  # R-1A-01：非唯一完整性错误原样上抛，不吞
        # 并发同 key 首写撞唯一索引：失败事务已回滚，新事务重查再更新
        with session_scope(factory=factory) as s:
            existing = s.execute(
                select(WorkoutLog).where(
                    WorkoutLog.user_id == user_id,
                    WorkoutLog.idempotency_key == key)).scalars().first()
            if existing is None:
                raise DomainError(
                    "并发重试未命中目标行，写入未生效（目标记录可能已被删除）"
                ) from e
            _apply_workout_log_payload(
                s, existing, session_date=session_date,
                exercise_name=exercise_name, sets=sets, plan_id=plan_id,
                rpe=rpe, duration_min=duration_min, note=note)
            return existing.id


def add_workout_log(user_id: int, session_date: date, exercise_name: str,
                    sets: list, plan_id: int | None = None,
                    rpe: float | None = None,
                    duration_min: int | None = None,
                    note: str | None = None,
                    factory: EngineFactory | None = None, *,
                    idempotency_key: str | None = None) -> int:
    """写训练日志；plan_id 非空时同事务校验归属（B1-2）。

    idempotency_key 非空时按 (user_id, key) 幂等（B1-11，详见
    upsert_workout_log_by_key）；key=None 走普通 insert。
    factory 保持位置参数兼容（R-1B-05：旧调用可按位置传 factory），
    idempotency_key 为 keyword-only。
    """
    return upsert_workout_log_by_key(
        user_id, idempotency_key, session_date, exercise_name, sets,
        plan_id=plan_id, rpe=rpe, duration_min=duration_min, note=note,
        factory=factory)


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
