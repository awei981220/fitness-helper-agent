"""maintenance —— 数据保留维护任务编排（上线门禁方案设计 §5.3，G-06/G-21/Z4）

对外入口 `run_maintenance`：每项任务独立事务、独立返回值（失败一项
不影响其余，汇总含每项行数与错误）；重入互斥——PostgreSQL 用
pg_advisory_xact_lock（事务级，随任务事务自动释放，异常不泄漏锁），
SQLite 用运行目录文件锁（获取失败即整体退出，上一轮仍在跑）。

exit code 契约（scripts/maintenance.py CLI，部署侧 cron 每日调用）：
0 全部成功 / 1 有任务失败（部分失败）/ 2 锁冲突（含部分任务被跳过）。
1 优先于 2：失败比跳过更严重，运维先看到失败。
"""

from maintenance.runner import (
    MaintenanceLockError, MaintenanceRoleError, TaskResult,
    assert_maintenance_role, maintenance_file_lock, pg_global_lock,
    run_maintenance,
)

__all__ = ["MaintenanceLockError", "MaintenanceRoleError", "TaskResult",
           "assert_maintenance_role", "maintenance_file_lock",
           "pg_global_lock", "run_maintenance"]
