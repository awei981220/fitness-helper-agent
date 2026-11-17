"""备份主流程（上线门禁 §2.3/§4.1/§4.2，G-03/G-05/G-20/G-22/G-23/G-26）。

SQLite：wal_checkpoint(TRUNCATE)（busy≠0 重试后失败）→ sqlite3 在线
备份 API → 对副本 integrity_check → age 加密；`:memory:` 拒绝（G-20）。
PG：维护角色守卫（G-05）+ 会话级 advisory 锁（与清理互斥，G-26）→
pg_dump --format=custom（PGPASSWORD 环境传递，argv 无口令，G-23）→
age 加密；pg_dump 缺失退出码 3 语义由 CLI 映射（PgToolNotFoundError）。

加密经 `_encrypt_file` 可注入（默认真实 age CLI）——无 age 环境也能
全链路测试；任何路径失败都不留明文产物（fail-closed，G-22）。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import inspect, text
from sqlalchemy.engine.url import make_url

from maintenance.runner import (
    MaintenanceLockError, assert_maintenance_role, maintenance_file_lock,
    pg_global_lock,
)
from storage.engine import EngineFactory, get_database_url
from storage.models import Base
from storage.engine import session_scope
from backup.settings import BackupConfigError, BackupSettings


class BackupError(RuntimeError):
    """备份失败（基类）：部分产物已在 finally 清理，无明文残留。"""


class BackupLockError(BackupError):
    """备份/清理与维护互斥锁冲突（G-26：同 §5.3 锁，上一轮仍在跑）。"""


class AgeNotFoundError(BackupError):
    """age CLI 缺失（G-22）：响亮失败，绝不回退明文备份。"""


class PgToolNotFoundError(BackupError):
    """pg_dump/createdb/dropdb/pg_restore 缺失：CLI 映射退出码 3 + 安装指引。"""


@dataclass
class BackupResult:
    """单次备份结果（scripts/backup.py 序列化为 JSON 供调度留痕）。"""

    engine: str                       # "sqlite" | "postgresql"
    artifact: str                     # .age 产物绝对路径
    manifest: str                     # sidecar manifest 路径
    artifact_sha256: str
    schema_version: str | None
    tables: dict = field(default_factory=dict)
    bytes_written: int = 0


@dataclass
class CleanupResult:
    """滚动清理结果（G-26）。"""

    removed: list
    kept: list


# ---------------------------------------------------------------------------
# 公共小工具
# ---------------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _ensure_backup_dir(settings: BackupSettings) -> None:
    os.makedirs(settings.backup_dir, exist_ok=True)
    try:
        os.chmod(settings.backup_dir, stat.S_IRWXU)  # 0700（§2.3）
    except OSError:
        pass  # Windows 权限位弱化：显式设置过即可


def _chmod600(path: str) -> None:
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)  # 0600（§2.3）
    except OSError:
        pass


def business_table_names() -> list[str]:
    """14 张业务表（storage.models 单一事实源）。"""
    return sorted(Base.metadata.tables.keys())


def _quote_ident(name: str) -> str:
    if not name.replace("_", "").isalnum():
        raise BackupError(f"非法表名，拒绝拼接 SQL: {name!r}")
    return f'"{name}"'


def schema_version(factory: EngineFactory) -> str | None:
    """源库 schema 版本（alembic_version.version_num；无表则 None）。

    init_db（create_all）建的测试库无 alembic_version，属合法 None。
    """
    with factory.engine.connect() as c:
        if not inspect(c).has_table("alembic_version"):
            return None
        return c.execute(text("SELECT version_num FROM alembic_version")) \
            .scalar_one_or_none()


def count_tables_sqlite(path: str) -> dict[str, int]:
    """对 SQLite 文件按表计数（副本校验用，G-03）。"""
    conn = sqlite3.connect(path)
    try:
        return _count_tables_conn(conn)
    finally:
        conn.close()


def _count_tables_conn(conn: sqlite3.Connection) -> dict[str, int]:
    """在指定连接上按表计数——读事务内调用时与 backup 同一快照（G-03）。"""
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")]
    out = {}
    for n in sorted(names):
        out[n] = conn.execute(
            f"SELECT count(*) FROM {_quote_ident(n)}").fetchone()[0]
    return out


def count_tables_factory(factory: EngineFactory) -> dict[str, int]:
    """对活库按表计数（业务表全集 + 存在的 alembic_version）。"""
    names = business_table_names()
    with factory.engine.connect() as c:
        existing = set(inspect(c).get_table_names())
        out = {}
        for n in names:
            if n in existing:
                out[n] = c.execute(
                    text(f"SELECT count(*) FROM {_quote_ident(n)}")
                ).scalar_one()
        if "alembic_version" in existing:
            out["alembic_version"] = c.execute(
                text("SELECT count(*) FROM \"alembic_version\"")).scalar_one()
        return out


def _stable_counts_factory(factory: EngineFactory,
                           attempts: int = 3) -> dict[str, int]:
    """源库计数稳定值（R-3A-03/R-3A-11）：连续两次采样相同才返回。

    pg_dump 产物对应备份完成时刻的源库；dump 内容无法不恢复即读，
    manifest 记录稳定计数作为该时刻的最佳可观测值，内容级核验由
    restore_check（恢复到临时库逐表比对）兜底。

    R-3A-11：持续不稳定（attempts 次采样无一重复）抛 BackupError，
    G-03 fail-closed——不记录中间态计数，避免 manifest 记错值后
    恢复校验才暴露、备份本身却已判成功。
    """
    import time
    last: dict | None = None
    for i in range(attempts):
        cur = count_tables_factory(factory)
        if cur == last:
            return cur
        last = cur
        if i < attempts - 1:
            time.sleep(0.05)
    raise BackupError(
        "源库表计数持续不稳定（连续采样无一相同）：备份期间写入过频，"
        "拒绝记录中间态 manifest（G-03 fail-closed，R-3A-11）")


# ---------------------------------------------------------------------------
# age 加解密（可注入：_encrypt_file / _decrypt_file）
# ---------------------------------------------------------------------------

def _age_cli() -> str:
    exe = shutil.which("age")
    if not exe:
        raise AgeNotFoundError(
            "age CLI 缺失（G-22）：备份产物必须 age 加密，绝不回退明文。"
            "安装：brew install age / apt install age / "
            "https://age-encryption.org")
    return exe


def _age_encrypt_file(plain_path: str, artifact_path: str,
                      public_key: str) -> None:
    """age 加密（公钥入 argv 无妨——公钥非 secret；明文在完成后删除）。"""
    exe = _age_cli()
    r = subprocess.run([exe, "-r", public_key, "-o", artifact_path,
                        plain_path], capture_output=True, text=True)
    if r.returncode != 0:
        raise BackupError(
            f"age 加密失败（rc={r.returncode}）: {r.stderr.strip()[:200]}")


def _age_decrypt_file(artifact_path: str, plain_path: str,
                      identities: tuple[str, ...]) -> None:
    """依次尝试多 identity 解密（G-22 轮换）；identity 经 0600 临时文件
    传递，不落 argv（G-16）。"""
    exe = _age_cli()
    last_err = ""
    for ident in identities:
        fd, ident_path = tempfile.mkstemp(prefix="age-ident-")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(ident + "\n")
            _chmod600(ident_path)
            r = subprocess.run([exe, "-d", "-i", ident_path, "-o",
                                plain_path, artifact_path],
                               capture_output=True, text=True)
            if r.returncode == 0:
                return
            last_err = r.stderr.strip()[:200]
        finally:
            try:
                os.remove(ident_path)
            except OSError:
                pass
    raise BackupError(f"age 解密失败（已尝试 {len(identities)} 个 identity）"
                      f"{': ' + last_err if last_err else ''}")


def _age_fingerprint(public_key: str) -> str:
    """age 公钥指纹：bech32（hrp=age）解码载荷的 SHA-256；解码失败回退
    原始串 SHA-256（前缀区分），保证任何输入都有确定性指纹。"""
    data = None
    try:
        hrp, payload = _bech32_decode(public_key.strip())
        if hrp == "age" and payload:
            data = bytes(payload)
    except Exception:
        data = None
    if data is None:
        return "sha256:" + hashlib.sha256(
            public_key.strip().encode()).hexdigest()
    return "age-sha256:" + hashlib.sha256(data).hexdigest()


# --- bech32（BIP-0173）解码，供公钥指纹使用 ---

_BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_BECH32_REV = {c: i for i, c in enumerate(_BECH32_CHARSET)}
_BECH32_GEN = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)


def _bech32_polymod(values: list[int]) -> int:
    chk = 1
    for v in values:
        b = chk >> 25
        chk = (chk & 0x1FFFFFF) << 5 ^ v
        for i in range(5):
            chk ^= _BECH32_GEN[i] if (b >> i) & 1 else 0
    return chk


def _bech32_hrp_expand(hrp: str) -> list[int]:
    return [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]


def _bech32_decode(s: str) -> tuple[str, list[int]]:
    if not s or any(ord(c) < 33 or ord(c) > 126 for c in s):
        raise ValueError("非法 bech32 字符")
    s = s.lower()
    pos = s.rfind("1")
    if pos < 1 or pos + 7 > len(s):
        raise ValueError("非法 bech32 结构")
    hrp, data = s[:pos], s[pos + 1:]
    vals = [_BECH32_REV[c] for c in data]
    if _bech32_polymod(_bech32_hrp_expand(hrp) + vals) != 1:
        raise ValueError("bech32 校验和失败")
    # 8→5 位转换（去掉 6 字符校验和）
    acc, bits, out = 0, 0, []
    for v in vals[:-6]:
        acc = (acc << 5) | v
        bits += 5
        if bits >= 8:
            bits -= 8
            out.append((acc >> bits) & 0xFF)
    return hrp, out


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# SQLite 在线备份
# ---------------------------------------------------------------------------

def _sqlite_checkpoint(source_path: str, retries: int = 3) -> None:
    """wal_checkpoint(TRUNCATE)：busy≠0 短重试，仍失败即整体失败。"""
    import time
    conn = sqlite3.connect(source_path)
    try:
        for attempt in range(retries):
            busy, _log, _ck = conn.execute(
                "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy == 0:
                return
            if attempt < retries - 1:
                time.sleep(0.05)
        raise BackupError(
            f"wal_checkpoint(TRUNCATE) 持续 busy={busy}（有连接阻塞"
            f"checkpoint），拒绝在不一致窗口内备份: {source_path}")
    finally:
        conn.close()


def _sqlite_online_copy(source_path: str, target_path: str) -> None:
    """SQLite 官方在线一致性备份 API（等价 VACUUM INTO，§4.1）。

    不依赖"部署侧保证无并发写"：副本事务一致，内容对应备份完成
    时刻的源库（备份期间源库被修改会自动重启拷贝）。
    """
    src = sqlite3.connect(source_path)
    try:
        dst = sqlite3.connect(target_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _sqlite_integrity_check(path: str) -> None:
    """integrity_check 对**备份副本**执行（不对源库长锁，§4.1）。

    副本损坏到无法解析（非数据库文件）统一映射 BackupError——备份
    失败须走结构化出口（CLI exit 1），不得漏 traceback 语义。"""
    try:
        conn = sqlite3.connect(path)
        try:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
        finally:
            conn.close()
    except sqlite3.DatabaseError as e:
        raise BackupError(f"备份副本无法解析（integrity_check）: {e}") from e
    if rows != [("ok",)]:
        raise BackupError(
            f"备份副本 integrity_check 失败: {[r[0] for r in rows][:5]}")


# ---------------------------------------------------------------------------
# 备份主流程
# ---------------------------------------------------------------------------

def _resolve_factory(settings: BackupSettings,
                     factory: EngineFactory | None) -> EngineFactory:
    if factory is not None:
        return factory
    if settings.db_url:
        return EngineFactory(settings.db_url)  # 独立实例，不进全局缓存
    return EngineFactory(get_database_url())


def run_backup(settings: BackupSettings | None = None,
               factory: EngineFactory | None = None,
               now: datetime | None = None,
               _encrypt_file=None,
               _hooks: dict | None = None) -> BackupResult:
    """执行一次整库备份（§4.1/§4.2）。

    - fail-closed：未配置 age 公钥 / age CLI 缺失 → 报错且无产物（G-22）；
    - G-03：备份完成即核对副本行数与源库一致（源库计数短重试 + 整副本
      重拷一轮，静态后仍不符判截断——并发写入下副本可能落在中间态）；
    - 加密可注入（测试用假实现）；明文临时件 finally 删除。
    """
    settings = settings or BackupSettings.from_env()
    if not settings.age_public_key:
        raise BackupConfigError(
            "未配置 BACKUP_AGE_PUBLIC_KEY（G-22 fail-closed）：拒绝产出"
            "明文备份——配置 age 公钥（age-keygen 生成）后重试")
    encrypt = _encrypt_file or _age_encrypt_file
    f = _resolve_factory(settings, factory)
    kind = f.engine.dialect.name
    if kind == "sqlite" and not f.is_file_sqlite():
        raise BackupError(
            "拒绝备份 :memory: SQLite 库（G-20）：内存库无文件可备份")
    if kind not in ("sqlite", "postgresql"):
        raise BackupError(f"不支持的引擎: {kind}")

    _ensure_backup_dir(settings)
    stamp = _ts(now or _utcnow())
    suffix = "sqlite" if kind == "sqlite" else "dump"
    artifact = os.path.join(
        settings.backup_dir, f"fitness-backup-{stamp}.{suffix}.age")
    manifest_path = artifact + ".manifest.json"

    if kind == "sqlite":
        result = _run_sqlite_backup(settings, f, artifact, manifest_path,
                                    encrypt, _hooks or {})
    else:
        result = _run_pg_backup(settings, f, artifact, manifest_path,
                                encrypt)
    return result


def _write_manifest(path: str, *, created_at: datetime, engine: str,
                    schema_version: str | None, tables: dict,
                    artifact: str, artifact_sha256: str,
                    public_key: str) -> None:
    doc = {
        "created_at_utc": created_at.astimezone(timezone.utc).isoformat(),
        "engine": engine,
        "schema_version": schema_version,
        "tables": tables,
        "artifact": os.path.basename(artifact),
        "artifact_sha256": artifact_sha256,
        "age_fingerprint": _age_fingerprint(public_key),
    }
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(doc, fp, ensure_ascii=False, indent=2, sort_keys=True)
        fp.write("\n")
    _chmod600(path)


def _verify_counts_against_source(copy_path: str, source_path: str,
                                  attempts: int = 3) -> None:
    """G-03：备份副本行数须与源库一致。

    在线备份 API 保证副本事务一致、内容对应备份完成时刻的源库；
    与活库核对时允许窗口内并发提交——源库计数短重试，稳定后仍
    不符才判截断（副本不可变，只重计源库）。"""
    import time
    counts_copy = count_tables_sqlite(copy_path)
    last: dict | None = None
    for i in range(attempts):
        last = count_tables_sqlite(source_path)
        if last == counts_copy:
            return
        if i < attempts - 1:
            time.sleep(0.05)
    raise BackupError(
        "G-03 行数核对失败：备份副本与源库行数不一致"
        f"（副本 {counts_copy} / 源库 {last}），视为截断备份")


def _run_sqlite_backup(settings, factory, artifact, manifest_path,
                       encrypt, hooks) -> BackupResult:
    source_path = os.path.abspath(make_url(factory.url).database)
    plain_tmp = artifact[:-4]  # 去掉 .age：明文临时件
    try:
        # G-26：与维护/清理同一把运行目录文件锁，备份期间禁并发维护
        with maintenance_file_lock():
            _sqlite_checkpoint(source_path)
            hook = hooks.get("after_checkpoint")
            if hook:
                hook()  # 测试并发写入注入点
            # G-03：副本须与源库行数一致。在线备份副本对应备份完成时刻；
            # 并发写入可能让副本落在中间态——源库计数短重试 + 整副本重拷
            # 一轮（静态后仍不符才判截断）
            for attempt in range(2):
                _sqlite_online_copy(source_path, plain_tmp)
                _sqlite_integrity_check(plain_tmp)
                try:
                    _verify_counts_against_source(plain_tmp, source_path)
                    break
                except BackupError:
                    if attempt == 1:
                        raise
            counts_copy = count_tables_sqlite(plain_tmp)
            ver = schema_version(factory)
            encrypt(plain_tmp, artifact, settings.age_public_key)
            _chmod600(artifact)
            digest = _sha256_file(artifact)
            _write_manifest(manifest_path, created_at=_utcnow(),
                            engine="sqlite", schema_version=ver,
                            tables=counts_copy, artifact=artifact,
                            artifact_sha256=digest,
                            public_key=settings.age_public_key)
            return BackupResult(
                engine="sqlite", artifact=artifact, manifest=manifest_path,
                artifact_sha256=digest, schema_version=ver,
                tables=counts_copy,
                bytes_written=os.path.getsize(artifact))
    except MaintenanceLockError as e:
        raise BackupLockError(str(e)) from e
    except Exception:
        for p in (artifact, manifest_path):
            try:
                os.remove(p)
            except OSError:
                pass
        raise
    finally:
        try:
            os.remove(plain_tmp)  # 明文不落盘（§2.3）
        except OSError:
            pass


def _pg_conninfo(url: str) -> str:
    """pg_dump/pg_restore 连接串：只含 host/port/user/dbname——口令经
    PGPASSWORD 环境传递，绝不进 argv（G-23）。"""
    u = make_url(url)
    parts = [f"host={u.host}", f"dbname={u.database}"]
    if u.port:
        parts.append(f"port={u.port}")
    if u.username:
        parts.append(f"user={u.username}")
    return " ".join(parts)


def _run_pg_backup(settings, factory, artifact, manifest_path,
                   encrypt) -> BackupResult:
    if not shutil.which("pg_dump"):
        raise PgToolNotFoundError(
            "pg_dump 缺失：PG 备份需要 PostgreSQL 客户端工具"
            "（postgresql-client / postgresql<ver>-client）；"
            "容器部署请挂客户端工具镜像或 sidecar")
    # G-05：维护/备份专用角色守卫（RLS 表在应用角色下 pg_dump 漏数据）
    with session_scope(factory=factory) as s:
        assert_maintenance_role(s)
    conninfo = _pg_conninfo(factory.url)
    plain_tmp = artifact[:-4]
    session = factory.sessionmaker()
    try:
        # G-26/R-3A-02：与清理/维护整轮共用 PG 全局会话锁
        with pg_global_lock(session):
            r = subprocess.run(
                ["pg_dump", "--format=custom", "--file", plain_tmp,
                 conninfo], capture_output=True, text=True,
                env=dict(os.environ))  # PGPASSWORD 透传，本进程不设置
            if r.returncode != 0:
                raise BackupError(
                    f"pg_dump 失败（rc={r.returncode}）: "
                    f"{r.stderr.strip()[:200]}")
            # R-3A-03：manifest 取 dump 完成后的源库稳定计数（而非
            # 备份前计数——并发写场景下与 dump 内容可能脱节）
            counts = _stable_counts_factory(factory)
            ver = schema_version(factory)
            encrypt(plain_tmp, artifact, settings.age_public_key)
            _chmod600(artifact)
            digest = _sha256_file(artifact)
            _write_manifest(manifest_path, created_at=_utcnow(),
                            engine="postgresql", schema_version=ver,
                            tables=counts, artifact=artifact,
                            artifact_sha256=digest,
                            public_key=settings.age_public_key)
            return BackupResult(
                engine="postgresql", artifact=artifact,
                manifest=manifest_path, artifact_sha256=digest,
                schema_version=ver, tables=counts,
                bytes_written=os.path.getsize(artifact))
    except MaintenanceLockError as e:
        raise BackupLockError(str(e)) from e
    except Exception:
        # R-3A-08：PG 路径失败同样不得残留半成品 .age/manifest
        for p in (artifact, manifest_path):
            try:
                os.remove(p)
            except OSError:
                pass
        raise
    finally:
        try:
            session.close()
        except Exception:
            pass
        try:
            os.remove(plain_tmp)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 滚动清理（G-26）
# ---------------------------------------------------------------------------

def cleanup_backups(settings: BackupSettings | None = None,
                    now: datetime | None = None,
                    factory: EngineFactory | None = None) -> CleanupResult:
    """滚动清理：只删 mtime < now-keep_days 的产物；最新一份 .age
    永不删除；与备份/维护互斥——SQLite 用同一把运行目录文件锁，
    PG 用同一把全局会话 advisory 锁（G-26/R-3A-02）。

    R-3A-12：factory 可注入——显式传入时按 factory 的引擎选锁，
    避免"settings.db_url 与实际库不一致"时走错锁路径；调用方持有
    的 factory 不代为 dispose，内部自建的一次性 factory finally
    dispose。
    """
    settings = settings or BackupSettings.from_env()
    _ensure_backup_dir(settings)
    cutoff = (now or _utcnow()) - timedelta(days=settings.keep_days)
    owned = False
    if factory is None:
        factory = EngineFactory(settings.db_url or get_database_url())
        owned = True
    try:
        if make_url(factory.url).get_backend_name() == "postgresql":
            session = factory.sessionmaker()
            try:
                with pg_global_lock(session):
                    return _cleanup_dir(settings, cutoff)
            finally:
                session.close()
        with maintenance_file_lock():
            return _cleanup_dir(settings, cutoff)
    except MaintenanceLockError as e:
        raise BackupLockError(str(e)) from e
    finally:
        if owned:
            factory.dispose()


def _cleanup_dir(settings: BackupSettings,
                 cutoff: datetime) -> CleanupResult:
    """清理动作本体（持锁后调用）：删窗口外产物及其 manifest sidecar。"""
    ages = [os.path.join(settings.backup_dir, n)
            for n in os.listdir(settings.backup_dir)
            if n.endswith(".age")]
    newest = max(ages, key=os.path.getmtime) if ages else None
    removed, kept = [], []
    for p in ages:
        if p == newest or os.path.getmtime(p) >= cutoff.timestamp():
            kept.append(os.path.basename(p))
            continue
        os.remove(p)
        removed.append(os.path.basename(p))
        sidecar = p + ".manifest.json"
        if os.path.exists(sidecar):
            os.remove(sidecar)
    return CleanupResult(removed=removed, kept=kept)
