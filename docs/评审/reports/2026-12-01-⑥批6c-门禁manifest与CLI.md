# 评审报告：⑥-6c 质量门禁 / Manifest / 摄取 CLI 与批准工作流

- **审查对象**：基线 `dd36ee8` → 工作区未提交改动（⑥-6a/6b 已审部分之外的增量）：
  新增 `scripts/ingest_pdf.py`（778 行）、`knowledge/pdf_manifest.json`（空 sources）；
  修改 `rag/readers/pdf.py`（JS/附件/多栏检测）、`rag/registry.py`（READERS 注册 pdf）、
  `rag/chunkers/page.py`（figure 防重/docstring）、`tests/test_pdf_ingest.py`（+9 用例）、
  `tests/test_rag_contracts.py`（reader 注册断言）、`docs/知识检索设计文档.md`
  （§14 补两条已知限制）、进展记录
- **审查时间**：`2026-12-01`
- **参与 Agent**：编码方未知（⑥-6c 批）；审查：DSH 评审会话
- **批次整改项**：⑥-6c 切片（《PDF 摄取实现设计 v1.0》§4/§6/§8/§9、
  《知识检索设计文档 v1.4》§2.4/§4.2/§4.3/§4.6/§6.5/§10）+ ⑥-6a/6b 评审处置
- **审查结论**：**通过**——无 P0/P1；R-⑥6c-01～04（P2）登记遗留，
  建议 01/03 随 ⑥-6d 顺手收口；⑥-6a/6b 处置项全部闭环

---

## 1. 范围与证据

- 新提交：0 个（基线 `dd36ee8`；6a/6b/6c 同工作区分片送审，提交拆分建议见 §7）。
- 测试命令与结果（**全部由审查会话实跑**）：
  - 定向：`tests.test_pdf_ingest + test_chunking + test_rag_contracts +
    test_isolation` → `Ran 86 tests / OK`——与声明一致；
  - SQLite 全量：`Ran 768 tests / OK (skipped=51)`，exit 0——与声明一致
    （758 + 10：pdf_ingest 9 + contracts reader 注册 1）；
  - **PG 全量**：`TEST_POSTGRES_URL + TEST_POSTGRES_REQUIRED=1 +
    TEST_BACKUP_REQUIRED=1` → `Ran 768 tests / OK`（0 skipped，95.7s），exit 0；
  - **懒加载三重复验**：子进程 `import rag.registry, scripts.ingest_pdf` 后
    `'pypdf' in sys.modules` → **False**——注册表新增 `pdf` 项与摄取脚本导入链
    均不触发 pypdf 加载（DoD 2 / v1.4 §12 懒加载契约在 6c 后仍成立）。
- `python -B scripts/lint_docs.py` exit 0。
- 切片纪律：按文档选 chunker/索引加载/`RAG_*` 运行时接线未动（⑥-6d）、
  评测 fixture 未动（⑥-6e）——与"本批不做"声明一致，**无范围蔓延**。

## 2. 逐项核对（⑥-6c 切片）

| 设计条款 | 实现位置 | 测试 | 判定 | 说明 |
|---|---|---|---|---|
| §4.1/D-⑥6-02 manifest 顶层 `{"schema_version":1,"sources":[…]}`、原子写、未知字段保留 | `knowledge/pdf_manifest.json`；`ingest_pdf.py:164-173`（tmp+`os.replace`）、`_manifest_sources:513-526`（按 id 替换、他项原样保留） | `test_manifest_validation_errors`、`test_happy_path_manifest_report_and_render` | 符合 | — |
| §4.2 校验：id 唯一/category/status/storage/language 枚举/sha256 64 位小写/pages>0/license 非空/title 非空/tags 数组/路径越界 | `validate_manifest:176-219` + `resolve_entry_path:120-135`（绝对路径、`..`、`resolve().relative_to` 三重防越界） | `test_manifest_validation_errors` | 符合 | v1.4 §2.4"不接受绝对路径入库"落实；路径不接受请求参数拼接（§4.5）✓ |
| §4.2 状态机 pending→extracted→approved/rejected；approved 源 hash 变化默认拒绝、`--force` 重摄取且旧批准稿不自动删 | `ingest_entry:411-428`（skip/hash 变化 `FileExistsError`→exit 4/force 放行）、`approve_entry:547`（仅 extracted 可批准） | `test_approve_gate_hash_and_move`、幂等声明（同 sha 二次 skip） | 符合 | 与 D-⑥6-04"_pending + status 双保险"一致 |
| §4.3 质量门禁五指标 + 扫描件 + language 联动（CJK 仅 zh） | `evaluate_quality:349-387`（阈值常量 200/1%/30%/10%/5×，`PDF_MIN_CHARS_PER_PAGE` 等可覆盖） | `test_quality_gate_rejects_blank_pdf` | 符合 | 突变 >5× → warning（anomaly 人工判断）与 v1.4 分级一致；拒绝含 metric/actual/threshold/advice |
| §4.3 拒绝即整本拒绝、不产待审稿；门禁不改写内容 | `ingest_entry:478-490`（rejected 分支不渲染不写稿） | 同上 | 符合 | — |
| §4.5/v1.4 安全：JS/附件不执行仅报告 | `pdf.py:347-360 _security_flags`（只读 /Names 与 attachments 计数）、`evaluate_quality:381-384` → warning | `test_pdf_ingest` Reader 报告 JS/附件断言 | 符合 | ⑥-6a 观察项 4 闭环 |
| §4.2 多栏疑似仅标记 | `pdf.py:363 _multi_column_suspect` → `multi_column_suspect_pages` → warning | 同上 | 符合 | ⑥-6a 初审"归属待明确"项落位 Reader 报告面 |
| §4.6.6（v1.4）sample_plan：首/中/末各 2 页 + ceil(pages×ratio) + 随机图注 10 个，确定性可复现 | `build_sample_plan:332-346`、`_sample_pages:313-329`（seed=entry_id，必审页不被取整截掉） | `test_sample_pages_keeps_first_mid_last` | 符合 | 确定性种子设计使审核清单可复跑核验——加分项 |
| §4.6.6 批准门槛：`reviewed_pages ≥ ceil(pages×ratio)` + 含首中末必审页 + 图注样本覆盖 + `pending_sha256` 一致；不足 exit 4；`--waiver` 显式留痕、`--waive-hash` 人工修补留痕 | `approve_entry:543-596` | `test_approve_gate_hash_and_move`、`test_approve_rejects_hash_mismatch_and_waive` | 符合 | R-⑥6D-01（⑥批6 设计评审 P1）的实现侧完整落地；waiver 追加 `[waiver] …` 进 review_notes 可审计 |
| §8 Markdown 产物：frontmatter 全字段（含 pending_sha256/reviewed_pages/extractor）、`<!-- page: N -->`、章节 `##`、图注独立成段、页标记不进正文 | `render_markdown:269-294`、`_render_frontmatter:234-266` | `test_happy_path_manifest_report_and_render` | 部分符合 | 转义/引号规则未实现（D-doc §8"标题含 `:`/`[` 按最小规则转义或双引号包裹"）——R-⑥6c-03 |
| §6.5（v1.4）生成稿 hash 指纹：`canonical_pending_hash` 剔除自身行后可复算，批准时校验 | `canonical_pending_hash:297-301`、`render_extracted:304-310`、`approve_entry:553-556` | `test_approve_rejects_hash_mismatch_and_waive` | 符合 | R-⑥6D-05 实现侧闭环；"人工修补后 hash 变化须留痕"以 `--waive-hash` 显式化 |
| §6.2 报告 JSON：路径 `data/knowledge_sources/reports/<id>-<sha8>-<UTC>.json`（gitignore）、字段齐备（extractor 版本/extraction_mode/metrics/page_anomalies/chapters/captions/sample_plan/warnings/reasons/pending_sha256/duration） | `report_path:390-394`、`report_payload:462-477` | happy path 用例断言报告存在与字段 | 部分符合 | `duration_s` 未记录；"报告记录实际使用阈值"仅拒绝时进 reasons——R-⑥6c-04 |
| §9 CLI：--id/--all/--approve/--validate、--dry-run 不写、--force、--extract-images 明确拒绝（exit 1 提示 ⑥-7）、PDF_EXTRACTOR 白名单（非 pypdf exit 1）、结构化 JSON 输出、退出码 0/1/2/3/4 | `main:663-774`、常量 `:43-47` | `test_dry_run_does_not_write`、`test_cli_validate_and_extract_images` | 部分符合 | `--file` 调试参数未实现（R-⑥6c-02）；退出码 3 实际不可达（R-⑥6c-01）；其余逐字对应 |
| §9 不联网、不调用 LLM、不写 knowledge/ 之外（除显式参数） | 全文件仅 stdlib + rag 导入；写路径仅 pending/external/report/manifest | 代码审阅 | 符合 | — |
| D-⑥6-04 批准移动：repo → `knowledge/<category>/<id>.md` + 删待审稿；external → 原地改 status | `approve_entry:580-592`、`approved_path:144-146`、`_replace_frontmatter_status:599-623` | `test_approve_gate_hash_and_move`、`test_external_output_stays_in_place` | 符合 | frontmatter 同步 status/reviewed_pages/review_notes ✓ |
| R-⑥6b-01 READERS 注册 | `rag/registry.py`（`"pdf": PdfReader`，build_reader 返回类型改 `ReaderPort`） | `test_rag_contracts`（`available("reader")==["markdown","pdf"]`、`build_reader("pdf")`） | 符合 | ⑥-6b P2 闭环 |
| R-⑥6b-02 v1.4 §14 登记 | §14 第 11 条（罗马数字误剥）；多栏人工校对既有条目覆盖 | grep 实证 | 符合 | ⑥-6b P2 闭环 |
| ⑥-6b 观察项 1/2 | `page.py:82-83`（换行不作切点的有意差异留痕）、`:313-321`（`figure_added` 防重复 extend） | — | 符合 | 闭环 |

## 3. 发现清单

| 编号 | 级别 | 证据 | 期望（设计） | 实际 | 建议 |
|---|---|---|---|---|---|
| R-⑥6c-01 | P2 | `ingest_entry:440-456` 内部捕获 `ReaderError` → manifest 置 `rejected` + 返回 status="rejected" → `main:761-762` 映射 exit 2；`main:766-768` 的 `ReaderError→EXIT_EXTRACT(3)` 分支成为**死代码**；tests 中加密/无效 PDF 仅直测 Reader，无 CLI 退出码用例 | D-⑥6-08"2 质量门禁拒绝 / **3 提取失败**"；v1.4 §4.2"rejected：门禁/人工拒绝" | 加密/无效/超限 PDF 经 CLI 一律 exit 2 且 manifest 状态写成 rejected——提取失败与门禁拒绝两语义合并，exit 3 不可达；状态机 rejected 语义被扩展 | ReaderError 不置 rejected（保持 pending、错误只进报告），透出给 main 映射 exit 3；补 CLI 级退出码 2/3 判别用例 |
| R-⑥6c-02 | P2 | D-doc §9 用法行 `[--file <explicit.pdf>]`（"仅本机显式调试用，仍要求 manifest 在册"）；v1.4 §2.4 处置口径"绝对路径仅 `--file` 调试参数"；`main:665-681` argparse 无 `--file`；⑥-6c"本批不做"清单未点名 | CLI 提供 `--file` 显式调试通道 | 未实现、未登记——静默缺项（R-⑥3-01 同模式，幸而影响面小：manifest 相对路径可覆盖全部正式流程） | ⑥-6d 补 `--file`（校验 manifest 在册 + 仅本机），或在进展记录显式登记不做并回写 D-doc §9 |
| R-⑥6c-03 | P2 | D-doc §8"标题含 `:`/`[` 等字符时按最小规则转义或用双引号包裹（写入器统一实现）"；`_yaml_value:229-231` 仅折叠换行，无引号/转义 | 写入器实现最小转义 | 边缘场景（如 title=`[入门]`）会被 `parse_frontmatter` 的方括号规则误读为列表；`:` 因 partition 语义无碍 | `_yaml_value` 对含 `[`/`]`/前导特殊字符的值加双引号；补一条往返用例（render → MarkdownReader 读回字段一致） |
| R-⑥6c-04 | P2 | v1.4 §6.1"阈值可由 PDF_* 配置覆盖，**报告记录实际使用值**"；`report_payload:462-477` 无 settings 快照字段，阈值仅在 rejected 的 reasons 内出现；§6.2 示例含 `duration_s`，实现未记 | 任何 decision 下报告都含实际阈值与耗时 | extracted/anomaly 报告无法复核"当时用的什么阈值"；调参留痕链不完整 | report_payload 增 `settings`（五阈值+ratio+extractor）与 `duration_s`；⑥-6c 内一行级改动 |

**观察项（不编号、不阻塞）**：

1. `approve_entry` 的 `required_count` 用**批准时**的 `review_sample_ratio` 计算，
   而必审页清单来自**提取时**报告的 sample_plan——两次运行间改环境变量会出现
   轻微不一致（必审页校验仍以 plan 为准，影响极小）；建议 required_count 也
   优先取报告内数值。
2. `_manifest_sources` 在 manifest 读取失败时回退 `[current]`（整表覆盖）——
   主流程已先校验 manifest，此分支实际不可达；防御性代码建议改为报错更安全。
3. sample_plan 以 seed=entry_id 确定性生成——审核人可独立复算核验清单，
   该设计值得在 ⑥-6e 评测报告中沿用同口径。

## 4. 超范围变更

无。`rag/readers/pdf.py`/`rag/chunkers/page.py`/`rag/registry.py` 改动均为
⑥-6b 评审处置或本批声明的 Reader 补充；`docs/评审/` 无触碰。

## 5. 文档一致性

1. 进展记录 ⑥-6c 条目与实物一致：交付清单、86/768/768(PG) 三组数字经独立
   复跑吻合；⑥-6b 处置六项逐条回验属实（R-⑥6b-01/02、观察项 1/2 代码实证，
   观察项 3/4 声明保留）；"本批不做"清单与切片一致。
2. v1.4 §14 新增第 11 条（罗马数字误剥）与代码注释互指成立——R-⑥6b-02 的
   "注释引用不存在登记"已消除。
3. 缺口即发现清单四项（exit 3 语义、--file、转义、报告阈值快照），均属
   "实现低于文档承诺"方向，无"状态高于实际"表述。

## 6. 未覆盖 / 无法判定

| 条款 | 缺什么 | 谁来补 |
|---|---|---|
| 真实书籍端到端摄取（门禁调参、sample_plan 实操、批准链路全走一遍） | 无真实语料；合成 fixture 只验机制 | 首本书摄取时按 §6.1"报告记录实际使用值"调参留档（依赖 R-⑥6c-04 先补） |
| CLI 退出码 3 | 当前不可达（R-⑥6c-01） | 随 R-⑥6c-01 修复补用例 |

## 7. 台账与基线建议

1. 本批**通过**（P2×4 登记遗留，其中 R-⑥6c-01/03 建议 ⑥-6d 顺手收口，
   R-⑥6c-02/04 最晚 ⑥-6e 文档批）。顺序：发起人确认 → 提交 → 台账 →
   `--update-baseline`。提交仍建议按 ⑥-6a/6b/6c 报告 §4 口径拆分 commit
   （设计定稿 / 6a / 6b / 6c）。
2. 台账"已评审"表建议行：
   `2026-12-01 | ⑥批6 设计+6a+6b+6c（PDF 摄取链路） | dd36ee8..<提交> | ✅ 通过 | 四份 ⑥批6 系列报告 | R-⑥6c-01~04（P2）`。
3. ⑥-6d 入口条件（累计）：R-⑥6c-01/02/03、R-⑥6b 观察项（caption embed 章节
   取值）；⑥-6d 自身范围按 D-doc §10 验收——按文档选 chunker（ingest_paths/
   build_index/retriever/eval 四处）、索引产物加载（v1.4 §6.4 list[dict] 还原 +
   版本校验 + 回退重建 warning）、`RAG_*` 七项接线、引用页码展示
   （`[K1] 书名 p.88`）、R-⑥3-02/R-⑥4-04 闭环证据。

---

*审查方法：`scripts/ingest_pdf.py` 778 行全文逐行阅读并与 v1.4 §2.4/§4/§6/§9、
D-doc §4/§6/§8/§9 逐条对拍；Reader 补充项（JS/附件/多栏）回验源码；测试实跑
三套（定向 86 / SQLite 768 / PG 768）+ 懒加载子进程复验；⑥-6a/6b 处置项
逐条回验。全部判定附条款原文 + file:line。*
