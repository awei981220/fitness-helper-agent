"""维护任务编排（上线门禁 §5.3：可分批/可重入/可观测，G-06/G-21）。

每项任务独立事务、独立结果；PG 侧每项任务以 pg_try_advisory_xact_lock
做事务级互斥（随任务事务自动释放，异常不泄漏锁），SQLite 侧以运行
目录文件锁做整轮互斥（非阻塞获取，失败即抛 MaintenanceLockError）。
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, select

from storage import repository as repo
from storage.engine import EngineFactory, session_scope
from memory.consolidation import consolidate_memories
from maintenance.embeddings import backfill_memory_embeddings

# 任务清单（顺序即执行顺序）：账号硬删 → 三类令牌清扫 → 会话归档
# → 已决候选清除；⑥-5 情景记忆巩固在 TASKS 之后固定追加，⑥-4 向量
# 回填仅在注入嵌入器时再追加。全部为系统级按时间/按用户扫描函数
# （隔离审计白名单登记，无 user_id）；运行期经 getattr(repo, name)
# 解析，便于测试注入故障与动态替换。
TASKS: tuple[str, ...] = (
    "purge_due_deletions",
    "purge_expired_password_resets",
    "purge_expired_refresh_tokens",
    "purge_expired_revoked_tokens",
    "archive_stale_sessions",
    # R-M2-08：已决记忆候选到期物理清除（180 天口径，pending 不清）
    "purge_decided_memory_candidates",
)

LOCK_FILE_NAME = ".fitness_maintenance.lock"

# ⑥-5/存储 §13：首次上线回填最近 N 个完整 ISO 周的周报（幂等，
# 之后每日调度只补新完成的周）。
CONSOLIDATION_WEEKS_BACKFILL = 4

# PG 全局互斥锁 key（G-26/R-3A-02）：备份、滚动清理、维护整轮在 PG 上
# 共用同一把会话级 advisory 锁（SQLite 侧对应物为运行目录文件锁）。
# 会话级而非 xact 级：备份持锁跨 subprocess（pg_dump），整轮持有。
PG_GLOBAL_LOCK_KEY = "fitness.global_maintenance"


class MaintenanceLockError(RuntimeError):
    """维护任务重入互斥冲突（上一轮仍在跑）或锁获取失败。"""


class MaintenanceRoleError(RuntimeError):
    """维护角色不合规（G-05）：PG 下当前角色非表 owner 且无 BYPASSRLS——

    继续执行会被 messages 的 RLS 策略静默降权（零可见 ≠ 报错，会产生
    "归档完成但消息未删"的假成功），故 fail-loud 拒绝整轮任务。"""


def _assert_maintenance_role(session) -> None:
    """G-05 守卫（仅 PG，SQLite 无 RLS 跳过）：当前角色须为 messages 表
    owner 或 BYPASSRLS/superuser，否则抛 MaintenanceRoleError。"""
    if session.bind.dialect.name != "postgresql":
        return
    from sqlalchemy import text
    ok = session.execute(text(
        "SELECT (SELECT rolsuper OR rolbypassrls FROM pg_roles"
        " WHERE rolname = current_user)"
        " OR pg_has_role(current_user,"
        " (SELECT tableowner FROM pg_tables"
        " WHERE schemaname = current_schema()"
        " AND tablename = 'messages'), 'MEMBER')")).scalar()
    if not ok:
        raise MaintenanceRoleError(
            "当前数据库角色非 messages 表 owner 且无 BYPASSRLS，不符合"
            "维护专用角色要求（G-05）：经应用角色执行会被 RLS 静默降权。"
            "请改用 BACKUP_DB_URL 专用维护角色运行")


@dataclass
class TaskResult:
    """单项任务结果（G-06：独立返回值、结构化汇总）。"""

    name: str
    status: str  # "ok" | "error" | "lock_conflict"
    rows: int = 0
    detail: dict = field(default_factory=dict)
    error: str | None = None


@dataclass
class MaintenanceReport:
    """整轮维护汇总；exit_code 按 §5.3 契约（0 全成 / 1 有失败 / 2 锁冲突）。"""

    tasks: list[TaskResult]

    @property
    def exit_code(self) -> int:
        if any(t.status == "error" for t in self.tasks):
            return 1
        if any(t.status == "lock_conflict" for t in self.tasks):
            return 2
        return 0

    def to_dict(self) -> dict:
        return {"exit_code": self.exit_code,
                "tasks": [t.__dict__ for t in self.tasks]}


@contextmanager
def pg_global_lock(session, key: str = PG_GLOBAL_LOCK_KEY):
    """PG 全局互斥锁（G-26/R-3A-02：备份/清理/维护整轮共用）。

    会话级 advisory 锁（非 xact 级）：持锁跨多条事务/subprocess，
    finally 显式释放，异常不泄漏。获取失败抛 MaintenanceLockError。
    """
    got = session.execute(select(
        func.pg_try_advisory_lock(func.hashtext(key)))).scalar()
    if not got:
        raise MaintenanceLockError(
            f"PG 全局维护锁被占用（key={key}，另一备份/清理/维护"
            "仍在跑）")
    try:
        yield
    finally:
        try:
            session.execute(select(
                func.pg_advisory_unlock(func.hashtext(key))))
        except Exception:
            pass  # 释放失败不再掩盖原始异常


@contextmanager
def maintenance_file_lock(path: str | None = None):
    """公开整轮文件锁入口（G-26：备份/清理与维护互斥，同 §5.3 锁）。

    缺省取运行目录 LOCK_FILE_NAME；获取失败抛 MaintenanceLockError。
    """
    with _sqlite_file_lock(path or os.path.join(os.getcwd(),
                                                LOCK_FILE_NAME)):
        yield


def assert_maintenance_role(session) -> None:
    """公开维护角色守卫（G-05）：备份链路复用同一判定。"""
    _assert_maintenance_role(session)


@contextmanager
def _sqlite_file_lock(path: str):
    """SQLite 整轮文件锁（非阻塞；G-21：锁文件在数据目录外的运行目录）。

    与 PG advisory 锁语义对齐：获取失败即抛 MaintenanceLockError，
    调用方整体退出；释放（含异常路径）在 finally 完成，不泄漏。
    """
    if os.name == "nt":  # Windows：msvcrt.locking
        import msvcrt

        fd = os.open(path, os.O_CREAT | os.O_RDWR)
        try:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise MaintenanceLockError(
                    f"维护任务锁被占用（上一轮仍在跑？）: {path}") from exc
            yield
        finally:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass  # 释放失败不再掩盖原始异常
            os.close(fd)
    else:  # POSIX：fcntl.flock
        import fcntl

        fd = os.open(path, os.O_CREAT | os.O_RDWR)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise MaintenanceLockError(
                    f"维护任务锁被占用（上一轮仍在跑？）: {path}") from exc
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)


def _try_pg_task_lock(session, key: str) -> bool:
    """PG 事务级 advisory 锁（G-21）：随本事务自动释放，异常不泄漏。"""
    return bool(session.execute(
        select(func.pg_try_advisory_xact_lock(func.hashtext(key)))
    ).scalar())


def _run_one(name: str, fn, now: datetime | None,
             factory: EngineFactory | None) -> TaskResult:
    """单项任务：先取 PG 事务级锁（SQLite 无此分支，整轮文件锁已兜底），
    再执行——锁与任务同在外层事务窗口内，锁覆盖任务全程。"""
    with session_scope(factory=factory) as s:
        if s.bind.dialect.name == "postgresql":
            if not _try_pg_task_lock(s, name):
                return TaskResult(name=name, status="lock_conflict",
                                  error="advisory 锁被占用，上一轮仍在跑")
        result = fn(now=now, factory=factory)
    if isinstance(result, dict):  # archive_stale_sessions 等结构化结果
        return TaskResult(name=name, status="ok",
                          rows=int(result.get(
                              "rows", result.get("deleted_messages", 0))),
                          detail=result)
    return TaskResult(name=name, status="ok", rows=int(result))


def run_maintenance(now: datetime | None = None,
                    factory: EngineFactory | None = None,
                    url: str | None = None,
                    embedder=None) -> MaintenanceReport:
    """执行全部维护任务（Z4 调度挂接点；每项独立事务、失败互不影响）。

    - PG：每项任务独立事务 + pg_try_advisory_xact_lock 事务级互斥；
    - SQLite：整轮非阻塞文件锁（运行目录），冲突抛 MaintenanceLockError
      由 CLI 映射 exit code 2；
    - 任务顺序：TASKS（保留策略）→ ⑥-5 情景记忆巩固（固定）→
      ⑥-4 向量回填（仅注入 embedder 时追加）；
    - 连接来源（G-05/R-2C-03）：显式 factory 优先；否则 url 参数；
      否则环境变量 BACKUP_DB_URL（维护专用角色连接串，owner 或
      BYPASSRLS）——以独立 EngineFactory 实例连接，不进全局工厂缓存，
      避免与应用角色引擎混用；三者皆无则回退默认 DATABASE_URL；
    - now 缺省取库内统一时间基准（各 repository 函数内部缺省），
      测试可显式注入。

    维护角色约束（G-05）：运行期经 _assert_maintenance_role 校验
    （owner/BYPASSRLS），不合规 fail-loud 拒绝整轮。
    """
    from storage.engine import get_factory

    if factory is not None:
        f = factory
    else:
        maintenance_url = url or os.environ.get("BACKUP_DB_URL")
        f = (EngineFactory(maintenance_url) if maintenance_url
             else get_factory())
    # G-05 守卫：PG 下先校验维护角色合规（fail-loud，拒绝静默降权）
    with session_scope(factory=f) as s:
        _assert_maintenance_role(s)
    results: list[TaskResult] = []

    def _run_all() -> None:
        for name in TASKS:
            try:
                results.append(_run_one(name, getattr(repo, name), now, f))
            except Exception as exc:  # 失败一项不影响其余（G-06）
                results.append(TaskResult(name=name, status="error",
                                          error=str(exc)))
        # ⑥-5：情景记忆巩固每日执行（无嵌入部署同样需要周报）。
        # 放在向量回填之前——本轮回填可顺带覆盖新生成的周报。
        try:
            results.append(_run_one(
                "consolidate_memories",
                lambda **kwargs: consolidate_memories(
                    weeks_backfill=CONSOLIDATION_WEEKS_BACKFILL, **kwargs),
                now, f))
        except Exception as exc:  # noqa: BLE001
            results.append(TaskResult(name="consolidate_memories",
                                      status="error", error=str(exc)))
        # ⑥-4：仅配置嵌入器时追加向量回填任务（未配置时保持既有
        # 无嵌入部署契约，避免维护退出码被"未配置"污染）。
        if embedder is not None:
            try:
                results.append(_run_one(
                    "backfill_memory_embeddings",
                    lambda **kwargs: backfill_memory_embeddings(
                        embedder=embedder, **kwargs),
                    now, f))
            except Exception as exc:  # noqa: BLE001
                results.append(TaskResult(
                    name="backfill_memory_embeddings", status="error",
                    error=str(exc)))

    if f.engine.dialect.name == "postgresql":
        # G-26/R-3A-02：PG 整轮持全局会话锁（与备份/清理互斥，同一把
        # key）；任务级 xct advisory 锁保留（G-21 任务重入语义不变）
        lock_session = f.sessionmaker()
        try:
            with pg_global_lock(lock_session):
                _run_all()
        finally:
            lock_session.close()
    else:
        with _sqlite_file_lock(os.path.join(os.getcwd(), LOCK_FILE_NAME)):
            _run_all()
    return MaintenanceReport(results)
