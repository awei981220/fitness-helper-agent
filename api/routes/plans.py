"""计划路由（2B/B2-7 资源集：plan）。

- POST /plans：写入口统一过 agent.plan_builder.validate_plan_for_write
  （R-2A-10 形状 + 目录校验 / R-2A-14 slot 唯一）；
- 幂等键（B2-7 item 3）：Idempotency-Key 头或请求体键，命中进程内
  缓存直接回放首次响应（单进程 MVP；多进程须换共享存储，接口不变）；
  同键不同体重放抛 409（R-2B-31），不再静默当新请求执行。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from agent.plan_builder import validate_plan_for_write
from agent.safety import assert_can_generate_plan
from storage import repository as repo
from storage.engine import EngineFactory

from api.deps import get_factory, rate_limit, rls_context
from api.idempotency import body_fingerprint, idempotency_run
from api.schemas import PlanCreateRequest

router = APIRouter(prefix="/plans", tags=["plans"])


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
    fingerprint = body_fingerprint(payload.plan)

    def _business() -> dict:
        # R-2B-02：写入口红线硬门禁（与 agent 编排同一 assert 入口）——
        # 被 blocked 的用户任何入口都无法落库新计划
        revision = repo.get_current_profile_revision(user.id,
                                                     factory=factory)
        assert_can_generate_plan(user.id,
                                 revision if revision is not None else 0,
                                 factory=factory)
        validate_plan_for_write(user.id, payload.plan, factory=factory)
        plan_id = repo.create_plan(user.id, payload.plan, factory=factory)
        return {"plan_id": plan_id}

    # 幂等命名空间 "plans"（R-M1-01）；同键并发串行（R-M1-02）
    return idempotency_run("plans", user.id, key, fingerprint, _business)


@router.get("/history", dependencies=[Depends(rate_limit("api"))])  # R-2B-34
def plan_history(user=Depends(rls_context),
                 factory: EngineFactory | None = Depends(get_factory)):
    return {"history": repo.list_all_plans(user.id, factory=factory)}
