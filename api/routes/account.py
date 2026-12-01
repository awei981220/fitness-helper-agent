"""账户路由（2B/B2-7 资源集：account）：资料/同意/删除与撤销。

- POST /account/delete：软删（deleted_at），即刻禁止登录；
- POST /account/restore：宽限期（30 天）内撤销；
- POST /account/consent：记录隐私政策同意版本（审计）；
- 到期硬删由部署侧定时调用 repo.purge_due_deletions（决策 Z4）。
"""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends

from storage import repository as repo
from storage.engine import EngineFactory
from storage.errors import DomainError, PermissionDeniedError

from api.deps import get_factory, rate_limit, rls_context, rls_context_allow_deleted
from api.privacy import (
    AI_DATA_FLOW_CLAUSE, EMBEDDING_CLAUSE, MESSAGE_RETENTION_CLAUSE,
    PRIVACY_POLICY_VERSION,
)
from api.schemas import AccountDeleteRequest, ConsentRequest
from api.security import verify_password

router = APIRouter(prefix="/account", tags=["account"],
                   dependencies=[Depends(rate_limit("api"))])  # R-2B-34


@router.get("")
def get_account(user=Depends(rls_context),
                factory: EngineFactory | None = Depends(get_factory)):
    u = repo.get_user(user.id, factory=factory)
    # R-2B-34：deletion_scheduled_at 语义 = 硬删执行日（deleted_at + 宽限期），
    # 不再直接等于 deleted_at（软删发生时刻）
    scheduled = (u.deleted_at + timedelta(days=repo.SOFT_DELETE_GRACE_DAYS)
                 if u.deleted_at is not None else None)
    return {
        "id": u.id, "username": u.username, "timezone": u.timezone,
        "consent_version": u.consent_version, "consent_at": u.consent_at,
        "created_at": u.created_at,
        "deletion_scheduled_at": scheduled,
        "soft_delete_grace_days": repo.SOFT_DELETE_GRACE_DAYS,
        # 上线门禁 G-18：消息明细保留期用户可见（隐私政策 v1.1 条款）
        "message_retention_days": repo.MESSAGE_RETENTION_DAYS,
        # R-2C-06：政策版本入 API，客户端可据此判断 consent 是否过期
        "privacy_policy_version": PRIVACY_POLICY_VERSION,
        "consent_up_to_date": (u.consent_version == PRIVACY_POLICY_VERSION),
        # v1.2 隐私同意门禁：政策增量条款随账户信息下发，前端据此渲染
        # 可读的条款全文（用户知情同意的可见载体）
        "privacy_clauses": {
            "message_retention": MESSAGE_RETENTION_CLAUSE,
            "ai_data_flow": AI_DATA_FLOW_CLAUSE,
            "embedding": EMBEDDING_CLAUSE,
        },
    }


@router.post("/consent", status_code=204)
def record_consent(payload: ConsentRequest,
                   user=Depends(rls_context),
                   factory: EngineFactory | None = Depends(get_factory)):
    # R-2C-06：只接受当前政策版本的同意记录，旧/未知版本显式拒绝（422），
    # 避免客户端用任意版本号"刷新"同意时间线
    if payload.version != PRIVACY_POLICY_VERSION:
        raise DomainError(
            f"同意版本与当前隐私政策版本（{PRIVACY_POLICY_VERSION}）不一致")
    repo.record_consent(user.id, payload.version, factory=factory)


@router.post("/delete", status_code=204)
def delete_account(payload: AccountDeleteRequest,
                   user=Depends(rls_context),
                   factory: EngineFactory | None = Depends(get_factory)):
    """R-2B-25：口令再认证——access 令牌/Cookie 失窃 alone 不足以删号。"""
    auth = repo.get_user_by_username(user.username, factory=factory)
    if auth is None or not verify_password(auth.password_hash,
                                            payload.password):
        raise PermissionDeniedError("口令错误，无法删除账号")
    repo.soft_delete_user(user.id, factory=factory)


@router.post("/restore", status_code=204)
def restore_account(user=Depends(rls_context_allow_deleted),
                    factory: EngineFactory | None = Depends(get_factory)):
    """宽限期内撤销删除（唯一软删放行的已认证端点，见 deps 注释）。"""
    repo.restore_user(user.id, factory=factory)
