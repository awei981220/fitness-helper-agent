# Agent 层设计文档（v1.0 草案）

> 版本：v1.0　日期：2026-10-13　状态：待发起人审核
> 上位文档：《需求分析报告 v1.1》第 5 章
> 设计原则：**LangChain 单 Agent、三层解耦、可独立部署、全流程可测试**

---

## 1. 设计目标与约束

| 编号 | 目标/约束 | 来源 |
|---|---|---|
| G1 | Agent 编排层独立于 Kimi Work，可单独部署运行 | 发起人决策（产品化） |
| G2 | 单 Agent 架构，不引入多智能体框架 | 发起人决策 |
| G3 | `tools/`、`knowledge/` 框架无关，仅通过适配器接触 | 需求报告 5.1 |
| G4 | 健康红线优先于一切生成逻辑 | 需求报告 3.2 |
| G5 | 所有推送代码必须有对应测试用例 | 开发约定 |
| G6 | LLM 提供方可替换（不锁定单一厂商） | 工程稳健性 |

## 2. 技术选型

| 项目 | 选型 | 理由 |
|---|---|---|
| Agent 框架 | **LangChain（`langchain-core`）的 `create_agent`** | 官方推荐的 function-calling 单 Agent 入口，依赖最小；不引入 langchain-community 的重依赖 |
| 模型接入 | **OpenAI 兼容接口**（`langchain-openai` 的 `ChatOpenAI`，配置 `base_url`） | Kimi（Moonshot）、DeepSeek、OpenAI 均提供兼容接口，换厂商只改环境变量 |
| 对话记忆 | `InMemoryStore` + 线程级 session（langchain 标准 Checkpointer） | MVP 内存级，后续可换 SQLite 持久化 |
| 依赖管理 | `requirements.txt`，核心依赖仅 3 个 | 见 §8 |

## 3. 模块划分与目录

```
agent/
├── DESIGN.md               # 本文档
├── app.py                  # Agent 应用入口（对外唯一接口）
├── agent_factory.py        # 构建 Agent（装配 LLM + 工具 + 提示词）
├── prompts.py              # 系统提示词模板（角色/约束/流程规则）
├── tools_adapter.py        # 工具层适配器：tools/ → LangChain Tool
├── knowledge_adapter.py    # 知识层适配器：knowledge/ → 检索接口
├── session.py              # 会话状态机（采集流程的确定性控制）
└── config.py               # 配置读取（环境变量 → 配置对象）
```

**依赖方向检查**：`agent/*` 可以 import `tools/*`、`knowledge/*`（经适配器）；**反向禁止**；`tools/*`、`knowledge/*` 之间互不依赖（现状已满足）。

## 4. 各模块接口设计

### 4.1 config.py —— 配置

```python
@dataclass
class AgentConfig:
    model: str            # 如 "kimi-k2" / "gpt-4o-mini"
    base_url: str         # OpenAI 兼容端点
    api_key: str          # 从环境变量读取，禁止硬编码
    knowledge_dir: str    # 默认 "../knowledge"
    data_dir: str         # 默认 "../data"

def load_config() -> AgentConfig: ...   # 读 .env / 环境变量，缺关键项抛 ConfigError
```

### 4.2 tools_adapter.py —— 工具层适配器

```python
def build_tools() -> list[BaseTool]:
    """把 tools/ 的纯函数包装为 LangChain Tool。

    每个工具：
    - 用 @tool 装饰，函数 docstring 同时作为 Agent 的工具说明（决定 LLM 何时调用，
      因此 docstring 必须写明"什么时候用这个工具"）；
    - 只做参数透传与结果转 dict，不含业务逻辑（业务逻辑留在 tools/）；
    - 包装顺序与 tools/ 模块一一对应，新增工具在此登记。
    """
```

首批 5 个工具映射：

| LangChain Tool 名 | 底层函数 | 说明 |
|---|---|---|
| `check_health_redline` | `profile.check_safety_redline` | **最高优先级**：任何计划生成前必须先调用 |
| `save_user_profile` | `profile.save_profile` + `validate_profile` | 保存档案，校验失败返回错误列表 |
| `calc_daily_energy` | `metabolism.calc_tdee` | 计算 TDEE 与目标热量 |
| `calc_daily_macros` | `metabolism.calc_macros` | 分配三大营养素 |
| `map_goal_to_params` | `profile.goal_to_calc_params` | 档案目标 → 计算参数 |

### 4.3 knowledge_adapter.py —— 知识层适配器

```python
class KnowledgeRetriever:
    """关键词检索器（MVP）。后期换向量检索时只改本文件。"""

    def __init__(self, knowledge_dir: str): ...
        # 启动时扫描 knowledge/**/*.md，建立 (文件名, 标题, 正文) 索引

    @tool
    def search(self, query: str, top_k: int = 3) -> list[dict]:
        """检索知识库条目。返回 [{file, title, excerpt, source}]，
        excerpt 为命中段落±2行；无命中时返回空列表并明确说明。"""
```

设计要点：
- 检索到才允许引用；**无命中时 Agent 必须明说"知识库未覆盖"，不得编造**（需求报告 4.3）；
- 每个返回条目带 `source` 字段，Agent 输出时须随答案附来源；
- 索引在启动时构建、运行时只读，文件更新需重启（MVP 可接受，记入限制清单）。

### 4.4 session.py —— 采集流程状态机（确定性控制）

**核心设计决策**：采集流程用**状态机**控制（而非完全交给 LLM 自由发挥），LLM 只负责"把状态机的问题自然地问出来"。理由：采集字段是确定的（16 个必填），状态机保证不漏问、不多问、格式合法，LLM 只润色交互体验。

```python
class IntakeStateMachine:
    """必填字段按序采集。每步输出 (字段名, 提问文案, 解析器)。"""

    def next_question(self) -> Question | None: ...   # None = 采集完成
    def feed_answer(self, raw: str) -> StepResult: ...
        # StepResult: ok / parse_error(带重问提示) / redline_triggered(立即中断)
    def to_profile(self) -> Profile: ...               # 组装并校验档案
    @property
    def progress(self) -> str: ...                     # "7/16" 供 UI/日志用
```

流程：`问答循环 → 16 项收齐 → validate_profile → check_safety_redline → blocked 则输出就医引导并终止；通过则进入计划生成`。

### 4.5 prompts.py —— 系统提示词

系统提示词固化四层约束（内容写死在模板中，不随对话漂移）：

1. **角色**：循证健身规划助手，非医疗建议；
2. **数字纪律**：任何数值必须来自工具返回，禁止自行计算或编造；
3. **引用纪律**：动作/营养细节必须来自 `search` 结果并附来源，无命中明说未覆盖；
4. **红线纪律**：`check_health_redline` 返回 blocked 时，只能输出就医引导文案，禁止生成任何计划。

### 4.6 agent_factory.py —— 装配

```python
def create_fitness_agent(config: AgentConfig) -> Agent:
    """装配：LLM(ChatOpenAI) + tools(build_tools) + 系统提示词 + Checkpointer。
    返回的 Agent 暴露 .invoke({"messages": [...]}, config={"configurable": {"thread_id": ...}})"""
```

### 4.7 app.py —— 对外入口

```python
def run_cli() -> None:
    """命令行对话入口（MVP 形态）：
    启动 → 问候+说明 → IntakeStateMachine 驱动采集 → 生成计划摘要
    → 进入自由问答循环（Agent.invoke）"""
```

## 5. 关键流程时序

```
用户输入
   │
   ▼
[阶段A 采集] session.IntakeStateMachine（确定性）
   │ 收齐后
   ▼
[阶段B 红线] tool: check_health_redline
   │ blocked ──────────▶ 输出就医引导，流程终止
   │ 通过
   ▼
[阶段C 生成] Agent 编排：map_goal_to_params → calc_daily_energy → calc_daily_macros
   │           （数字全部来自工具）
   ▼
[阶段D 计划文案] Agent 结合 search(知识库) 生成训练/饮食计划文本，附来源与免责声明
   │
   ▼
[阶段E 自由问答] Agent.invoke 循环（带对话记忆）
```

## 6. 错误处理与日志

| 场景 | 处理 |
|---|---|
| LLM API 失败/超时 | 重试 1 次后向用户说明"模型服务暂不可用"，不静默失败 |
| 工具参数非法 | tools/ 层抛 ValueError → 适配器捕获 → 把错误信息作为 tool result 返回给 LLM 自我纠正（最多 3 次） |
| 知识库无命中 | 明确回复未覆盖，绝不编造 |
| 配置缺失 | 启动即报错退出，附缺失项清单 |

日志：标准库 `logging`，关键事件（工具调用、红线触发、会话开始/结束）落日志，不记录敏感对话原文。

## 7. 测试策略（对应开发约定）

| 层级 | 内容 | 工具 |
|---|---|---|
| 状态机单测 | 16 步采集全流程、解析错误重问、红线中断 | `tests/test_session.py`（mock LLM，无需 API key） |
| 适配器单测 | tools_adapter 每个工具的包装正确性、参数透传 | `tests/test_adapters.py` |
| 检索单测 | 关键词命中/未命中、excerpt 截取、source 字段 | `tests/test_knowledge.py` |
| Agent 集成测 | 用 LangChain 的 FakeChatModel 跑通"采集→红线→生成"全流程，不断言文案只断言工具调用顺序与参数 | `tests/test_agent_flow.py` |
| 红线专项 | blocked 档案在 Agent 层也绝无可能生成计划（断言生成分支未被触发） | 同上 |

**CI 前本地门禁**：`python -m unittest discover -s tests` 全绿才允许请求推送确认。

## 8. 依赖清单（requirements.txt 草案）

```
langchain-core>=0.3
langchain>=0.3          # create_agent
langchain-openai>=0.2   # ChatOpenAI（OpenAI 兼容接口）
python-dotenv>=1.0      # .env 加载
```

不引入：向量数据库（MVP 关键词检索足够）、langchain-community（依赖过重）。

## 9. 配置模板（.env.example，入库）

```
# LLM 提供方（OpenAI 兼容接口，示例为 Kimi/Moonshot）
AGENT_MODEL=kimi-k2
AGENT_BASE_URL=https://api.moonshot.cn/v1
AGENT_API_KEY=sk-xxxxxxxxxxxxxxxx
```

`.env` 本身在 .gitignore，禁止入库。

## 10. 实现里程碑（阶段 1 细分）

| 步骤 | 交付物 | 验收 |
|---|---|---|
| 1A | config.py + .env.example | 缺配置时启动报错并列出缺失项（有测试） |
| 1B | tools_adapter.py + tests | 5 个工具可被 LangChain 正常调用（有测试） |
| 1C | knowledge_adapter.py + tests | 检索命中/未命中行为正确（有测试） |
| 1D | session.py + tests | 状态机全流程、红线中断（有测试，mock LLM） |
| 1E | prompts.py + agent_factory.py + app.py | FakeChatModel 集成测试跑通全流程 |
| 1F | requirements.txt + README 运行说明 | 真实 API 联调（需发起人提供 key） |

## 11. 已知限制（MVP 接受，后续迭代）

1. 知识库索引启动时构建，条目更新需重启 Agent；
2. 关键词检索精度有限，阶段 2 评估升级向量检索；
3. 对话记忆在内存中，进程重启即失（阶段 2 持久化到 SQLite）；
4. 计划生成模板（gen_program/adjust_load）工具尚未实现，阶段 1 先输出"训练原则+当日建议"级文案，完整周期化计划在阶段 2 随工具补齐。

---

*本设计经发起人确认后进入实现（步骤 1A–1E 不需要真实 API key，1F 联调需要）。*
