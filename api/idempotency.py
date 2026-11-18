"""幂等键助手（B2-7 item 3；① 记忆写入批从 plans.py 上提为公共模块）。

- 键来源：请求体 idempotency_key 或 Idempotency-Key 头（调用方约定）；
- 命名空间（R-M1-01）：缓存键 = (namespace, user_id, key)——不同路由
  的同名 key 互不命中，避免跨端点串响应；
- 串行化（R-M1-02）：idempotency_run 对同键请求按 per-key 锁串行
  执行 check → 业务 → store，并发同键重试只落一条（不同 key 之间
  无串扰）；无键请求直接执行业务；
- 键长度（R-M1-04）：key 超 64 字符响亮拒绝（DomainError），防超长
  header 刷内存；body 键的 64 上限由 pydantic 兜住，这里统一收口；
- 容量（R-M1-04）：缓存超上限先清过期项，仍超按最久未用淘汰（LRU，
  时间戳在命中时刷新）；
- 进程内缓存（单进程 MVP；多进程须换共享存储，接口不变）；
- 同键不同体为客户端误用，抛 409 ConflictError（R-2B-31，不静默
  当新请求执行）。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable

from storage.errors import ConflictError, DomainError

_idem_lock = threading.Lock()
_idem_cache: dict[tuple[str, int, str], tuple[float, str, dict]] = {}
_idem_key_locks: dict[tuple[str, int, str], threading.Lock] = {}
_IDEM_TTL_SECONDS = 24 * 3600
_IDEM_KEY_MAX_LENGTH = 64
_CACHE_MAX_ENTRIES = 5000


def body_fingerprint(payload: dict) -> str:
    """请求体指纹：sha256(canonical JSON) 前 16 位（键排序 + 中文不转义）。"""
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True,
                   ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def _validate_key(key: str) -> None:
    if len(key) > _IDEM_KEY_MAX_LENGTH:
        raise DomainError(
            f"幂等键超长（>{_IDEM_KEY_MAX_LENGTH} 字符），请更换短键")


def idempotency_replay(namespace: str, user_id: int, key: str | None,
                       ) -> tuple[str, dict] | None:
    """命中幂等缓存返回 (请求体指纹, 已存响应)（并刷新 LRU 时间戳）；
    未命中返回 None。"""
    if not key:
        return None
    cache_key = (namespace, user_id, key)
    with _idem_lock:
        hit = _idem_cache.get(cache_key)
        if hit is None:
            return None
        if time.monotonic() - hit[0] >= _IDEM_TTL_SECONDS:
            _idem_cache.pop(cache_key, None)
            return None
        _idem_cache[cache_key] = (time.monotonic(), hit[1], hit[2])
        return hit[1], dict(hit[2])


def _sweep_expired_and_lru() -> None:
    """超容量清理（调用方须已持 _idem_lock）：先清过期项，仍超按
    最久未用（时间戳最小）淘汰。"""
    now = time.monotonic()
    for k in [k for k, v in _idem_cache.items()
              if now - v[0] > _IDEM_TTL_SECONDS]:
        _idem_cache.pop(k, None)
    overflow = len(_idem_cache) - _CACHE_MAX_ENTRIES
    if overflow > 0:
        victims = sorted(_idem_cache.items(),
                         key=lambda kv: kv[1][0])[:overflow]
        for k, _ in victims:
            _idem_cache.pop(k, None)


def idempotency_store(namespace: str, user_id: int, key: str | None,
                      fingerprint: str, response: dict) -> None:
    if not key:
        return
    _validate_key(key)
    with _idem_lock:
        _idem_cache[(namespace, user_id, key)] = (
            time.monotonic(), fingerprint, dict(response))
        if len(_idem_cache) > _CACHE_MAX_ENTRIES:
            _sweep_expired_and_lru()


def idempotency_check(namespace: str, user_id: int, key: str | None,
                      fingerprint: str) -> dict | None:
    """命中且指纹一致返回已存响应（调用方标 replay）；命中但指纹不
    一致抛 409；未命中返回 None。"""
    replay = idempotency_replay(namespace, user_id, key)
    if replay is None:
        return None
    stored_fp, response = replay
    if stored_fp != fingerprint:
        # R-2B-31：同键不同体 = 客户端误用，响亮拒绝（防串响应/误重放）
        raise ConflictError("幂等键与请求体不匹配：同键不同体的重放被拒绝")
    return response


def idempotency_run(namespace: str, user_id: int, key: str | None,
                    fingerprint: str,
                    business: Callable[[], dict]) -> dict:
    """串行化组合入口（R-M1-02）：同键请求按 per-key 锁串行执行
    check → business → store。

    - 无键：直接执行业务（不重试安全承诺，由调用方语义决定）；
    - 命中同指纹：回放已存响应（调用方标注 idempotent_replay）；
    - 命中异指纹：409；
    - 未命中：执行业务并落缓存。业务抛错不落缓存、释放锁；极端
      并发下失败请求双方各执行一次业务属可接受窗口（见
      repository.find_active_memory_by_content 的无唯一约束说明）。
    """
    if not key:
        return business()
    _validate_key(key)
    cache_key = (namespace, user_id, key)
    with _idem_lock:
        key_lock = _idem_key_locks.setdefault(cache_key, threading.Lock())
    with key_lock:
        try:
            replay = idempotency_check(namespace, user_id, key, fingerprint)
            if replay is not None:
                replay["idempotent_replay"] = True
                return replay
            response = business()
            idempotency_store(namespace, user_id, key, fingerprint, response)
            return response
        finally:
            # 业务完成（成功或失败）即释放 per-key 锁；等待方持有旧锁
            # 引用仍能正确串行，后到者新建锁时缓存已有结果。
            with _idem_lock:
                if _idem_key_locks.get(cache_key) is key_lock:
                    _idem_key_locks.pop(cache_key, None)
