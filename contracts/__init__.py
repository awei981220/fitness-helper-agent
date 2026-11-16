"""contracts/ —— 领域契约（2A/B2-1）

Plan / NutritionPlan / MealLog / Exercise 的 Pydantic Schema 与稳定 ID。
纯契约包：不依赖 storage/memory/tools/knowledge/api 任何内部模块，
可被 api/agent/storage 各层共同引用（依赖方向铁律的最底层）。

设计原则（整改方案 B2-1）：
- 计划结构由确定性代码生成，LLM 只解释；Schema 负责形状校验；
- plan_json / nutrition_json / profile_json 均带 schema_version，
  读取侧经 upcaster 升级（B2-8）；
- 所有 date 字段为客户端本地日期（服务端按 D11 做范围校验）。
"""
