"""档案路由（2B/B2-7 资源集：profile）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from storage import repository as repo
from storage.engine import EngineFactory
from storage.errors import DomainError
from tools.profile import profile_from_dict, validate_profile

from api.deps import get_factory, rate_limit, rls_context
from api.schemas import ProfileSaveRequest

router = APIRouter(prefix="/profile", tags=["profile"],
                   dependencies=[Depends(rate_limit("api"))])  # R-2B-34


@router.get("")
def get_profile(user=Depends(rls_context),
                factory: EngineFactory | None = Depends(get_factory)):
    profile = repo.get_current_profile(user.id, factory=factory)
    if profile is None:
        return {"profile": None, "schema_version": None}
    return {"profile": profile, "schema_version": profile.get("schema_version")}


@router.put("")
def save_profile(payload: ProfileSaveRequest,
                 user=Depends(rls_context),
                 factory: EngineFactory | None = Depends(get_factory)):
    # 写入口契约校验（与 agent 侧同一 validate_profile，R-2A-12 口径）：
    # 非法档案（如 sex="男"）拒绝落库，防止下游 diet/trends 计算爆 500
    try:
        profile = profile_from_dict(payload.profile)
    except TypeError as e:
        raise DomainError(f"档案形状非法：{e}") from e
    errors = validate_profile(profile)
    if errors:
        raise DomainError("档案校验未通过：" + "；".join(errors[:3]))
    row_id = repo.save_profile(user.id, payload.profile,
                               expected_version=payload.expected_version,
                               factory=factory)
    return {"saved": True, "row_id": row_id}


@router.get("/history")
def profile_history(user=Depends(rls_context),
                    factory: EngineFactory | None = Depends(get_factory)):
    return {"history": repo.list_profile_history(user.id, factory=factory)}
