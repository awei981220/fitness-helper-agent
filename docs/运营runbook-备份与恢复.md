# 运营 runbook：备份与恢复（上线门禁 §6，G-09）

> 适用对象：运维/值班。代码侧契约见 `docs/上线门禁方案设计.md`
> §4/§6；部署侧前置条件与验收证据见 `docs/部署与上线检查清单.md`。
> 本文只写操作：每项给出命令、判读与处置。

## 1. 日常监控（每日）

| 探针 | 命令 | 判读 | 非 0 处置 |
|---|---|---|---|
| 备份产物 | `python scripts/backup_freshness.py`（每日多次） | 24 小时内新 `.age` 产物存在为 0 | 查 `/var/log/fitness-backup.log`：备份 cron 是否运行、exit code 是什么 |
| 恢复演练台账 | 核对 `BACKUP_RESTORE_LOG`（JSONL）最近一次记录的 `ts_utc` | 7 天内有新行且 `exit_code=0` | 超过 7 天无成功记录 → 立即手动跑一次 §3 |
| 维护任务 | 每日 04:07 cron 输出 | exit 0；JSON 汇总每项 `status=ok` | 见 §5 |

告警挂接约定（§8 非目标，实现由部署侧选择）：以上三探针**非 0 即告警**
（邮件/webhook）；`scripts/` 各 CLI 保证 stdout 为结构化 JSON、
exit code 语义稳定，可直接被监控解析。

台账文件约定：`BACKUP_RESTORE_LOG` JSONL 创建权限 0600，只含
产物路径/行数/校验结果等元数据，**不含密钥与口令**；轮转由部署侧
接 logrotate（或等价物），保留 ≥ 90 天以备审计核对。

## 2. 备份失败处置（`scripts/backup.py`）

exit code 契约：**0 成功 / 1 失败 / 2 锁冲突（上一轮仍在跑）/
3 工具缺失（错误信息含安装指引）**。

| exit | 含义与处置 |
|---|---|
| 1 | 看 JSON `error`：配置类（公钥缺失/URL 含口令）改配置重跑；PG dump 失败检查 `PGPASSWORD` 与网络；行数不稳定（持续并发写）稍候重跑 |
| 2 | 上一轮仍在跑：查进程（`ps`/任务管理器）确认备份进程是否存活，**等其退出后锁自然释放再重跑**；仍有冲突说明存在活进程——**禁止删除 `.fitness_maintenance.lock` 绕过**（删锁不会让旧进程停下，还会让两个进程同时写备份） |
| 3 | 按错误信息安装客户端工具（PG 容器部署挂客户端工具镜像） |

**失败不留误用产物**：PG 路径异常会清理半成品 dump 与 manifest；
SQLite 路径同理。目录里不会残留"看似可用"的半截 `.age`。

## 3. 恢复演练（每周一次，§6 留痕）

```bash
BACKUP_DIR=/var/backups BACKUP_AGE_IDENTITY=<identity> \
    BACKUP_DB_URL=<维护角色 URL，PG 时> PGPASSWORD=<口令> \
    python scripts/restore_check.py \
    --log /var/log/fitness-restore.jsonl
```

- 校验链：SHA-256 → 解密 → 恢复到临时库 → schema 版本/完整性/
  行数 → **重放维护并断言到期软删用户已清除（G-08）**；
- 通过/失败都会向 `--log`（或环境变量 `BACKUP_RESTORE_LOG`）追加
  一行 JSON 台账：UTC 时间/exit code/引擎/产物/manifest 时间/校验
  清单/错误。监控据此判断"上次成功演练距今 < 7 天"；
- 演练只读备份与临时库，**不接触生产数据**；临时库/明文 finally
  清理。

## 4. 真实灾难恢复（RTO ≤ 4 小时口径）

1. **定位产物**：`ls -t $BACKUP_DIR/*.age | head -1`，取对应
   `.manifest.json` 核对 `created_at_utc` 与 `artifact_sha256`；
2. **解密**：identity 仅经环境变量/0600 临时文件提供，**绝不写进
   命令行参数**；`age -d -i <identity> 产物 -o 明文`；
3. **恢复到新库**（不覆盖生产库）：
   - PG：`createdb fitness_recovery`，`pg_restore --no-owner
     --no-privileges -d fitness_recovery < dump`；
   - SQLite：解密产物即库文件副本，`PRAGMA integrity_check` 应
     返回 `ok`；
4. **行数核对**：对照 manifest `tables` 逐表 count；差异即该备份
   不可用，取上一份产物重试；
5. **重放维护（目标必须为新库，R-4A-01）**：用显式 `--url` 指向
   新库维护角色连接串——**不要靠改 `DATABASE_URL`**（维护 CLI 优先
   读 `BACKUP_DB_URL`，不改环境会对生产库执行硬删/归档）：
   `BACKUP_DB_URL=<生产> python scripts/maintenance.py --url
   postgresql+psycopg://maint@新库`；跑前确认 JSON 汇总落在新库
   （行数与第 4 步核对值一致），跑后复查到期软删用户已清除
   （G-08 口径）；
6. **切流（DATABASE_URL 与 BACKUP_DB_URL 都要切，R-4A-06）**：
   停应用 → 指 `DATABASE_URL` 到新库 → **同步把 `BACKUP_DB_URL`
   更新到新库维护角色连接串**（否则每日 cron 的备份/维护仍指向旧
   库，新库从此无备份、旧库被持续写入）→ 起应用 → 冒烟（登录/
   发消息/查记录）→ **对新库各冒烟一次** `python scripts/maintenance.py`
   与 `python scripts/backup.py`（确认 cron 口径在新库上工作正常）
   → 旧库保留观察期，期间确认每日 cron 不再触达旧库（必要时临时
   停用旧库 cron 条目），确认无回切需求后按数据保留策略处理旧库。

## 5. 维护任务非 0 排查（`scripts/maintenance.py`）

exit code 契约：**0 全成 / 1 有任务失败 / 2 锁冲突**。JSON 汇总
每项含 `status/rows/error`；exit 1 时按 `error` 字段定位单项任务，
**单项失败不影响其余任务结果**（G-06），修复后次日 cron 自然重试
即可，无需手工补跑全轮。角色不合规（非 owner 且无 BYPASSRLS）会
fail-loud exit 1，按 G-05 调整 `BACKUP_DB_URL` 角色权限。

## 6. age 密钥轮换

1. `age-keygen` 生成新 identity，`-y` 导出公钥；
2. 更新 `BACKUP_AGE_PUBLIC_KEY` 为新公钥（**从下一次备份起**新
   产物用新密钥加密）；
3. `BACKUP_AGE_IDENTITY` 配置为**新+旧逗号并列**——恢复演练对旧
   产物按多 identity 依次尝试解密（G-22），保留期（默认 14 天）
   内旧产物必须可解；
4. 保留期过后摘除旧 identity，旧备份随滚动清理删除。

## 7. 数据权利口径（对客话术）

- 账号删除后 **14 天备份保留期内**，备份副本仍可能含该用户数据
  （加密存储，私钥部署侧托管）；滚动清理删除窗口外产物，但**最新
  一份备份始终保留**——若长期无新备份，旧产物可超过 14 天仍在，
  账号删除数据的实际残留以"当前最新一份产物的时间"为准（最长
  ≈ 保留期 + 距上次备份的间隔），不与"保留期过后无残留"挂钩；
- 恢复任何备份到临时/新库后必须重放维护（§3/§4 第 5 步已内置），
  到期硬删用户不会被恢复"复活"（G-08）；
- 上述口径随隐私政策 1.1 版本已告知用户（180 天消息归档 +
  账号删除条款）。
