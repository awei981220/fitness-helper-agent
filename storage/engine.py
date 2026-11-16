"""storage/engine.py —— 引擎工厂、连接池、事务管理（双引擎）

- 引擎由 DATABASE_URL 决定（sqlite:///... 或 postgresql+psycopg://...），业务代码零感知；
- SQLite：WAL（读写并发）+ 外键约束 + busy_timeout=5000（多进程等锁而非立刻报错）；
- PostgreSQL：连接池默认小起步（生产按负载调）；
- EngineFactory 按 URL 缓存（加锁防首次并发竞态），不同 URL 互不串库（B1-8）；
- session_scope 短事务上下文：with 块即事务边界，异常自动回滚；
  支持显式传入 factory（测试/FastAPI 依赖注入），否则用默认工厂。

本文件不 import langchain 等任何框架。
"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager

from dotenv import load_dotenv
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from storage.models import Base

DEFAULT_SQLITE_URL = "sqlite:///./data/fitness.db"


def get_database_url() -> str:
    """读取 DATABASE_URL；未配置时回退到开发默认（./data/fitness.db）。

    B1-6：`APP_ENV=production` 且无 DATABASE_URL → 启动即抛错并列出缺失项，
    禁止生产环境静默落到开发默认库。
    """
    load_dotenv()
    url = os.getenv("DATABASE_URL")
    if url:
        return url
    if os.getenv("APP_ENV", "").strip().lower() == "production":
        raise RuntimeError(
            "生产环境启动失败，缺少必需配置：DATABASE_URL"
            "（PostgreSQL 连接串，如 postgresql+psycopg://user:pass@host/db）；"
            "请配置环境变量或 .env 后重试")
    return DEFAULT_SQLITE_URL


def _ensure_sqlite_parent_dir(url: str) -> None:
    """文件型 SQLite 自动创建数据目录（B1-6）；`:memory:` 与 Postgres 跳过。

    SQLite URI 模式（R-1C-04）：`sqlite:///file:xxx?...&uri=true` 不受本工厂
    支持。SQLAlchemy 方言层对带 uri=true 的 URL 确会传 uri=True（URI 有效），
    但 EngineFactory 为文件库配置的 pool_size/max_overflow 与方言为 memory
    URI 选择的 SingletonThreadPool 冲突，实测 create_engine 抛 TypeError
    （无效参数 max_overflow）；相对路径时本函数是 no-op（dirname 为当前目录）。
    """
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite":
        return
    if parsed.database is None or parsed.database == ":memory:":
        return
    directory = os.path.dirname(os.path.abspath(parsed.database))
    if directory:  # 纯文件名（cwd 内）无需建目录
        os.makedirs(directory, exist_ok=True)


def _apply_sqlite_pragmas(engine: Engine) -> None:
    """SQLite 专用：WAL 模式 + 外键约束 + busy_timeout（B1-9/V12）。"""
    if not engine.url.get_backend_name() == "sqlite":
        return

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()


class EngineFactory:
    """一个数据库 URL 对应一个引擎 + sessionmaker（B1-8：替代可变全局单例）。

    生产（FastAPI）与测试均可显式实例化并注入 session_scope(factory=...)；
    模块级 get_factory(url) 提供按 URL 缓存的默认工厂，兼容 repository 直调。
    """

    def __init__(self, url: str | None = None) -> None:
        self.url = url or get_database_url()
        kwargs: dict = {"pool_pre_ping": True}
        if self.url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False}
            if self._is_memory_sqlite():
                # 内存库（R-1A-02）：SingletonThreadPool 不接受 pool_size/max_overflow，
                # 用 StaticPool 保证跨连接共享同一块内存数据
                kwargs["poolclass"] = StaticPool
            else:
                # 文件库：单写者模型，连接池保持小而确定
                kwargs["pool_size"] = 1
                kwargs["max_overflow"] = 0
        else:
            # PostgreSQL：生产起步配置
            kwargs["pool_size"] = 5
            kwargs["max_overflow"] = 5
        self.engine: Engine = create_engine(self.url, **kwargs)
        _apply_sqlite_pragmas(self.engine)
        self.sessionmaker = sessionmaker(bind=self.engine, expire_on_commit=False)

    def dispose(self) -> None:
        self.engine.dispose()

    def is_file_sqlite(self) -> bool:
        """是否为文件型 SQLite（区别于 :memory: 与 Postgres）。"""
        url = make_url(self.url)
        return (
            url.get_backend_name() == "sqlite"
            and url.database is not None
            and url.database != ":memory:"
        )

    def _is_memory_sqlite(self) -> bool:
        """是否为内存型 SQLite（sqlite:// 或 :memory:，R-1A-02/B1-6）。"""
        url = make_url(self.url)
        return (
            url.get_backend_name() == "sqlite"
            and (url.database is None or url.database == ":memory:")
        )


# ---------------------------------------------------------------------------
# 默认工厂缓存（按 URL）+ 首次构建锁
# ---------------------------------------------------------------------------

_factories: dict[str, EngineFactory] = {}
_factories_lock = threading.Lock()


def get_factory(url: str | None = None) -> EngineFactory:
    """返回该 URL 的工厂（缓存）；不同 URL 各持独立引擎，互不串库。"""
    url = url or get_database_url()
    with _factories_lock:
        if url not in _factories:
            _factories[url] = EngineFactory(url)
        return _factories[url]


def get_engine(url: str | None = None) -> Engine:
    """兼容旧接口：返回该 URL 的引擎。"""
    return get_factory(url).engine


def init_db(url: str | None = None) -> Engine:
    """建表（MVP 用 create_all；Alembic 基线建立后逐步退出）。

    B1-6：文件型 SQLite 先自动创建数据目录（fresh clone 即可直接启动）。
    """
    url = url or get_database_url()
    _ensure_sqlite_parent_dir(url)
    engine = get_engine(url)
    Base.metadata.create_all(engine)
    return engine


# ---------------------------------------------------------------------------
# 每请求 RLS 注入（2B/R-2A-08）：API 层统一钩子
# ---------------------------------------------------------------------------

import contextvars

# 请求级 RLS 用户上下文：API 依赖在请求边界 set/reset，session_scope
# 建连时自动注入 set_config（仅 PostgreSQL 生效，SQLite no-op）。
# contextvars 在 asyncio.to_thread / create_task 间正确传播，
# 仓储层全程无感知（仍只传 factory）。
_rls_user_var: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "app_rls_user", default=None)


def rls_request_context(user_id: int) -> contextvars.Token:
    """进入请求级 RLS 上下文；返回的 token 交由 reset_rls_request 复位。"""
    return _rls_user_var.set(int(user_id))


def reset_rls_request(token: contextvars.Token) -> None:
    _rls_user_var.reset(token)


@contextmanager
def session_scope(url: str | None = None, factory: EngineFactory | None = None) -> Session:
    """短事务上下文：进入即开事务，退出提交；任何异常自动回滚。

    使用约束：单个 with 块只做紧凑的一组写操作，禁止长事务。
    优先使用显式 factory（测试/依赖注入）；否则按 url 取默认工厂。

    2B/R-2A-08：请求级 RLS 上下文生效时（API 每请求钩子设置），
    建连即注入 app.user_id——应用角色（非 owner、无 BYPASSRLS）下
    所有经本上下文创建的事务自动满足 messages 策略，fail-closed
    语义不变（未设置仍拒绝）。
    """
    f = factory or get_factory(url)
    session = f.sessionmaker()
    rls_user = _rls_user_var.get()
    if rls_user is not None:
        set_rls_context(session, rls_user)  # PG 生效；SQLite no-op
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def set_rls_context(session: Session, user_id: int) -> None:
    """2A/B2-2（R-2A-08）：注入 RLS 隔离键 `app.user_id`（仅 PostgreSQL）。

    应用角色（非 owner、无 BYPASSRLS）访问 messages 时，须在每个事务内
    调用本函数，否则策略 fail-closed（不可见/拒绝写）。SQLite 无 RLS，
    为 no-op（双引擎同码路径）。生产部署约束（整改方案 B2-2）：
    DATABASE_URL 须使用非超级用户的应用角色，否则策略被 BYPASSRLS 绕过。

    每请求钩子（FastAPI 依赖注入统一调用）属 2B API 层职责；本函数为
    storage 层提供的唯一注入入口，测试（tests/test_postgres.py::TestPgRLS）
    经真实应用角色连接验证其行为。
    """
    bind = getattr(session, "bind", None)
    dialect = getattr(session, "dialect", None) or getattr(bind, "dialect", None)
    if dialect is None or dialect.name != "postgresql":
        return
    session.execute(text("SELECT set_config('app.user_id', :uid, true)"),
                    {"uid": str(int(user_id))})
