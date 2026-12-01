# 评审报告：⑥-2 知识 frontmatter 规范化 + 同义词 + 索引/向量缓存 + 检索评测

- **审查对象**：基线 `9c3613d` → 工作区未提交改动：`knowledge/*.md` 15 条（纯增
  frontmatter，129+/0−）、`rag/synonyms.py`、`rag/cache.py`（新增）、`rag/text.py`、
  `rag/bm25.py`、`rag/stores/memory.py`（修改）、`scripts/build_index.py`、
  `scripts/eval_retrieval.py`、`tests/fixtures/knowledge_queries.json`、
  `docs/检索评测/2026-12-01-bm25.md`、测试 3 新文件 + contracts 增补、
  两份设计文档里程碑行补 synonyms、`进展记录.md`
- **审查时间**：`2026-12-01`
- **参与 Agent**：编码方未知（⑥-2 批）；审查：DSH 评审会话
- **批次整改项**：⑥-2（追踪矩阵行；依据《知识检索设计文档 v1.3》§2.2/§6.3/§7.1/§11/§13、
  决策 Z10、⑥-1 评审报告 §8.3 入口条件）
- **审查结论**：初审**有条件通过**（R-⑥2-01 P1 + 4 项 P2）；复审 **R-⑥2-01～05 全部闭环，
  本批通过**（见 §8；新增 R-⑥2-06 P2——golden set 处置期改动未登记，提交前补记即可）

---

## 1. 范围与证据

- 新提交：0 个（⑥-1 已随 `edc863d`/`9c3613d` 提交并推进基线）；本批全部为工作区未提交改动。
- 测试命令与结果（审查会话实跑，去代理环境变量）：
  - 全量：`.venv\Scripts\python.exe -B -m unittest discover -s tests` →
    `Ran 660 tests / OK (skipped=47)`，exit 0——与声明一致；
  - 用例核算：⑥-1 收口基线 648（647 + `4b064a8` 的 llm 构造回归 1 条）+
    本批 12（test_knowledge_meta 6 + test_eval_retrieval 2 + test_index_build 2 +
    test_rag_contracts 增补 2）= 660 ✓；
- 评测独立复跑：`python -B scripts/eval_retrieval.py --mode bm25 --k 3 --out <临时路径>`
  → `recall 1.0 / mrr 0.9744 / negative_false_rate 0.0`，exit 0——与入库报告
  `docs/检索评测/2026-12-01-bm25.md` 数字完全一致（确定性达标，§11.3"CI 可跑"）。
  审查复跑写临时路径，未触碰仓库内报告。
- `python -B scripts/lint_docs.py` exit 0。
- 索引缓存目录 gitignore：`git check-ignore -v data/knowledge_index/test.json` 命中
  `.gitignore:15 data/`（§10"`KNOWLEDGE_INDEX_DIR`（gitignore）"满足）。

## 2. 逐项核对（⑥-2 里程碑范围）

| 设计条款 | 实现位置 | 测试 | 判定 | 说明 |
|---|---|---|---|---|
| §2.2 frontmatter 规范（必填字段/枚举/id 唯一/exercise_id 对齐/方括号列表） | `knowledge/*.md` 15 条 | `test_knowledge_meta.py`（6 用例）+ 抽读原文（protein_intake、barbell_squat） | 符合 | 15 条全部补齐 9 字段；`exercise_id == id`（§2.2"建议相同"）；正文零改动（git diff 129+/0−） |
| §2.3 nutrition/FAQ 指定 id | 6 条 frontmatter | `test_knowledge_meta.py::test_designed_nutrition_faq_ids` | 符合 | 六个指定 id 全部落位 |
| §2.6 来源纪律（source 须在 SOURCES.md 登记） | frontmatter `source` 字段 | `test_sources_registered` | 部分符合 | 断言偏弱：exercise 类只查 `"NSCA" in SOURCES`（一次性、非逐条映射）；非 exercise 按 title 查——见观察项 3 |
| §7.1.4 同义词扩展（查询与索引两侧、静态表） | `rag/synonyms.py:18-66`、`rag/text.py:69-72`（tokenize_expanded）、`rag/bm25.py:72,92`（索引+查询两侧接入） | `test_rag_contracts.py::test_synonyms_expand` | 符合 | §7.1 示例组（卧推/bench press/胸推、蛋白粉/乳清/whey、平台期/停滞期、空腹训练/fasted）全部在表；归一化口径与 text.normalize 一致；无 rag 外依赖（§3.5） |
| §6.3 向量缓存（content_hash→vector、原子写、断点续跑语义） | `rag/cache.py:20-81` | `test_rag_contracts.py::test_vector_cache_roundtrip_and_fill` | 符合 | tmp+`os.replace` 原子写；损坏/缺失视为空；`embed_missing` 按 `EMBEDDING_BATCH=16` 分批、条数不符抛 `EmbeddingError`；hash 命中即复用 |
| §6.4 索引构建不在请求路径、部署/维护期执行 | `scripts/build_index.py`（独立脚本，运行时不加载） | `test_index_build.py`（2 用例） | 符合 | 默认 `--embedder none` 不联网；minimax 缺密钥显式 `SystemExit`；产物 `index-<space>.json` + `vectors-<space>.json` |
| §3.4 组件版本写进索引元数据 | `scripts/build_index.py:117-132` | `test_index_build.py::test_hybrid_build`（embedder_model/mode 断言） | 部分符合 | reader_version/chunker_version/embedder_model/mode 齐；**缺 `pipeline_version`**（R-⑥2-04，`rag/ingest.py:20` 已有常量未带入） |
| §11.1 golden query 30 条（10 动作/8 营养/4 FAQ/4 跨条目/4 负样本） | `tests/fixtures/knowledge_queries.json` | `test_eval_retrieval.py::test_query_set_shape` | 符合 | 构成精确匹配（脚本实测 Counter：exercise 10/nutrition 8/faq 4/cross 4/negative 4） |
| §11.2 门槛（BM25 recall@3 ≥0.70 CI 必过、负样本 ≤0.25） | `scripts/eval_retrieval.py:29-30,144-146` | `test_eval_retrieval.py::test_thresholds` | 部分符合 | 门槛执行与退出码正确、复跑达标；但**指标口径为 any-hit 且 cross 查询未被真实检验**（R-⑥2-02）、**评测绕过线上准入阈值**（R-⑥2-03） |
| §11.3 报告留档 `docs/检索评测/YYYY-MM-DD-<mode>.md` | `docs/检索评测/2026-12-01-bm25.md` | 审查复跑比对 | 部分符合 | 格式与数字一致；但 top-3 混入 `SOURCES` 条目（R-⑥2-01），报告纯净性受损 |
| §13 ⑥-2 里程碑行补 synonyms（⑥-1 报告 §8.3 入口条件） | 知识 §13、存储 §11 各 1 行 | — | 符合 | 文档 diff 仅此 2 处，无夹带 |
| 语料边界（§2.1 语料表 = 15 条，SOURCES.md 是总账非条目） | `rag/ingest.py:36-42` + `rag/readers/markdown.py:49-51,83,91` | — | **不符合** | `SOURCES.md` 被 `iter_markdown_files` 收录、entry_id 回退 stem `"SOURCES"`、status 缺省 approved → 进入索引与评测，见 R-⑥2-01 |

**里程碑范围核对**：运行时索引加载与 `knowledge/retriever.py` 门面（⑥-3）、PDF（⑥-6）、
混合评测（需真实嵌入）未做——与进展记录"未做（按计划）"一致，**无范围蔓延**。

## 3. 发现清单

| 编号 | 级别 | 证据 | 期望（设计） | 实际 | 建议 |
|---|---|---|---|---|---|
| R-⑥2-01 | **P1** | 评测报告 `docs/检索评测/2026-12-01-bm25.md` q19/q20/q21 行 top-3 第三位为 `SOURCES`；`rag/ingest.py:36-42`（`iter_markdown_files` 仅按 `is_skipped` 过滤）、`rag/readers/markdown.py:49-51`（跳过规则只有 `_` 前缀/`_pending`）、`:83`（status 缺省 approved）、`:91`（无 frontmatter id 回退 `path.stem`）；`tests/test_knowledge_meta.py:40` 测试侧显式排除 `SOURCES.md`（自证其非知识条目） | §2.1 语料表为 15 条内容 + 模板，`SOURCES.md` 定位是"来源总账"（§2.6）；§2.2 `id` 为"全局唯一稳定 id"（可入索引条目应有 frontmatter） | 总账文件被当条目摄取：占用 q19/20/21 各一个 top-3 席位（评测失真）；⑥-3 接入 chat 后总账文本可被注入 `<knowledge>` 并获 `[K#]` 引用编号 | 摄取侧收口：**无 frontmatter `id` 的 `.md` 不入索引**（与 §2.2 语义一致，比硬编码文件名更一般），或显式排除 `SOURCES.md`；补回归用例（对 `knowledge/` 建索引断言无 `entry_id=="SOURCES"` 块）；重跑评测并更新报告 |
| R-⑥2-02 | P2 | `scripts/eval_retrieval.py:74-78`（首个 expected 命中即计 1）；报告 q23/q24/q26 行：top-3 全为同一 entry 的块，第二期望条目未进 top-3 仍判 ✅ | §11.1 专设 4 条"跨条目"查询（双期望条目）；§11.2 "recall@3 ≥ 0.70" 未定义公式 | "recall@3"实为 any-hit@3：recall 1.000 高估（按条目级口径约 0.94，门槛结论不变）；cross 场景的多条目召回能力未被真实检验 | 在 §11.2 或报告头写明指标口径；如需检验 cross 能力：按 entry 去重取 top-k 条目，或对 cross 查询单独断言"全部期望条目命中" |
| R-⑥2-03 | P2 | `scripts/eval_retrieval.py:60`（`min_bm25=0.0`） | §7.4 线上准入"BM25 ≥1.0 或余弦 ≥0.30" | 评测绕过准入阈值，与线上口径不一致（正样本更宽松、负样本更严格）；负样本 0.000 在更严口径下是更强结果，但未声明 | 报告头注明"min_bm25=0，测纯排序质量"，或补一组按线上阈值的对照数字 |
| R-⑥2-04 | P2 | `scripts/build_index.py:117-132`（meta 无 pipeline_version）；`rag/ingest.py:20`（常量已存在） | §3.4"组件版本写进索引元数据：reader_version / chunker_version / embedder_model / **pipeline_version**" | 索引清单缺 pipeline_version（R-⑥1-05 的残留尾巴：IngestReport 补了、清单漏了） | meta 补一行 `"pipeline_version": PIPELINE_VERSION` |
| R-⑥2-05 | P2 | `scripts/build_index.py:86-95`（逐目录独立 Store 摄取后 `chunks.extend` 合并）；`rag/stores/memory.py:33-35`（重复检查仅单目录内） | §10 `KNOWLEDGE_EXTRA_DIRS` 外置语料与仓库语料共同构建（⑥-3/⑥-6 场景）；§3.3 不变量"chunk_id 全局唯一" | 跨目录同 id 条目会静默产生重复 chunk_id 写入索引 JSON，错误延迟到 ⑥-3 运行时加载才暴露 | 写清单前全局唯一性断言，冲突时响亮失败并报出冲突目录/条目 |

**观察项（不编号、不阻塞）**：

1. 同条目多块占满 top-k（q01 `barbell_squat×3`）：⑥-3 chat 注入 `<knowledge>` 时
   建议考虑条目多样性（每条目至多 N 块）；§8.1 未约束，留 ⑥-3 设计判断。
2. `test_eval_retrieval::test_thresholds` 对 BM25 基线额外断言 MRR ≥0.65——比 §11.2
   （MRR 门槛属"混合"行）更严，属正向加严，无需改。
3. `test_sources_registered` 的 exercise 断言只查 `"NSCA"` 出现一次，强度弱；
   可收紧为逐条 source 登记核对（⑥-3 顺手）。
4. synonyms 子串匹配（如"平板"组）在健身域语料下误扩展风险可接受，docstring 已写
   维护纪律（§7.1"人工维护"口径）。
5. ⑥-1 遗留闭环确认：`agent/llm.py` InvalidURL 连带观察已随 `4b064a8` 修复
   （构造异常映射 + `test_client_construction_error_maps_unavailable` 回归，
   发起人批准），⑥-1 报告 §8.3 遗留 1 关闭。

## 4. 超范围变更

| 文件 | 变更 | 是否属本批 | 处理建议 |
|---|---|---|---|
| `docs/评审/reports/2026-11-18-确定性E2E.md` | 前批 §8 复审追加（仍未提交） | 否 | 持续保持原状；提醒：该文件已跨 3 个批次悬置，建议随下次文档批一并提交收口 |

除上表外无超范围变更；设计文档改动严格限定为 2 处里程碑行（diff 实证）。

## 5. 文档一致性

1. 进展记录 ⑥-2 条目与实物一致：交付清单、660 用例、评测数字、"未做（按计划）"
   清单均经实证；无"状态高于实际"表述。
2. 评测报告 `2026-12-01-bm25.md` 的数字可复现（审查独立复跑一致），但其
   "recall@3：1.000"的语义受 R-⑥2-01/02 影响（SOURCES 占位 + any-hit 口径），
   修复后应重新生成并在报告头标注口径。
3. ⑥-2 入口条件（⑥-1 报告 §8.3：synonyms 写入里程碑行）已在本批闭环——
   编码方按评审意见先行修订文档再实施，流程正确。

## 6. 未覆盖 / 无法判定

| 条款 | 缺什么 | 谁来补 |
|---|---|---|
| §11.2 混合模式门槛（recall@3 ≥0.80 且 ≥BM25+0.05、MRR ≥0.65） | 需真实 `embo-01` 嵌入；`--mode` 仅实现 bm25 | staging 发布前手动跑（§11.3），结果进交付记录——⑥-3/⑥-4 批 |
| §11.1 PDF 追加 6 条 golden query（总数 36） | 属 ⑥-6 | ⑥-6 批 |
| 真实 MiniMax 嵌入下的向量缓存往返 | `test_index_build` 用 FakeEmbedder（dim=8）；真实 wire 已在 ⑥-1 test_embedding mock 覆盖 | staging 冒烟（`TEST_EMBEDDING=1` 口径） |

## 7. 台账与基线建议

1. **不推进基线**：本批未提交。顺序：修 R-⑥2-01（P1，含回归用例 + 重跑评测更新
   报告）→ DSH 复核（本报告 §8）→ 发起人确认 → 按《开发约定》提交 → 推进基线。
   R-⑥2-04/05 均为一行级修复，建议随 P1 顺手收掉；R-⑥2-02/03 至少落"报告头
   标注口径"。
2. 台账"已评审"表建议行（提交后登记）：
   `2026-12-01 | ⑥-2 frontmatter/同义词/索引/评测（含复审） | 9c3613d..<提交> | ✅ | 2026-12-01-⑥批2-frontmatter与检索评测.md | R-⑥2-02/03（口径标注）`。
3. 追踪矩阵 ⑥-2 行：`未开始` → `部分交付（待 P1 修复）` → 复审通过后 `已交付`。
4. ⑥-3 入口条件：R-⑥2-05 跨目录唯一性（外置语料接入前必须）；观察项 1/3 建议
   随 ⑥-3 处理；`2026-11-18-确定性E2E.md` 悬置改动收口。

---

*审查方法：新增/修改代码全部逐行阅读；15 条 frontmatter 抽读 2 条原文 + 6 用例
测试面覆盖；评测由审查会话独立复跑比对（写临时路径，未触碰仓库报告）；
用例净增数逐文件清点核算（648+12=660）。全部判定附设计条款原文位置 + file:line。*

---

## 8. 复审（2026-12-01，R-⑥2-01～05 处置核验）

### 8.1 复审对象与证据

- 对象：工作区未提交改动——`rag/readers/markdown.py`（id 强制）、
  `scripts/eval_retrieval.py`（口径重构）、`scripts/build_index.py`（版本/唯一性）、
  `tests/test_knowledge_meta.py`、`tests/test_index_build.py`（各 +1 用例）、
  `tests/fixtures/knowledge_queries.json`（4 条查询改动，见 R-⑥2-06）、
  `docs/检索评测/2026-12-01-bm25.md`（重新生成）、`进展记录.md` 处置条目。
- 测试（审查会话实跑，去代理变量）：全量 `Ran 662 tests / OK (skipped=47)`，
  exit 0——与声明一致（660 + 2 新用例）。
- 评测独立复跑（写临时路径）：`recall 1.0 / MRR 0.9808 / 负样本 0.0 /
  cross_full 1/4`——与重新生成的入库报告（1.000/0.981/0.000/1/4）完全一致；
  报告全文 `SOURCES` 出现次数 = 0。
- `python -B scripts/lint_docs.py` exit 0。

### 8.2 逐项处置判定（5/5 闭环）

| 编号 | 处置 | 复审判定 | 证据 |
|---|---|---|---|
| R-⑥2-01（P1） | Reader 强制 frontmatter `id`，无 id 的 `.md` 抛 `SkipSourceError`（比硬编码文件名更一般，与 §2.2"id 为全局唯一稳定标识"语义一致） | **闭环** | `rag/readers/markdown.py:86-90`（id 检查先于 entry_id 回退删除）；回归 `test_knowledge_meta.py:86 test_sources_md_not_indexed`（直读 SOURCES.md 断言 Skip + 全库摄取断言无 `entry_id=="SOURCES"` 块）；重跑评测报告 top-k 无 SOURCES（q19 现为 `fasting_training, meal_timing`，席位归还真实条目） |
| R-⑥2-02（P2） | `evaluate` 改条目级去重：同一 entry 多块只占一名；新增 `cross_total/cross_full/cross_full_rate`；报告头写明口径 | **闭环** | `scripts/eval_retrieval.py:82-88`（unique 去重）、`:96-100`（cross 统计）；报告头"指标口径"行 + 表格列名"Top-k（条目去重）"；跨条目全命中 1/4 如实**记录且不设门槛**——诚实呈现，未粉饰 |
| R-⑥2-03（P2） | 增 `--min-bm25` 参数（默认 0=纯排序），报告头标注线上默认 1.0 | **闭环** | `scripts/eval_retrieval.py:163-164`（CLI）、`:131-132`（报告头"准入阈值"行含 min_bm25 快照值） |
| R-⑥2-04（P2） | index meta 补 `pipeline_version` | **闭环** | `scripts/build_index.py:137`（引用 `rag/ingest.py:20` 常量）——§3.4 四项版本溯源齐备 |
| R-⑥2-05（P2） | 跨目录 chunk_id 冲突在写清单前失败 | **闭环** | `scripts/build_index.py:98-106`（全局 seen 字典，`ValueError` 携带冲突 chunk_id/entry_id/重复来源）；`test_index_build.py:55 test_cross_dir_duplicate_chunk_id_fails` |

### 8.3 新增发现（复审期间）

| 编号 | 级别 | 证据 | 问题 | 建议 |
|---|---|---|---|---|
| R-⑥2-06 | P2 | `tests/fixtures/knowledge_queries.json` 与初审时评测报告快照逐行比对：q23 措辞改动（原"膝伤还能做深蹲吗蛋白质要加吗"——与知识文档 §11.1 跨条目示例句一致——改为"膝伤做深蹲，蛋白质摄入要加吗"）；q24/q26 改用条目全名（"罗马尼亚硬拉""杠铃俯身划船"）；q22 expected 从 2 条收窄为 1 条（收窄后 cross 查询恰为 4 条，与 §11.1 构成对齐，方向合理）；`进展记录.md` ⑥-2 处置条目**未登记**上述改动 | golden set 是评测基线（§11.1），处置期改动未留痕，审计链断裂；q23 改动后与 §11.1 示例句不再一致；q24/q26 改全名降低了 cross 查询难度（对记录项 cross_full_rate 有影响）。**门槛结论不受影响**（recall 1.000、负样本 0.000 前后一致，MRR 0.974→0.981 无门槛，cross_full 仅记录） | ① 进展记录补登 golden set 改动清单与动机（提交前完成，无需再走复审）；② §11.1 示例句与 fixture 对齐（改文档或还原 q23 原句，二选一）；③ 确立纪律：评测集改动须登记 + 附理由，报告头可考虑记录 fixture 内容 hash |

### 8.4 复审结论与遗留

**⑥-2 批复审通过（R-⑥2-01～05 全部闭环，评测可复现，662 用例全绿）。
提交前须完成 R-⑥2-06 ①（进展记录补登 golden set 改动）——轻量文书动作，
不要求二次复审；②③ 可随 ⑥-3。**

遗留（不阻塞提交）：

1. R-⑥2-06 ②③（§11.1 示例句对齐、评测集变更纪律/fixture hash）。
2. 初审观察项 1（⑥-3 chat 注入的条目多样性）、观察项 3（sources 断言强度）
   随 ⑥-3 处理。
3. `docs/评审/reports/2026-11-18-确定性E2E.md` 悬置改动仍未提交（跨 3 批），
   建议随本批文档一并收口。
4. 台账登记建议（提交后）：已评审表补行
   `2026-12-01 | ⑥-2 frontmatter/同义词/索引/评测（含复审） | 9c3613d..<提交> | ✅ 通过 | 2026-12-01-⑥批2-frontmatter与检索评测.md（§8） | R-⑥2-06（P2 登记项）`；
   追踪矩阵 ⑥-2 行改"已交付"；随后 `--update-baseline`。
