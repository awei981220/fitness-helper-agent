"""数据导出路由（2B/B2-7 资源集：export；数据可携带权）。

- GET /export：全量个人数据 JSON（覆盖账户/档案/记录/计划/日志/
  打卡/会话/记忆/红线评估）；
- GET /export/csv：CSV 导出（体重记录 + 打卡两表，UTF-8 BOM 供
  Excel 直接打开）。
"""

from __future__ import annotations

import csv
import io
from dataclasses import asdict, is_dataclass

from fastapi import APIRouter, Depends
from fastapi.responses import PlainTextResponse

from storage import repository as repo
from storage.engine import EngineFactory

from api.deps import get_factory, rate_limit, rls_context

router = APIRouter(prefix="/export", tags=["export"])


def _jsonable(node):
    if is_dataclass(node):
        return _jsonable(asdict(node))
    if isinstance(node, dict):
        return {k: _jsonable(v) for k, v in node.items()}
    if isinstance(node, (list, tuple)):
        return [_jsonable(v) for v in node]
    # date/datetime 由 FastAPI jsonable_encoder 兜底；str() 保底
    from datetime import date, datetime
    if isinstance(node, (date, datetime)):
        return node.isoformat()
    return node


@router.get("", dependencies=[Depends(rate_limit("api"))])
def export_json(user=Depends(rls_context),
                factory: EngineFactory | None = Depends(get_factory)):
    return _jsonable(repo.export_user_data(user.id, factory=factory))


@router.get("/csv", dependencies=[Depends(rate_limit("api"))])
def export_csv(user=Depends(rls_context),
               factory: EngineFactory | None = Depends(get_factory)):
    data = repo.export_user_data(user.id, factory=factory)
    buf = io.StringIO()
    buf.write("# body_records\n")
    w = csv.writer(buf)
    w.writerow(["date", "weight_kg", "body_fat_pct", "waist_cm"])
    for r in data["body_records"]:
        w.writerow([r["date"], r["weight_kg"], r["body_fat_pct"],
                    r["waist_cm"]])
    buf.write("\n# checkins\n")
    w = csv.writer(buf)
    w.writerow(["date", "workout_done", "diet_followed", "note"])
    for c in data["checkins"]:
        w.writerow([c["date"], c["workout_done"], c["diet_followed"],
                    c["note"] or ""])
    return PlainTextResponse("\ufeff" + buf.getvalue(), media_type="text/csv")
