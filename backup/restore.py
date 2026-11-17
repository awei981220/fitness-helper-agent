"""恢复演练（上线门禁 §4.3，G-07/G-10/G-16/G-20/G-27）。

取最新备份 → 解密（identity 未配置即响亮失败，G-16；多 identity
依次尝试，G-22）→ 恢复到**临时库** → 三层校验：

1. schema 版本一致（alembic_version vs manifest；None==None 合法，
   init_db 建的库无版本表）；
2. 完整性：SQLite 对恢复副本 PRAGMA integrity_check；PG 产物可解析
   （pg_restore --list）+ 恢复到临时库；
3. 各表行数与 manifest 一致。

PG 恢复统一 --no-owner --no-privileges（G-27：非 owner 备份角色导出
的 custom dump 含 OWNER TO，不加时恢复必失败）。临时产物 finally
清理（G-07）；解密可注入（无 age 环境测试用假实现）。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
from dataclasses import dataclass, field

from sqlalchemy import func, inspect, select, text
from sqlalchemy.engine.url import make_url

from backup.core import (
    PgToolNotFoundError, _age_decrypt_file, _quote_ident, _sha256_file,
    count_tables_sqlite, schema_version,
)
from backup.settings import BackupSettings
from storage.engine import EngineFactory, session_scope
from storage.models import User
from storage.repository import SOFT_DELETE_GRACE_DAYS


class RestoreError(RuntimeError):
    """恢复演练失败：任一层校验不过即失败（门禁，不是可选项，§4.3）。"""


@dataclass
class RestoreResult:
    """恢复演练结果（留痕供 runbook 台账）。"""

    engine: str
    artifact: str
    manifest_created_at: str | None
    checks: list = field(default_factory=list)  # [(name, "ok"|detail)]

    @property
    def ok(self) -> bool:
        return all(c[1] == "ok" for c in self.checks)


def _load_manifest(artifact_path: str) -> dict:
    sidecar = artifact_path + ".manifest.json"
    if not os.path.exists(sidecar):
        raise RestoreError(f"备份产物缺少 manifest sidecar: {sidecar}")
    try:
        with open(sidecar, encoding="utf-8") as f:
            return json.load(f)
    except json.JSONDecodeError as e:
        raise RestoreError(
            f"manifest sidecar 损坏（非合法 JSON，G-03）: {sidecar}: {e}"
        ) from e
    except OSError as e:
        raise RestoreError(f"manifest sidecar 不可读: {sidecar}: {e}") from e


def find_latest_artifact(settings: BackupSettings) -> str:
    """备份目录内最新 .age 产物（按 mtime）；无产物即 RestoreError。"""
    if not os.path.isdir(settings.backup_dir):
        raise RestoreError(f"备份目录不存在: {settings.backup_dir}")
    ages = [os.path.join(settings.backup_dir, n)
            for n in os.listdir(settings.backup_dir) if n.endswith(".age")]
    if not ages:
        raise RestoreError(f"备份目录内无任何 .age 产物: {settings.backup_dir}")
    return max(ages, key=os.path.getmtime)


def run_restore_check(settings: BackupSettings | None = None,
                      factory: EngineFactory | None = None,
                      _decrypt_file=None) -> RestoreResult:
    """执行一次恢复演练（§4.3 三层校验，全部通过返回 RestoreResult）。

    PG 路径 factory 缺省时按 `settings.db_url`（BACKUP_DB_URL 维护
    角色）构造独立 EngineFactory 并在 finally dispose（R-3A-01——
    CLI 场景无显式 factory，此前必然失败）。
    """
    settings = settings or BackupSettings.from_env()
    decrypt = _decrypt_file or _age_decrypt_file
    if not settings.age_identities:
        raise RestoreError(
            "未配置 BACKUP_AGE_IDENTITY（G-16）：恢复演练必须能解密备份，"
            "拒绝'跳过算绿'——部署侧注入 age identity 后重试")
    artifact = find_latest_artifact(settings)
    manifest = _load_manifest(artifact)
    engine = manifest.get("engine")
    if _sha256_file(artifact) != manifest.get("artifact_sha256"):
        raise RestoreError("备份产物 SHA-256 与 manifest 不符：产物已损坏"
                           "或被篡改（G-03）")
    checks: list = [("artifact_sha256", "ok")]
    owned_factory = False
    if engine == "postgresql" and factory is None:
        if not settings.db_url:
            raise RestoreError(
                "PG 恢复演练需 BACKUP_DB_URL（维护角色）或显式 factory")
        factory = EngineFactory(settings.db_url)  # 独立实例，finally dispose
        owned_factory = True
    try:
        with tempfile.TemporaryDirectory(
                prefix="fitness-restore-") as work:  # G-07 finally 清理
            plain = os.path.join(work, "restored." +
                                 ("sqlite" if engine == "sqlite"
                                  else "dump"))
            try:
                decrypt(artifact, plain, settings.age_identities)
            except Exception as e:
                raise RestoreError(
                    f"解密失败（identity 不匹配或产物损坏）: {e}") from e
            if engine == "sqlite":
                _check_sqlite(plain, manifest, checks)
            elif engine == "postgresql":
                _check_pg(plain, manifest, settings, factory, checks)
            else:
                raise RestoreError(f"manifest 引擎未知: {engine!r}")
        return RestoreResult(engine=engine, artifact=artifact,
                             manifest_created_at=manifest.get(
                                 "created_at_utc"), checks=checks)
    finally:
        if owned_factory and factory is not None:
            factory.dispose()


def replay_maintenance_and_verify(factory: EngineFactory) -> None:
    """G-08/§4.5：恢复临时库重放一轮 run_maintenance（含到期硬删），
    再断言到期软删用户已被物理清除——保证"恢复不会复活已删除用户"
    （删除权承诺；备份保留期内副本仍含已删用户属预期，重放后必须清）。

    任一维护任务失败或仍有到期未硬删用户 → RestoreError。
    """
    from datetime import datetime, timedelta, timezone

    from maintenance import run_maintenance

    report = run_maintenance(factory=factory)
    if report.exit_code != 0:
        raise RestoreError(
            "恢复临时库重放维护失败（G-08）："
            f"{report.to_dict()}")
    now = datetime.now(timezone.utc).replace(tzinfo=None)  # 库内 UTC naive
    with session_scope(factory=factory) as s:
        due = s.execute(
            select(func.count()).select_from(User).where(
                User.deleted_at.is_not(None),
                User.deleted_at <= now
                - timedelta(days=SOFT_DELETE_GRACE_DAYS))).scalar_one()
    if due:
        raise RestoreError(
            f"恢复临时库重放维护后仍有 {due} 个到期软删用户未硬删"
            "（G-08：恢复复活了已删除用户）")


def _check_sqlite(path: str, manifest: dict, checks: list) -> None:
    """SQLite 恢复副本：integrity_check + schema 版本 + 行数（§4.3）
    + 维护重放（G-08）。"""
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        if rows != [("ok",)]:
            raise RestoreError(
                f"恢复副本 integrity_check 失败: {[r[0] for r in rows][:5]}")
        checks.append(("integrity_check", "ok"))
        ver = None
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "alembic_version" in names:
            ver = conn.execute(
                "SELECT version_num FROM alembic_version").fetchone()[0]
        if ver != manifest.get("schema_version"):
            raise RestoreError(
                "schema 版本不一致（§4.3 第 1 层）：恢复副本 "
                f"{ver!r} != manifest {manifest.get('schema_version')!r}")
        checks.append(("schema_version", "ok"))
        counts = count_tables_sqlite(path)
        for table, expect in (manifest.get("tables") or {}).items():
            actual = counts.get(table)
            if actual != expect:
                raise RestoreError(
                    f"表 {table} 行数与 manifest 不符（§4.3 第 3 层）:"
                    f" 恢复副本 {actual} != manifest {expect}")
        checks.append(("table_counts", "ok"))
        # G-08/§4.5：重放维护（到期硬删），断言不复活已删用户
        tf = EngineFactory(f"sqlite:///{os.path.abspath(path)}")
        try:
            replay_maintenance_and_verify(tf)
        finally:
            tf.dispose()
        checks.append(("maintenance_replay", "ok"))
    finally:
        conn.close()


def _pg_restore_tools() -> None:
    missing = [t for t in ("pg_restore", "createdb", "dropdb")
               if not shutil.which(t)]
    if missing:
        raise PgToolNotFoundError(
            f"PG 恢复工具缺失: {', '.join(missing)}（需 PostgreSQL 客户端"
            "工具包；容器部署挂客户端工具镜像或 sidecar）")


def _check_pg(path: str, manifest: dict, settings: BackupSettings,
              factory: EngineFactory | None, checks: list) -> None:
    """PG：产物可解析（--list）→ 临时库恢复（--no-owner/--no-privileges，
    G-27）→ schema 版本 + 行数校验 → finally dropdb（G-07）。"""
    _pg_restore_tools()
    if factory is None:
        raise RestoreError("PG 恢复演练需显式传入维护角色 factory")
    r = subprocess.run(["pg_restore", "--list", path],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RestoreError(f"pg_restore --list 解析失败: {r.stderr[:200]}")
    checks.append(("pg_restore_list", "ok"))

    base = make_url(factory.url)
    tmp_db = f"fitness_restore_{os.urandom(4).hex()}_test"  # _test 安全约定
    tmp_url = base.set(database=tmp_db)
    try:
        r = subprocess.run(["createdb", "-h", base.host,
                            *( ["-p", str(base.port)] if base.port else [] ),
                            *( ["-U", base.username] if base.username else [] ),
                            tmp_db],
                           capture_output=True, text=True,
                           env=dict(os.environ))  # PGPASSWORD 透传
        if r.returncode != 0:
            raise RestoreError(f"createdb 临时库失败: {r.stderr[:200]}")
        r = subprocess.run(
            ["pg_restore", "--no-owner", "--no-privileges",
             "-d", tmp_db, "-h", base.host,
             *(["-p", str(base.port)] if base.port else []),
             *(["-U", base.username] if base.username else []),
             path], capture_output=True, text=True, env=dict(os.environ))
        if r.returncode != 0:
            raise RestoreError(f"pg_restore 恢复到临时库失败: {r.stderr[:200]}")
        checks.append(("pg_restore_tmpdb", "ok"))
        tf = EngineFactory(str(tmp_url))
        try:
            ver = schema_version(tf)
            if ver != manifest.get("schema_version"):
                raise RestoreError(
                    "schema 版本不一致：恢复临时库 "
                    f"{ver!r} != manifest {manifest.get('schema_version')!r}")
            checks.append(("schema_version", "ok"))
            with tf.engine.connect() as c:
                existing = set(inspect(c).get_table_names())
                for table, expect in (manifest.get("tables") or {}).items():
                    if table not in existing:
                        raise RestoreError(f"恢复临时库缺表: {table}")
                    actual = c.execute(text(
                        f"SELECT count(*) FROM {_quote_ident(table)}")
                    ).scalar_one()
                    if actual != expect:
                        raise RestoreError(
                            f"表 {table} 行数不符: 恢复 {actual} != "
                            f"manifest {expect}")
            checks.append(("table_counts", "ok"))
            # G-08/§4.5：重放维护（到期硬删），断言不复活已删用户
            # （临时库属维护角色，过 G-05 守卫）
            replay_maintenance_and_verify(tf)
            checks.append(("maintenance_replay", "ok"))
        finally:
            tf.dispose()
    finally:
        subprocess.run(["dropdb", "--if-exists", "-h", base.host,
                        *( ["-p", str(base.port)] if base.port else [] ),
                        *( ["-U", base.username] if base.username else [] ),
                        tmp_db], capture_output=True, text=True,
                       env=dict(os.environ))
