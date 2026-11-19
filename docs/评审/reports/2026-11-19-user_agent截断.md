# 评审报告：user_agent 截断修复

- **审查对象**：`storage/repository.py`、`tests/test_2b_memory.py`、`tests/test_api.py` 工作区未提交改动
- **审查时间**：`2026-11-19 16:01–16:30`（Asia/Shanghai）
- **审查结论**：**通过**（无 P0/P1；2 项 P2）

> 说明：工作区还有 ⑤ 截图/项目总结等无关改动，不在本报告范围；审查未修改代码/测试。
> 本地 PostgreSQL 服务当前不可用（连接超时），未能独立复现 PG 端 500 修复；结论基于代码路径、SQLite 定向/全量测试与 staging 复现记录。

## 0. 关键信息

| 项 | 值 |
|---|---|
| **快照指纹** | `c1dc2b6f70fb3be0` |
| **代码改动** | `repo.create_refresh_token` 入库前按 `RefreshToken.user_agent` 列宽截断 |
| **新增测试** | 1 条 repository 截断 + 1 条 API 长 UA 登录 |
| **测试** | 定向 14 条 OK；全量 `Ran 582 / OK (skipped=46)`（SQLite） |
| **阻塞项** | 无 |

## 1. 问题与修复

### 1.1 根因

`refresh_tokens.user_agent` 是 `VARCHAR(128)`（`storage/models.py:351`，迁移 `2b/2c` 同口径）。
登录/注册/换发时 `request.headers.get("user-agent")` 原样传给 `repo.create_refresh_token`；
无头浏览器/长 UA 超过 128 字符时，PostgreSQL 抛
`StringDataRightTruncation`，登录 500。staging ⑤ 走查已实证。

### 1.2 修复

`storage/repository.py:1436-1445`：

```python
if user_agent is not None:
    col_len = RefreshToken.__table__.c.user_agent.type.length or 128
    user_agent = user_agent[:col_len]
```

- 截断点唯一收口在 `create_refresh_token`；
- 注册/登录/换发均经该函数（`api/security.py:92-101`）；
- `rotate_refresh_token` 不复制 UA（新行不写 UA），无同类风险；
- 长度取模型列宽，避免硬编码 128 与迁移漂移。

### 1.3 测试

- `test_create_refresh_token_truncates_long_user_agent`：200+ 字符 UA → 落库 128 且为前缀；
- `test_login_with_long_user_agent_succeeds`：200 字符 UA 登录 200，Set-Cookie 正常；
- 定向 14 条 OK；全量 582 条 SQLite OK（skipped=46）。

## 2. 发现清单

| 编号 | 级别 | 证据 | 期望 | 实际 | 建议 |
|---|---|---|---|---|---|
| R-UA-01 | P2 | 新增测试均跑 SQLite；SQLite 不强制执行 `VARCHAR(128)`，`test_login_with_long_user_agent_succeeds` 在修复前也可能通过 | 回归测试应锁住 PG 的真实 500 场景 | 缺少 PG 端长 UA 集成用例；当前只有“截断后长度”断言 | 在 `tests/test_postgres.py` 增加 PG 长 UA 登录/建 token 用例（`TEST_POSTGRES_URL`），断言不抛 `StringDataRightTruncation` 且落库 128 |
| R-UA-02 | P2 | 截断为静默 `[:128]` 字符；无进度记录 | 长 UA 处理应有可观测性/文档 | 不记录被截断；`进展记录.md` 无该修复条目（工作区仅 ⑤ 文档改动） | 可加 debug 日志/计数器（不含完整 UA），并在进展记录补一条“UA 截断修复 + 测试” |

## 3. 边界/未覆盖

| 项 | 结论 |
|---|---|
| 注册/登录/refresh 全路径 | 登录/注册共用 `create_refresh_token`；refresh 轮换不写 UA；覆盖 |
| Unicode/多字节 UA | Python 按字符切片，PG `VARCHAR` 按字符计数；理论一致；未加边界用例（P2） |
| `user_agent=None` | 保持 None；覆盖 |
| 其他 VARCHAR 字段 | 本次只发现 UA；未发现同类未截断入口 |
| PG 实际复现 | 本机 PG 连接超时，未能独立复现；需 CI/PG 测试环境补 R-UA-01 |

## 4. 结论

**通过**。修复位置正确、收口在唯一创建入口，SQLite 定向/全量测试通过；
无 P0/P1。R-UA-01/02 为 P2：补 PostgreSQL 长 UA 回归、补进度记录/可观测性。

- 本批可提交；建议同批补 PG 用例后提交。
- 工作区其他 ⑤ 截图/项目总结改动与本修复无关，不应混入本次提交。
