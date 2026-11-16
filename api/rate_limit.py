"""进程内滑动窗口限流（2B/B2-7 item 6，MVP 单进程实现）。

按 (key) 计数窗口内请求数，超限抛 RateLimited（映射 429）。
多进程部署时须替换为共享存储实现（Redis 等），接口保持不变；
key 由调用方给出（认证端点按 username+IP，业务端点按 user_id）。
"""

from __future__ import annotations

import threading
import time


class RateLimited(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__(f"限流：请 {retry_after} 秒后重试")
        self.retry_after = retry_after


class SlidingWindowLimiter:
    def __init__(self, max_requests: int, window_seconds: int) -> None:
        self._max = max_requests
        self._window = window_seconds
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}

    def check(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._hits.get(key, [])
                    if now - t < self._window]
            if len(hits) >= self._max:
                retry = int(self._window - (now - hits[0])) + 1
                self._hits[key] = hits
                raise RateLimited(retry)
            hits.append(now)
            self._hits[key] = hits
            # 顺手清理久未活动的 key，防内存膨胀
            if len(self._hits) > 10000:
                for k in [k for k, v in self._hits.items() if not v
                          or now - v[-1] > self._window * 2]:
                    self._hits.pop(k, None)
