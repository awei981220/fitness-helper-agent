"""storage/errors.py —— 统一领域异常层级（B1-2）。

约定：
- DomainError：所有领域异常基类；
- NotFoundError：资源不存在或无权视为不存在（统一语义，防资源枚举）；
- PermissionDeniedError：资源存在但归属他人（同时是内置 PermissionError 子类，
  兼容既有 `except PermissionError` 调用方与测试）；
- ConflictError：并发冲突（乐观锁、重复作废、唯一 current/active 竞争等）。
"""

from __future__ import annotations


class DomainError(Exception):
    """领域异常基类。"""


class NotFoundError(DomainError):
    """资源不存在（含"存在但无权查看"，对外统一 404 语义）。"""


class PermissionDeniedError(DomainError, PermissionError):
    """资源存在但跨用户访问/引用被拒绝。"""


class ConflictError(DomainError):
    """并发冲突：乐观锁版本不符、重复作废、唯一索引竞争等。"""
