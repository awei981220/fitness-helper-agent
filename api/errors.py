"""错误码表与异常映射（2B/B2-7 item 3）。

统一错误响应：{"error": {"code": <错误码>, "detail": <可读详情>}}。
错误码表（API 契约的一部分，前端按码分支，不按文案）：

| code              | HTTP | 语义                                     |
|-------------------|------|------------------------------------------|
| invalid_request   | 400  | 请求参数/载荷非法                        |
| validation_failed | 422  | 领域校验未通过（形状/范围/日期越界）     |
| unauthorized      | 401  | 未认证/令牌无效/已吊销/已过期            |
| forbidden         | 403  | 已认证但无权访问该资源                   |
| not_found         | 404  | 资源不存在（防枚举统一文案）             |
| conflict          | 409  | 版本冲突/唯一约束竞争（调用方显式重试）  |
| guard_refused     | 422  | 红线/输出校验拒绝生成                    |
| rate_limited      | 429  | 触发限流                                 |
| internal_error    | 500  | 未预期异常（附 trace 语义由日志承担）    |
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from storage.errors import (
    ConflictError, DomainError, NotFoundError, PermissionDeniedError,
)

# code → (http_status, 默认可读文案)
ERROR_TABLE: dict[str, tuple[int, str]] = {
    "invalid_request": (400, "请求参数非法"),
    "validation_failed": (422, "领域校验未通过"),
    "unauthorized": (401, "未认证或凭证无效"),
    "forbidden": (403, "无权访问该资源"),
    "not_found": (404, "资源不存在"),
    "conflict": (409, "资源冲突，请重试"),
    "guard_refused": (422, "安全校验拒绝生成"),
    "rate_limited": (429, "请求过于频繁，请稍后重试"),
    "internal_error": (500, "服务内部错误"),
}


def error_body(code: str, detail: str | None = None) -> dict:
    status, default = ERROR_TABLE[code]
    return {"error": {"code": code,
                      "detail": detail or default}}, status


def error_response(code: str, detail: str | None = None) -> JSONResponse:
    body, status = error_body(code, detail)
    return JSONResponse(body, status_code=status)


def register_exception_handlers(app: FastAPI) -> None:
    """把领域异常与认证异常统一映射到错误码表。"""

    @app.exception_handler(DomainError)
    async def _domain(request: Request, exc: DomainError):
        return error_response("validation_failed", str(exc))

    @app.exception_handler(RequestValidationError)
    async def _request_invalid(request: Request,
                               exc: RequestValidationError):
        # 请求形状非法（缺字段/类型错）统一入错误码表，不走 FastAPI 默认 422
        fields = ",".join(str(e["loc"][-1]) for e in exc.errors()[:3])
        return error_response("invalid_request",
                              f"请求参数非法: {fields}")

    @app.exception_handler(ConflictError)
    async def _conflict(request: Request, exc: ConflictError):
        return error_response("conflict", str(exc))

    @app.exception_handler(NotFoundError)
    async def _not_found(request: Request, exc: NotFoundError):
        return error_response("not_found", str(exc))

    @app.exception_handler(PermissionDeniedError)
    async def _forbidden(request: Request, exc: PermissionDeniedError):
        return error_response("forbidden", str(exc))

    from agent.safety import SafetyGateError
    from api.rate_limit import RateLimited
    from api.security import AuthError, ReuseDetected

    @app.exception_handler(RateLimited)
    async def _limited(request: Request, exc: RateLimited):
        resp = error_response("rate_limited", str(exc))
        resp.headers["Retry-After"] = str(exc.retry_after)
        return resp

    @app.exception_handler(SafetyGateError)
    async def _guard(request: Request, exc: SafetyGateError):
        return error_response("guard_refused", str(exc))

    @app.exception_handler(ReuseDetected)
    async def _reuse(request: Request, exc: ReuseDetected):
        return error_response("unauthorized", str(exc))

    @app.exception_handler(AuthError)
    async def _auth(request: Request, exc: AuthError):
        # AuthError 子码（invalid_token 等）统一归入 unauthorized；
        # 白名单内子码（forbidden=CSRF 拒绝）保留 403
        code = exc.code if exc.code in ERROR_TABLE else "unauthorized"
        return error_response(code, str(exc))
