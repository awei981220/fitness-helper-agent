# ⑤ 批浏览器级全流程走查记录（复跑留档）

- **时间**：2026-11-19 15:15–15:32（Asia/Shanghai）
- **走查人**：编码 Agent（InAppBrowser 驱动 SPA，经 `http://localhost:8080` 同源反代）
- **对应评审项**：DSH《2026-11-19-⑤staging与G01-G09.md》R-⑤-03（走查无可复核产物）
- **账号**：`e2e-walk-20261119`（本记录专用新注册账号，consent v1.2 勾选注册）
- **环境**：staging 三件套（api=④批原子 accept 版本，web=④批候选确认组件版本，
  MiniMax-M3 真实模型，TLS 出网代理 :8899 常驻）

## 走查路径与证据

| 步骤 | 结果 | 证据 |
|---|---|---|
| 1. 注册（隐私条款 v1.2 勾选前全文可见） | ✅ 注册 200，自动登录进 /chat | 网络 15344.10 |
| 2. 首轮对话落入采集（档案空） | ✅ 预期行为（intake 提问"生理性别"） | 会话 #33 |
| 3. 档案页填写（年龄 30/175cm/70kg/伤病=膝） | 422 拒绝：伤病须枚举 `['无','膝','腰','肩颈','其他']`；改"膝"后保存 200 | api 15344.17（422）/15344.18（200）；留档字段校验实证 |
| 4. 档案页伤病改"膝"→再保存 | ✅ 200 | api 15344.29 |
| 5. 对话生成计划（档案齐后） | 首次 guard 拒答（模型把全文放进 `<think>`，空输出×2→按安全策略拒绝，guard_failed）——真实模型已知不稳定行为，记录备查；重试后 ✅ 计划生成成功（含规范免责声明，finish=plan，create_plan 完成） | 会话 #35，guard_failed×1 → 计划已生成 |
| 6. 计划问答（含个人事实/偏好消息） | 首次同样空输出拒答；重试后 ✅ 回答完成（含免责声明，引用"右膝"上下文） | 会话 #35，guard_failed×1 → 回答完成 |
| 7. 候选提取事件 | ✅ 活动流提示"提取到 4 条记忆候选，请到「记忆」页确认或拒绝"（R-M2-05） | 会话 #35 DOM 文本 |
| 8. 记忆页候选确认卡 | ✅ 4 条候选（kind/content/启发置信 0.7 标注/R-M2-13 保留口径文案全渲染） | 记忆页 DOM 快照 |
| 9. accept 第 1 条（饮食上不吃牛肉） | ✅ 201 `{"entry_id":10}`，提示"已确认写入长期记忆"，全部记忆出现"来源 agent"条目 | `api-accept-candidate13-201.json`，api 15344.48 |
| 10. decline 其余 3 条 | ✅ 204 ×3，pending 清空"暂无待确认候选" | api 15344.51/52/53，`api-candidates-final-200.json` = `{"items":[]}` |
| 11. 数据权利页 | ✅ v1.2 同意覆盖状态 + 消息保留/外部 AI 处理双条款（后端下发，前端零硬编码） | 权利页 DOM 快照 |
| 12. 导出 JSON | ✅ 200，34 KB；`memory_candidates` 4 条审计痕（accepted×1 + declined×3）端到端在导出内（R-M2-02 实证） | `api-export-200.json` |
| 13. PG 侧审计痕核验 | ✅ `memory_candidates` 表本账号 4 行：accepted→entry_id=10，declined×3 | psql 查询留档（见下） |

## PG 侧佐证（fitness 库 memory_candidates，本账号 4 行）

```
 preference | declined | 每周三和周六晚上进行力量训练。
 preference | declined | 习惯早上六点空腹做有氧，已坚持多年。
 profile    | declined | 右膝有旧伤，做深蹲时需特别注意。
 preference | accepted | 饮食上不吃牛肉。                    | entry_id=10
```

## 走查观察（非代码缺陷）

- **guard 空输出拒答复现 2 次**（步骤 5/6 各 1 次，重试均恢复）——与 ③.5 批缺陷 #4
  同因（MiniMax-M3 偶发把整段回答内联进 `<think>`），确定性代码路径已按
  "重写一次→拒答"处理，行为符合设计，记录备查。
- **档案伤病枚举校验 422**（步骤 3）——后端 fail-closed 校验生效，前端如实呈现
  错误文案，属正确行为实证。
- 计划文案出现"用药提示"段落（档案用药=无）——模型生成偏差，不构成红线
  误拒，记为观察项。

## 产物清单

| 文件 | 内容 |
|---|---|
| `api-accept-candidate13-201.json` | accept 响应体（entry_id=10） |
| `api-candidates-final-200.json` | 决选后 pending 列表（空） |
| `api-export-200.json` | 全量导出（含 memory_candidates 审计痕） |
| `shot-register.png` | 登录页（无头 Edge 截取） |
| `shot-register-clauses.png` | 注册表单：隐私条款 v1.2 勾选前全文可见（滚动区） |
| `shot-rights.png` | 数据权利页：consent 覆盖状态 + 双条款 + 导出/删除入口 |
| `shot-memories.png` | 记忆页：候选确认卡（R-M2-13 口径）、pending 空、"来源 agent"条目 |
| `shot-chat.png` | 对话页（会话列表） |

> 截图方式：`scripts/wt_screenshots.ps1`（headless Edge + CDP，登录态页面
> 由脚本登录后逐页截取；脚本为一次性走查工具，不进 CI）。

## 走查新发现（缺陷，待修）

- **登录 500：user_agent 超 varchar(128) 截断**——headless Edge UA（129+ 字符）
  使 `create_refresh_token` 插入 `refresh_tokens.user_agent` 触发
  `StringDataRightTruncation`，登录路由 500（无头/长尾 UA 客户端可复现，
  常规浏览器 UA 较短未触发）。处置建议：入库前截断至 128 字符（或加宽列），
  补回归用例；列待修复批跟进。

