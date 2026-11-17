"""认证与令牌生命周期（2B/B2-7 item 1）。

- 口令：Argon2id（argon2-cffi）；
- access：JWT 15 分钟，jti 入吊销表即吊销（登出/风控）；
- refresh：30 天滑动 + 每次使用轮换新令牌；旧令牌重放（已吊销后
  再次出现）→ 重用检测：吊销该用户全部 refresh（令牌族失效）；
- 令牌本体不落库，只存 SHA-256（hash 即不可枚举凭证）。

时间基准：UTC naive（与库内 _utcnow 一致，B1-7/D3 方案 A）。
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta, timezone

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import (InvalidHashError, VerificationError,
                               VerifyMismatchError)

from storage import repository as repo
from storage.engine import EngineFactory, session_scope
from storage.errors import DomainError
from storage.models import User

from api.config import ApiSettings

_hasher = PasswordHasher()  # Argon2id 为 argon2-cffi 默认类型


class AuthError(Exception):
    """认证失败（401 语义）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ReuseDetected(AuthError):
    """refresh 重用检测触发（须吊销令牌族并强制重新登录）。"""


def hash_password(plain: str) -> str:
    return _hasher.hash(plain)


def verify_password(password_hash: str, plain: str) -> bool:
    """口令校验；不匹配/哈希损坏/异构格式一律返回 False（认证失败，

    R-2D-05：损坏哈希不得把登录打成 500——InvalidHashError 按失败
    处理，与错误口令同语义，不泄露哈希状态）。"""
    try:
        return _hasher.verify(password_hash, plain)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    """argon2 参数升级后的 rehash 时机判定（§3.2/G-12 更正）：

    下次登录校验成功时按新参数 rehash 落库，不强制批量迁移；
    无法判定的哈希（损坏/异构格式）返回 False——登录会先被
    verify_password 按认证失败拦下（R-2D-05），不会到达本函数。"""
    try:
        return _hasher.check_needs_rehash(password_hash)
    except (VerificationError, ValueError):
        return False


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _create_access_token(settings: ApiSettings, user_id: int) -> tuple[str, str, datetime]:
    # G-04：取 active 密钥，令牌头带 kid（轮换时按 kid 验签）
    kid, secret = settings.secrets.signing_key()
    jti = uuid.uuid4().hex
    exp = _utcnow() + timedelta(seconds=settings.access_token_ttl_seconds)
    payload = {"sub": str(user_id), "jti": jti, "exp": exp,
               "iat": _utcnow(), "typ": "access"}
    return jwt.encode(payload, secret, algorithm=settings.jwt_algorithm,
                      headers={"kid": kid}), jti, exp


def issue_token_pair(settings: ApiSettings, user_id: int,
                     user_agent: str | None = None,
                     factory: EngineFactory | None = None
                     ) -> dict:
    """登录/注册/轮换成功后的令牌对签发（refresh 落库待轮换）。"""
    access, _jti, _exp = _create_access_token(settings, user_id)
    refresh = uuid.uuid4().hex + uuid.uuid4().hex  # 256bit 随机
    expires_at = _utcnow() + timedelta(
        seconds=settings.refresh_token_ttl_seconds)
    repo.create_refresh_token(user_id, _hash_token(refresh), expires_at,
                              user_agent=user_agent, factory=factory)
    return {"access_token": access, "refresh_token": refresh,
            "expires_in": settings.access_token_ttl_seconds}


def rotate_token_pair(settings: ApiSettings, old_refresh: str,
                      user_agent: str | None = None,
                      factory: EngineFactory | None = None) -> dict:
    """refresh 滑动轮换（B2-7 item 1）。

    - 旧令牌不存在 / 过期 → 401；
    - 旧令牌已吊销（revoked_at 非空）→ 重用检测：吊销令牌族 + 401；
    - 正常 → 轮换（旧行指向新行），签发新 access + 新 refresh。
    """
    old_hash = _hash_token(old_refresh)
    row = repo.get_refresh_token(old_hash, factory=factory)
    now = _utcnow()
    if row is None or row["expires_at"] < now:
        raise AuthError("invalid_refresh", "refresh 令牌无效或已过期")
    if row["revoked_at"] is not None:
        # 重用检测：令牌族全部吊销，强制重新登录
        repo.revoke_all_user_refresh_tokens(row["user_id"], now=now,
                                            factory=factory)
        raise ReuseDetected("reuse_detected",
                              "检测到 refresh 令牌重用，"
                              "会话已全部吊销，请重新登录")
    new_refresh = uuid.uuid4().hex + uuid.uuid4().hex
    new_expires = now + timedelta(
        seconds=settings.refresh_token_ttl_seconds)  # 滑动续期 30 天
    try:
        repo.rotate_refresh_token(old_hash, _hash_token(new_refresh),
                                  new_expires, now=now, factory=factory)
    except Exception as e:
        raise AuthError("invalid_refresh", f"refresh 轮换失败：{e}") from e
    access, _jti, _exp = _create_access_token(settings, row["user_id"])
    return {"access_token": access, "refresh_token": new_refresh,
            "expires_in": settings.access_token_ttl_seconds}


def logout(settings: ApiSettings, refresh_token: str | None,
           access_jti: str | None, access_exp: datetime | None,
           factory: EngineFactory | None = None) -> None:
    """登出：吊销 refresh（若提供）+ access jti 入黑名单。"""
    if refresh_token:
        repo.revoke_refresh_token(_hash_token(refresh_token),
                                  factory=factory)
    if access_jti and access_exp:
        repo.revoke_access_token(access_jti, access_exp, factory=factory)


def decode_access_token(settings: ApiSettings, token: str) -> dict:
    """解 access JWT 并做吊销检查；异常统一映射 AuthError(401)。

    G-04：按令牌头 kid 查验签密钥，未带 kid 的存量令牌视为 "k1"
    （回退兼容）；未知 kid 拒绝（防回滚）；algorithms 显式白名单
    （G-22，不依赖库默认值）。
    """
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as e:
        raise AuthError("invalid_token", f"access 令牌无效：{e}") from e
    kid = header.get("kid", "k1")  # 存量令牌回退（G-04）
    secret = settings.secrets.verify_key(kid)
    if secret is None:
        raise AuthError("invalid_token", f"access 令牌 kid 未知：{kid}")
    try:
        payload = jwt.decode(token, secret,
                             algorithms=[settings.jwt_algorithm])
    except jwt.PyJWTError as e:
        raise AuthError("invalid_token", f"access 令牌无效：{e}") from e
    if payload.get("typ") != "access":
        raise AuthError("invalid_token", "令牌类型不是 access")
    if repo.is_access_token_revoked(payload["jti"]):
        raise AuthError("token_revoked", "access 令牌已吊销")
    return payload


def request_password_reset(settings: ApiSettings, user_id: int,
                           factory: EngineFactory | None = None) -> str:
    """签发找回密码令牌（一次性，1 小时有效）；返回令牌本体。

    MVP 无邮件通道：令牌由调用方按部署方式投递（开发环境直接返回，
    生产接邮件/短信网关，不硬编码通道）。
    """
    token = uuid.uuid4().hex + uuid.uuid4().hex
    expires = _utcnow() + timedelta(hours=1)
    repo.create_password_reset(user_id, _hash_token(token), expires,
                               factory=factory)
    return token


def confirm_password_reset(token: str, new_password_hash: str,
                           factory: EngineFactory | None = None) -> int:
    """消费重置令牌并更新口令；返回 user_id。"""
    user_id = repo.consume_password_reset(_hash_token(token),
                                          factory=factory)
    if user_id is None:
        raise AuthError("invalid_reset_token", "重置令牌无效或已过期")
    with session_scope(factory=factory) as s:  # 短事务，与仓储约定一致
        user = s.get(User, user_id)
        if user is None:
            raise DomainError(f"用户 {user_id} 不存在")
        user.password_hash = new_password_hash
    return user_id
