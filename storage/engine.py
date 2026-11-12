"""
storage/engine.py —— 引擎创建、连接池、事务管理（双引擎）

- 引擎由 DATABASE_URL 决定（sqlite:///... 或 postgresql+psycopg://...），业务代码零感知；
- SQLite：启动时开启 WAL（读写并发）与外键约束；
- PostgreSQL：连接池默认小起步（生产按负载调）；
- 提供 session_scope 上下文管理器：保证短事务（with 块即事务边界，异常自动回滚）。

本文件不 import langchain 等任何框架。
"""

from __future__ import annotations

import os
from contextlib import contextmanager

from dotenv import load_dotenv
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from storage.models import Base

DEFAULT_SQLITE_URL = "sqlite:///./data/fitness.db"

_engine: Engine | None = None
_SessionLocal: sessionmaker | None = None


def get_database_url() -> str:
    """读取 DATABASE_URL；未配置时回退到开发默认（./data/fitness.db）。"""
    load_dotenv()
    return os.getenv("DATABASE_URL", DEFAULT_SQLITE_URL)


def _apply_sqlite_pragmas(engine: Engine) -> None:
    """SQLite 专用：WAL 模式（读写并发）+ 外键约束。"""
    if not engine.url.get_backend_name() == "sqlite":
        return

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def get_engine(url: str | None = None) -> Engine:
    """创建（或返回单例）引擎。"""
    global _engine, _SessionLocal
    if _engine is not None:
        return _engine

    url = url or get_database_url()
    kwargs: dict = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        # SQLite：单写者模型，连接池保持小而确定
        kwargs["pool_size"] = 1
        kwargs["max_overflow"] = 0
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        # PostgreSQL：生产起步配置
        kwargs["pool_size"] = 5
        kwargs["max_overflow"] = 5

    _engine = create_engine(url, **kwargs)
    _apply_sqlite_pragmas(_engine)
    _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


def init_db(url: str | None = None) -> Engine:
    """建表（MVP 用 create_all；阶段 4 引入 Alembic 后此方法逐步退出）。"""
    engine = get_engine(url)
    Base.metadata.create_all(engine)
    return engine


@contextmanager
def session_scope(url: str | None = None) -> Session:
    """短事务上下文：进入即开事务，退出提交；任何异常自动回滚。

    使用约束：单个 with 块只做紧凑的一组写操作，禁止长事务。
    """
    engine = get_engine(url)
    session = Session(bind=engine) if _SessionLocal is None else _SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def reset_engine() -> None:
    """测试专用：销毁单例引擎，强制下次 get_engine 重建。"""
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionLocal = None
