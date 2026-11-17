"""备份 CLI（上线门禁 §4/§6，Z4 调度挂接点：cron 每日 03:17）。

用法（部署侧 cron）：
    BACKUP_DB_URL=postgresql+psycopg://maint@host/db \
    PGPASSWORD=*** BACKUP_AGE_PUBLIC_KEY=age1... \
        python scripts/backup.py

连接来源：优先环境变量 BACKUP_DB_URL（维护专用角色，禁含口令，G-23；
口令只经 PGPASSWORD 传递），缺省回退 DATABASE_URL。

输出：stdout 打印结构化 JSON（产物路径/manifest/SHA-256/行数摘要）；
exit code 契约：0 成功 / 1 备份失败（含配置非法）/ 2 锁冲突（上一轮
仍在跑）/ 3 外部工具缺失（age 或 pg_dump，输出安装指引）。非 0 即
告警（runbook §6）。
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".."))

from backup import (  # noqa: E402
    AgeNotFoundError, BackupError, BackupLockError, PgToolNotFoundError,
    run_backup,
)
from backup.settings import BackupConfigError  # noqa: E402


def main() -> int:
    try:
        result = run_backup()
    except BackupLockError as exc:
        print(json.dumps({"exit_code": 2, "error": str(exc)},
                         ensure_ascii=False, indent=2))
        return 2
    except (AgeNotFoundError, PgToolNotFoundError) as exc:
        print(json.dumps({"exit_code": 3, "error": str(exc)},
                         ensure_ascii=False, indent=2))
        return 3
    except (BackupError, BackupConfigError) as exc:
        print(json.dumps({"exit_code": 1, "error": str(exc)},
                         ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({
        "exit_code": 0,
        "engine": result.engine,
        "artifact": result.artifact,
        "manifest": result.manifest,
        "artifact_sha256": result.artifact_sha256,
        "schema_version": result.schema_version,
        "tables": result.tables,
        "bytes_written": result.bytes_written,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
