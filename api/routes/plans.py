"""计划路由（2B/B2-7 资源集：plan）。

- POST /plans：写入口统一过 agent.plan_builder.validate_plan_for_write
  （R-2A-10 形状 + 目录校验 / R-2A-14 slot 唯一）；
- 幂等键（B2-7 item 3）：Idempotency-Key 头或请求体键，命中进程内
  缓存直接回放首次响应（单进程 MVP；多进程须换共享存储，接口不变）；
  同键不同体重放抛 409（R-2B-31），不再静默当新请求执行。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time

from fastapi import APIRouter, Depends, Request

from agent.plan_builder import validate_plan_for_write
from agent.safety import assert_can_generate_plan
from storage import repository as repo
from storage.engine import EngineFactory
from storage.errors import ConflictError

from api.deps import get_factory, rate_limit, rls_context
from api.schemas import PlanCreateRequest

router = APIRouter(prefix="/plans", tags=["plans"])

_idem_lock = threading.Lock()
# R-2B-31：缓存键 = (user_id, key)，值含请求体指纹——同键同体重放首次
# 响应；同键不同体为客户端误用，抛 409（不再静默当新请求执行）。
_idem_cache: dict[tuple[int, str], tuple[float, str, dict]] = {}
_IDEM_TTL_SECONDS = 24 * 3600


def _idempotency_replay(user_id: int, key: str | None,
                        fingerprint: str) -> tuple[str, dict] | None:
    """命中幂等缓存返回 (请求体指纹, 已存响应)（并刷新 TTL）；未命中返回 None。"""
    if not key:
        return None
    cache_key = (user_id, key)
    with _idem_lock:
        hit = _idem_cache.get(cache_key)
        if hit is None:
            return None
        if time.monotonic() - hit[0] >= _IDEM_TTL_SECONDS:
            _idem_cache.pop(cache_key, None)
            return None
        _idem_cache[cache_key] = (time.monotonic(), hit[1], hit[2])
        return hit[1], dict(hit[2])


def _idempotency_store(user_id: int, key: str | None, fingerprint: str,
                       response: dict) -> None:
    if not key:
        return
    with _idem_lock:
        _idem_cache[(user_id, key)] = (time.monotonic(), fingerprint,
                                       dict(response))
        if len(_idem_cache) > 5000:  # 简单上限防膨胀
            now = time.monotonic()
            for k in [k for k, v in _idem_cache.items()
                      if now - v[0] > _IDEM_TTL_SECONDS]:
                _idem_cache.pop(k, None)


@router.get("/active", dependencies=[Depends(rate_limit("api"))])  # R-2B-34
def get_active_plan(user=Depends(rls_context),
                    factory: EngineFactory | None = Depends(get_factory)):
    return {"plan": repo.get_active_plan(user.id, factory=factory)}


@router.post("", status_code=201,
          dependencies=[Depends(rate_limit("api"))])
def create_plan(payload: PlanCreateRequest, request: Request,
                user=Depends(rls_context),
                factory: EngineFactory | None = Depends(get_factory)):
    key = payload.idempotency_key or request.headers.get("Idempotency-Key")
    # R-2B-22：幂等键绑定请求体——同键不同体重放拒绝，防串响应
    body_fingerprint = hashlib.sha256(
        json.dumps(payload.plan, sort_keys=True,
                   ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
    replay = _idempotency_replay(user.id, key, body_fingerprint)
    if replay is not None:
        stored_fp, response = replay
        if stored_fp != body_fingerprint:
            # R-2B-31：同键不同体 = 客户端误用，响亮拒绝（防串响应/误重放）
            raise ConflictError(
                "幂等键与请求体不匹配：同键不同体的重放被拒绝")
        response["idempotent_replay"] = True
        return response
    # R-2B-02：写入口红线硬门禁（与 agent 编排同一 assert 入口）——
    # 被 blocked 的用户任何入口都无法落库新计划
    revision = repo.get_current_profile_revision(user.id, factory=factory)
    assert_can_generate_plan(user.id,
                           revision if revision is not None else 0,
                           factory=factory)
    validate_plan_for_write(user.id, payload.plan, factory=factory)
    plan_id = repo.create_plan(user.id, payload.plan, factory=factory)
    response = {"plan_id": plan_id}
    _idempotency_store(user.id, key, body_fingerprint, response)
    return response


@router.get("/history", dependencies=[Depends(rate_limit("api"))])  # R-2B-34
def plan_history(user=Depends(rls_context),
                 factory: EngineFactory | None = Depends(get_factory)):
    return {"history": repo.list_all_plans(user.id, factory=factory)}
