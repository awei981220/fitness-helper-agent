# Agent 层设计文档（v1.1）

> 版本：v1.1　日期：2026-11-16　状态：2B 实施后修订（原 v1.0 草案经发起人确认的原则保留）
> 上位文档：《需求分析报告 v2.0》第 5 章、《阶段 1 复审结论与整改方案 v1.3.1》
> 设计原则：**LLMPort 协议 + 确定性编排、三层解耦、全流程可测试**
> v1.1 变更：技术选型由 LangChain `create_agent` 改为自研编排 + LLMPort
> 协议（决策 Z1，见整改方案 §7 实施计划）；模块清单/采集字段数/阶段
> 编号/依赖清单对齐 1A–2B 已交付实现；去除 `InMemoryStore`、适配器、
> `run_cli` 等未采用设计。

---

## 1. 设计目标与约束

| 编号 | 目标/约束 | 来源 |
|---|---|---|
| G1 | Agent 编排层独立于 Kimi Work，可单独部署运行 | 发起人决策（产品化） |
| G2 | 单 Agent 架构，不引入多智能体框架 | 发起人决策 |
| G3 | `tools/`、`storage/` 框架无关，仅经端口/仓储接触 | 需求报告 5.1 |
| G4 | 健康红线优先于一切生成逻辑 | 需求报告 3.2 |
| G5 | 所有推送代码必须有对应测试用例 | 开发约定 |
| G6 | LLM 提供方可替换（不锁定单一厂商） | 工程稳健性（LLMPort 协议兜底） |

## 2. 技术选型

| 项目 | 选型 | 理由 |
|---|---|---|
| Agent 编排 | **自研确定性编排**（`agent/orchestrator.py`，采集→红线→计算→生成→校验） | 计划 JSON 由确定性代码生成（Z2），LLM 只写文案；状态机保证不漏问不多问 |
| 模型接入 | **LLMPort 协议**（`agent/llm.py` 的 `Protocol`；测试基座 `ScriptedLLM`） | 厂商无关；不引入 langchain 重依赖（Z1）；真实 OpenAI 兼容客户端留联调批实现同一端口 |
| 对话记忆 | **storage 层落盘**（`conversation_sessions`/`messages`/`memory_entries`） | v1.0 的 `InMemoryStore` 未采用——进程重启即失与数据权利要求冲突，直接落库 |
| 对外接口 | **FastAPI + SSE**（`api/routes/chat.py`，事件流见 §4.6） | 需求报告 §5.1a 确认的前后端分离形态；无 `run_cli` |
| 依赖管理 | `requirements.txt` | 见 §8 |

## 3. 模块划分与目录（与实现一致）

```
agent/
├── __init__.py
├── events.py         # SSE 事件判别联合（Token/ToolStart/ToolResult/Error/Done/Cancelled/Heartbeat/Reconnect）
├── llm.py            # LLMPort 协议 + ScriptedLLM 测试基座
├── prompts.py        # 系统提示词模板（角色/数字纪律/引用纪律/红线纪律）
├── intake.py         # 采集状态机：19 个必填字段按序采集（确定性控制）
├── safety.py         # 红线评估 + 落库（safety_assessments）+ SafetyGateError 硬门禁
├── plan_builder.py   # 确定性计划 JSON 生成 + 写入口统一校验（R-2A-10/14）
├── guard.py          # 输出校验：数字可溯（±0.51 容差）+ 免责声明必附
└── orchestrator.py   # FitnessAgent：采集→红线→计算→生成→校验 编排
```

**依赖方向检查**：`agent/*` 可以 import `tools/*`、`storage/*`（经仓储/端口）；**反向禁止**；
`tools/*` 与 `storage/*` 互不依赖（隔离性由 `tests/test_isolation.py` 白名单收口）。

## 4. 各模块接口设计

### 4.1 llm.py —— 模型端口

```python
class LLMPort(Protocol):
    async def complete(self, system: str, messages: list[dict],
                       *, context: dict | None = None) -> str: ...
```

`context` 承载本轮只读上下文（facts / plan / 记忆命中），与可编辑的
`messages` 分离——LLM 可引用其中数字但不得改写历史。

class ScriptedLLM:
    """测试基座：按预置响应脚本回答；调用次数/历史可断言。"""
    def __init__(self, responses: list[str] | None = None) -> None: ...
    def push(self, response: str) -> None: ...          # 追加响应
    @property
    def call_count(self) -> int: ...
```

- 生产客户端（OpenAI 兼容）在联调批实现 `LLMPort` 同一协议，经
  `create_app(llm=...)` 注入 `app.state.llm`（默认 `ScriptedLLM` 离线兜底）；
- 系统提示词数字纪律要求：LLM 输出中的数字必须来自 facts/plan JSON，
  `guard.collect_allowed_numbers` 收集全部允许数字（含字符串内嵌数字），
  测试断言文本数字必须在该集合内，否则用例失败。

### 4.2 intake.py —— 采集状态机（确定性控制）

**核心设计决策**（v1.0 保留）：采集用**状态机**控制，LLM 只负责把问题问得自然。
19 个必填字段按序采集：`sex / age / height_cm / weight_kg / diseases /
injuries / medications / pregnancy / ed_weight_distress / ed_binge_purge /
primary_goal / goal_horizon_weeks / environment / days_per_week /
session_minutes / experience / daily_activity / dietary_restrictions /
eat_out_freq`。

```python
class IntakeStateMachine:
    def __init__(self, existing_profile: dict | None = None): ...
        # 从既有档案续采（只增不减）；非采集字段（如 schema_version）忽略
    def next_question(self) -> tuple[str, str] | None: ...  # (字段名, 文案)；None=完成
    def feed(self, raw: str) -> tuple[str, Any]: ...         # ok / parse_error / redline
```

流程：`问答循环 → 19 项收齐 → validate_profile → check_safety_redline →
blocked 输出就医引导并终止；通过则进入计划生成`。

### 4.3 safety.py —— 红线评估与硬门禁

- `assess_and_record(...)`：档案 + 近期趋势（R-2A-04：14 天降 ≥3% 体重
  blocked、1.5–3% caution，仅减脂目标判定）→ 评估落库 `safety_assessments`
  （生成计划前的硬查询依据）；
- `SafetyGateError`：blocked 时抛出——`/plans` 等同步端点经 API 层映射
  `guard_refused`（422）；chat（SSE）路径由编排捕获，以
  `DoneEvent(finish_reason="refused")` 下发就医引导，同一语义两种载体；
- `assert_can_generate_plan(user_id, current_profile_revision)`：计划写
  入口前置硬查询——评估存在、未 blocked、且评估时档案 revision 与当前
  一致（R-2B-05），三条件任一不满足抛 `SafetyGateError`。

### 4.4 plan_builder.py —— 确定性计划生成与写入口校验

- `build_plan_json(profile, catalog, start)`：按档案（天数/经验/环境/伤病
  禁忌）从动作目录选材排期（主项模式轮转、同周不重复、目录不足补齐），
  输出契约 `Plan` 形状 JSON（`schema_version=1`）；
- `validate_plan_for_write(user_id, plan_json)`：API 与 agent 共用的写入口
  ——形状校验（R-2A-10，含 exercise_id 命中目录）+ slot_id 计划内唯一
  （R-2A-14）。

### 4.5 guard.py —— 输出校验

- 数字可溯：输出文本中的数字须命中允许集合（facts/plan/记忆内数字，
  ±0.51 容差），含中文数字（R-2B-19："十二周"/"三组"与阿拉伯数字同检）；
- 免责声明必附且不得被反向声明否定（R-2B-19："这不是非医疗建议"判失败）；
  `validate_output` 返回失败原因列表（不抛异常），编排层重写一次后仍
  失败则拒答并携带 trace_id（支持审计）。

### 4.6 orchestrator.py —— 编排与事件流

`FitnessAgent.handle_message(user_id, session_id, text)` 为 async
generator，按序产出 `events.py` 判别联合事件（SSE 直出）：
采集提问/工具调用/令牌/完成/取消（`CancelledEvent`）/心跳（空闲 15 秒
发一次保活；`ReconnectEvent` 为前端断线重连提示，服务端只定义事件，
前端实现留联调批）。

**纪律**：`user_id` 等身份字段由编排器内部注入工具调用，绝不来自用户
输入（注入防御，`tests/test_agent.py` 覆盖）。

## 5. 关键流程时序

```
用户输入（SSE /api/v1/chat）
   │
   ▼
[阶段A 采集] intake.IntakeStateMachine（确定性，19 项）
   │ 收齐后
   ▼
[阶段B 红线] safety.assess_and_record（含 R-2A-04 体重趋势）
   │ blocked ──────▶ SSE：refused（就医引导文案，流程终止）；
   │                /plans 同步端点：SafetyGateError → 422 guard_refused
   │ 通过
   ▼
[阶段C 计算] tools/：map_goal_to_params → calc_tdee → calc_macros
   │           （数字全部来自工具）
   ▼
[阶段D 生成] plan_builder.build_plan_json（确定性 JSON）+ LLM 仅写文案
   ▼
[阶段E 校验] guard：数字可溯 + 免责声明 → 计划落库 / 拒答
```

## 6. 错误处理与日志

| 场景 | 处理 |
|---|---|
| LLM API 失败/超时 | 重试 1 次后向用户说明"模型服务暂不可用"，不静默失败 |
| 工具参数非法 | `DomainError` 经 API 层映射 `validation_failed`（422） |
| 红线 blocked | chat：SSE `finish_reason=refused`；`/plans` 等同步端点：`SafetyGateError` → `guard_refused`（422），文案校验通过前计划不落库 |
| 输出校验失败 | 重写一次 → 仍失败拒答并携带 trace_id |
| 配置缺失 | 生产缺 `JWT_SECRET` 启动即报错（api.config.load_settings） |

日志：标准库 `logging`，关键事件（红线触发、评估落库、写入口拒绝）落
日志，不记录敏感对话原文。

## 7. 测试策略（对应开发约定）

| 层级 | 内容 | 实际文件 |
|---|---|---|
| 状态机单测 | 19 步采集全流程、解析错误重问、档案续采 | `tests/test_agent.py::TestIntakePipeline` |
| 红线专项 | blocked 档案绝无可能生成计划（断言生成分支未触发）、趋势红线 | `tests/test_agent.py`、`tests/test_2b_memory.py` |
| 输出校验 | 数字可溯/免责声明/重写后拒答 | `tests/test_agent.py` |
| 编排集成 | ScriptedLLM 跑通"采集→红线→生成→校验"，取消与注入防御 | `tests/test_agent.py` |
| 隔离白名单 | agent/storage/memory 禁 import 面（fastapi 等） | `tests/test_isolation.py` |

**CI 前本地门禁**：`python -m unittest discover -s tests` 全绿 +
`python scripts/lint_docs.py` 通过，才允许请求推送确认。

## 8. 依赖清单（requirements.txt 摘录，2B 起生效）

```
fastapi>=0.163,<1.0       # HTTP API（资源集 + auth + SSE）
uvicorn[standard]>=0.54   # ASGI 服务器
PyJWT>=2.10,<3.0         # access/refresh 令牌
argon2-cffi>=23.1        # Argon2id 口令散列
httpx>=0.28              # TestClient
```

不引入（Z1）：langchain 全家族、向量数据库（召回用 CJK bigram + 英文词
关键词匹配 + 置信阈值，`memory/manager.py`）。

## 9. 配置（环境变量）

```
JWT_SECRET=...            # 生产必需；开发缺省 dev-only 值
APP_ENV=production        # 生产态：secure Cookie、缺 JWT_SECRET 即拒启动
CORS_ORIGINS=https://...  # 逗号分隔白名单
DATABASE_URL=postgresql+psycopg://<app 角色>:...@.../...   # 应用角色须非 owner（RLS 生效前提）
```

`.env` 本身在 .gitignore，禁止入库。

## 10. 里程碑对齐（实际交付）

| 阶段 | 交付 | 快照 |
|---|---|---|
| 1A–1G | tools/ 目录、存储地基、隔离与迁移测试 | v0.5 |
| 2A | 领域契约包/RLS/筛查/计划契约/D11 时区 | v0.6.0-rc |
| 2B | agent/ 编排 + api/ 资源集 + 记忆墓碑/上下文窗口 + 文档治理 | v0.6.0（本版） |

## 11. 已知限制（MVP 接受，后续迭代）

1. 召回为关键词匹配（bigram + 词切分），无向量检索；
2. 计划生成模板为确定性选材，自适应 periodization 待打卡数据积累；
3. `ScriptedLLM` 为离线兜底，真实 LLM 客户端联调批接入；
4. 限流为进程内滑动窗口，多进程部署须换共享存储（接口不变）。

---

*v1.1 由 2B 批次按整改方案 B2-9 修订，实现即文档；后续漂移以
`scripts/lint_docs.py` + 审查流程收口。*
