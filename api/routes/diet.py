"""饮食路由（2B/B2-7 资源集：diet，决策 Z8）。

MVP 范围：目标计算端点（档案 → 工具确定性计算，数字可溯）。
单餐摄入记录（MealLog）落表按 contracts/nutrition.py 注释属后续迭代
（缓做项，不阻塞阶段 2）；届时本路由扩展 CRUD。
"""

from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, Depends

from storage import repository as repo
from storage.engine import EngineFactory
from storage.errors import DomainError
from tools.metabolism import calc_macros, calc_tdee
from tools.profile import goal_to_calc_params, profile_from_dict

from api.deps import get_factory, rate_limit, rls_context

router = APIRouter(prefix="/diet", tags=["diet"])


@router.get("/target", dependencies=[Depends(rate_limit("api"))])
def get_diet_target(user=Depends(rls_context),
                    factory: EngineFactory | None = Depends(get_factory)):
    """当前档案的饮食目标（TDEE + 宏量分配，工具直算）。"""
    raw = repo.get_current_profile(user.id, factory=factory)
    if raw is None:
        raise DomainError("尚未建立档案，无法计算饮食目标")
    profile = profile_from_dict(raw)  # 载荷版本校验（upcast）
    params = goal_to_calc_params(profile)
    tdee = calc_tdee(profile.weight_kg, profile.height_cm, profile.age,
                     profile.sex, params["activity"], params["calc_goal"])
    macros = calc_macros(profile.weight_kg, tdee.target_kcal,
                         params["protein_per_kg"], params["fat_per_kg"])
    return {"tdee": asdict(tdee), "macros": asdict(macros),
            "source": "tools/metabolism.py（公式出处见工具内标注）"}
