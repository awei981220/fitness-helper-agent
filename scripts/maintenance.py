"""维护任务 CLI（上线门禁 §5.3/§6，Z4 调度挂接点）。

用法（部署侧 cron 每日调用，如 04:07——避开整点/半点）：
    BACKUP_DB_URL=postgresql+psycopg://maint:***@host/db \
        python scripts/maintenance.py

连接来源（G-05/R-2C-03）：优先环境变量 BACKUP_DB_URL（维护专用角色，
owner 或 BYPASSRLS；独立工厂、不与应用角色引擎混用），缺省回退
DATABASE_URL。运行期会校验维护角色合规（非 owner 且无 BYPASSRLS
fail-loud 拒绝，exit 1）。

输出：stdout 打印结构化 JSON 汇总（每项 status/rows/error，附
archive_stale_sessions 明细）；exit code 契约：0 全部成功 / 1 有任务
失败 / 2 锁冲突（上一轮仍在跑）。exit 非 0 即告警（runbook §6）。
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".."))

from maintenance import (  # noqa: E402
    MaintenanceLockError, MaintenanceRoleError, run_maintenance,
)


def main() -> int:
    try:
        report = run_maintenance()
    except MaintenanceLockError as exc:
        print(json.dumps({"exit_code": 2, "error": str(exc)},
                         ensure_ascii=False, indent=2))
        return 2
    except MaintenanceRoleError as exc:
        print(json.dumps({"exit_code": 1, "error": str(exc)},
                         ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2,
                     default=str))
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
