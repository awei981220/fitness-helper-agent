# Agent 层设计文档（v1.2）

> 版本：v1.2　日期：2026-12-01　状态：⑥ 批 0 设计定稿（待发起人确认）
> 上位文档：《需求分析报告 v2.2》第 5 章、《阶段 1 复审结论与整改方案 v1.3.1》
> 关联文档：《知识检索设计文档》《存储与记忆模块设计文档 v1.1》
> 设计原则：**LLMPort 协议 + 确定性编排、三层解耦、全流程可测试**
> v1.1 变更：技术选型由 LangChain `create_agent` 改为自研编排 + LLMPort
> 协议（决策 Z1，见整改方案 §7 实施计划）；模块清单/采集字段数/阶段
> 编号/依赖清单对齐 1A–2B 已交付实现；去除 `InMemoryStore`、适配器、
> `run_cli` 等未采用设计。
> v1.2 变更（⑥ 改造）：RAG 组件下沉到 `rag/` 五端口（读取/分块/增强/向量化/索引），
> Agent 只注入 `Retriever` 与 `Embedder`；新增 `agent/context.py`（上下文预算）；
> 知识检索接入 chat/plan（引用校验、守卫数字集扩展）；依赖口径改为
> 「不引独立向量数据库，BM25 + embo-01 混合」，已知限制同步更新。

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
| Agent 编排 | **自研确定性编排**（`agent/orchestrator.py`，采集→红线→计算→检索→生成→校验） | 计划 JSON 由确定性代码生成（Z2），LLM 只写文案；状态机保证不漏问不多问 |
| 模型接入 | **LLMPort 协议**（`agent/llm.py` 的 `Protocol`；测试基座 `ScriptedLLM`） | 厂商无关；不引入 langchain 重依赖（Z1）；真实 OpenAI 兼容客户端留联调批实现同一端口 |
| 对话记忆 | **storage 层落盘**（`conversation_sessions`/`messages`/`memory_entries`） | v1.0 的 `InMemoryStore` 未采用——进程重启即失与数据权利要求冲突，直接落库 |
| 向量化 | **EmbedderPort 协议**（`rag/embedders/`；生产 MiniMax `embo-01`，测试 `FakeEmbedder`） | 混合检索需要；嵌入失败降级 BM25、不阻断回答（Z7） |
| 对外接口 | **FastAPI + SSE**（`api/routes/chat.py`，事件流见 §4.6） | 需求报告 §5.1a 确认的前后端分离形态；无 `run_cli` |
| 依赖管理 | `requirements.txt` | 见 §8 |

## 3. 模块划分与目录（与实现一致）

```
agent/
├── __init__.py
├── events.py         # SSE 事件判别联合（Token/ToolStart/ToolResult/Error/Done/Cancelled/Heartbeat/Reconnect）
├── llm.py            # LLMPort 协议 + ScriptedLLM 测试基座
├── prompts.py        # 系统提示词模板（角色/数字纪律/引用纪律/红线纪律）
├── intake.py         # 采集状态机：19 个必填字段按序采集（确定性控制；别名/模糊/evidence/逐字段采用）
├── intake_safety.py  # SAFETY_LEXICON 安全扫描：分句归属判定 + 指代规则（无 LLM，确定性）
├── intake_llm.py     # 采集 LLM 辅助层：extract（契约 JSON 清洗）/ phrase（首问润色+白名单闸门）
├── safety.py         # 红线评估 + 落库（safety_assessments）+ SafetyGateError 硬门禁
├── plan_builder.py   # 确定性计划 JSON 生成 + 写入口统一校验（R-2A-10/14）
├── guard.py          # 输出校验：数字可溯（±0.51 容差）+ 免责声明必附 + 引用校验
├── context.py        # 上下文预算组装（facts/plan/知识/记忆/历史）
└── orchestrator.py   # FitnessAgent：采集→红线→计算→检索→生成→校验 编排
```

**依赖方向检查**：`agent/*` 可以 import `tools/*`、`storage/*`、`memory/*`、
`knowledge/*`、`rag/*`；**反向禁止**；`tools/*` 与 `storage/*` 互不依赖
（隔离性由 `tests/test_isolation.py` 白名单收口）。读取/分块/向量化组件全部在
`rag/`，Agent 只注入 `Retriever` 与 `Embedder`，不感知文件格式。

## 4. 各模块接口设计

### 4.1 llm.py —— 模型端口

```python
class LLMPort(Protocol):
    async def complete(self, system: str, messages: list[dict],
                       *, context: dict | None = None) -> str: ...
```

`context` 承载本轮只读上下文（facts / plan / 记忆命中 / 知识块），与可编辑的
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
    def feed_parsed(self, parsed: dict) -> dict: ...  # 逐字段独立采用（LLM 提取结果入口）
    def retract(self, field: str) -> None: ...        # 恢复路径撤回字段（仅内存）
    def set_answer(self, field: str, value: Any) -> None: ...  # 扫描确认直接写档（标准值）
```

流程：`问答循环 → 19 项收齐 → validate_profile → check_safety_redline →
blocked 输出就医引导并终止；通过则进入计划生成`。

**2026-12-09 智能化扩展**（定稿见 `docs/superpowers/specs/2026-12-09-采集
智能化与卡死修复-design.md`，此处为契约摘要）：

- `IntakeField` 携带元数据：`options / multi / aliases（唯一同义表，
  歧义口语不设别名）`；`_parse_diseases / _parse_injuries` 归一存标准名。
- 每轮消息管道（`orchestrator._ensure_profile`，0~6 步）：裸确认词本地
  拦截（零 LLM）→ SAFETY_LEXICON 安全扫描（`intake_safety.scan`，分句
  归属判定 + 否定窗 + 指代规则）→ `intake_llm.extract`（每轮 ≤1 次调用，
  失败静默降级为严格解析）→ 逐字段三关（本地 parser / evidence 强度 /
  关联校验）→ 固定文案拼装（回显 → side_answer → 扫描确认 → 过渡句 →
  回采题 → 常驻重置提示）。
- extract 输出契约 JSON：`{fields: {name: {value, evidence}}, side_q,
  side_answer}`——值一律原始字符串，服务端做最终校验；evidence 强度不足
  的合法值进确认槽（kind=value）；扫描命中进确认槽（kind=scan，按类别
  合并上限 5，scan 优先于 value，v0.9 R-IL-72）；确认槽同一时刻一项，
  value 排队上限 1（队列满丢弃后到项，保留先到项）。
- 打断提问先答后采：side_q 经知识检索（疑问词预筛 k=4）由模型回答并受
  守卫（数字可溯 / 引用存在性 / 健康敏感词门），`[K#]` 下发前剥离；
  回答后固定拼接"回到刚才的问题"。
- done 路径：`validate_profile_fields` 首个错误字段 → retract 重问（落
  库 assistant）；同字段 2 次未过 → 重置引导；收齐时未结案的扫描确认
  项**不清槽**——原样复述确认问句，确认/取消后再走完成或丢弃
  （v0.9 R-IL-64，自述必入档不变式）；首轮"齐全但非法"档案同样复用
  本恢复流程（v0.9 R-IL-68）。
- `intake_llm` 默认 `None`=关闭（测试零 LLM 调用断言保持有效）；生产由
  `create_app` 在 `INTAKE_LLM_ENABLED=1` 时注入独立适配器实例（8s 短超时
  / max_retries=2，与聊天主链路配置解耦；默认 0=未启用，供应商确认签署
  前不构造，v0.9 R-IL-66）。
- 回复拼装为部件类型标记（v0.9 R-IL-70/85）：仅 side_answer 可截断，
  回显/确认问句/回采题/重置提示永不截断；固定部件合计超 800 字拆多条
  assistant 消息下发。回显/待确认标签取字段固定标签表（R-IL-69）；元
  问题（"为什么问这个"）固定口径回答、跳过检索（R-IL-76）；伤病口语
  同义归一（R-IL-79）。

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

### 4.7 rag / context.py —— 检索与预算（v1.2 新增）

- RAG 组件在顶层 `rag/` 包：`ReaderPort`（Markdown/PDF/图像/字幕）、
  `ChunkerPort`（heading/page/figure/transcript）、`EnricherPort`（OCR/caption，默认关）、
  `EmbedderPort`（MiniMax `embo-01` / Fake）、`StorePort`（内存索引）；
  新增格式只加实现并在注册表白名单登记，在线检索与 Agent 零改动
  （详见《知识检索设计文档》§3）；
- `EmbedderPort` 同步协议 `embed(texts, *, kind: "db"|"query") -> list[list[float]]`；
  生产实现走 httpx 直连 `/embeddings`（`vectors` 信封 + `base_resp` 错误映射），
  测试实现为确定性 `FakeEmbedder`；模型与维度显式校验，不符即降级；
- `context.assemble()`：按《存储与记忆模块设计文档》§6.6 的预算表组装系统提示
  与消息序列——超限时优先保 facts/plan，其次知识、记忆、历史；token 估算复用
  `rag/text.py::estimate_tokens`（确定性口径，不引 tokenizer 依赖）；
- 编排层不持有密钥与索引：`Retriever`/`Embedder` 由 `create_app` 依配置构造后注入
  `FitnessAgent`；知识检索经 `KnowledgeRetriever.search()`（薄门面），
  记忆召回经 `MemoryManager.recall()`，两者共用 `rag` 的 BM25/融合实现。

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
[阶段C2 检索] knowledge.search(text, k=4) → <knowledge> 块
   │           （嵌入失败降级 BM25；无命中则要求明说「知识库未覆盖」）
   ▼
[阶段D 生成] plan_builder.build_plan_json（确定性 JSON）+ LLM 仅写文案
   │           （计划材料按 exercise_id 精确取块，不参与选材）
   ▼
[阶段E 校验] guard：数字可溯（含知识块）+ 免责声明 + [K#] 引用完整
   │           → 计划落库 / 拒答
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
| 采集智能化 | 安全扫描归属/指代、确认槽、extract/phrase 契约、降级零 LLM、拼装顺序 | `tests/test_intake_smart.py` |
| 红线专项 | blocked 档案绝无可能生成计划（断言生成分支未触发）、趋势红线 | `tests/test_agent.py`、`tests/test_2b_memory.py` |
| 输出校验 | 数字可溯/免责声明/重写后拒答 | `tests/test_agent.py` |
| 编排集成 | ScriptedLLM 跑通"采集→红线→生成→校验"，取消与注入防御 | `tests/test_agent.py` |
| 知识接入 | `<knowledge>` 注入、`[K#]` 引用校验、知识数字进 allowed | `tests/test_agent.py`、`tests/test_guard_citations.py` |
| 检索底座 | 分词/BM25/分块/RRF/评测门槛 | `tests/test_rag_contracts.py`、`tests/test_bm25.py`、`tests/test_fusion.py` |
| 多格式摄取 | 端口契约、PDF 质量门禁、页界分块 | `tests/test_pdf_ingest.py`、`tests/test_chunking.py` |
| 向量适配器 | 请求 wire shape、`base_resp` 错误映射、超时降级、维度校验 | `tests/test_embedding.py` |
| 隔离白名单 | agent/storage/memory 禁 import 面（fastapi 等） | `tests/test_isolation.py` |

**CI 前本地门禁**：`python -m unittest discover -s tests` 全绿 +
`python scripts/lint_docs.py` 通过，才允许请求推送确认。

## 8. 依赖清单（requirements.txt 摘录，2B 起生效）

```
fastapi>=0.163,<1.0       # HTTP API（资源集 + auth + SSE）
uvicorn[standard]>=0.54   # ASGI 服务器
PyJWT>=2.10,<3.0         # access/refresh 令牌
argon2-cffi>=23.1        # Argon2id 口令散列
httpx>=0.28              # TestClient + 嵌入调用
pypdf>=7,<8              # 仅 PDF 摄取脚本（离线），不进入运行时 import 面
```

不引入（Z1/Z7）：langchain 全家族、独立向量数据库（pgvector / sqlite-vec /
Chroma 等）。召回采用 **BM25 + MiniMax `embo-01` 向量混合**（RRF 融合）：
向量以 BLOB 存现有库、以缓存文件存知识索引，余弦在进程内计算；
嵌入失败自动降级为纯 BM25（见《知识检索设计文档》）。
读取/分块/增强/向量化/索引均在 `rag/` 五端口内，新增 PDF/图像/音视频只扩展
Reader/Chunker/Enricher，在线检索与 Agent 层零改动。

## 9. 配置（环境变量）

```
JWT_SECRET=...            # 生产必需；开发缺省 dev-only 值
APP_ENV=production        # 生产态：secure Cookie、缺 JWT_SECRET 即拒启动
CORS_ORIGINS=https://...  # 逗号分隔白名单
DATABASE_URL=postgresql+psycopg://<app 角色>:...@.../...   # 应用角色须非 owner（RLS 生效前提）
EMBEDDING_ENABLED=1       # 向量路开关；0 = 纯 BM25
EMBEDDING_MODEL=embo-01   # MiniMax 嵌入模型（1536 维）
EMBEDDING_BASE_URL=https://api.minimaxi.com/v1
EMBEDDING_API_KEY=...     # 与 AGENT_API_KEY 同源；缺省时向量路自动关闭
```

`.env` 本身在 .gitignore，禁止入库。

## 10. 里程碑对齐（实际交付）

| 阶段 | 交付 | 快照 |
|---|---|---|
| 1A–1G | tools/ 目录、存储地基、隔离与迁移测试 | v0.5 |
| 2A | 领域契约包/RLS/筛查/计划契约/D11 时区 | v0.6.0-rc |
| 2B | agent/ 编排 + api/ 资源集 + 记忆墓碑/上下文窗口 + 文档治理 | v0.6.0 |
| ⑥-1~⑥-7 | 检索地基、知识 RAG、记忆混合召回、情景巩固、PDF 书籍（可提前）/多模态（按需），见存储与记忆设计文档 §11 | 待交付 |

## 11. 已知限制（MVP 接受，后续迭代）

1. 召回为 BM25 + `embo-01` 向量混合（RRF）；无 cross-encoder 重排；
   嵌入不可用时降级 BM25；知识库仅 15 条，覆盖有限；
2. PDF 书籍靠「文本层 + 章节 + 图注」入索引（图注关联不需要 OCR）；独立图片/
   音视频靠 caption/字幕投影；未实现跨模态向量；无文本投影的素材不入索引；
2. 计划生成模板为确定性选材，自适应 periodization 待打卡数据积累；
3. `ScriptedLLM` 为离线兜底，真实 LLM 客户端联调批接入；
4. 限流为进程内滑动窗口，多进程部署须换共享存储（接口不变）。

---

*v1.2 由 ⑥ 批 0 修订（检索与预算），实现按批次跟进；后续漂移以
`scripts/lint_docs.py` + 审查流程收口。*
