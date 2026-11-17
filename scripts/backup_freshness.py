"""备份新鲜度检查 CLI（上线门禁 §6/G-26，监控挂接点）。

用法（cron 每日多次或随监控探针调用）：
    BACKUP_DIR=./backups python scripts/backup_freshness.py

exit code 契约：24 小时内存在新 .age 产物为 0，否则 1（备份目录缺失、
无产物、产物全部过期均返回 1——沉默即断备，非 0 即告警）。
"""

from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".."))

from backup.settings import BackupConfigError, BackupSettings  # noqa: E402

FRESH_SECONDS = 24 * 3600  # RPO ≤ 24h（§6）：每日全量


def main() -> int:
    try:
        settings = BackupSettings.from_env()
    except BackupConfigError as exc:  # R-3A-09：配置异常输出 JSON 而非 traceback
        print(json.dumps({"exit_code": 1, "error": str(exc)},
                         ensure_ascii=False))
        return 1
    if not os.path.isdir(settings.backup_dir):
        print(f"备份目录不存在: {settings.backup_dir}")
        return 1
    cutoff = time.time() - FRESH_SECONDS
    for name in os.listdir(settings.backup_dir):
        if name.endswith(".age") and \
                os.path.getmtime(os.path.join(settings.backup_dir, name)) \
                >= cutoff:
            print(f"OK: {name}")
            return 0
    print("备份新鲜度检查失败：24 小时内无新 .age 产物")
    return 1


if __name__ == "__main__":
    sys.exit(main())
