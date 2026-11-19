"""认证路由（2B/B2-7 item 1）：注册/登录/刷新/登出/找回。

- 登录/刷新成功：access 返回体下发，refresh 同时写入 httpOnly
  Cookie（CSRF 双提交保护，见 deps.csrf_protect）；
- 找回密码 MVP：令牌直接返回（开发通道），生产接邮件/短信网关。
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request, Response

from storage import repository as repo
from storage.engine import EngineFactory
from storage.errors import ConflictError, DomainError

from api.config import ApiSettings
from api.privacy import PRIVACY_POLICY_VERSION
from api.deps import (
    csrf_protect, get_factory, get_settings, rate_limit,
)
from api.errors import error_body
from api.schemas import (
    LoginRequest, PasswordResetConfirmRequest, PasswordResetRequestRequest,
    RefreshRequest, RegisterRequest, TokenResponse,
)
from api.security import (
    AuthError, decode_access_token, hash_password, issue_token_pair,
    logout, password_needs_rehash, request_password_reset,
    confirm_password_reset, rotate_token_pair, verify_password,
)

router = APIRouter(prefix="/auth", tags=["auth"])


def _set_refresh_cookie(response: Response, settings: ApiSettings,
                        refresh_token: str, csrf_token: str) -> None:
    response.set_cookie(
        settings.refresh_cookie_name, refresh_token, httponly=True,
        secure=settings.cookie_secure, samesite="lax", path="/api/v1/auth")
    # R-FE-02：csrf_token 需被前端 JS 读取做双提交（csrfHeaders 在 SPA
    # 根路径读 document.cookie）；path 限定 /api/v1/auth 时 SPA 读不到、
    # refresh/logout 403。path="/" 让非 httpOnly 的 csrf Cookie 对整站
    # 可读（refresh Cookie 保持 auth 路径收窄）。
    response.set_cookie(
        settings.csrf_cookie_name, csrf_token, httponly=False,
        secure=settings.cookie_secure, samesite="lax", path="/")


@router.post("/register", response_model=TokenResponse,
             dependencies=[Depends(rate_limit("auth"))])
def register(payload: RegisterRequest, request: Request,
             response: Response,
             settings: ApiSettings = Depends(get_settings),
             factory: EngineFactory | None = Depends(get_factory)
             ) -> TokenResponse:
    dto = repo.get_user_by_username(payload.username, factory=factory)
    if dto is not None:
        raise ConflictError("用户名已被注册")
    # R-35-01：注册必须显式同意**当前**政策版本——缺省/旧版本一律 422，
    # 避免用户在未看到外部 AI 条款的情况下把健康数据发给供应商
    if payload.consent_version != PRIVACY_POLICY_VERSION:
        raise DomainError(
            f"注册需同意当前隐私政策版本（{PRIVACY_POLICY_VERSION}），"
            "请在注册页阅读外部 AI 处理条款后勾选同意")
    user_id = repo.create_user(payload.username, hash_password(payload.password),
                               timezone=payload.timezone,
                               consent_version=payload.consent_version,
                               factory=factory)
    tokens = issue_token_pair(settings, user_id,
                              user_agent=request.headers.get("user-agent"),
                              factory=factory)
    _set_refresh_cookie(response, settings, tokens["refresh_token"],
                        uuid.uuid4().hex)
    return TokenResponse(access_token=tokens["access_token"],
                         expires_in=tokens["expires_in"])


@router.post("/login", response_model=TokenResponse,
             dependencies=[Depends(rate_limit("auth"))])
def login(payload: LoginRequest, request: Request, response: Response,
          settings: ApiSettings = Depends(get_settings),
          factory: EngineFactory | None = Depends(get_factory)
          ) -> TokenResponse:
    dto = repo.get_user_by_username(payload.username, factory=factory)
    if dto is None or dto.deleted_at is not None \
            or not verify_password(dto.password_hash, payload.password):
        raise AuthError("unauthorized", "用户名或密码错误")
    # §3.2/G-12：argon2 参数升级后的 rehash 时机——登录校验成功即按
    # 新参数重算落库，不强制批量迁移
    if password_needs_rehash(dto.password_hash):
        repo.update_password_hash(dto.id,
                                  hash_password(payload.password),
                                  factory=factory)
    tokens = issue_token_pair(settings, dto.id,
                              user_agent=request.headers.get("user-agent"),
                              factory=factory)
    _set_refresh_cookie(response, settings, tokens["refresh_token"],
                        uuid.uuid4().hex)
    return TokenResponse(access_token=tokens["access_token"],
                         expires_in=tokens["expires_in"])


@router.post("/refresh", response_model=TokenResponse)
def refresh(request: Request, response: Response,
            settings: ApiSettings = Depends(get_settings),
            factory: EngineFactory | None = Depends(get_factory),
            _csrf=Depends(csrf_protect),
            payload: RefreshRequest | None = None,
            ) -> TokenResponse:
    # 空请求体兼容：浏览器前端只发 Cookie + CSRF 头不带 JSON body；
    # payload 整体可缺省（| None），否则全可选字段模型遇空体仍 422
    # （请求参数非法: body），refresh 链在浏览器端全挂。
    refresh_token = (payload.refresh_token if payload else None) or \
        request.cookies.get(settings.refresh_cookie_name)
    if not refresh_token:
        raise AuthError("unauthorized", "缺少 refresh 令牌")
    tokens = rotate_token_pair(settings, refresh_token,
                               user_agent=request.headers.get("user-agent"),
                               factory=factory)
    _set_refresh_cookie(response, settings, tokens["refresh_token"],
                        uuid.uuid4().hex)
    return TokenResponse(access_token=tokens["access_token"],
                         expires_in=tokens["expires_in"])


@router.post("/logout", status_code=204)
def logout_route(request: Request,
                 settings: ApiSettings = Depends(get_settings),
                 factory: EngineFactory | None = Depends(get_factory),
                 _csrf=Depends(csrf_protect)) -> Response:
    refresh_token = request.cookies.get(settings.refresh_cookie_name)
    access_jti = access_exp = None
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        try:
            payload = decode_access_token(settings, header[7:].strip())
            access_jti = payload["jti"]
            from datetime import datetime, timezone
            # R-2B-22：JWT exp 为 UTC epoch；统一转库内 UTC naive 基准
            access_exp = datetime.fromtimestamp(
                payload["exp"], timezone.utc).replace(tzinfo=None)
        except AuthError:
            pass  # 已失效的 access 无需再吊销
    logout(settings, refresh_token, access_jti, access_exp, factory=factory)
    return Response(status_code=204)


@router.post("/password-reset/request", status_code=200,
             dependencies=[Depends(rate_limit("auth"))])
def password_reset_request(payload: PasswordResetRequestRequest,
                           settings: ApiSettings = Depends(get_settings),
                           factory: EngineFactory | None = Depends(get_factory)
                           ) -> dict:
    """R-2B-03：统一响应防枚举（存在/不存在/软删用户响应字段一致）；
    令牌仅在显式开启的开发通道下随响应返回，生产绝不回传。"""
    dto = repo.get_user_by_username(payload.username, factory=factory)
    if dto is None or dto.deleted_at is not None:
        return {"ok": True, "detail": "若账号存在，重置令牌已签发"}
    if not settings.password_reset_dev_channel:
        # 生产路径：令牌走邮件/短信网关投递，响应不含令牌
        request_password_reset(settings, dto.id, factory=factory)
        return {"ok": True, "detail": "若账号存在，重置令牌已签发"}
    token = request_password_reset(settings, dto.id, factory=factory)
    return {"ok": True, "token": token,
            "detail": "开发通道：令牌随响应返回（PASSWORD_RESET_DEV_CHANNEL）"}


@router.post("/password-reset/confirm", status_code=204,
             dependencies=[Depends(rate_limit("auth"))])
def password_reset_confirm(payload: PasswordResetConfirmRequest,
                           settings: ApiSettings = Depends(get_settings),
                           factory: EngineFactory | None = Depends(get_factory)
                           ) -> Response:
    user_id = confirm_password_reset(payload.token,
                                     hash_password(payload.new_password),
                                     factory=factory)
    # R-2B-22：重置成功后吊销该用户全部 refresh（旧会话一律失效）
    from api.security import _utcnow  # 同库内 UTC naive 基准
    repo.revoke_all_user_refresh_tokens(user_id, now=_utcnow(),
                                        factory=factory)
    return Response(status_code=204)
