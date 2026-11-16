"""身体记录路由（2B/B2-7 资源集：body + trends）。"""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query

from storage import repository as repo
from storage.engine import EngineFactory

from api.deps import get_factory, rate_limit, rls_context
from api.schemas import BodyRecordPutRequest

router = APIRouter(prefix="/body", tags=["body"],
                   dependencies=[Depends(rate_limit("api"))])  # R-2B-34


@router.get("/records")
def list_records(user=Depends(rls_context),
                 cursor: date | None = Query(default=None),
                 limit: int = Query(default=30, ge=1, le=100),
                 factory: EngineFactory | None = Depends(get_factory)):
    rows = repo.list_body_records(user.id, order="desc", factory=factory)
    if cursor is not None:
        rows = [r for r in rows if r["date"] < cursor]
    page = rows[:limit]
    next_cursor = page[-1]["date"].isoformat() if len(rows) > limit else None
    return {"items": page, "next_cursor": next_cursor}


@router.put("/records/{record_date}",
          dependencies=[Depends(rate_limit("api"))])
def upsert_record(record_date: date, payload: BodyRecordPutRequest,
                  user=Depends(rls_context),
                  factory: EngineFactory | None = Depends(get_factory)):
    repo.upsert_body_record(
        user.id, record_date,
        **payload.model_dump(exclude_none=True), factory=factory)
    return {"saved": True}


@router.get("/trends")
def trends(user=Depends(rls_context),
           weight_days: int = Query(default=7, ge=1),
           factory: EngineFactory | None = Depends(get_factory)):
    """体重趋势（时间轴升序，供看板直接绘制；取最近 N 天）。"""
    rows = repo.list_body_records(user.id, order="desc", limit=weight_days,
                                  factory=factory)
    rows = rows[::-1]  # 反转为升序时间轴
    series = [{"date": r["date"].isoformat(), "weight_kg": r["weight_kg"],
               "body_fat_pct": r["body_fat_pct"]} for r in rows]
    return {"weight_days": weight_days, "series": series}
