"""恢复演练 CLI（上线门禁 §4.3，G-07/G-16——门禁，不是可选项）。

用法（部署侧每周一次，runbook §6）：
    BACKUP_DIR=./backups BACKUP_AGE_IDENTITY=<age identity 或逗号列表> \
        python scripts/restore_check.py

取最新 .age 备份 → age 解密（identity 未配置即失败，不做"跳过算绿"）
→ 恢复临时库三层校验（schema 版本/完整性/行数，§4.3）→ 临时产物
finally 清理。PG 路径需 pg_restore/createdb/dropdb 与 BACKUP_DB_URL
维护角色（--no-owner/--no-privileges，G-27）；factory 缺省时按
BACKUP_DB_URL 自行构造（R-3A-01）。

输出：stdout 打印结构化 JSON（校验清单）；exit code：0 全部通过 /
1 任一层失败（含工具缺失，错误信息含安装指引）。
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".."))

from backup import RestoreError, run_restore_check  # noqa: E402
from backup.core import PgToolNotFoundError  # noqa: E402
from backup.settings import BackupConfigError  # noqa: E402


def main() -> int:
    try:
        result = run_restore_check()
    except (RestoreError, PgToolNotFoundError, BackupConfigError) as exc:
        print(json.dumps({"exit_code": 1, "error": str(exc)},
                         ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({
        "exit_code": 0,
        "engine": result.engine,
        "artifact": result.artifact,
        "manifest_created_at": result.manifest_created_at,
        "checks": result.checks,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
