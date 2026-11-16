"""打卡路由（2B/B2-7 资源集：checkins）。

游标分页（B2-7 item 3）：cursor = 上一页最末条目的日期（ISO），
按日期倒序取 limit+1 条判定 next_cursor；写为 PATCH 语义幂等 upsert。
"""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query

from storage import repository as repo
from storage.engine import EngineFactory
from storage.errors import DomainError

from api.deps import get_factory, rate_limit, rls_context
from api.schemas import CheckinPutRequest

router = APIRouter(prefix="/checkins", tags=["checkins"],
                   dependencies=[Depends(rate_limit("api"))])  # R-2B-34


@router.get("")
def list_checkins(user=Depends(rls_context),
                  cursor: date | None = Query(default=None),
                  limit: int = Query(default=30, ge=1, le=100),
                  factory: EngineFactory | None = Depends(get_factory)):
    rows = repo.list_checkins(user.id, factory=factory)
    if cursor is not None:
        rows = [r for r in rows if r["date"] < cursor]
    page = rows[:limit]
    next_cursor = page[-1]["date"].isoformat() if len(rows) > limit else None
    return {"items": page, "next_cursor": next_cursor}


@router.put("/{checkin_date}")
def upsert_checkin(checkin_date: date, payload: CheckinPutRequest,
                   user=Depends(rls_context),
                   factory: EngineFactory | None = Depends(get_factory)):
    values = payload.model_dump(exclude_none=True)
    if not values:
        raise DomainError("空更新：至少提供一个字段")
    kwargs = {}
    if payload.workout_done is not None:
        kwargs["workout_done"] = payload.workout_done
    if payload.diet_followed is not None:
        kwargs["diet_followed"] = payload.diet_followed
    if payload.note is not None:
        kwargs["note"] = payload.note
    repo.upsert_checkin(user.id, checkin_date, **kwargs, factory=factory)
    return {"saved": True}
