"""JWT 密钥持有者（上线门禁 §2.4/§3.1，G-04/G-15/G-17）。

非 dataclass 小对象：`ApiSettings` 以本类型字段持有密钥——
`dataclasses.asdict(settings)` 对非 dataclass 字段会 `copy.deepcopy`，
本类覆写 `__deepcopy__`/`__copy__` 返回自身（实例不可变语义），
asdict 结果不再持有 secret 副本，序列化只经脱敏 repr（G-17，R-2D-02：
"asdict 只按引用复制"系原设计表述偏差，实际机制为 deepcopy + 本
防线）。构造时一次性解析
`JWT_SECRETS`（JSON 对象数组，G-15）/ `JWT_SECRET`（兼容回退，G-04）；
`__repr__` 脱敏；访问口只有 `signing_key()` / `verify_key(kid)`。
配置非法一律 `SecretConfigError` fail-loud（启动即报错），且错误消息
只含 kid/结构信息，绝不携带 secret 值。
"""

from __future__ import annotations

import json
import os


class SecretConfigError(RuntimeError):
    """JWT 密钥配置非法（G-15）：JSON 解析失败/结构非法/kid 重复/active

    不唯一——启动即报错；消息只含 kid 与结构信息，绝不携带 secret。"""


def _normalize(entries: list) -> list[dict]:
    """校验并规范化 [{"kid","secret","active"}] 元素列表。"""
    if not entries:
        raise SecretConfigError("JWT 密钥列表为空：JWT_SECRETS 至少含一个元素")
    seen: set[str] = set()
    normalized: list[dict] = []
    active_count = 0
    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            raise SecretConfigError(
                f"JWT_SECRETS 第 {i} 个元素须为对象，实际: {type(e).__name__}")
        kid = e.get("kid")
        if not kid or not isinstance(kid, str):
            raise SecretConfigError(f"JWT_SECRETS 第 {i} 个元素缺少 kid")
        if kid in seen:
            raise SecretConfigError(f"JWT_SECRETS kid 重复：{kid}")
        seen.add(kid)
        secret = e.get("secret")
        if not secret or not isinstance(secret, str):
            raise SecretConfigError(f"JWT_SECRETS kid={kid} 缺少 secret")
        is_active = e.get("active", False)
        if not isinstance(is_active, bool):
            # R-2D-01：active 必须是 JSON 布尔——"false"/1 等常见配置
            # 错误不得被 bool() 静默转成 True（轮换语义被破坏）；
            # R-2D-06：错误消息只报类型不回显原值——配置误把 secret
            # 填进 active 时，原值落启动日志即泄露
            raise SecretConfigError(
                f"JWT_SECRETS kid={kid} 的 active 必须是布尔值，"
                f"实际类型: {type(is_active).__name__}")
        active_count += is_active
        normalized.append({"kid": kid, "secret": secret, "active": is_active})
    if active_count != 1:
        raise SecretConfigError(
            f"JWT_SECRETS active 标记须恰好一个（当前 {active_count} 个）")
    return normalized


class SecretStore:
    """JWT 密钥的非 dataclass 持有者（G-17）；实例不可变语义，构造即校验。"""

    def __init__(self, entries: list[dict] | None = None, *,
                 legacy_secret: str | None = None) -> None:
        if entries is None:
            entries = ([{"kid": "k1", "secret": legacy_secret,
                         "active": True}] if legacy_secret else [])
        self._entries = _normalize(entries)

    # ------------------------------------------------------------------
    # 构造入口
    # ------------------------------------------------------------------

    @classmethod
    def from_env(cls) -> "SecretStore":
        """按 §3.1 优先级解析环境变量：JWT_SECRETS（JSON 数组）优先，

        仅配 JWT_SECRET 时兼容为单元素 [{kid:"k1", active:true}]（G-04）。
        两者都未配置时抛 SecretConfigError（调用方按 R-2B-15 先行处理
        开发缺省回退）。"""
        raw = os.getenv("JWT_SECRETS")
        if raw and raw.strip():
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as e:
                raise SecretConfigError(
                    f"JWT_SECRETS 不是合法 JSON：{e.msg}") from e
            if not isinstance(data, list):
                raise SecretConfigError("JWT_SECRETS 须为 JSON 对象数组")
            return cls(entries=data)
        legacy = os.getenv("JWT_SECRET")
        if legacy:
            return cls(legacy_secret=legacy)
        raise SecretConfigError("未配置 JWT_SECRETS / JWT_SECRET")

    @classmethod
    def single(cls, secret: str, kid: str = "k1") -> "SecretStore":
        """测试/工具便捷构造：单密钥单 kid 且 active。"""
        return cls(entries=[{"kid": kid, "secret": secret, "active": True}])

    # ------------------------------------------------------------------
    # 访问口（唯一出口；不暴露内部结构）
    # ------------------------------------------------------------------

    def signing_key(self) -> tuple[str, str]:
        """签发用 (kid, secret)：active 唯一元素（构造已保证存在）。"""
        for e in self._entries:
            if e["active"]:
                return e["kid"], e["secret"]
        raise SecretConfigError("没有 active 的 JWT 密钥")  # pragma: no cover

    def verify_key(self, kid: str) -> str | None:
        """按 kid 取验签 secret；未知 kid 返回 None（调用方拒绝，防回滚）。"""
        for e in self._entries:
            if e["kid"] == kid:
                return e["secret"]
        return None

    def __deepcopy__(self, memo: dict) -> "SecretStore":
        """G-17：asdict() 对非 dataclass 字段走 copy.deepcopy——

        实例语义不可变，深拷贝返回自身，避免 secret 被复制进
        asdict 结果对象（序列化仍只经脱敏 repr）。"""
        return self

    def __copy__(self) -> "SecretStore":
        return self

    def __repr__(self) -> str:
        kids = [e["kid"] for e in self._entries]
        active = [e["kid"] for e in self._entries if e["active"]]
        return (f"SecretStore(kids={kids!r}, active={active!r},"
                " secrets=<redacted>)")
