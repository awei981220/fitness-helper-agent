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
- 2A/B2-2：append_message 随消息落 user_id（RLS 隔离键，取自已校验
  归属的会话）；2A/B2-1/D12/E1：exercises 目录全局只读（白名单豁免，
  理由见 test_isolation）；2A/D4：checkins 不再携带体重（统一走
  body_records）；2A/D11：打卡/记录/日志接口做日期范围校验；
- 所有公开函数接受可选 factory 参数（测试/FastAPI 依赖注入，R-1A-05）；
- 本文件不 import langchain 等任何框架。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError

from storage.engine import EngineFactory, session_scope
from storage.errors import (
    ConflictError, DomainError, NotFoundError, PermissionDeniedError,
)
from storage.models import (
    BodyRecord, Checkin, ConversationSession, Exercise, MemoryCandidate,
    MemoryEmbedding, MemoryEntry, Message, PasswordReset, RefreshToken,
    RevokedToken,
    SafetyAssessment, User, UserProfile, WorkoutLog, WorkoutPlan, _utcnow,
)

_UNSET = object()  # B1-1：区分"未传"与"显式传 None"的哨兵


def _validate_record_date(user, d: date) -> None:
    """2A/D11：服务端日期范围校验（打卡/记录接口拒绝越界值）。

    - 不早于账户创建日（防伪造早于注册的过期日期）；
    - 不晚于当前日期 +1 天（时区冗余：客户端按本地日期提交，允许跨时区
      差一天的"明天"；防伪造远超未来的日期）。

    R-2A-03：创建日与"今天"均按 user.timezone 换算（B2-5 item 9）——
    created_at 为 UTC naive，直接 .date() 在负偏移时区会把创建日算早一天，
    可能拒绝合法的"本地同日"记录；时区非法响亮失败（配置错误不静默回退）。
    """
    tz_name = getattr(user, "timezone", None) or "Asia/Shanghai"
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        raise DomainError(f"用户时区 {tz_name!r} 无法识别，写入被拒绝")
    created_day = user.created_at.replace(
        tzinfo=timezone.utc).astimezone(tz).date()
    today = datetime.now(tz).date()
    if d < created_day:
        raise DomainError(
            f"日期 {d} 早于账户创建日 {created_day}（{tz_name}），写入被拒绝")
    if d > today + timedelta(days=1):
        raise DomainError(
            f"日期 {d} 晚于当前日期 +1 天（{tz_name}），写入被拒绝")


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
    """对外公开的用户信息（B1-7 DTO）：不含 password_hash，可安全进 API 响应。

    2A/B2-5：含 timezone（周复盘基准）与 consent 记录（数据权利）。
    """
    id: int
    username: str
    timezone: str
    consent_version: str | None
    consent_at: datetime | None
    created_at: datetime
    deleted_at: datetime | None = None  # 2B/B2-7：软删状态（认证层据此拒绝）


@dataclass(frozen=True)
class UserAuthDTO:
    """认证专用 DTO（B1-7）：含 password_hash，仅 auth 层使用，禁止外泄。

    2B/B2-7：含 deleted_at——软删用户禁止登录（认证层据此拒绝，
    不暴露软删状态细节）。
    """
    id: int
    username: str
    password_hash: str
    created_at: datetime
    deleted_at: datetime | None = None


def create_user(username: str, password_hash: str,
                timezone: str | None = None,
                consent_version: str | None = None,
                factory: EngineFactory | None = None) -> int:
    """注册新用户（B2-5：可携带时区与首次同意记录）。"""
    with session_scope(factory=factory) as s:
        user = User(username=username, password_hash=password_hash,
                    timezone=timezone or "Asia/Shanghai",
                    consent_version=consent_version,
                    consent_at=_utcnow() if consent_version else None)
        s.add(user)
        s.flush()
        return user.id


def record_consent(user_id: int, version: str,
                   factory: EngineFactory | None = None) -> None:
    """记录隐私政策/同意版本与时间（B2-5 item 8，数据权利审计）。"""
    with session_scope(factory=factory) as s:
        user = s.get(User, user_id)
        if user is None:
            raise DomainError(f"用户 {user_id} 不存在，写入被拒绝")
        user.consent_version = version
        user.consent_at = _utcnow()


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
                           created_at=u.created_at,
                           deleted_at=u.deleted_at)


def list_user_ids(factory: EngineFactory | None = None) -> list[int]:
    """⑥-4 维护任务：全部用户 id（系统级扫描，隔离白名单登记）。

    仅返回主键；调用方按需逐用户读取同意状态与记忆条目。
    """
    with session_scope(factory=factory) as s:
        return [int(row[0]) for row in
                s.execute(select(User.id).order_by(User.id)).all()]


def get_user(user_id: int, factory: EngineFactory | None = None
             ) -> UserPublic | None:
    """按 id 查用户，返回公开 DTO（不含 password_hash，B1-7）。"""
    with session_scope(factory=factory) as s:
        u = s.get(User, user_id)
        if u is None:
            return None
        return UserPublic(id=u.id, username=u.username, timezone=u.timezone,
                          consent_version=u.consent_version,
                          consent_at=u.consent_at, created_at=u.created_at,
                          deleted_at=u.deleted_at)


def update_password_hash(user_id: int, password_hash: str,
                         factory: EngineFactory | None = None) -> None:
    """登录 rehash 落库（§3.2/G-12 更正）：argon2 参数升级后，校验成功

    即按新参数重算哈希更新，不强制批量迁移。"""
    with session_scope(factory=factory) as s:
        user = s.get(User, user_id)
        if user is None:
            raise DomainError(f"用户 {user_id} 不存在")
        user.password_hash = password_hash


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


def get_current_profile_revision(user_id: int,
                                 factory: EngineFactory | None = None
                                 ) -> int | None:
    """当前档案行的 revision（UserProfile.schema_version，逐次 +1 的行
    版本）。红线评估记录与断言均绑定该 revision（R-2B-05：档案变更后旧
    评估失效，须重新评估）；无档案返回 None。"""
    with session_scope(factory=factory) as s:
        row = s.execute(
            select(UserProfile)
            .where(UserProfile.user_id == user_id, UserProfile.is_current.is_(True))
            .order_by(UserProfile.id.desc())
        ).scalars().first()
        return row.schema_version if row else None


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


def deactivate_current_profile(user_id: int,
                               factory: EngineFactory | None = None) -> bool:
    """将当前档案版本标记为非当前（R-2B-33 余项：重置采集入口）。

    不物理删除（档案历史留痕可审计）；返回是否有行被翻转。
    翻转后 get_current_profile 返回 None，采集从第一问重新开始。
    """
    with session_scope(factory=factory) as s:
        result = s.execute(
            update(UserProfile)
            .where(UserProfile.user_id == user_id,
                   UserProfile.is_current.is_(True))
            .values(is_current=False))
        return (result.rowcount or 0) > 0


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
        user = s.get(User, user_id)
        if user is None:
            raise DomainError(f"用户 {user_id} 不存在，写入被拒绝")  # R-1A-01
        _validate_record_date(user, date_value)  # 2A/D11：日期范围校验
        result = s.execute(
            update(model)
            .where(getattr(model, "user_id") == user_id,
                   getattr(model, date_field) == date_value)
            .values(**values))
        if result.rowcount == 0:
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
                      since: date | None = None, until: date | None = None,
                      factory: EngineFactory | None = None) -> list[dict]:
    """按日期读取体重趋势（B1-6：`order`/`limit` 语义化）。

    - `order`："asc"（默认，旧的无参行为）或 "desc"；非法值抛 DomainError；
    - `limit`：最多返回条数，须为正整数；
    - `since`/`until`：可选闭区间日期过滤（⑥-5 巩固按周取数）；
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
        if since is not None:
            q = q.where(BodyRecord.record_date >= since)
        if until is not None:
            q = q.where(BodyRecord.record_date <= until)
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
            # B2-1/B2-8：plan_json 契约版本入库（缺省 1，须为正整数）；
            # R-2A-11：高于当前契约版本拒绝写入——否则写进去的计划
            # 经 upcast_plan 读不回来（写读不对称）
            from contracts.plan import PLAN_SCHEMA_VERSION
            plan_schema_version = plan.get("schema_version", 1)
            if (not isinstance(plan_schema_version, int)
                    or isinstance(plan_schema_version, bool)
                    or plan_schema_version < 1):
                raise DomainError(
                    f"plan schema_version 须为正整数，实际: {plan_schema_version!r}")
            if plan_schema_version > PLAN_SCHEMA_VERSION:
                raise DomainError(
                    f"plan schema_version {plan_schema_version} 高于当前支持的 "
                    f"{PLAN_SCHEMA_VERSION}，写入被拒绝（请升级应用）")
            row = WorkoutPlan(user_id=user_id, plan_json=plan,
                              plan_version=max_version + 1,
                              schema_version=plan_schema_version,
                              status="active", activated_at=_utcnow())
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
    """读取 active 计划 plan_json（R-2A-01：读取侧统一过 upcast_plan——
    旧数据（无 schema_version）按 v1 通过，高于当前契约版本拒绝读取；
    形状校验属写入侧/API 层职责，见 R-2A-10/2B）。

    R-2A-12：契约层的 ValueError 统一映射为 DomainError（仓储层错误约定），
    由调用方（API 层）决定 HTTP 语义。"""
    from contracts.plan import upcast_plan  # 局部导入避免顶层循环
    with session_scope(factory=factory) as s:
        row = s.execute(
            select(WorkoutPlan)
            .where(WorkoutPlan.user_id == user_id,
                   WorkoutPlan.status == "active")).scalars().first()
        if row is None:
            return None
        try:
            return upcast_plan(row.plan_json)
        except ValueError as e:
            raise DomainError(str(e)) from e


def _validate_plan_ownership(s, plan_id: int | None, user_id: int) -> None:
    """plan_id 归属校验（B1-2）：不存在与他人统一抛 NotFoundError。"""
    if plan_id is None:
        return
    plan = s.get(WorkoutPlan, plan_id)
    if plan is None:
        raise NotFoundError(f"计划 {plan_id} 不存在")
    if plan.user_id != user_id:
        raise PermissionDeniedError("无权引用其他用户的计划")


def _validate_exercise_id(s, exercise_id: str | None) -> None:
    """exercise_id 目录校验（B2-1）：非空时必须在 exercises 目录中存在。"""
    if exercise_id is None:
        return
    if s.get(Exercise, exercise_id) is None:
        raise DomainError(f"动作 {exercise_id} 不在目录中，写入被拒绝")


def _insert_workout_log(s, user_id: int, session_date: date,
                        exercise_name: str, sets: list,
                        plan_id: int | None, rpe: float | None,
                        duration_min: int | None, note: str | None,
                        idempotency_key: str | None,
                        exercise_id: str | None,
                        slot_id: str | None) -> int:
    user = s.get(User, user_id)
    if user is None:
        raise DomainError(f"用户 {user_id} 不存在，写入被拒绝")  # R-1A-01
    _validate_record_date(user, session_date)  # 2A/D11
    _validate_plan_ownership(s, plan_id, user_id)
    _validate_exercise_id(s, exercise_id)
    row = WorkoutLog(user_id=user_id, plan_id=plan_id,
                     session_date=session_date, exercise_name=exercise_name,
                     exercise_id=exercise_id, slot_id=slot_id,
                     sets_json=sets, rpe=rpe, duration_min=duration_min,
                     note=note, idempotency_key=idempotency_key)
    s.add(row)
    s.flush()
    return row.id


def _apply_workout_log_payload(s, row: WorkoutLog, *, session_date: date,
                               exercise_name: str, sets: list,
                               plan_id: int | None, rpe: float | None,
                               duration_min: int | None,
                               note: str | None,
                               exercise_id: str | None,
                               slot_id: str | None) -> None:
    """幂等重试的载荷更新：整单替换业务字段（调用方重试须发完整载荷）。

    R-2A-09：更新命中即刷新 updated_at 审计字段（ORM onupdate 兜底）。"""
    user = s.get(User, row.user_id)
    if user is not None:
        _validate_record_date(user, session_date)  # 2A/D11
    _validate_plan_ownership(s, plan_id, row.user_id)
    _validate_exercise_id(s, exercise_id)
    row.session_date = session_date
    row.exercise_name = exercise_name
    row.exercise_id = exercise_id
    row.slot_id = slot_id
    row.sets_json = sets
    row.plan_id = plan_id
    row.rpe = rpe
    row.duration_min = duration_min
    row.note = note
    row.updated_at = _utcnow()


def upsert_workout_log_by_key(user_id: int, key: str | None,
                              session_date: date, exercise_name: str,
                              sets: list, plan_id: int | None = None,
                              rpe: float | None = None,
                              duration_min: int | None = None,
                              note: str | None = None,
                              factory: EngineFactory | None = None, *,
                              exercise_id: str | None = None,
                              slot_id: str | None = None) -> int:
    """按 (user_id, idempotency_key) 幂等写训练日志（B1-11，专用 helper）。

    - key=None → 普通 insert（同日多条原样插入，V2 决策）；
    - key 非空 → 命中则整单替换业务字段，未命中则 insert；不按 session_date 更新；
    - 并发撞唯一索引 → 在**新 session_scope** 重查再更新（不在失败事务内，
      B 组决策 5）；重查未命中抛 DomainError（R-1A-01 纪律）；
    - plan_id 归属校验 insert / update 两路都保留（B1-2）；
    - exercise_id（B2-1，keyword-only）非空时须命中动作目录；exercise_name
      始终保留作展示快照；
    - slot_id（B2-8/R-2A-02，keyword-only）定位计划槽位（自由训练为 None）；
      槽位归属 plan_json 的校验随 2B 计划写路径。
    """
    if key is None:
        with session_scope(factory=factory) as s:
            return _insert_workout_log(s, user_id, session_date,
                                       exercise_name, sets, plan_id, rpe,
                                       duration_min, note, None, exercise_id,
                                       slot_id)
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
                                           duration_min, note, key, exercise_id,
                                           slot_id)
            _apply_workout_log_payload(
                s, existing, session_date=session_date,
                exercise_name=exercise_name, sets=sets, plan_id=plan_id,
                rpe=rpe, duration_min=duration_min, note=note,
                exercise_id=exercise_id, slot_id=slot_id)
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
                rpe=rpe, duration_min=duration_min, note=note,
                exercise_id=exercise_id, slot_id=slot_id)
            return existing.id


def add_workout_log(user_id: int, session_date: date, exercise_name: str,
                    sets: list, plan_id: int | None = None,
                    rpe: float | None = None,
                    duration_min: int | None = None,
                    note: str | None = None,
                    factory: EngineFactory | None = None, *,
                    idempotency_key: str | None = None,
                    exercise_id: str | None = None,
                    slot_id: str | None = None) -> int:
    """写训练日志；plan_id 非空时同事务校验归属（B1-2）。

    idempotency_key 非空时按 (user_id, key) 幂等（B1-11，详见
    upsert_workout_log_by_key）；key=None 走普通 insert。
    factory 保持位置参数兼容（R-1B-05：旧调用可按位置传 factory），
    idempotency_key / exercise_id / slot_id 为 keyword-only。
    """
    return upsert_workout_log_by_key(
        user_id, idempotency_key, session_date, exercise_name, sets,
        plan_id=plan_id, rpe=rpe, duration_min=duration_min, note=note,
        factory=factory, exercise_id=exercise_id, slot_id=slot_id)


# ---------------------------------------------------------------------------
# 打卡（PATCH 语义幂等 upsert，B1-1）
# ---------------------------------------------------------------------------

def upsert_checkin(user_id: int, checkin_date: date,
                   workout_done=_UNSET, diet_followed=_UNSET, *,
                   note=_UNSET,
                   factory: EngineFactory | None = None) -> None:
    """PATCH 语义：只更新显式传入字段；首次写入必填两个布尔。

    位置参数保持兼容：既有 `upsert_checkin(uid, d, True, True)` 调用不变。

    兼容性说明（2A/D4）：体重不再随打卡写入——checkins.weight_kg 列已移除，
    体重统一走 upsert_body_record（迁移时已把历史打卡体重 backfill 到
    body_records）。旧关键字调用 `weight_kg=...` 将抛 TypeError（响亮失败）。
    """
    pairs = (("workout_done", workout_done),
             ("diet_followed", diet_followed),
             ("note", note))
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


def list_checkins(user_id: int, days: int | None = None, *,
                  since: date | None = None, until: date | None = None,
                  factory: EngineFactory | None = None) -> list[dict]:
    """最近打卡（可按日期闭区间过滤，⑥-5 巩固按周取数）。"""
    with session_scope(factory=factory) as s:
        q = select(Checkin).where(Checkin.user_id == user_id)
        if since is not None:
            q = q.where(Checkin.checkin_date >= since)
        if until is not None:
            q = q.where(Checkin.checkin_date <= until)
        q = q.order_by(Checkin.checkin_date.desc())
        if days:
            q = q.limit(days)
        rows = s.execute(q).scalars().all()
        return [{"date": r.checkin_date, "workout_done": r.workout_done,
                 "diet_followed": r.diet_followed,
                 "note": r.note} for r in rows]  # D4：体重走 body_records


# ---------------------------------------------------------------------------
# 动作目录（2A/B2-1/D12/E1：全局只读共享目录，无 user_id 维度）
# ---------------------------------------------------------------------------

def _exercise_to_dict(r: Exercise) -> dict:
    return {"id": r.id, "name": r.name, "pattern": r.pattern,
            "primary_muscles": list(r.primary_muscles or []),
            "equipment": r.equipment, "level": r.level,
            "contraindications": list(r.contraindications or []),
            "aliases": list(r.aliases or []), "source_ref": r.source_ref}


def list_exercises(equipment: str | None = None, level: str | None = None,
                   pattern: str | None = None,
                   exclude_contraindications: list | None = None,
                   factory: EngineFactory | None = None) -> list[dict]:
    """动作目录只读查询（B2-1 item 5 验收：按 equipment/level/
    contraindications 过滤）。

    E1：本函数经接口审计白名单豁免（无 user_id）——exercises 是全局只读
    共享目录，无用户维度；seed 只走迁移，运行期无公开写接口。
    """
    with session_scope(factory=factory) as s:
        q = select(Exercise).order_by(Exercise.id)
        if equipment:
            q = q.where(Exercise.equipment == equipment)
        if level:
            q = q.where(Exercise.level == level)
        if pattern:
            q = q.where(Exercise.pattern == pattern)
        rows = s.execute(q).scalars().all()
        result = [_exercise_to_dict(r) for r in rows]
    if exclude_contraindications:
        banned = set(exclude_contraindications)
        result = [r for r in result
                  if not banned.intersection(r["contraindications"])]
    return result


def get_exercise(exercise_id: str,
                 factory: EngineFactory | None = None) -> dict | None:
    """按稳定 id 查目录条目（E1 白名单同 list_exercises）。"""
    with session_scope(factory=factory) as s:
        r = s.get(Exercise, exercise_id)
        return _exercise_to_dict(r) if r else None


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


# 2B/B2-9 item 4：枚举白名单（与迁移 CHECK 约束同集；Python 侧前置校验，
# 双引擎行为一致，非法值响亮失败不落到库）
VALID_MESSAGE_ROLES = ("user", "assistant")
VALID_MEMORY_KINDS = ("profile", "fact", "preference")
VALID_MEMORY_SOURCES = ("tools", "agent", "user")


def append_message(session_id: int, user_id: int, role: str,
                   content: str,
                   factory: EngineFactory | None = None) -> int:
    if role not in VALID_MESSAGE_ROLES:
        raise DomainError(
            f"消息角色必须是 {VALID_MESSAGE_ROLES} 之一，实际: {role!r}")
    with session_scope(factory=factory) as s:
        sess = _owned_session(s, session_id, user_id)
        # 上线门禁 G-31：新消息 = 会话重新激活——清归档标记（重新进入
        # 保留周期，未来可再次归档）与关闭标记（关闭计时与"活跃 =
        # 最近 180 天内有消息"口径自洽，G-19）
        sess.archived_at = None
        sess.closed_at = None
        # B2-2：user_id 随消息落库（RLS 隔离键 + 审计直查维度），
        # 取自已校验归属的会话，保证与会话属主一致
        row = Message(session_id=session_id, user_id=sess.user_id,
                      role=role, content=content)
        s.add(row)
        s.flush()
        return row.id


def close_session(session_id: int, user_id: int,
                  now: datetime | None = None,
                  factory: EngineFactory | None = None) -> None:
    """上线门禁 G-02/G-19：用户显式关闭会话（写 closed_at）。

    ended_at 保持归档边界语义不改，会话"真正关闭"时间落 closed_at；
    归属校验同 _owned_session（不存在与他人统一 NotFoundError，防枚举，
    API 层 404）。重复关闭 = 刷新关闭时间（幂等，无副作用）；关闭后再
    发消息由 append_message 清 closed_at 重新激活。
    """
    now = now or _utcnow()
    with session_scope(factory=factory) as s:
        sess = _owned_session(s, session_id, user_id)
        sess.closed_at = now


def list_messages(session_id: int, user_id: int,
                  include_meta: bool = False,
                  factory: EngineFactory | None = None) -> list[dict]:
    """列出会话消息（按时间 + 主键排序，避免同秒歧义）。

    include_meta=True 时附带 created_at/id——2B/B2-6 上下文归档
    （归档边界取保留窗口最早一条消息的时间）需要。
    """
    with session_scope(factory=factory) as s:
        _owned_session(s, session_id, user_id)
        rows = s.execute(
            select(Message)
            .where(Message.session_id == session_id)
            .order_by(Message.created_at, Message.id)).scalars().all()
        if include_meta:
            return [{"role": r.role, "content": r.content,
                     "created_at": r.created_at, "id": r.id} for r in rows]
        return [{"role": r.role, "content": r.content} for r in rows]


def list_user_sessions(user_id: int,
                       factory: EngineFactory | None = None) -> list[dict]:
    with session_scope(factory=factory) as s:
        rows = s.execute(
            select(ConversationSession)
            .where(ConversationSession.user_id == user_id)
            .order_by(ConversationSession.id.desc())).scalars().all()  # 主键排序，避免同秒歧义
        return [{"session_id": r.id, "started_at": r.started_at,
                 "ended_at": r.ended_at, "closed_at": r.closed_at,
                 "archived_at": r.archived_at, "summary": r.summary}
                for r in rows]


# ---------------------------------------------------------------------------
# 长期记忆条目（分层逻辑在 memory/ 模块；原子作废见 B1-4）
# ---------------------------------------------------------------------------

def add_memory_entry(user_id: int, kind: str, content: str,
                     source: str = "agent", confidence: float = 1.0,
                     factory: EngineFactory | None = None, *,
                     dedupe_key: str | None = None) -> int:
    """新增一条长期记忆。

    ⑥-5：`dedupe_key` 为巩固任务幂等键（如 weekly:2026-W49）。非空时
    由部分唯一索引 `uq_memory_user_dedupe` 收口，重复写入抛 ConflictError
    （调用方按"已存在即成功"处理，不更新旧周报）。
    """
    if kind not in VALID_MEMORY_KINDS:
        raise DomainError(
            f"记忆类型必须是 {VALID_MEMORY_KINDS} 之一，实际: {kind!r}")
    if source not in VALID_MEMORY_SOURCES:
        raise DomainError(
            f"记忆来源必须是 {VALID_MEMORY_SOURCES} 之一，实际: {source!r}")
    if dedupe_key is not None:
        if not isinstance(dedupe_key, str) or not dedupe_key.strip():
            raise DomainError("dedupe_key 必须是非空字符串")
        dedupe_key = dedupe_key.strip()
        if len(dedupe_key) > 64:
            raise DomainError("dedupe_key 长度不得超过 64")
    try:
        with session_scope(factory=factory) as s:
            row = MemoryEntry(user_id=user_id, kind=kind, content=content,
                              source=source, confidence=confidence,
                              dedupe_key=dedupe_key)
            s.add(row)
            s.flush()
            return row.id
    except IntegrityError as e:
        if dedupe_key is not None and _is_unique_conflict(e):
            raise ConflictError(
                f"该记忆幂等键已存在（dedupe_key={dedupe_key}）") from e
        raise  # R-1A-01：非唯一完整性错误原样上抛，不吞


def find_active_memory_by_content(user_id: int, kind: str, content: str,
                                  factory: EngineFactory | None = None
                                  ) -> int | None:
    """① 记忆写入批：按 (用户, kind, 内容) 查仍有效的条目 id（查重用）。

    仅匹配未作废（superseded_by IS NULL）且未删除（deleted_at IS NULL）
    的条目；无命中返回 None。

    匹配语义（R-M1-03）：精确等值匹配——大小写不折叠、内部空白不
    规范化（路由层已统一 strip 首尾空白后落库，故首尾空白不构成
    差异；大小写/内部空白变体或同义表达可各自落库，属设计接受的
    UX 窗口，重试安全由幂等键保证）。无唯一约束兜底，UX 级尽力
    查重；并发双写可产生重复记录，属可接受窗口。
    """
    with session_scope(factory=factory) as s:
        row = s.execute(
            select(MemoryEntry.id)
            .where(MemoryEntry.user_id == user_id,
                   MemoryEntry.kind == kind,
                   MemoryEntry.content == content,
                   MemoryEntry.superseded_by.is_(None),
                   MemoryEntry.deleted_at.is_(None))
            .order_by(MemoryEntry.id.desc())).scalars().first()
        return row


def list_memory_entries(user_id: int, kind: str | None = None,
                        include_superseded: bool = False,
                        include_deleted: bool = False,
                        factory: EngineFactory | None = None) -> list[dict]:
    """列出长期记忆条目。

    - 默认排除已作废（superseded_by 非空）与已删除（2B/B2-4 墓碑，
      deleted_at 非空）条目——recall/snapshot/列表默认不可见，仅审计
      时经 include_* 显式开启；
    - 墓碑行 content 已置空，superseded_by 链保留（留痕可审计）。
    """
    with session_scope(factory=factory) as s:
        q = select(MemoryEntry).where(MemoryEntry.user_id == user_id)
        if kind:
            q = q.where(MemoryEntry.kind == kind)
        if not include_superseded:
            # superseded_by IS NULL 表示仍有效；被作废的条目通过 superseded_by 链可溯
            q = q.where(MemoryEntry.superseded_by.is_(None))
        if not include_deleted:
            q = q.where(MemoryEntry.deleted_at.is_(None))
        rows = s.execute(q.order_by(MemoryEntry.id.desc())).scalars().all()  # 主键排序，避免同秒歧义
        return [{"id": r.id, "kind": r.kind, "content": r.content,
                 "source": r.source, "confidence": r.confidence,
                 "superseded_by": r.superseded_by,
                 "deleted_at": r.deleted_at, "deleted_by": r.deleted_by,
                 "dedupe_key": r.dedupe_key,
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
        # ⑥-4/R-⑥0-03：作废与向量清理同一事务——向量可近似还原原文，
        # 不得以"行留痕"为由残留；新条目由懒回填按需重生成。
        s.execute(delete(MemoryEmbedding).where(
            MemoryEmbedding.entry_id == old_entry_id))
        return new.id



# ---------------------------------------------------------------------------
# 2B/B2-4：记忆墓碑删除（行保留可审计，recall/snapshot/list 默认不可见）
# ---------------------------------------------------------------------------

def delete_memory(user_id: int, entry_id: int, deleted_by: str = "user",
                  factory: EngineFactory | None = None) -> None:
    """墓碑删除长期记忆条目：content 置空、行与 superseded_by 链保留。

    - 不存在或属于他人 → NotFoundError（同文案，防枚举，B1-2 同款）；
    - 已删除 → ConflictError（响亮失败，不假幂等绿灯）；
    - 已作废（superseded_by 非空）的条目不可删除——留痕链必须完整，
      作废链上的条目随账号级删除（B2-7 硬删 CASCADE）一并清理。
    """
    if deleted_by not in ("user", "agent", "system"):
        raise DomainError(
            f"deleted_by 必须是 user/agent/system，实际: {deleted_by!r}")
    with session_scope(factory=factory) as s:
        row = s.execute(
            select(MemoryEntry)
            .where(MemoryEntry.id == entry_id, MemoryEntry.user_id == user_id)
            .with_for_update()).scalar_one_or_none()
        if row is None:
            raise NotFoundError("记忆条目不存在")
        if row.deleted_at is not None:
            raise ConflictError("该记忆已被删除")
        if row.superseded_by is not None:
            raise ConflictError("已作废的记忆条目不可删除（留痕链须完整）")
        row.content = ""
        row.deleted_at = _utcnow()
        row.deleted_by = deleted_by
        # ⑥-4/R-⑥0-03：墓碑删除与向量清理同一事务。
        s.execute(delete(MemoryEmbedding).where(
            MemoryEmbedding.entry_id == entry_id))


# ---------------------------------------------------------------------------
# ⑥-4：记忆向量（user_id 由条目同源取值，不接受调用方分别传入）
# ---------------------------------------------------------------------------

def save_memory_embedding(entry_id: int, model: str, dim: int, vector: bytes,
                          factory: EngineFactory | None = None) -> int:
    """写入/更新一条记忆向量；仅 active（未作废/未删除）条目可写。

    返回该条目所属 user_id（供调用方记日志；不信任外部传入 user_id）。
    """
    if not model or dim <= 0:
        raise DomainError(f"向量模型/维度非法：model={model!r} dim={dim!r}")
    if not isinstance(vector, (bytes, bytearray)) or len(vector) != dim * 4:
        raise DomainError("向量必须是 float32 小端字节串（len == dim*4）")
    with session_scope(factory=factory) as s:
        entry = s.get(MemoryEntry, entry_id)
        if entry is None:
            raise NotFoundError("记忆条目不存在")
        if entry.deleted_at is not None or entry.superseded_by is not None:
            raise ConflictError("仅有效记忆可写入向量")
        row = s.get(MemoryEmbedding, entry_id)
        if row is None:
            row = MemoryEmbedding(entry_id=entry_id, user_id=entry.user_id,
                                  model=model, dim=dim, vector=bytes(vector))
            s.add(row)
        else:
            row.user_id = entry.user_id
            row.model = model
            row.dim = dim
            row.vector = bytes(vector)
        s.flush()
        return entry.user_id


def get_memory_embeddings(user_id: int, entry_ids: list[int], *,
                          model: str | None = None, dim: int | None = None,
                          factory: EngineFactory | None = None) -> dict[int, bytes]:
    """按 user_id + entry_id 批量取向量；model/dim 不匹配视为缺失。"""
    ids = [int(item) for item in entry_ids]
    if not ids:
        return {}
    with session_scope(factory=factory) as s:
        q = select(MemoryEmbedding.entry_id, MemoryEmbedding.vector).where(
            MemoryEmbedding.user_id == user_id,
            MemoryEmbedding.entry_id.in_(ids))
        if model is not None:
            q = q.where(MemoryEmbedding.model == model)
        if dim is not None:
            q = q.where(MemoryEmbedding.dim == dim)
        return {entry_id: bytes(vector)
                for entry_id, vector in s.execute(q).all()}


def delete_memory_embedding(entry_id: int,
                            factory: EngineFactory | None = None) -> None:
    """删除单条向量（维护任务/测试；墓碑与作废已在同事务内删除）。"""
    with session_scope(factory=factory) as s:
        s.execute(delete(MemoryEmbedding).where(
            MemoryEmbedding.entry_id == entry_id))


# ---------------------------------------------------------------------------
# ④ 记忆写入 B：Agent 提取的记忆候选（pending → accepted|declined）
# ---------------------------------------------------------------------------

def add_memory_candidate(user_id: int, session_id: int, kind: str,
                         content: str, confidence: float = 0.7,
                         factory: EngineFactory | None = None) -> int:
    """落库一条待确认记忆候选。kind 白名单由模型 CheckConstraint 收口。"""
    with session_scope(factory=factory) as s:
        row = MemoryCandidate(user_id=user_id, session_id=session_id,
                              kind=kind, content=content,
                              confidence=confidence)
        s.add(row)
        s.flush()
        return row.id


def find_pending_candidate_by_content(user_id: int, kind: str, content: str,
                                      factory: EngineFactory | None = None
                                      ) -> int | None:
    """同用户同 kind 同内容的 pending 候选去重（编排层提取防重）。"""
    with session_scope(factory=factory) as s:
        return s.execute(
            select(MemoryCandidate.id)
            .where(MemoryCandidate.user_id == user_id,
                   MemoryCandidate.kind == kind,
                   MemoryCandidate.content == content,
                   MemoryCandidate.status == "pending")
            .order_by(MemoryCandidate.id.desc())).scalars().first()


def list_pending_candidates(user_id: int,
                            factory: EngineFactory | None = None
                            ) -> list[MemoryCandidate]:
    """待确认候选列表（记忆页确认组件数据源），主键倒序。"""
    with session_scope(factory=factory) as s:
        return s.execute(
            select(MemoryCandidate)
            .where(MemoryCandidate.user_id == user_id,
                   MemoryCandidate.status == "pending")
            .order_by(MemoryCandidate.id.desc())).scalars().all()


def accept_memory_candidate(user_id: int, candidate_id: int,
                            factory: EngineFactory | None = None) -> int:
    """④ 评审 R-M2-01/R-M2-03：单事务原子 accept——行锁取候选 →
    pending 校验 → active 查重/建条目 → 置 accepted 回填 entry_id。
    返回 entry_id。

    并发双 accept 由行锁串行：先到者全成，后到者在 pending 校验处
    响亮 409——绝不产生重复条目；已 declined/accepted 的候选也在
    校验处直接拒绝，不会先建记忆再 409（无孤儿条目）。

    引擎限制（R-M2-11）：with_for_update 在 SQLite 被忽略（单写者
    库 + 单 uvicorn worker 下无实际并发窗口）；生产 PG 行锁生效。
    R-M2-15：直接构造 MemoryEntry 而非走 add_memory_entry——字段
    全部来自已落库且受 CheckConstraint 约束的候选行（kind 白名单/
    非空 content），与集中校验等价；后续若给 add_memory_entry 增
    校验，需同步此处。
    """
    with session_scope(factory=factory) as s:
        row = s.execute(
            select(MemoryCandidate)
            .where(MemoryCandidate.id == candidate_id,
                   MemoryCandidate.user_id == user_id)
            .with_for_update()).scalar_one_or_none()
        if row is None:
            raise NotFoundError("记忆候选不存在")
        if row.status != "pending":
            verb = "确认" if row.status == "accepted" else "拒绝"
            raise ConflictError(f"该候选已被{verb}，请勿重复操作")
        # 查重命中已有有效条目 → 关联该 entry_id（幂等友好，不 409），
        # 与① POST /memories 的 409 口径不同：候选确认是补链而非双写
        entry_id = s.execute(
            select(MemoryEntry.id)
            .where(MemoryEntry.user_id == user_id,
                   MemoryEntry.kind == row.kind,
                   MemoryEntry.content == row.content,
                   MemoryEntry.superseded_by.is_(None),
                   MemoryEntry.deleted_at.is_(None))
            .order_by(MemoryEntry.id.desc())).scalars().first()
        if entry_id is None:
            entry = MemoryEntry(user_id=user_id, kind=row.kind,
                                content=row.content, source="agent",
                                confidence=row.confidence)
            s.add(entry)
            s.flush()
            entry_id = entry.id
        row.status = "accepted"
        row.entry_id = entry_id
        row.decided_at = _utcnow()
        row.decided_by = "user"
        s.flush()
        return entry_id


def list_memory_candidates(user_id: int, include_all_status: bool = False,
                           factory: EngineFactory | None = None
                           ) -> list[dict]:
    """候选列表（R-M2-02 导出口径）：默认 pending；include_all_status
    含已决审计痕（declined 内容同为个人数据，数据可携带权覆盖）。"""
    with session_scope(factory=factory) as s:
        q = select(MemoryCandidate).where(
            MemoryCandidate.user_id == user_id)
        if not include_all_status:
            q = q.where(MemoryCandidate.status == "pending")
        q = q.order_by(MemoryCandidate.id)
        return [{"candidate_id": r.id, "session_id": r.session_id,
                 "kind": r.kind, "content": r.content,
                 "confidence": r.confidence, "status": r.status,
                 "entry_id": r.entry_id, "created_at": r.created_at,
                 "decided_at": r.decided_at, "decided_by": r.decided_by}
                for r in s.execute(q).scalars()]


def decide_memory_candidate(user_id: int, candidate_id: int,
                            decision: str, entry_id: int | None = None,
                            decided_by: str = "user",
                            factory: EngineFactory | None = None
                            ) -> MemoryCandidate:
    """候选状态机收口：pending → accepted（回填 entry_id）| declined。

    - 不存在或属于他人 → NotFoundError（防枚举统一文案）；
    - 已决（非 pending）→ ConflictError（响亮失败，不假幂等绿灯，
      与 delete_memory 同口径）；并发双决由行锁（with_for_update）
      串行，后到者拿到已决行响亮失败。
    """
    if decision not in ("accepted", "declined"):
        raise DomainError(f"decision 必须是 accepted/declined：{decision!r}")
    if decided_by not in ("user", "agent", "system"):
        raise DomainError(
            f"decided_by 必须是 user/agent/system：{decided_by!r}")
    with session_scope(factory=factory) as s:
        row = s.execute(
            select(MemoryCandidate)
            .where(MemoryCandidate.id == candidate_id,
                   MemoryCandidate.user_id == user_id)
            .with_for_update()).scalar_one_or_none()
        if row is None:
            raise NotFoundError("记忆候选不存在")
        if row.status != "pending":
            verb = "确认" if row.status == "accepted" else "拒绝"
            raise ConflictError(f"该候选已被{verb}，请勿重复操作")
        row.status = decision
        row.entry_id = entry_id if decision == "accepted" else None
        row.decided_at = _utcnow()
        row.decided_by = decided_by
        s.flush()
        return row


# ---------------------------------------------------------------------------
# 2B/B2-6 + 上线门禁 G-24/G-29：会话摘要（token 预算归档 + 保留策略归档共用）
# ---------------------------------------------------------------------------

# 单字段 summary 上限（字符数）：超出后保留最新条目，旧内容以截断
# 标记收尾——审计链定义（G-29）：截断后保留最新归档窗口的摘要 +
# 会话壳 + ended_at/closed_at 时间线；早期归档正文不永久保留。
SUMMARY_MAX_CHARS = 2000
SUMMARY_TRUNCATION_MARKER = "……（早期归档说明已截断）"


def _write_summary_entries(sess: ConversationSession, parts: list[str],
                           *, keep_newest_tail: bool = True) -> None:
    """按给定顺序合并写入 summary（None/空段跳过，段间以换行连接）。

    parts 即完整有序条目列表（调用方决定顺序）：保留策略归档 =
    既有条目在前、新条目追加在后（keep_newest_tail=True，超限从
    尾部保留完整最新条目）；token 预算归档 = 新摘要在前、既有条目
    在后（keep_newest_tail=False，超限从头部保留——最新预算窗口
    优先，G-24/R-2C-02）。
    超出 SUMMARY_MAX_CHARS 时按上述端保留完整条目（旧条目整段丢弃，
    保证保留的都是完整条目），丢弃端换以截断标记收尾（G-29）。
    """
    parts = [p for p in parts if p]
    merged = "\n".join(parts)
    if len(merged) <= SUMMARY_MAX_CHARS:
        sess.summary = merged
        return
    marker = SUMMARY_TRUNCATION_MARKER
    kept: list[str] = []
    total = len(marker)
    ordered = reversed(parts) if keep_newest_tail else iter(parts)
    for entry in ordered:
        extra = len(entry) + (1 if kept else 0)  # 段间换行符
        if total + extra > SUMMARY_MAX_CHARS:
            break  # 另一端条目整段丢弃
        kept.append(entry)
        total += extra
    if keep_newest_tail:
        body = "\n".join(reversed(kept))
        sess.summary = marker + ("\n" + body if body else "")
    else:
        body = "\n".join(kept)
        sess.summary = body + ("\n" + marker if body else marker)


def archive_session_summary(session_id: int, user_id: int, summary: str,
                            ended_at: datetime,
                            factory: EngineFactory | None = None) -> None:
    """写入会话归档摘要与归档边界（B2-6；G-24 改为前置合并）。

    ended_at 语义 = 归档边界（保留窗口最早一条消息的时间），非会话终止；
    归属校验同 _owned_session（B1-2）。G-24：已有 summary（如保留策略
    归档摘要/说明）时新摘要插在既有内容之前，归档说明条目原样保留——
    归档后新消息再触发预算裁剪不得冲掉归档摘要。
    """
    with session_scope(factory=factory) as s:
        sess = _owned_session(s, session_id, user_id)
        # G-24 前置合并：新摘要插在既有内容（含归档说明）之前；超限
        # 时优先保留本条最新预算窗口（keep_newest_tail=False，R-2C-02）
        _write_summary_entries(sess, [summary] + ([sess.summary]
                                                  if sess.summary else []),
                               keep_newest_tail=False)
        sess.ended_at = ended_at


def get_session_summary(session_id: int, user_id: int,
                        factory: EngineFactory | None = None) -> str | None:
    """读取会话归档摘要（B2-6 上下文注入用；无摘要返回 None）。

    归属校验同 _owned_session（B1-2）。
    """
    with session_scope(factory=factory) as s:
        sess = _owned_session(s, session_id, user_id)
        return sess.summary


# ---------------------------------------------------------------------------
# 2B/B2-3：安全红线评估落库（生成计划前硬查询）
# ---------------------------------------------------------------------------

def record_safety_assessment(user_id: int, blocked: bool, reasons: list,
                             profile_version: int, source: str = "agent",
                             factory: EngineFactory | None = None) -> int:
    """记录一次健康红线评估结果（B2-3 item 3）。

    blocked/reasons/profile_version 一并落库；生成计划前硬查询最近一条
    评估，blocked 或档案版本过期（profile_version 与当前档案不符）
    均拒绝生成。
    """
    with session_scope(factory=factory) as s:
        if s.get(User, user_id) is None:
            raise DomainError(f"用户 {user_id} 不存在，写入被拒绝")
        row = SafetyAssessment(user_id=user_id, blocked=blocked,
                               reasons_json=list(reasons),
                               profile_version=profile_version, source=source)
        s.add(row)
        s.flush()
        return row.id


def get_latest_safety_assessment(user_id: int,
                                 factory: EngineFactory | None = None
                                 ) -> dict | None:
    """取该用户最近一条红线评估（生成计划前的硬查询入口，B2-3 item 3）。"""
    with session_scope(factory=factory) as s:
        row = s.execute(
            select(SafetyAssessment)
            .where(SafetyAssessment.user_id == user_id)
            .order_by(SafetyAssessment.id.desc())).scalars().first()
        if row is None:
            return None
        return {"id": row.id, "assessed_at": row.assessed_at,
                "blocked": row.blocked, "reasons": list(row.reasons_json),
                "profile_version": row.profile_version, "source": row.source}


# ---------------------------------------------------------------------------
# 2B/B2-7：账号数据权利（软删 → 30 天 → 硬删 CASCADE；期间可撤销）
# ---------------------------------------------------------------------------

SOFT_DELETE_GRACE_DAYS = 30


def soft_delete_user(user_id: int,
                     factory: EngineFactory | None = None) -> None:
    """账号软删：打 deleted_at 标记，禁止登录（B2-7 item 4）。

    重复软删为 no-op（幂等，API 重试安全）；墓碑记忆不替代账号删除。
    """
    with session_scope(factory=factory) as s:
        user = s.get(User, user_id)
        if user is None:
            raise DomainError(f"用户 {user_id} 不存在")
        if user.deleted_at is None:
            user.deleted_at = _utcnow()


def restore_user(user_id: int, factory: EngineFactory | None = None,
                  now: datetime | None = None) -> None:
    """撤销账号删除（软删 30 天宽限期内，B2-7 item 4）。

    宽限期外（含已到期待 purge）抛 ConflictError（API 409），防止软删
    31 天后仍可通过 restore 复活账号。
    """
    now = now or _utcnow()
    with session_scope(factory=factory) as s:
        user = s.get(User, user_id)
        if user is None:
            raise DomainError(f"用户 {user_id} 不存在")
        if user.deleted_at is not None and \
                now > user.deleted_at + timedelta(days=SOFT_DELETE_GRACE_DAYS):
            raise ConflictError("删除宽限期已过，账号无法撤销")
        user.deleted_at = None


def purge_due_deletions(now: datetime | None = None,
                        factory: EngineFactory | None = None) -> int:
    """硬删到期软删用户（B2-7 item 4：软删满 30 天 → CASCADE 硬删）。

    返回硬删用户数。调度由部署侧负责（定时任务挂接点），本函数可
    反复安全调用；now 缺省取库内统一时间基准，测试可显式注入。
    """
    now = now or _utcnow()
    with session_scope(factory=factory) as s:
        rows = s.execute(
            select(User).where(User.deleted_at.is_not(None),
                               User.deleted_at <= now
                               - timedelta(days=SOFT_DELETE_GRACE_DAYS))
        ).scalars().all()
        for user in rows:
            s.delete(user)  # FK ondelete=CASCADE 清理全部业务数据
        return len(rows)


def _list_safety_assessments(user_id: int,
                             factory: EngineFactory | None = None
                             ) -> list[dict]:
    with session_scope(factory=factory) as s:
        rows = s.execute(
            select(SafetyAssessment)
            .where(SafetyAssessment.user_id == user_id)
            .order_by(SafetyAssessment.id)).scalars().all()
        return [{"assessed_at": r.assessed_at, "blocked": r.blocked,
                 "reasons": list(r.reasons_json),
                 "profile_version": r.profile_version, "source": r.source}
                for r in rows]


def list_all_plans(user_id: int,
                    factory: EngineFactory | None = None) -> list[dict]:
    """全部计划版本（导出用；读取侧不经 upcast，保留原始载荷）。"""
    with session_scope(factory=factory) as s:
        rows = s.execute(
            select(WorkoutPlan).where(WorkoutPlan.user_id == user_id)
            .order_by(WorkoutPlan.plan_version)).scalars().all()
        return [{"plan_version": r.plan_version, "status": r.status,
                 "schema_version": r.schema_version,
                 "created_at": r.created_at, "plan": r.plan_json}
                for r in rows]


def list_workout_logs(user_id: int, *, since: date | None = None,
                      until: date | None = None,
                      factory: EngineFactory | None = None) -> list[dict]:
    """该用户全部训练日志（按 session_date, id 升序；⑥-5 支持日期区间）。

    导出与巩固共用同一查询口径，避免两处漂移。
    """
    with session_scope(factory=factory) as s:
        q = select(WorkoutLog).where(WorkoutLog.user_id == user_id)
        if since is not None:
            q = q.where(WorkoutLog.session_date >= since)
        if until is not None:
            q = q.where(WorkoutLog.session_date <= until)
        rows = s.execute(q.order_by(WorkoutLog.session_date,
                                    WorkoutLog.id)).scalars().all()
        return [{"session_date": r.session_date,
                 "exercise_name": r.exercise_name,
                 "exercise_id": r.exercise_id, "slot_id": r.slot_id,
                 "sets": list(r.sets_json or []), "rpe": r.rpe,
                 "duration_min": r.duration_min, "note": r.note,
                 "idempotency_key": r.idempotency_key,
                 "created_at": r.created_at, "updated_at": r.updated_at}
                for r in rows]


def _list_messages_by_session(user_id: int,
                              factory: EngineFactory | None = None
                              ) -> dict[int, list[dict]]:
    """一次性取该用户全部消息并按会话分组（R-2B-34：导出消除 N+1）。

    每组内保持 (created_at, id) 排序，与 list_messages 口径一致；
    无消息的会话不在返回字典中（调用方按 .get 处理）。
    """
    with session_scope(factory=factory) as s:
        rows = s.execute(
            select(Message)
            .where(Message.user_id == user_id)
            .order_by(Message.session_id, Message.created_at, Message.id)
        ).scalars().all()
    grouped: dict[int, list[dict]] = {}
    for r in rows:
        grouped.setdefault(r.session_id, []).append(
            {"role": r.role, "content": r.content, "created_at": r.created_at})
    return grouped


def export_user_data(user_id: int,
                     factory: EngineFactory | None = None) -> dict:
    """导出该用户的全部个人数据（B2-7 item 4：数据可携带权，JSON 形态）。

    覆盖资源集全部域：账户/档案/身体记录/计划/打卡/日志/会话/记忆/
    红线评估（safety 含评估结论与原因，属个人健康数据一并导出）。
    """
    sessions = list_user_sessions(user_id, factory=factory)
    messages_by_session = _list_messages_by_session(user_id, factory=factory)
    return {
        "user": get_user(user_id, factory=factory),
        "profile_history": list_profile_history(user_id, factory=factory),
        "body_records": list_body_records(user_id, factory=factory),
        "plans": list_all_plans(user_id, factory),
        "workout_logs": list_workout_logs(user_id, factory=factory),
        "checkins": list_checkins(user_id, factory=factory),
        "sessions": sessions,
        "messages": [
            {"session_id": s["session_id"],
             "items": messages_by_session.get(s["session_id"], [])}
            for s in sessions],
        "memories": list_memory_entries(user_id, include_superseded=True,
                                        include_deleted=True, factory=factory),
        # R-M2-02：候选同属个人数据（含 declined 审计内容），数据可携带权覆盖
        "memory_candidates": list_memory_candidates(
            user_id, include_all_status=True, factory=factory),
        "safety_assessments": _list_safety_assessments(user_id, factory),
    }


# ---------------------------------------------------------------------------
# 2B/B2-7：令牌生命周期（refresh 轮换/重用检测/吊销；access jti 吊销）
# ---------------------------------------------------------------------------

def create_refresh_token(user_id: int, token_hash: str, expires_at: datetime,
                         user_agent: str | None = None,
                         factory: EngineFactory | None = None) -> int:
    # 长尾 UA（如无头浏览器，129+ 字符）曾使插入触发
    # StringDataRightTruncation（列 varchar(128)）导致登录 500——入库前
    # 按模型列宽截断（2026-11-19 ⑤ 批走查实证，staging 复现）。
    if user_agent is not None:
        col_len = RefreshToken.__table__.c.user_agent.type.length or 128
        if len(user_agent) > col_len:
            # R-UA-02：可观测性——只记长度，不记 UA 全文
            logger.debug("user_agent truncated to %d chars (was %d)",
                         col_len, len(user_agent))
        user_agent = user_agent[:col_len]
    with session_scope(factory=factory) as s:
        row = RefreshToken(user_id=user_id, token_hash=token_hash,
                           expires_at=expires_at, user_agent=user_agent)
        s.add(row)
        s.flush()
        return row.id


def get_refresh_token(token_hash: str,
                      factory: EngineFactory | None = None) -> dict | None:
    """按 hash 查 refresh 行（认证轮换流程用）。"""
    with session_scope(factory=factory) as s:
        r = s.execute(
            select(RefreshToken)
            .where(RefreshToken.token_hash == token_hash)).scalars().first()
        if r is None:
            return None
        return {"id": r.id, "user_id": r.user_id, "issued_at": r.issued_at,
                "expires_at": r.expires_at, "revoked_at": r.revoked_at,
                "replaced_by": r.replaced_by}


def revoke_refresh_token(token_hash: str, now: datetime | None = None,
                         factory: EngineFactory | None = None) -> bool:
    """吊销 refresh 行；返回是否有行被吊销。"""
    now = now or _utcnow()
    with session_scope(factory=factory) as s:
        r = s.execute(
            select(RefreshToken)
            .where(RefreshToken.token_hash == token_hash)).scalars().first()
        if r is None:
            return False
        if r.revoked_at is None:
            r.revoked_at = now
        return True


def revoke_all_user_refresh_tokens(user_id: int, now: datetime | None = None,
                                   factory: EngineFactory | None = None
                                   ) -> int:
    """重用检测触发时吊销该用户全部 refresh（令牌族失效，B2-7 item 1）。"""
    now = now or _utcnow()
    with session_scope(factory=factory) as s:
        rows = s.execute(
            select(RefreshToken)
            .where(RefreshToken.user_id == user_id,
                   RefreshToken.revoked_at.is_(None))).scalars().all()
        for r in rows:
            r.revoked_at = now
        return len(rows)


def rotate_refresh_token(old_hash: str, new_hash: str,
                         new_expires_at: datetime,
                         now: datetime | None = None,
                         factory: EngineFactory | None = None) -> int:
    """refresh 轮换：旧行标吊销并指向新行（留痕链），插入新行。

    返回新行 id；旧行已吊销抛 ConflictError（重用检测由调用方
    据 revoked_at + replaced_by 判定，见 api/security.py）。
    """
    now = now or _utcnow()
    with session_scope(factory=factory) as s:
        old = s.execute(
            select(RefreshToken)
            .where(RefreshToken.token_hash == old_hash)
            .with_for_update()).scalars().first()
        if old is None:
            raise DomainError("refresh 令牌不存在")
        if old.revoked_at is not None:
            raise ConflictError("refresh 令牌已吊销（可能为重放）")
        row = RefreshToken(user_id=old.user_id, token_hash=new_hash,
                           issued_at=now, expires_at=new_expires_at)
        s.add(row)
        s.flush()
        old.revoked_at = now
        old.replaced_by = row.id
        return row.id


def revoke_access_token(jti: str, expires_at: datetime,
                        factory: EngineFactory | None = None) -> None:
    """access 令牌吊销（jti 黑名单，B2-7 item 1）；幂等。

    R-2B-31：吊销事件顺带清扫已过期行——jti 黑名单只需覆盖令牌剩余
    有效期，过期行再无判定意义；随写路径清理，无需独立调度器。
    """
    with session_scope(factory=factory) as s:
        s.execute(delete(RevokedToken).where(RevokedToken.expires_at
                                             < _utcnow()))
        r = s.execute(
            select(RevokedToken).where(RevokedToken.jti == jti)
        ).scalars().first()
        if r is None:
            s.add(RevokedToken(jti=jti, expires_at=expires_at))


def purge_expired_revoked_tokens(now: datetime | None = None,
                                 factory: EngineFactory | None = None) -> int:
    """清扫 revoked_tokens 中 expires_at 已过期的行（R-2B-31）。

    返回删除行数；由 revoke_access_token 随事件触发，也可显式调用。
    """
    now = now or _utcnow()
    with session_scope(factory=factory) as s:
        result = s.execute(delete(RevokedToken).where(
            RevokedToken.expires_at < now))
        return result.rowcount or 0


def is_access_token_revoked(jti: str,
                            factory: EngineFactory | None = None) -> bool:
    with session_scope(factory=factory) as s:
        return s.execute(
            select(RevokedToken).where(RevokedToken.jti == jti)
        ).scalars().first() is not None


def create_password_reset(user_id: int, token_hash: str, expires_at: datetime,
                          factory: EngineFactory | None = None) -> int:
    with session_scope(factory=factory) as s:
        row = PasswordReset(user_id=user_id, token_hash=token_hash,
                            expires_at=expires_at)
        s.add(row)
        s.flush()
        return row.id


def consume_password_reset(token_hash: str, now: datetime | None = None,
                           factory: EngineFactory | None = None
                           ) -> int | None:
    """消费找回密码令牌：有效则标记 used_at 并返回 user_id，否则 None。"""
    now = now or _utcnow()
    with session_scope(factory=factory) as s:
        row = s.execute(
            select(PasswordReset)
            .where(PasswordReset.token_hash == token_hash)
            .with_for_update()).scalars().first()
        if row is None or row.used_at is not None or row.expires_at < now:
            return None
        row.used_at = now
        return row.user_id


# ---------------------------------------------------------------------------
# 上线门禁第 1 批（docs/上线门禁方案设计.md §5，G-02/G-06/G-11/G-19/G-28/G-31）
# 数据保留与维护任务（系统级按时间扫描，无 user_id——隔离审计白名单登记）
# ---------------------------------------------------------------------------

# 消息明细保留期（天）：会话闲置或关闭超过该期限 → 归档清理消息明细，
# 保留会话壳 + 最新归档窗口摘要（隐私政策随本变更升版，G-18）。
MESSAGE_RETENTION_DAYS = 180

# 归档分页大小（每页一个独立事务，G-28：缩短事务、失败重入续跑）
ARCHIVE_PAGE_SIZE = 500

# refresh 令牌行保留期（天）：过期/吊销后再保留该窗口供重用检测审计，
# 窗口外物理删除（G-11：replaced_by 链 ON DELETE SET NULL，删除顺序不敏感）
REFRESH_TOKEN_RETENTION_DAYS = 7

# password_resets 保留期（天）：至 expires_at 后再留 1 天，之后物理删除
PASSWORD_RESET_RETENTION_DAYS = 1


def purge_expired_password_resets(now: datetime | None = None,
                                  factory: EngineFactory | None = None
                                  ) -> int:
    """物理删除 expires_at 已过且超过 1 天宽限的找回密码令牌（§5.1）。

    返回删除行数；可反复安全调用（调度由部署侧负责，Z4）。
    """
    now = now or _utcnow()
    with session_scope(factory=factory) as s:
        result = s.execute(delete(PasswordReset).where(
            PasswordReset.expires_at
            < now - timedelta(days=PASSWORD_RESET_RETENTION_DAYS)))
        return result.rowcount or 0


def purge_expired_refresh_tokens(now: datetime | None = None,
                                 factory: EngineFactory | None = None
                                 ) -> int:
    """物理删除"过期/吊销后超 7 天保留窗口"的 refresh 令牌行（§5.1，G-11）。

    判定基准 = COALESCE(revoked_at, expires_at)（R-2C-04）：已吊销的按
    吊销时刻起算，未吊销的按过期时刻起算，两者取较早者 + 7 天窗口外
    物理删除——早期吊销的令牌不必等到原有效期结束再留 7 天。
    重用检测依赖 revoked_at 非空判定，该判定窗口由有效期 + 7 天覆盖；
    replaced_by 链已 ON DELETE SET NULL，链上旧行随删随断、无 FK 冲突。
    """
    now = now or _utcnow()
    with session_scope(factory=factory) as s:
        result = s.execute(delete(RefreshToken).where(
            func.coalesce(RefreshToken.revoked_at, RefreshToken.expires_at)
            < now - timedelta(days=REFRESH_TOKEN_RETENTION_DAYS)))
        return result.rowcount or 0


def _select_stale_session_ids(s, cutoff: datetime) -> list[int]:
    """归档候选：archived_at IS NULL 且满足关闭/闲置分支之一（G-19/G-31）。

    分支 1（已关闭超期）：closed_at IS NOT NULL AND closed_at < cutoff；
    分支 2（闲置）：COALESCE(max(messages.created_at), started_at) < cutoff
    （从未有消息的闲会话按 started_at 判定——可归档，不再"NULL 永不清理"）。
    活跃定义自洽：append_message 会同时清 closed_at/archived_at，
    "180 天内有消息"的会话两个分支都不会命中。
    """
    latest_msg = (select(func.max(Message.created_at))
                  .where(Message.session_id == ConversationSession.id)
                  .scalar_subquery())
    return list(s.execute(
        select(ConversationSession.id)
        .where(ConversationSession.archived_at.is_(None),
               or_(and_(ConversationSession.closed_at.is_not(None),
                        ConversationSession.closed_at < cutoff),
                   func.coalesce(latest_msg, ConversationSession.started_at)
                   < cutoff))
        .order_by(ConversationSession.id)).scalars().all())


def _build_archive_digest(page: list[Message]) -> str:
    """归档内容摘要（确定性）：角色分布 + 首/末条消息摘录——
    格式与 get_context 的 token 预算摘要同口径（G-19/G-24）。"""
    role_counts: dict[str, int] = {}
    for m in page:
        role_counts[m.role] = role_counts.get(m.role, 0) + 1
    first_excerpt = (page[0].content or "")[:40]
    last_excerpt = (page[-1].content or "")[:40]
    return (f"已归档清理 {len(page)} 条消息明细（角色分布 {role_counts}）。"
            f"首条摘录：{first_excerpt}……；末条摘录：{last_excerpt}……")


def _archive_session_messages(session_id: int, now: datetime,
                              factory: EngineFactory | None,
                              page_size: int = ARCHIVE_PAGE_SIZE
                              ) -> tuple[int, bool]:
    """归档单个会话的消息明细，逐页独立事务（G-28）+ 归档水位线（R-2C-01）。

    水位线：归档开始时锁定会话行并取当前最大消息 id（watermark），
    只删 `id <= watermark` 的消息——归档期间新来的消息（append_message
    已同时清零 archived_at/closed_at 重新激活）绝不进入删除页，也不会
    被收尾置位覆盖（G-31：活跃会话不得归档）。候选选出后到本事务前
    的窗口同样在此重新校验归档条件（R-2C-09）：行锁串行化并发
    append，条件不满足（新消息已激活会话）直接退出，本轮不删不置位。

    每页内先写摘要条目（内容摘要在前、清理说明在后）、再删该页消息，
    同页同事务原子；中途失败重跑时未处理页续跑、已处理页天然跳过
    （消息已删）。全部页处理完后置 archived_at = now（G-31 幂等标记）：
    收尾事务锁会话行并确认水位线之后无新消息才置位，否则保留
    archived_at = NULL 交下一周期。

    返回 (删除消息总数, 是否完成归档置位)。
    """
    cutoff = now - timedelta(days=MESSAGE_RETENTION_DAYS)
    # 1) 水位线事务：锁会话行（串行并发归档工作者）；重新校验归档
    #    条件（R-2C-09，与 _select_stale_session_ids 同口径）——候选
    #    选出后、本事务前的新消息已把会话重新激活，不得进入归档；
    #    通过则取最大消息 id 作水位线
    with session_scope(factory=factory) as s:
        sess = s.execute(
            select(ConversationSession)
            .where(ConversationSession.id == session_id)
            .with_for_update()).scalar_one_or_none()
        if sess is None or sess.archived_at is not None:
            return 0, False
        latest = s.execute(
            select(func.max(Message.created_at)).where(
                Message.session_id == session_id)).scalar()
        active_at = latest or sess.started_at
        stale = ((sess.closed_at is not None
                  and sess.closed_at < cutoff) or active_at < cutoff)
        if not stale:
            return 0, False
        watermark = s.execute(
            select(func.max(Message.id)).where(
                Message.session_id == session_id)).scalar()

    # 2) 逐页事务：只处理水位线之前（含）的消息
    deleted = 0
    if watermark is not None:
        while True:
            with session_scope(factory=factory) as s:
                page = s.execute(
                    select(Message)
                    .where(Message.session_id == session_id,
                           Message.id <= watermark)
                    .order_by(Message.id)
                    .limit(page_size)).scalars().all()
                if not page:
                    break  # 水位线前的消息已全部处理完毕
                digest = _build_archive_digest(page)
                note = (f"[归档 {now:%Y-%m-%d} UTC] 已清理"
                        f" {len(page)} 条消息明细")
                sess = s.get(ConversationSession, session_id)
                # 既有条目在前、新条目追加在后（G-19：内容摘要在前、
                # 清理说明在后）
                _write_summary_entries(sess, ([sess.summary]
                                              if sess.summary else [])
                                     + [digest, note])
                for m in page:
                    s.delete(m)
                deleted += len(page)

    # 3) 收尾事务：锁会话行，水位线之后无新消息才置 archived_at
    with session_scope(factory=factory) as s:
        sess = s.execute(
            select(ConversationSession)
            .where(ConversationSession.id == session_id)
            .with_for_update()).scalar_one()
        newer = select(func.count()).select_from(Message).where(
            Message.session_id == session_id)
        if watermark is not None:
            newer = newer.where(Message.id > watermark)
        if s.execute(newer).scalar() == 0:
            sess.archived_at = now
            return deleted, True
        return deleted, False


def archive_stale_sessions(now: datetime | None = None,
                           factory: EngineFactory | None = None,
                           page_size: int = ARCHIVE_PAGE_SIZE) -> dict:
    """归档到期会话（§5.2/G-19/G-28/G-31，Z4 调度挂接点）。

    归档条件：archived_at IS NULL 且（已关闭超 180 天 / 闲置超 180 天，
    口径见 _select_stale_session_ids）。动作：逐页生成确定性内容摘要 +
    清理说明追加进 summary，物理删除消息明细，完成后置 archived_at。
    幂等可重入：已归档会话不再被选中，重复调度零追加零计数；中途失败
    重跑只续未处理页。

    维护角色约束（G-05/R-2C-10）：入口执行前经 _assert_maintenance_role
    校验（与 run_maintenance 同一守卫，直接调 repository 也不出"归档完成
    但消息未删"的假成功；仅 PG 生效，SQLite 无 RLS 跳过）——非 owner 且
    无 BYPASSRLS 的角色 fail-loud 拒绝（MaintenanceRoleError）。
    返回 {"archived_sessions": N, "deleted_messages": M, "sessions": [...]}。
    """
    from maintenance.runner import _assert_maintenance_role
    now = now or _utcnow()
    cutoff = now - timedelta(days=MESSAGE_RETENTION_DAYS)
    with session_scope(factory=factory) as s:
        _assert_maintenance_role(s)
    with session_scope(factory=factory) as s:
        candidates = _select_stale_session_ids(s, cutoff)
    archived = 0
    deleted_messages = 0
    detail: list[dict] = []
    for sid in candidates:
        deleted, done = _archive_session_messages(sid, now, factory, page_size)
        deleted_messages += deleted
        if done:
            archived += 1
        detail.append({"session_id": sid, "deleted_messages": deleted,
                       "archived": done})
    return {"archived_sessions": archived,
            "deleted_messages": deleted_messages, "sessions": detail}


def purge_decided_memory_candidates(now: datetime | None = None,
                                    factory: EngineFactory | None = None
                                    ) -> int:
    """④ 评审 R-M2-08：已决记忆候选到期物理清除——与消息 180 天保留
    同口径；pending 候选永不清理（等用户决选，或随账号删除 FK 级联）。

    候选内容含健康信息，已决（accepted/declined）即完成其审计使命，
    超期删除与 §5.2 保留策略一致；accepted 候选的正式记忆条目不受
    影响（memory_entries 走墓碑/作废语义，不物理删除）。
    返回清除条数。
    """
    from maintenance.runner import _assert_maintenance_role
    now = now or _utcnow()
    cutoff = now - timedelta(days=MESSAGE_RETENTION_DAYS)
    with session_scope(factory=factory) as s:
        _assert_maintenance_role(s)
    with session_scope(factory=factory) as s:
        rows = s.execute(
            select(MemoryCandidate).where(
                MemoryCandidate.status.in_(("accepted", "declined")),
                MemoryCandidate.decided_at < cutoff)).scalars().all()
        n = len(rows)
        for r in rows:
            s.delete(r)
        return n
