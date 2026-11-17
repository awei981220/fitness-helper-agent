"""备份配置（上线门禁 §4.4，G-07/G-13/G-16/G-23）。

独立 `BackupSettings`，不复用 ApiSettings、不依赖 JWT 配置。口令类
一律运行时从环境读取：本类**不持有**数据库口令（BACKUP_DB_URL 经
校验禁含口令——userinfo password 与 query string 的 password/
passfile 一律拒绝，G-23，R-3A-06）；age identity 属部署侧 secret
（G-16），仅作构造期注入的元组持有——`__repr__` 脱敏、`__slots__`
屏蔽 `vars()`/`__dict__` 遍历（R-3A-07）；解密时 identity 落 0600
临时文件传参（见 core._age_decrypt_file）。
"""

from __future__ import annotations

import os

from sqlalchemy.engine.url import make_url

# query string 中视同口令的键（大小写不敏感，R-3A-06）
_PASSWORD_QUERY_KEYS = frozenset({"password", "passfile", "sslpassword"})


class BackupConfigError(RuntimeError):
    """备份配置非法（G-23 等）：响亮失败，不做静默降级。"""


def _validate_no_password(parsed, raw_url: str) -> None:
    """BACKUP_DB_URL 口令校验（G-23/R-3A-06）：userinfo 与 query string
    双路径——探针 `?password=topsecret` 必须被拒，不得进 repr/日志。"""
    if parsed.password:
        raise BackupConfigError(
            "BACKUP_DB_URL 禁止内嵌口令（G-23）：数据库口令只经 "
            "PGPASSWORD 环境传递，不出现在配置/argv/日志"
            f"（主机: {parsed.host} 库: {parsed.database}）")
    query = {k.lower() for k in (parsed.query or {})}
    bad = sorted(query & _PASSWORD_QUERY_KEYS)
    if bad:
        raise BackupConfigError(
            "BACKUP_DB_URL 的 query string 禁止携带口令参数"
            f"（G-23/R-3A-06）: {', '.join(bad)}——口令只经 PGPASSWORD "
            f"环境传递（主机: {parsed.host} 库: {parsed.database}）")


def _display_url(raw_url: str) -> str:
    """repr 用安全 URL：剥掉 query string 与口令，只留
    scheme://user@host:port/db（G-23：query 可能含敏感参数）。"""
    u = make_url(raw_url)
    userinfo = f"{u.username}@" if u.username else ""
    port = f":{u.port}" if u.port else ""
    return f"{u.drivername}://{userinfo}{u.host or ''}{port}/{u.database or ''}"


class BackupSettings:
    """备份配置值对象（G-07 独立配置；任何字段不持有数据库口令）。

    构造即校验 BACKUP_DB_URL 不含口令（含即 BackupConfigError，G-23）。
    `age_identities` 为逗号分隔解析后的 identity 列表（恢复侧专用，
    G-16）；`__repr__` 永不回显 identity，db_url 经 _display_url 脱敏。
    `__slots__` 使 `vars(settings)`/`__dict__` 遍历不可用（R-3A-07，
    对齐 G-17 secret 不落可遍历路径的口径）。
    """

    __slots__ = ("backup_dir", "keep_days", "age_public_key",
                 "age_identities", "db_url")

    def __init__(self, backup_dir: str = "./backups", keep_days: int = 14,
                 age_public_key: str | None = None,
                 age_identities: tuple[str, ...] = (),
                 db_url: str | None = None) -> None:
        if keep_days < 1:
            raise BackupConfigError(
                f"BACKUP_KEEP_DAYS 必须 ≥ 1，实际: {keep_days!r}")
        if db_url:
            _validate_no_password(make_url(db_url), db_url)
        self.backup_dir = backup_dir
        self.keep_days = int(keep_days)
        self.age_public_key = age_public_key
        self.age_identities = tuple(age_identities)
        self.db_url = db_url

    @classmethod
    def from_env(cls) -> "BackupSettings":
        """按 §4.4 从环境变量构造（load_dotenv 由调用方/环境保证）。"""
        keep_raw = os.getenv("BACKUP_KEEP_DAYS", "14").strip() or "14"
        try:
            keep_days = int(keep_raw)
        except ValueError as e:
            raise BackupConfigError(
                f"BACKUP_KEEP_DAYS 不是整数: {keep_raw!r}") from e
        identities = tuple(
            i.strip() for i in
            (os.getenv("BACKUP_AGE_IDENTITY") or "").split(",") if i.strip())
        return cls(
            backup_dir=os.getenv("BACKUP_DIR", "./backups"),
            keep_days=keep_days,
            age_public_key=(os.getenv("BACKUP_AGE_PUBLIC_KEY") or None),
            age_identities=identities,
            db_url=(os.getenv("BACKUP_DB_URL") or None),
        )

    def __repr__(self) -> str:
        db_url = _display_url(self.db_url) if self.db_url else None
        return (f"BackupSettings(backup_dir={self.backup_dir!r}, "
                f"keep_days={self.keep_days!r}, "
                f"age_public_key={self.age_public_key!r}, "
                f"age_identities=<redacted {len(self.age_identities)}>, "
                f"db_url={db_url!r})")
