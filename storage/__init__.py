"""
storage/ —— 多用户数据存储模块（框架无关，不 import langchain）

模块内容（按阶段 1 实施计划逐步填充）：
- models.py      数据模型（1B）
- engine.py      引擎/连接池/事务（1B）
- repository.py  数据访问层，强制 user_id（1C）
- migrations/    Alembic 迁移（阶段 4 引入，MVP 用 create_all）

设计约束见 docs/存储与记忆模块设计文档.md。
"""

__version__ = "0.1.0"
