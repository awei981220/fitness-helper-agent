"""看板趋势路由（2B/B2-7 资源集：trends）：组合视图，一次拉取。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from storage import repository as repo
from storage.engine import EngineFactory

from api.deps import get_factory, rate_limit, rls_context

router = APIRouter(prefix="/trends", tags=["trends"])


@router.get("", dependencies=[Depends(rate_limit("api"))])
def get_trends(user=Depends(rls_context),
               weight_days: int = Query(default=7, ge=1),
               checkin_days: int = Query(default=7, ge=1),
               factory: EngineFactory | None = Depends(get_factory)):
    rows = repo.list_body_records(user.id, order="desc",
                                  limit=weight_days, factory=factory)
    weights = rows[::-1]  # 反转为升序时间轴
    checkins = repo.list_checkins(user.id, days=checkin_days,
                                  factory=factory)
    plan = repo.get_active_plan(user.id, factory=factory)
    return {
        "weight_series": [
            {"date": r["date"].isoformat(), "weight_kg": r["weight_kg"]}
            for r in weights],
        "checkin_series": [
            {"date": c["date"].isoformat(),
             "workout_done": c["workout_done"],
             "diet_followed": c["diet_followed"]} for c in checkins],
        "current_plan_week": (plan or {}).get("current_week"),
    }
