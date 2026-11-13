"""测试支持工具（R-1A-05：reset_engine 从生产模块移出，仅供测试使用）。

生产代码不得 import 本模块；测试基类用它隔离 DATABASE_URL 缓存副作用。
"""

from storage import engine as _engine


def reset_engine() -> None:
    """销毁全部缓存工厂，强制下次 get_factory 重建。"""
    with _engine._factories_lock:
        for f in _engine._factories.values():
            f.dispose()
        _engine._factories.clear()
