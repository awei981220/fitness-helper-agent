"""backup —— 每日整库逻辑备份 + age 静态加密 + 恢复演练（上线门禁 §2.3/§4）。

- `run_backup`：SQLite 经 wal_checkpoint(TRUNCATE) + sqlite3 在线备份 API；
  PostgreSQL 经 pg_dump --format=custom（专用维护角色，G-05）；产物统一
  age 加密（未配置公钥/CLI 缺失一律 fail-closed，不回退明文，G-22）；
  sidecar manifest 记录行数/SHA-256/公钥指纹，备份完成即核对（G-03）。
- `cleanup_backups`：滚动清理（G-26：只删窗口内产物、最新一份永不删、
  与备份互斥同一把锁）。
- `run_restore_check`：取最新备份解密到临时库做三层校验（§4.3），
  临时产物 finally 清理（G-07）。

exit code 契约见 scripts/backup.py / scripts/restore_check.py /
scripts/backup_freshness.py（部署侧 cron 与告警挂接，§6 runbook）。
"""

from backup.core import (
    AgeNotFoundError, BackupConfigError, BackupError, BackupLockError,
    BackupResult, PgToolNotFoundError, cleanup_backups, run_backup,
)
from backup.restore import RestoreError, RestoreResult, run_restore_check
from backup.settings import BackupSettings

__all__ = [
    "AgeNotFoundError", "BackupConfigError", "BackupError", "BackupLockError",
    "BackupResult", "BackupSettings", "PgToolNotFoundError", "RestoreError",
    "RestoreResult", "cleanup_backups", "run_backup", "run_restore_check",
]
