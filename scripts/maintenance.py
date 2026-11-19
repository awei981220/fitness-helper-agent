"""维护任务 CLI（上线门禁 §5.3/§6，Z4 调度挂接点）。

用法（部署侧 cron 每日调用，如 04:07——避开整点/半点）：
    BACKUP_DB_URL=postgresql+psycopg://maint:***@host/db \
        python scripts/maintenance.py
    # 或显式指定目标库（灾难恢复 runbook §4 第 5 步/R-4A-01——
    # 覆盖 BACKUP_DB_URL 环境，杜绝误连生产库）：
    python scripts/maintenance.py --url postgresql+psycopg://maint@新库

连接来源（G-05/R-2C-03）：`--url` 显式参数优先；否则环境变量
BACKUP_DB_URL（维护专用角色，owner 或 BYPASSRLS；独立工厂、不与
应用角色引擎混用），缺省回退 DATABASE_URL。运行期会校验维护角色
合规（非 owner 且无 BYPASSRLS fail-loud 拒绝，exit 1）。

输出：stdout 打印结构化 JSON 汇总（每项 status/rows/error，附
archive_stale_sessions 明细）；exit code 契约：0 全部成功 / 1 有任务
失败 / 2 锁冲突（上一轮仍在跑）。exit 非 0 即告警（runbook §6）。

候选保留口径（R-M2-13）：记忆候选 pending 状态永不维护清理——
保留至用户确认/拒绝或账号删除（FK 级联）；已决候选
（accepted/declined）满 180 天由 purge_decided_memory_candidates
物理清除，与消息保留策略同口径。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".."))

from maintenance import (  # noqa: E402
    MaintenanceLockError, MaintenanceRoleError, run_maintenance,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    # R-4A-01：显式目标库，覆盖 BACKUP_DB_URL 环境（灾难恢复
    # runbook 在新恢复库重放维护时使用，防误连生产库）
    parser.add_argument("--url", default=None)
    args = parser.parse_args([] if argv is None else argv)
    try:
        report = run_maintenance(url=args.url)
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
    sys.exit(main(sys.argv[1:]))
