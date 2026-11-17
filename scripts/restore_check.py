"""恢复演练 CLI（上线门禁 §4.3/§6，G-07/G-16——门禁，不是可选项）。

用法（部署侧每周一次，runbook §6）：
    BACKUP_DIR=./backups BACKUP_AGE_IDENTITY=<age identity 或逗号列表> \
        python scripts/restore_check.py [--log /var/log/fitness-restore.jsonl]

取最新 .age 备份 → age 解密（identity 未配置即失败，不做"跳过算绿"）
→ 恢复临时库三层校验（schema 版本/完整性/行数 + 维护重放 G-08）→
临时产物 finally 清理。PG 路径需 pg_restore/createdb/dropdb 与
BACKUP_DB_URL 维护角色（--no-owner/--no-privileges，G-27）；factory
缺省时按 BACKUP_DB_URL 自行构造（R-3A-01）。

输出：stdout 打印结构化 JSON（校验清单）；exit code：0 全部通过 /
1 任一层失败（含工具缺失，错误信息含安装指引）。

--log <路径>（或环境变量 BACKUP_RESTORE_LOG）：每次运行追加一行
JSON 运行台账（§6 恢复演练留记录：UTC 时间/exit code/引擎/产物/
manifest 时间/校验清单/错误），成功与失败均留痕——供监控解析与
每周演练台账核对；缺省不记录（行为与旧版一致）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".."))

from backup import RestoreError, run_restore_check  # noqa: E402
from backup.core import PgToolNotFoundError  # noqa: E402
from backup.settings import BackupConfigError  # noqa: E402


def _append_log(path: str, record: dict) -> None:
    """JSONL 追加一行运行台账；目录不存在即创建，0600 创建（Unix），
    写入失败不掩盖演练本身的 exit code（台账是旁路留痕，不是校验
    层）；轮转策略（logrotate 等）由部署侧约定，见 runbook §1。"""
    try:
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--log", default=os.environ.get(
        "BACKUP_RESTORE_LOG") or None)
    # argv=None 视为无参数（单测经 sys.argv 携带 unittest 参数）；
    # 脚本入口显式传 sys.argv[1:]；未知参数严格报错（R-4A-03）
    args = parser.parse_args([] if argv is None else argv)
    started = time.time()
    try:
        result = run_restore_check()
    except (RestoreError, PgToolNotFoundError, BackupConfigError) as exc:
        if args.log:
            _append_log(args.log, {
                "ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                        time.gmtime()),
                "exit_code": 1,
                "error": str(exc),
                "duration_ms": round((time.time() - started) * 1000),
            })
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
    if args.log:
        _append_log(args.log, {
            "ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "exit_code": 0,
            "engine": result.engine,
            "artifact": result.artifact,
            "manifest_created_at": result.manifest_created_at,
            "checks": result.checks,
            "duration_ms": round((time.time() - started) * 1000),
        })
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
