"""FastAPI 依赖（2B/B2-7）：认证、RLS 每请求注入、CSRF、限流、引擎注入。

- get_current_user：Bearer access JWT → 解签 + 吊销检查 + 软删检查；
- rls_context：每请求 RLS 注入钩子（R-2A-08）——请求边界设置
  contextvar，session_scope 建连自动注入 set_config；
- csrf_protect：Cookie 模式双提交校验（refresh 端点使用）。
"""

from __future__ import annotations

from fastapi import Depends, Request

from storage import repository as repo
from storage.engine import (
    EngineFactory, reset_rls_request, rls_request_context,
)

from api.config import ApiSettings
from api.security import AuthError, decode_access_token
from api.rate_limit import SlidingWindowLimiter

# 限流器实例（MVP 单进程；参数经 create_app 注入 settings）
_auth_limiter: SlidingWindowLimiter | None = None
_api_limiter: SlidingWindowLimiter | None = None


def configure_limiters(settings: ApiSettings) -> None:
    global _auth_limiter, _api_limiter
    _auth_limiter = SlidingWindowLimiter(
        settings.auth_rate_limit_max_requests,
        settings.rate_limit_window_seconds)
    _api_limiter = SlidingWindowLimiter(
        settings.rate_limit_max_requests,
        settings.rate_limit_window_seconds)


def get_factory(request: Request) -> EngineFactory | None:
    """应用级引擎工厂注入（create_app 时显式构造；None = 默认工厂）。"""
    return request.app.state.factory


def get_settings(request: Request) -> ApiSettings:
    return request.app.state.settings


def get_current_user(request: Request,
                     settings: ApiSettings = Depends(get_settings),
                     factory: EngineFactory | None = Depends(get_factory)
                     ) -> repo.UserPublic:
    """Bearer 认证 + 吊销/软删检查（B2-7 item 1/4）。

    软删用户禁止一切已认证访问——唯一例外是撤销删除端点
    （get_current_user_allow_deleted），否则宽限期内无法自救。
    """
    user = get_current_user_allow_deleted(request, settings, factory)
    if user.deleted_at is not None:
        raise AuthError("unauthorized", "账号不可用（已进入删除宽限期，"
                                        "可凭有效凭证调用 /account/restore 撤销）")
    return user


def get_current_user_allow_deleted(request: Request,
                                   settings: ApiSettings = Depends(
                                       get_settings),
                                   factory: EngineFactory | None = Depends(
                                       get_factory)
                                   ) -> repo.UserPublic:
    """同 get_current_user 但不拦截软删（仅 /account/restore 使用）。"""
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        raise AuthError("unauthorized", "缺少 Bearer access 令牌")
    payload = decode_access_token(settings, header[7:].strip())
    user_id = int(payload["sub"])
    user = repo.get_user(user_id, factory=factory)
    if user is None:
        raise AuthError("unauthorized", "用户不存在")
    return user


async def rls_context(user: repo.UserPublic = Depends(get_current_user)):
    """每请求 RLS 注入（R-2A-08）：进入设置、退出复位。

    必须声明为 async 生成器：contextvar 在事件循环上下文 set/reset，
    同步端点才经 anyio 上下文拷贝读到值（线程池 worker 之间不共享
    彼此的 contextvar 写入）。
    """
    token = rls_request_context(user.id)
    try:
        yield user
    finally:
        reset_rls_request(token)


async def rls_context_allow_deleted(user: repo.UserPublic = Depends(
        get_current_user_allow_deleted)):
    """软删放行的 RLS 上下文（仅 /account/restore 使用）。"""
    token = rls_request_context(user.id)
    try:
        yield user
    finally:
        reset_rls_request(token)


def csrf_protect(request: Request,
                 settings: ApiSettings = Depends(get_settings)) -> bool:
    """Cookie 模式 CSRF 双提交校验（B2-7 item 6 / B2-3 item 6）。

    R-2B-04：不依赖 get_current_user——refresh 的意义就是 access
    过期后的续期，若 CSRF 挂在有效 access 上，access 一过期 refresh
    随之失效，30 天滑动续期被架空。双提交校验只比对 Cookie/Header，
    本身不承载认证语义。
    """
    cookie_token = request.cookies.get(settings.csrf_cookie_name)
    header_token = request.headers.get("X-CSRF-Token")
    if not cookie_token or cookie_token != header_token:
        raise AuthError("forbidden", "CSRF 校验失败")
    return True


def rate_limit(scope: str):
    """限流依赖工厂：scope='auth' 用严档（用户名@IP 组合键，防口令
    爆破——R-2B-13：依赖阶段直接解析请求体取 username，不再依赖
    handler 内赋值），'api' 用普通档。"""
    async def _dep(request: Request) -> None:
        limiter = _auth_limiter if scope == "auth" else _api_limiter
        if limiter is None:
            return
        client = request.client.host if request.client else "unknown"
        if scope == "auth":
            username = ""
            try:
                body = await request.json()  # Starlette 缓存请求体，可安全重读
                username = str(body.get("username", ""))[:64]
            except Exception:  # noqa: BLE001——非 JSON 体按 IP 限速即可
                pass
            key = f"auth:{username or client}@{client}"
        else:
            header = request.headers.get("Authorization", "")
            key = f"api:{header[-32:] or client}"
        limiter.check(key)
    return _dep
