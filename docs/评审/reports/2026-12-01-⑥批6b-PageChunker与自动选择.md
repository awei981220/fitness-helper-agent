# 评审报告：⑥-6b PageChunker 与自动选择

- **审查对象**：基线 `dd36ee8` → 工作区未提交改动（⑥-6a 已审部分之外的增量）：
  新增 `rag/chunkers/page.py`（385 行）；修改 `rag/registry.py`（注册 "page"）、
  `rag/chunkers/__init__.py`、`tests/test_chunking.py`（TestPageChunker 11 用例）、
  `tests/test_rag_contracts.py`（page 注册断言）、`docs/知识检索设计文档.md`
  （v1.3→v1.4，属设计定稿批回写）、⑥-6a 处置增量（`rag/readers/pdf.py` 观察项
  修订、`tests/test_pdf_ingest.py` 大小上限用例、`tests/pdf_fixtures.py` docstring）
- **审查时间**：`2026-12-01`
- **参与 Agent**：编码方未知（⑥-6b 批）；审查：DSH 评审会话
- **批次整改项**：⑥-6b 切片（《PDF 摄取实现设计 v1.0》§7/§12、《知识检索设计文档 v1.4》
  §5.3/§5.6/§5.7/§12）+ ⑥-6a 评审处置（R-⑥6a-01、观察项 1/2/3/5）
- **审查结论**：**通过**——无 P0/P1；R-⑥6b-01/02（P2）随 ⑥-6c 收口；
  ⑥-6a 处置项 5/5 闭环

---

## 1. 范围与证据

- 新提交：0 个（基线 `dd36ee8`；⑥-6a 与本批同工作区，分片送审口径已在
  ⑥-6a 报告 §4 建议提交拆分）。
- 测试命令与结果（**全部由审查会话实跑**）：
  - 定向：`tests.test_chunking + test_rag_contracts + test_pdf_ingest` →
    `Ran 67 tests / OK`——与声明一致；
  - SQLite 全量：`Ran 758 tests / OK (skipped=51)`，exit 0——与声明一致
    （746 + 12：PageChunker 11 + 大小上限 1）；
  - **PG 全量**：`TEST_POSTGRES_URL + TEST_POSTGRES_REQUIRED=1 +
    TEST_BACKUP_REQUIRED=1` → `Ran 758 tests / OK`（0 skipped，97.3s），exit 0；
  - **懒加载复验（DoD 2 在 6b 后仍成立）**：registry 现导入 `page.py` →
    `rag.readers.pdf`，子进程 `import rag.registry, rag.chunkers,
    knowledge.retriever` 后 `'pypdf' in sys.modules` → **False** ✓；
  - `python -B scripts/lint_docs.py` exit 0（含 v1.4 文档）。
- 切片纪律：`ingest_paths/build_index/KnowledgeRetriever` 的按文档选 chunker
  未动（⑥-6d）、门禁/manifest/CLI/渲染未动（⑥-6c）、评测 fixture 未动（⑥-6e）
  ——与"本批不做"声明一致，**无范围蔓延**。

## 2. 逐项核对（⑥-6b 切片）

| 设计条款 | 实现位置 | 测试 | 判定 | 说明 |
|---|---|---|---|---|
| §5.3/§7.1 页为硬边界、块不跨页、`locator={"page": N}` | `page.py::_group_pages`（按 locator 分页；无页码块归当前页；首页即缺页码抛 `ChunkingError`） | `test_page_boundaries_and_chunk_ids`、`test_missing_page_locator_raises` | 符合 | §7.1"无页则拒分块并报错"逐字落实 |
| §5.3 页内 300–600 字累积、硬上限 600 | `_build_pieces`（累积至 `max_chars` 即 flush） | `test_long_page_splits_and_short_merges` | 符合 | 300 为目标下限非硬约束，与 HeadingChunker 同口径 |
| §5.1.3 <80 字碎块同页合并 | `_merge_small`（优先并入前块；首块过小时并入后块） | 同上 | 符合 | — |
| §5.1.4 超长段落按句末标点切分、不重叠；单句超长硬切 | `_split_text`（`。！？；!?;` 后切；单句 >max_chars 定长硬切保底） | `test_long_page_splits_and_short_merges` | 符合 | 与 HeadingChunker 的 `\n` 切分点小差异见观察项 3 |
| §5.3 图注并入页块、`meta.figures=[{ref, caption}]` | `_caption_unit`（caption block 直取 meta；**paragraph 经 `detect_caption` 重识别**——Markdown 往返路径）、`_build_pieces` figures 透传 | `test_caption_merges_into_page_chunk`、`test_markdown_roundtrip_caption_and_page` | 符合 | §7.2 往返约束的核心实现：复用 `rag.readers.pdf.detect_caption` 单一正则源，不重复口径 |
| §5.3 整页图注单独成块（正文 <80 字且图注 ≥30 字）`#p<page>-fig<n>`、不重复进页块 | `chunk():204-242`（figure_units 判定 + `_build_pieces` 按 id 跳过） | `test_full_page_caption_becomes_figure_chunk` | 符合 | D-doc §7.3.3 两个阈值均写死为常量判断 |
| §5.6（v1.4 并入 §5.3）表格 ≤600 整块、超长按行切且每块重复表头 | `_split_table`（header=首行，每 piece 重挂） | `test_table_split_repeats_header` | 符合 | `meta.table_like` 透传 ✓；TableChunker 不独立设类与 v1.4 修订一致 |
| §5.7/R-⑥6D-07 chunk_id：首块 `#p<page>`、第 2 块起 `-2/-3…`、图注块 `#p<page>-fig<n>`、同输入稳定 | `_to_chunks:357-358` + `_renumber`（同页多章节段导致的重号统一重排，保持首块无后缀） | `test_page_boundaries_and_chunk_ids`、`test_deterministic` | 符合 | `_renumber` 处理了"一页多 segment 各自从 1 计数"的碰撞边界——实现细致 |
| §7.1 heading_path 按章节推进（该页及之前最近 heading；无章节用 title） | `chunk():167,181-185`（current_chapter 跨页持续推进，segment 记录所属章节） | `test_page_boundaries_and_chunk_ids` | 符合 | 跨页章节继承语义正确 |
| §7.4 cross_page_break 启发式（页末无句末标点 + 下页首块非章节/图注/表格 → 标记；只标不拼） | `_page_breaks:262-284`，写入页内全部块 meta | `test_cross_page_break_flag` | 符合 | 与 D-doc §7.4 条件逐字对应；句号 `.` 也视为完整结束（英文语料合理扩展） |
| §7.4 空页不产块、只有标题的页不产空块 | `chunk():197-198`（无 segment 跳过）、`_to_chunks:338-339`（空文本跳过） | `test_page_boundaries_and_chunk_ids`（fixture 含空页） | 符合 | — |
| §7.3 meta 完整（category/exercise_id/source_type/chunker/chunker_version/table_like/figures/cross_page_break） | `_to_chunks:344-355`、fig 块 `:235-241` | 契约断言（test_chunking 各用例 meta 检查） | 符合 | — |
| §7.2 Markdown 往返双路径测试 | — | `test_markdown_roundtrip_caption_and_page`（MarkdownReader 读 PDF 生成稿样式 fixture → PageChunker，断言页码/图注不丢） | 符合 | 初审报告点名的"最有价值设计"已落地 |
| §3.4/D-doc §10.1 注册表 `"page"` + auto 选择 | `registry.py:20`（CHUNKERS 增 page）、`auto_chunker_name`（既有 pdf→page 分支）、`build_chunker` 返回类型改 `ChunkerPort` | `test_auto_chunker_selection`、`test_rag_contracts`（`available("chunker")==["heading","page"]`） | 部分符合 | `READERS` 仍未注册 `"pdf"`（§10.1 前半句），且 6b/6c/6d"不做"清单均未点名归属——见 R-⑥6b-01 |
| §12/lazy import 纪律 | `page.py` 无 pypdf import；registry 导入链实测不加载 pypdf | `test_pypdf_only_in_pdf_reader` + 审查子进程实证 | 符合 | — |

### ⑥-6a 评审处置核验（5/5 闭环）

| 项 | 处置 | 证据 |
|---|---|---|
| R-⑥6a-01 大小上限用例 | **闭环** | `test_pdf_ingest.py:211`：`PdfReader(max_file_mb=0.0001)` 触发拒绝——正是初审建议的极小值构造法 |
| 观察项 1 cjk_ratio | **闭环** | `pdf.py:185-188`：始终记录真实占比，门禁采信留给 ⑥-6c（注释明示） |
| 观察项 2 罗马数字误剥 | **部分闭环** | `pdf.py:37-39` docstring 已写限制；但注释声称"v1.4 §14 已登记"而 v1.4 §14 无此条目——见 R-⑥6b-02 |
| 观察项 3 XObject 近似 | **闭环** | `pdf.py:234` 注释明确"回退分支统计全部 XObject（含 Form）" |
| 观察项 5 fixture docstring | **闭环** | `tests/pdf_fixtures.py` 头注更正："加密变体由测试内 pypdf PdfWriter 构造；图片等变体 ⑥-6c" |

## 3. 发现清单

| 编号 | 级别 | 证据 | 期望（设计） | 实际 | 建议 |
|---|---|---|---|---|---|
| R-⑥6b-01 | P2 | D-doc §10.1"`registry.READERS` 增加 `\"pdf\": PdfReader`"；`rag/registry.py:18` READERS 仍仅 `{"markdown": …}`；⑥-6b"本批不做"清单（6c/6d/6e 各项）均未点名该注册 | 注册表白名单是组件启用唯一入口（§3.4"注册用显式字典，只允许白名单名字"） | `PdfReader` 可被直接 import 使用（测试/未来脚本），但未进注册表；归属悬空——与 ⑥-2 synonyms 缝隙同模式 | 在 ⑥-6c（CLI 直接构造 PdfReader 时）或 ⑥-6d（`RAG_READERS` 接线时）注册并补 `available("reader")` 断言；进展记录未做清单点名 |
| R-⑥6b-02 | P2 | `rag/readers/pdf.py:38-39` 注释"……v1.4 §14 已登记"；`docs/知识检索设计文档.md` §14 grep 罗马/ivxlcdm 零命中 | 注释与文档互指必须真实（文档一致性纪律） | 代码注释引用了不存在的文档登记 | v1.4 §14 补一条"独立页码行剥离对纯罗马字母短词（mid/civil 等）可能误剥，报告可复核"；或改注释为"待登记" |

**观察项（不编号、不阻塞）**：

1. `_split_text` 句末集合不含 `\n`，HeadingChunker 含（v1.4 §5.1.4 修订后口径为
   "（。！？；!?;）与换行"）——PDF 页文本已经 `join_wrapped_lines` 合并，实际
   影响趋零；建议 ⑥-6c 在 docstring 注明差异是有意的，或统一集合。
2. `_build_pieces` 中超长 caption（>600 字）被 `_split_text` 切成多 part 时，
   每个 part 都 `extend(unit.figures)`——同一图注可能重复进两个 piece 的
   `meta.figures`，与"同一图注不重复进多个块"存在边缘张力；图注 ≥600 字
   现实概率极低，建议加 `if not current_figures` 防重即可。
3. 整页图注块 `embed_text` 用 `current_chapter`（页末最后章节）而非所在
   segment 章节——同页跨章节且含整页图注时章节标注可能偏移一页内最后一章；
   影响仅 embed 文本质量，留 ⑥-6c 真实书籍验证时观察。
4. `supports()` 对非 pdf source_type 但含 page locator 的 Document 也返回
   True——比 auto 选择更宽，作为端口自描述可接受；`auto_chunker_name`
   仍以 source_type 优先，行为一致。

## 4. 超范围变更

无。`docs/知识检索设计文档.md` v1.4 回写属设计定稿批（本审查抽验九处修订
全部落位：manifest 字段表 +5 行、批准门槛可执行化 §4.6.6、chunk_id 首块口径
§5.3/§5.7、TableChunker 并入 §5.6/§3.4、索引 list[dict] 加载 §6.4、
pending_sha256 指纹 §6.5/附录 B、PDF_EXTRACTOR 白名单消费 §10、图片导出延
⑥-7 §4.2/§10/§13、外置 file 相对路径 §2.4）；`docs/评审/` 无触碰。

## 5. 文档一致性

1. 进展记录 ⑥-6b 条目与实物一致：交付清单、67/758/758(PG) 三组数字经独立
   复跑吻合；⑥-6a 处置五项如实记载（观察项 4 has_javascript 明确留 ⑥-6c）；
   "当前限制"延续 6a 口径（真实中文书籍留首本报告调参）。
2. v1.4 头部版本行、变更说明与页脚修订记录完整；§12 测试表 test_pdf_ingest 行
   已含 pending_sha256/批准门槛/chunk_id 首块/list[dict] 加载四项新断言要求
   ——为 ⑥-6c/6d 送审提供了明确验收口径。
3. 唯一不一致即 R-⑥6b-02（代码注释指向不存在的 §14 登记）。

## 6. 未覆盖 / 无法判定

| 条款 | 缺什么 | 谁来补 |
|---|---|---|
| 真实书籍的 PageChunker 分块质量（章节推进/跨页标记/图注误配率） | 合成 fixture 只验机制 | ⑥-6c 首本摄取报告 + 抽样审核（§4.6 sample_plan） |
| `multi_column_suspect` 标记（v1.4 §4.2/§5.2） | ⑥-6a 初审已列"归属待明确"，本批仍未实现且未点名 | ⑥-6c 送审时明确（Reader 清洗面或报告人工判断） |

## 7. 台账与基线建议

1. 本批**通过**。提交建议（沿用 ⑥-6a 报告 §4）：设计定稿（v1.4 + PDF 摄取
   设计 v1.0 + 两份评审报告 + 台账/矩阵登记）、⑥-6a 实现、⑥-6b 实现分
   三个 commit，随后 `--update-baseline`。
2. 台账"已评审"表建议行：
   `2026-12-01 | ⑥批6 设计定稿 + ⑥-6a Reader + ⑥-6b PageChunker | dd36ee8..<提交> | ✅ 通过 | ⑥批6设计评审/⑥批6a/⑥批6b 三报告 | R-⑥6b-01/02（P2）+ 观察项`。
3. ⑥-6c 入口条件：R-⑥6b-01（READERS 注册归属）、R-⑥6b-02（§14 补登记）、
   观察项 1/2 顺手收、has_javascript（⑥-6a 观察项 4）、multi_column_suspect
   归属声明；门禁判定/manifest/CLI/渲染按 D-doc §4/§6/§8/§9 验收，
   批准门槛按 v1.4 §4.6.6 可执行化口径（sample_plan/比例/首中末/图注样本/
   pending_sha256/waiver）逐条对照。

---

*审查方法：`rag/chunkers/page.py` 全文逐行阅读并与 v1.4 §5.3/§5.6/§5.7、
D-doc §7 逐条对拍；⑥-6a 处置项逐条回验（含极小值大小上限用例实测）；
测试实跑三套（定向 67 / SQLite 758 / PG 758）；懒加载在注册表变更后复验；
v1.4 九处回写抽验。全部判定附条款原文 + file:line。*
