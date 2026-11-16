"""测试支持工具（R-1A-05：reset_engine 从生产模块移出，仅供测试使用）。

生产代码不得 import 本模块；测试基类用它隔离 DATABASE_URL 缓存副作用。
"""

from datetime import datetime, timedelta, timezone

from storage import engine as _engine
from storage.engine import session_scope
from storage.models import User


def reset_engine() -> None:
    """销毁全部缓存工厂，强制下次 get_factory 重建。"""
    with _engine._factories_lock:
        for f in _engine._factories.values():
            f.dispose()
        _engine._factories.clear()


def create_backdated_user(username: str, days_ago: int,
                          factory: _engine.EngineFactory | None = None) -> int:
    """创建"N 天前注册"的用户（2A/D11 测试需要：历史日期须晚于创建日）。

    不经 repository.create_user（其 created_at 固定为 now），仅测试使用。
    """
    created_at = (datetime.now(timezone.utc).replace(tzinfo=None)
                  - timedelta(days=days_ago))
    with session_scope(factory=factory) as s:
        user = User(username=username, password_hash="hash_" + username,
                    created_at=created_at)
        s.add(user)
        s.flush()
        return user.id
