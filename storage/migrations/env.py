"""Alembic 迁移环境（v1.3.2 方案 B1-9）。

- URL 一律取自环境变量 DATABASE_URL（经 storage.engine 的解析逻辑，含默认值）；
- target_metadata 指向 storage.models.Base，autogenerate 与 models.py 对齐；
- 迁移脚本与 models.py 双写时以迁移脚本为准（models 供新库 create_all 测试用）。
"""

from __future__ import annotations

import os
import sys
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

# 允许从项目根目录以外的 cwd 运行 alembic -c storage/migrations/alembic.ini
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from storage.engine import get_database_url  # noqa: E402
from storage.models import Base  # noqa: E402

config = context.config

# 日志配置来自 alembic.ini。disable_existing_loggers=False：
# 迁移不应关闭进程内已存在的应用 logger（否则同进程测试/服务的
# 后续 warning 被静默吞掉；ALEMBIC 的 fileConfig 默认 True 会如此）。
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# ConfigParser 会对值做 % 插值：DATABASE_URL 中百分号编码的密码（如 %40）
# 必须先转义为 %%，否则 set_main_option 直接抛 ValueError（R-1A-03）。
config.set_main_option("sqlalchemy.url",
                       get_database_url().replace("%", "%%"))

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """离线模式：只生成 SQL，不连接数据库。"""
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """在线模式：连接数据库执行迁移。"""
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
