"""API 载荷 Schema（2B/B2-7）：pydantic 请求/响应模型。

入参在协议层做形状校验（对齐仓储层 PATCH 语义：未传字段不下发）。
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# 认证
# ---------------------------------------------------------------------------

class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=8, max_length=128)
    timezone: str | None = Field(default=None, max_length=64)
    consent_version: str | None = Field(default=None, max_length=16)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class TokenResponse(BaseModel):
    """R-2B-14：响应体只含短寿 access——refresh 仅经 httpOnly Cookie
    下发（JS 不可读，XSS 无法窃取 30 天令牌）。"""
    access_token: str
    expires_in: int


class RefreshRequest(BaseModel):
    refresh_token: str | None = None  # 仅兼容非浏览器客户端；缺省读 Cookie


class PasswordResetRequestRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)


class PasswordResetConfirmRequest(BaseModel):
    token: str = Field(min_length=16)
    new_password: str = Field(min_length=8, max_length=128)


# ---------------------------------------------------------------------------
# 账户
# ---------------------------------------------------------------------------

class ConsentRequest(BaseModel):
    """R-2B-25：同意版本改走 JSON body（原为 query 参数，审计语义不应进 URL）。"""
    version: str = Field(min_length=1, max_length=16)


class AccountDeleteRequest(BaseModel):
    """R-2B-25：删号要求口令再认证（防 Cookie/会话失窃即删号）。"""
    password: str = Field(min_length=1, max_length=128)


# ---------------------------------------------------------------------------
# 档案
# ---------------------------------------------------------------------------

class ProfileSaveRequest(BaseModel):
    profile: dict
    expected_version: int | None = None  # 乐观锁（B1-3）


# ---------------------------------------------------------------------------
# 打卡 / 身体记录
# ---------------------------------------------------------------------------

class CheckinPutRequest(BaseModel):
    workout_done: bool | None = None
    diet_followed: bool | None = None
    note: str | None = None


class BodyRecordPutRequest(BaseModel):
    weight_kg: float | None = Field(default=None, gt=0)
    body_fat_pct: float | None = Field(default=None, gt=0)
    waist_cm: float | None = Field(default=None, gt=0)


# ---------------------------------------------------------------------------
# 计划（R-2A-10：写入口形状由 agent.plan_builder.validate_plan_for_write 收口）
# ---------------------------------------------------------------------------

class PlanCreateRequest(BaseModel):
    plan: dict
    idempotency_key: str | None = Field(default=None, max_length=64)


# ---------------------------------------------------------------------------
# 聊天
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    session_id: int | None = None
    text: str = Field(min_length=1, max_length=4000)


# ---------------------------------------------------------------------------
# 记忆（① 记忆写入 A：用户显式保存）
# ---------------------------------------------------------------------------

MEMORY_CONTENT_MAX = 2000  # 与 messages 的 4000 同量级减半：记忆是浓缩事实


class MemoryCreateRequest(BaseModel):
    """用户显式保存长期记忆。

    - kind 白名单与落库 CHECK 约束同口径（repository.VALID_MEMORY_KINDS）；
    - source 服务端固定 "user"（审计语义不接受客户端输入）；
    - confidence 服务端固定 1.0（用户显式保存即确证，不参与召回置信游戏）；
    - 全空白内容在路由层剥离后再判（pydantic 只能拒零长度原始值）。
    """

    kind: Literal["profile", "fact", "preference"]
    content: str = Field(min_length=1, max_length=MEMORY_CONTENT_MAX)
    idempotency_key: str | None = Field(default=None, max_length=64)


class MemorySupersedeRequest(BaseModel):
    """⑥-4 纠错入口：用新内容作废旧记忆（旧条目留痕，不物理删除）。"""

    content: str = Field(min_length=1, max_length=MEMORY_CONTENT_MAX)
