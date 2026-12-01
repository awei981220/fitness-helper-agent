# PDF 摄取实现设计（⑥-6 定稿 v1.0）

> 状态：**设计定稿 v1.0**（2026-12-01 发起人确认 Q1～Q7；v1.3→v1.4 回写已执行）；
> 实现按 ⑥-6a～e 分批送审。
> v0.2 变更（按 DSH `2026-12-01-⑥批6-PDF摄取设计评审.md`）：
> R-⑥6D-01 批准门槛改为抽样比例校验；R-⑥6D-05 增生成稿 hash；
> R-⑥6D-07 写死 chunk_id 首块口径；R-⑥6D-08 修正索引加载描述；
> 补章节“上下文留白”观察项与 v1.3→v1.4 回写清单（§14）。
> 依据：《知识检索设计文档 v1.3》§2.4/§4.2/§4.3/§4.6/§5.3/§5.7/§6.3/§6.4/§10/§11/§12/§13；
> ⑥-3 复审 R-⑥3-02（索引产物加载）、⑥-4 R-⑥4-04（RAG_* 配置）、R-⑥4-06（PDF_* 配置）；
> 《Agent 层设计文档 v1.2》§8（`pypdf>=7,<8` 仅离线摄取）。
> 范围：⑥-6——PDF 书籍离线摄取、页界分块、manifest、质量门禁、抽样审核、页码/图注引用。
> 非范围：运行时 PDF 解析、用户上传、OCR、图片资产导出（建议延 ⑥-7，见 Q1）、
> 跨模态向量（⑥-7）。

---

## 1. 完成定义（DoD）

1. `scripts/ingest_pdf.py` 能按 manifest 摄取一本带文本层的 PDF，产出：
   - 待审 Markdown（页标记、章节标题、图注、页码定位）；
   - 结构化摄取报告（质量指标、拒绝/异常原因、章节与图注命中率、耗时）；
   - manifest 状态与字段更新（`has_text_layer/figures/pages/extractor`）。
2. `rag/readers/pdf.py` 只由脚本调用；运行时 import 不加载 `pypdf`。
3. `rag/chunkers/page.py` 以页为硬边界分块，块不跨页，`locator={"page": N}`；
   图注进入索引，整页图注可单独成块。
4. 索引构建与在线检索按文档类型选择 PageChunker：PDF 生成稿的页码
   **不丢**；`citations` 带 `page`/`figure`。
5. 质量门禁拒绝扫描件、乱码、超限、加密 PDF；异常页留报告可复核。
6. 合成/自有 fixture 覆盖摄取、门禁、分块、引用；不引入版权书籍内容。
7. `RAG_*` 配置接线（R-⑥4-04）；索引产物加载（R-⑥3-02）作为 ⑥-6
   前置集成项或显式拆分（Q5）。
8. `--approve` 按 §8.1 校验抽样比例/首中末页/图注样本/`pending_sha256`；
   报告输出 `sample_plan`，人工修补 hash 变化可审计（waiver 留痕）。

---

## 2. 设计决策（建议）

| ID | 决策 | 理由 / 影响 |
|---|---|---|
| D-⑥6-01 | `pypdf>=7,<8`，加入 `requirements.txt`；`PdfReader` 内**函数级懒 import**，注册表可导入类而不加载 pypdf | 满足“运行时不加载”；`test_isolation` 白名单需允许 `pypdf` 仅出现在 `rag/readers/pdf.py` |
| D-⑥6-02 | manifest 用**顶层对象** `{"schema_version": 1, "sources": [...]}`，原子写；未知字段保留 | 便于演进与校验；与 v1.3 字段表兼容 |
| D-⑥6-03 | `PdfReader` 只产出 `Document`；Markdown 渲染、manifest、报告、CLI 全在 `scripts/ingest_pdf.py` | 保持 Reader 单一职责，渲染可独立测试 |
| D-⑥6-04 | 产物状态机 `pending → extracted → approved/rejected`；`repo` 源写 `_pending/<id>.md`，批准时移到 `knowledge/<category>/<id>.md`；`external` 源写 `data/knowledge_sources/corpus/<id>.md`，原地改 `status` | `_pending` 与 `status!=approved` 双重拦截，避免误入索引 |
| D-⑥6-05 | ⑥-6 **不做图片资产导出**（`--extract-images` 明确报错并提示 ⑥-7）；图注仍进索引 | 不引入 Pillow/EXIF 依赖；检索与引用不依赖图片二进制（Q1） |
| D-⑥6-06 | PageChunker 消费 **MarkdownReader 产出的 Document**（`source_type=pdf`、页标记已转 locator），不直接读 PDF | 离线脚本产出 Markdown，运行时索引仍只读 Markdown；`ingest_paths`/`build_index`/`KnowledgeRetriever` 按文档选择 chunker |
| D-⑥6-07 | 质量门禁沿用 §4.3 阈值；新增可选 `language`（`zh`/`en`），CJK 占比门禁仅 `zh` 生效 | 避免英文书被中文比例误杀（Q3） |
| D-⑥6-08 | CLI 退出码：0 成功 / 1 用法或配置错 / 2 质量门禁拒绝 / 3 提取失败 / 4 状态冲突 | 与备份/维护/恢复脚本的“非 0 即告警”口径一致 |
| D-⑥6-09 | ⑥-6 接线 `RAG_TOP_K/RAG_MIN_BM25/RAG_MIN_COSINE/RAG_READERS/RAG_CHUNKER/RAG_STORE`；`RAG_WARMUP` 视 Q6 | R-⑥4-04 的登记项；语料扩充后需要调参 |
| D-⑥6-10 | 测试用**合成 PDF**（文本层、多页、页眉页脚、章节、图注、乱码/空页/加密/超限变体）+ 纯函数单测；不提交版权书籍 | 可进 CI、确定性、无许可风险 |
| D-⑥6-11 | 知识块头部对 PDF 命中显示页码/图号（如 `[K1] 书名 p.88`），`citations.locator` 同步 | 满足 §5.8/§8.5 的“页码/图注引用” |

---

## 3. 模块与数据流

```text
离线摄取：
  knowledge/pdf_manifest.json
    → scripts/ingest_pdf.py（校验/限流/状态机）
    → rag/readers/pdf.py::PdfReader（pypdf 懒加载）
    → Document（blocks + page locator + caption/figure meta）
    → 质量门禁（纯函数，见 §6）
    → 渲染 Markdown（frontmatter + <!-- page: N --> + ## 章节 + 图注）
    → knowledge/_pending/<id>.md  或  data/knowledge_sources/corpus/<id>.md
    → 摄取报告 JSON（data/knowledge_sources/reports/）

在线索引：
  MarkdownReader（识别 source_type=pdf 与 <!-- page: N -->）
    → 按文档选择 chunker（pdf → PageChunker，其余 → HeadingChunker）
    → Chunk（locator={"page": N}，meta.figures）
    → Store / 向量缓存
    → 检索 → citations.locator.page / figure
```

新增文件：

| 文件 | 职责 |
|---|---|
| `rag/readers/pdf.py` | PDF → Document；清洗、页眉页脚、章节、图注、页级质量指标 |
| `rag/chunkers/page.py` | 页界分块、图注块、chunk_id/locator/meta |
| `scripts/ingest_pdf.py` | manifest 校验、CLI、Markdown 渲染、报告、状态机、批准移动 |
| `knowledge/pdf_manifest.json` | 来源登记（初始空 `sources`） |
| `tests/test_pdf_ingest.py` | 读取/门禁/CLI/manifest 测试 |
| `tests/pdf_fixtures.py` | 合成 PDF fixture 生成器（自有内容，无版权） |

修改文件：`rag/registry.py`、`rag/ingest.py`、`scripts/build_index.py`、
`knowledge/retriever.py`、`scripts/eval_retrieval.py`、`agent/orchestrator.py`、
`api/config.py`、`.env.example`、部署清单、`requirements.txt`、`test_isolation.py`。

---

## 4. Manifest 设计

### 4.1 结构

```json
{
  "schema_version": 1,
  "sources": [
    {
      "id": "strength_training_guide",
      "file": "strength_training_guide.pdf",
      "sha256": "9f2c…（64 位小写十六进制）",
      "title": "力量训练指南（第 3 版）",
      "source": "NSCA's Guide to Strength Training",
      "category": "exercise",
      "tags": ["深蹲", "硬拉", "卧推"],
      "license": "个人学习，不随仓库分发",
      "pages": 287,
      "status": "pending",
      "storage": "external",
      "language": "zh",
      "has_text_layer": false,
      "figures": 0,
      "pending_sha256": "",
      "reviewed_pages": [],
      "review_notes": "",
      "added_at": "2026-12-01"
    }
  ]
}
```

- `storage=repo`：`file` 必须是 `knowledge/pdfs/` 下的**相对路径**；
- `storage=external`：`file` 建议相对 `data/knowledge_sources/`（Q2），
  不接受绝对路径写入入库 manifest，避免提交本机目录；
- `language` 可选，默认 `zh`；`source` 可选（书目来源，缺省用 `title`）；
  `review_notes` 可选；`pending_sha256`（渲染稿 hash）由脚本回填，`--approve`
  时校验当前稿 hash 与之一致；
- `sha256/pages/has_text_layer/figures/extractor` 由脚本回填，人不要手填猜值。

### 4.2 校验与状态机

- 唯一 `id`；`category`/`status`/`storage` 枚举；`sha256` 64 位；
  `pages>0`；`license` 非空；路径不得越出允许根目录（`resolve().relative_to`）；
- `pending`：仅登记；`extracted`：脚本成功产出待审稿；`approved`：人工批准；
  `rejected`：门禁/人工拒绝（保留原因）；
- 已 `approved` 的源文件 hash 变化：默认拒绝（`status_conflict`），
  `--force` 时重置 `pending/extracted` 并写新的 `_pending` 稿，旧批准稿不自动删；
- manifest 原子写（tmp + `os.replace`）；脚本只更新自己负责的字段。

---

## 5. PdfReader 设计

### 5.1 打开与提取

0. 脚本入口校验 `PDF_EXTRACTOR`：白名单仅 `pypdf`；未知值 exit 1
   （避免出现无人消费的配置项，R-⑥6D-09）；
1. 大小检查 `PDF_MAX_FILE_MB`；`PdfReader(path, strict=False)`；
2. `is_encrypted` → 尝试空口令 `decrypt("")`；仍失败 → `ReaderError("encrypted")`；
3. 页数 `PDF_MAX_PAGES`；逐页 `extract_text(extraction_mode="layout")`，
   不支持/异常回退默认 `extract_text()`；记录 `extraction_mode`；
4. 页文本为空但存在图片 XObject → `needs_ocr`（扫描页）；整本无文本层 →
   `has_text_layer=false` 并拒绝；
5. 不执行 PDF JS/附件/外部链接；可检测并记录 `has_javascript`（仅报告）。

### 5.2 清洗（纯函数）

- NFKC、小写化仅用于匹配；正文保留大小写；去软连字符/零宽字符/控制符；
- 英文断词合并：`(\w)-\n(\w)` → 合并；中文断行：前后均为 CJK 时直接拼接；
- 页眉页脚：取每页首/尾各 3 个非空行，数字归一（`\d+`→`#`）后统计
  跨页重复率，`≥PDF_HEADER_FOOTER_RATIO` 且长度 ≤80 的行删除；
- 独立页码行（阿拉伯/罗马数字，可带 `-—–`）删除；
- 表格疑似行：`|` 或多列空白分隔的连续行 → `table` block，`meta.table_like=true`；
- 多栏疑似：layout 文本出现长空白列或同页左右两段交替 → `meta.multi_column_suspect=true`，
  不重排，仅报告。

### 5.3 Block 构造

| 行/条件 | Block |
|---|---|
| `第…章` / `Chapter N` 且行短（≤20 字）且上下文留白 | `heading` level=2，`locator={"page": N}` |
| `图/Figure/Fig. N` 开头 | `caption`，`meta.figure_ref`，同页关联 |
| 表格疑似行组 | `table` |
| 其余连续非空行 | `paragraph`（按空行/段落间距分组） |
| 页边界 | 只改 locator，不产生正文块 |

- `Document.title` 取 manifest `title`；`meta` 带 category/tags/license；
- **章节留白条件**（评审观察项 2）：优先要求命中行前后至少一侧为空行/页首
  （layout 模式的留白）；layout 模式不可用或留白信息丢失时，退化为
  “正则 + 行短”，并在报告 `chapters.weak_heuristic=true` 留痕，不静默放宽；
- `Provenance.source_path`：repo 源用 `knowledge/pdfs/<file>`，external 源用
  `<id>.pdf`（不暴露本机绝对路径）；`source_sha256` 取文件 hash；
- 章节命中率、图注数、页级指标一并返回在 `Document.meta["pdf_report"]`，
  供脚本写报告（不进入索引正文）。

### 5.4 纯函数边界（便于单测）

`clean_page_text` / `detect_header_footer` / `detect_chapter` / `detect_caption` /
`build_page_blocks` / `page_metrics` 均为无 I/O 函数；pypdf 适配层只负责取每页
原始文本与图片数量。中文乱码、断词、页眉页脚可用字符串单测覆盖，不依赖
真实书籍。

---

## 6. 质量门禁与摄取报告

### 6.1 指标（全书 + 每页）

| 指标 | 公式 | 阈值 | 处理 |
|---|---|---|---|
| 每页中位字符数 | median(每页去空白字符数) | ≥200 | 拒绝 |
| 替换字符占比 | `count("�") / 总字符` | ≤1% | 拒绝 |
| CJK 占比（`language=zh`） | CJK 字符 / 非空白字符 | ≥30% | 拒绝 |
| 空页率 | 字符<20 的页 / 总页 | ≤10% | 拒绝 |
| 相邻页字符突变 | `max/max(1,min)` | >5× | anomaly，人工判断 |
| 扫描页 | 字符<20 且图片 XObject>0 | 任意 | 标 `needs_ocr`；整本无文本层则拒绝 |

- 任一项“拒绝”即整本拒绝，不产出待审稿；anomaly 允许产出但报告要求人工复核；
- 拒绝原因必须含页码、指标、建议（重新导出带 ToUnicode 的 PDF / OCR / 拆分文件）；
- 阈值可由 `PDF_*` 配置覆盖，报告记录实际使用值，便于后续调参。

### 6.2 报告 JSON（建议路径）

`data/knowledge_sources/reports/<id>-<sha8>-<UTC时间>.json`（gitignore）：

```json
{
  "id": "strength_training_guide",
  "sha256": "9f2c…",
  "file": "strength_training_guide.pdf",
  "extractor": "pypdf==7.2.0",
  "extraction_mode": "layout",
  "pages": 287,
  "decision": "extracted|rejected|anomaly",
  "metrics": {"median_chars": 512, "replacement_ratio": 0.0,
              "cjk_ratio": 0.93, "empty_page_rate": 0.01,
              "max_adjacent_jump": 2.1},
  "page_anomalies": [{"page": 42, "reason": "low_chars", "chars": 8, "images": 1}],
  "chapters": {"count": 12, "hit_rate": 0.86, "weak_heuristic": false},
  "captions": {"count": 42, "figure_refs": 38},
  "pending_sha256": "ab12…（渲染稿 hash，批准时校验）",
  "sample_plan": {
    "required_pages": [1, 2, 143, 144, 286, 287, 7, 88, 201],
    "required_count": 29,
    "figure_samples": [{"page": 88, "ref": "图 3-2"},
                       {"page": 42, "ref": "Figure 1-4"}]
  },
  "output": "knowledge/_pending/strength_training_guide.md",
  "warnings": [],
  "duration_s": 38.4
}
```

---

## 7. PageChunker 设计

### 7.1 输入与分组

- 输入 `Document`：`provenance.source_type=="pdf"`，blocks 带 `locator["page"]`；
- 按页分组，页序升序；**块绝不跨页**；无页码的 block 归入当前页（无页则拒分块并报错）；
- 当前章节 = 该页及之前最近的 `heading` block；`heading_path` 用章节文本，
  无章节则 `doc.title`。

### 7.2 Markdown 往返约束（关键）

`PdfReader` 的 `caption`/`table` block 写入 Markdown 后，`MarkdownReader` 只会按行
产出 `paragraph`/`table`；因此 PageChunker **不依赖 block.kind**：

- 渲染器把每条图注单独成段（前后空行），不与其他段落粘连；
- PageChunker 对 `paragraph` 行重新匹配图注正则（`图/Figure/Fig.`），命中即按
  caption 处理，并记录 `meta.figures`；
- pipe 表格由 MarkdownReader 产 `table` block；空白分隔的疑似表格由 PageChunker
  按“多列空白/连续行”重新识别并标 `meta.table_like=true`；
- 单测同时覆盖「PdfReader Document 直接输入」与「Markdown 往返后输入」两条路径，
  防止只在 Reader 测试里通过、线上索引丢图注/页码。

### 7.3 组块规则

1. 每页正文按 block 顺序累积，目标 300–600 字，硬上限 `max_chars=600`；
2. 同页内 <80 字的碎块与相邻块合并；超长块按句末标点切分（复用 HeadingChunker
   的切分语义，不重叠）；
3. 图注：
   - 同页图注并入该页块正文，`meta.figures=[{ref, caption}]`；
   - 整页图（除图注外正文 <80 字）且图注 ≥30 字 → 单独块
     `chunk_id=<entry_id>#p<page>-fig<n>`，图注不重复进其他块；
4. 表格块 ≤600 整块保留；超长按行切，每块重复表头行（简单策略）；
5. `text` = 正文（含图注），不加页标记；`embed_text` = 标题 + 章节 + 正文；
6. `locator` = `{"page": N}`（图注块加 `"figure": ref`）；
   `meta` = category/exercise_id/source_type/chunker/chunker_version/
   table_like/figures/cross_page_break。

### 7.4 跨页与确定性

- 跨页段落不拼接；`cross_page_break` 启发式：本页末行无句末标点且下一页首行
  不是章节/图注/标题 → 报告标该页，供人工补上下文；
- `chunk_id` 规则（写死，R-⑥6D-07）：
  - 首块 `<entry_id>#p<page>`，同页第 2 块起 `<entry_id>#p<page>-2`、
    `-3`…（首块无 `-1` 后缀，与 HeadingChunker 的 anchor 后缀语义一致）；
  - 图注块 `<entry_id>#p<page>-fig<n>`（n 从 1 起）；
  - 同一输入必须稳定，跨版本不得改变首块口径；
- 空页不产块；只有标题的页不产空块。

---

## 8. Markdown 产物规范

```markdown
---
id: strength_training_guide
title: 力量训练指南（第 3 版）
category: exercise
tags: [深蹲, 硬拉, 卧推]
aliases: []
source: NSCA's Guide to Strength Training
confidence: high
updated_at: 2026-12-01
status: pending
source_type: pdf
storage: external
source_pdf: strength_training_guide.pdf
pdf_sha256: 9f2c…
pending_sha256: ab12…
pages: 287
figures: 42
reviewed_pages: []
extractor: pypdf==7.2.0
---

<!-- page: 1 -->
## 第 1 章 基础

<!-- page: 2 -->
正文段落……

图 1-1 深蹲的起始姿势（p.2）
```

- 只输出 manifest 中已知且可公开的字段；`source_pdf` 用相对名/外部相对路径；
- `status` 初始 `pending`；批准后仅改 `status/reviewed_pages/review_notes`；
- 页标记与图注标记不进入 `text`/`embed_text`（由 Reader/Chunker 剥离）；
- 标题含 `:`/`[` 等字符时按最小规则转义或用双引号包裹（写入器统一实现）。

### 8.1 批准工作流（R-⑥6D-01 收口）

- `storage=repo`：脚本写 `knowledge/_pending/<id>.md`；人工按报告
  `sample_plan` 抽样审核后执行：
  ```text
  python scripts/ingest_pdf.py --approve <id> \
      --reviewed-pages 1,2,143,144,286,287,7,88,201
  ```
  → 校验通过后移动到 `knowledge/<category>/<id>.md`、`status: approved`、
  manifest 更新；
- `storage=external`：脚本写 `data/knowledge_sources/corpus/<id>.md`；
  人工审核后原地把 `status` 改为 `approved`，manifest 的
  `reviewed_pages/pending_sha256` 同步；
- **批准门槛（默认）**：
  1. `len(reviewed_pages) ≥ ceil(pages × PDF_REVIEW_SAMPLE_RATIO)`；
  2. 必含首/中/末页（按报告 `sample_plan.required_pages` 校验）；
  3. 图注样本：`reviewed_figures` 覆盖报告给出的 10 个图注及所在页；
  4. 当前 Markdown hash 必须等于 manifest `pending_sha256`；人工修补后 hash
     变化，须在 `review_notes` 说明并显式 `--waive-hash`，否则拒绝；
- 不满足门槛 → exit 4，并打印缺失的页码/图注；确需放宽时使用显式
  `--waiver "<理由>"`，该理由写入 manifest `review_notes`（可审计，非默认路径）；
- 摄取报告自动输出抽样建议清单（`sample_plan.required_pages` +
  10 个随机图注及页码），审核人照单核验，把 §4.6 五步变成可执行工具链；
- 未批准稿永不入索引（路径跳过 + status 跳过双保险）；
- `knowledge/SOURCES.md` 由批准人同步登记来源与许可；脚本只在报告/输出中给出
  建议登记行，不自动改写总账（避免格式漂移）。

---

## 9. CLI 设计

```text
python scripts/ingest_pdf.py --id <id> [--file <explicit.pdf>] [--force] [--dry-run]
python scripts/ingest_pdf.py --all [--force] [--dry-run]
python scripts/ingest_pdf.py --approve <id> --reviewed-pages 1,2,143,144,286,287 \
    --reviewed-figures 88:图3-2,42:Figure1-4 [--notes "..."] [--waive-hash]
python scripts/ingest_pdf.py --validate           # 只校验 manifest/路径/hash
```

- 参数：`--manifest/--source-dir/--pending-dir/--external-dir/--report-dir` 可覆盖；
- `--id` 只从 manifest 取路径；`--file` 仅本机显式调试用，仍要求 manifest 存在；
- `--dry-run` 跑读取/门禁/渲染但不写文件、不改 manifest；
- `--approve` 校验抽样比例/首中末页/图注样本/`pending_sha256`；
  `--waive-hash` 仅用于人工修补后显式留痕；`--waiver <理由>` 仅在
  发起人批准的例外下使用，理由写入 `review_notes`；
- `--force` 仅对已 `approved` 且 hash 变化、或已 `extracted` 重跑生效；
- 退出码：0 成功/skip 未变化；1 用法或配置；2 质量门禁拒绝；
  3 提取/渲染失败；4 状态冲突；输出结构化 JSON 汇总与报告路径；
- 不联网、不调用 LLM、不写 `knowledge/` 之外（除显式 `--out`）。

---

## 10. 集成设计

### 10.1 注册表与懒加载

- `registry.READERS` 增加 `"pdf": PdfReader`，`CHUNKERS` 增加 `"page": PageChunker`；
- `PdfReader.read()` 内部 `from pypdf import PdfReader as _PdfReader`；
  模块导入不触发 pypdf；缺失 pypdf 抛 `ReaderError` 并给出安装提示；
- `auto_chunker_name` 已返回 `page`（`source_type=="pdf"`），无需改顺序；
- `test_isolation` 放行 `pypdf` 仅 `rag/readers/pdf.py`；`RAG_READERS` 默认仍
  `markdown`，运行时不会读取 `.pdf`。

### 10.2 按文档选 Chunker（关键集成点）

问题：`ingest_paths/build_index/KnowledgeRetriever` 当前硬编码 HeadingChunker，
PDF 生成稿会丢页码。设计：

- `ingest_paths` 增加可选 `chunker_for_doc: Callable[[Document], ChunkerPort] | None`；
  未传时保持单一 `chunker`（向后兼容）；
- `scripts/build_index.py` 与 `knowledge/retriever.py::_ensure_index` 用
  `rag.registry.build_chunker("auto", doc)` 逐文档选择；
- `scripts/eval_retrieval.py::load_chunks` 同步；
- 回归：`test_rag_contracts` 增补按 `source_type=pdf` 自动选择 PageChunker 的用例。

### 10.3 索引产物加载（R-⑥3-02）

- `KnowledgeRetriever._ensure_index` 优先加载 `data/knowledge_index/index-<space>.json`；
  校验 `space`、`reader/chunker/embedder` 版本、来源目录；不匹配或缺失时回退
  现重建路径并 warning；
- 索引 JSON 的 `chunks` 是 **`list[dict]`**（`build_index.py` 用
  `asdict(chunk)` 写入）；加载时逐项 `Chunk(**item)` 还原，`tags` 转 tuple；
  缺字段/类型不符/JSON 损坏视为缓存无效，整体回退重建并 warning，
  不半加载、不静默丢块；
- `RAG_WARMUP=1` 可选后台线程重建，不在请求线程内编码（Q6）。

### 10.4 RAG_* 配置（R-⑥4-04）

| 变量 | 默认 | 接线点 |
|---|---|---|
| `RAG_TOP_K` | 4 | `KnowledgeRetriever`/`Retriever` |
| `RAG_MIN_BM25` | 1.0 | 同上 |
| `RAG_MIN_COSINE` | 0.30 | 同上 |
| `RAG_READERS` | `markdown` | 门面/摄取白名单 |
| `RAG_CHUNKER` | `auto` | 逐文档选择 |
| `RAG_STORE` | `memory` | 门面构建 |
| `RAG_WARMUP` | 0 | 启动预热（Q6） |

- `api/config.py` 解析后注入 `create_app`/门面；测试注入 Fake；
- `PDF_*` 仅由 `scripts/ingest_pdf.py` 读取（默认值见知识文档 §10），不进入
  API 运行时 settings，避免部署面误把摄取参数当在线配置；
- `.env.example` 与部署清单补 `RAG_*`/`PDF_*`；PDF_* 仅离线脚本读取。

### 10.5 引用展示

- `agent/orchestrator._format_knowledge` 对 `locator.page` 输出
  `[K1] 书名 p.88 › 章节`；`locator.figure` 追加图号；
- `DoneEvent.citations` 已透传 locator，无需改事件字段；
- 前端页码/图号渲染仍属前端批，本批只保证数据与文本头部。

---

## 11. 测试与验收

### 11.1 合成 PDF fixture

- `tests/pdf_fixtures.py` 提交**自有生成器**（或测试内构造）产出的小体积 PDF：
  6–10 页、ASCII 正文 + 中文字符串单测；不使用版权书籍；
- 变体：正常书（章节/图注/页眉页脚/页码）、扫描页（无文本+图片）、
  乱码页（`�`）、空页、加密、超页数/超大、缺文本层；
- PDF 生成器只依赖标准库/`pypdf`，测试内生成到临时目录，不提交二进制大文件。

### 11.2 用例

`tests/test_pdf_ingest.py`：
- 正常摄取：frontmatter、页标记、章节 heading、图注、页码 locator、无页眉页脚；
- 章节留白：有留白命中、无留白时报告 `weak_heuristic=true`（不静默放宽）；
- 质量门禁：中位字符/替换字符/CJK/空页/突变/扫描件分别拒绝或 anomaly；
- 限制：加密、超页、超大、无文本层；
- manifest：唯一 id、hash 变化、storage 路径、状态机、`--force`、
  `pending_sha256` 回填与批准时校验；
- 批准门槛：抽样比例不足/缺首中末页/图注样本不足/`pending_sha256` 不符
  均 exit 4；`--waiver` 理由落 `review_notes`；`--waive-hash` 仅显式使用；
- CLI：`--dry-run` 不写、`--validate`、`--approve` 移动、退出码 0/1/2/3/4；
- 幂等：同 sha 第二次 skip；改 sha 重新提取。

`tests/test_chunking.py` 增补：
- 页边界不跨页、≤600、<80 合并、超长切分；
- 图注合并/整页图注单块/不重复；
- **chunk_id 首块 `#p<page>`、第 2 块起 `-2`**，图注块 `#p<page>-fig<n>`；
- `locator={"page":...}`、`meta.figures`、确定性；
- 无页 locator 的 PDF 文档报错/回退口径。

`tests/test_rag_contracts.py`：
- `PdfReader`/`PageChunker` 端口契约；
- `build_chunker("auto", pdf_doc)` 选中 page；
- `pypdf` 懒加载：未安装时 import 注册表不报错，`read()` 报清晰错误；
- 索引加载：`list[dict] → Chunk(**item)` 往返、缺字段/损坏回退 warning。

`tests/test_isolation.py`：`pypdf` 仅 `rag/readers/pdf.py` 白名单。

评测：
- 主 30 条 BM25 门槛不变；
- 新增 `tests/fixtures/pdf_corpus/` + 6 条 PDF 查询（页码、图注 2 条、表格段落、
  多页长文、扫描件负样本）单独评测，不污染生产 `knowledge/`；
- 有真实书籍后，按 §11.1 把 6 条并入主集（总数 36），门槛不变。

### 11.3 验收命令

```text
.venv/Scripts/python.exe -B -m unittest tests.test_pdf_ingest -v
.venv/Scripts/python.exe -B -m unittest tests.test_chunking -v
.venv/Scripts/python.exe -B -m unittest tests.test_rag_contracts tests.test_isolation -v
.venv/Scripts/python.exe -B scripts/lint_docs.py
```

---

## 12. 实施切分（建议）

| 切片 | 内容 | 依赖 |
|---|---|---|
| ⑥-6a | `PdfReader` 纯函数 + 合成 fixture + 读取/清洗/章节/图注测试 | 依赖确认 |
| ⑥-6b | `PageChunker` + 分块测试 + 注册表/自动选择 | ⑥-6a |
| ⑥-6c | manifest + `scripts/ingest_pdf.py` + 质量门禁/报告/批准工作流 | ⑥-6a/b |
| ⑥-6d | 集成：按文档选择 chunker、索引产物加载、`RAG_*`/`PDF_*` 配置、引用页码 | ⑥-6b/c |
| ⑥-6e | 评测 fixture/6 条查询、文档/部署清单、全量回归 | ⑥-6d |

每片独立可审；⑥-6d 的索引加载若工作量过大，可按 Q5 拆出。

---

## 13. 已确认口径（Q1～Q7）与已收口（Q8）

> 2026-12-01 发起人确认 Q1～Q7 按建议口径执行；Q8 按 R-⑥6D-01 收口。
> Q1～Q7 对应的 v1.3 回写已完成，见《知识检索设计文档 v1.4》与 §14 清单。

| ID | 问题 | 确认口径 |
|---|---|---|
| Q1 | ⑥-6 是否包含内嵌图资产导出（`--extract-images`）？ | **不含**，延 ⑥-7；v1.3 §4.2/§10/§13 已回写 |
| Q2 | 外置语料 `file` 是否允许绝对路径入库 manifest？ | **相对 `data/knowledge_sources/`**；绝对路径仅 `--file` 调试；v1.3 §2.4 已回写 |
| Q3 | 是否新增可选 manifest 字段 `language`（`zh`/`en`）？ | **新增**，CJK 门禁仅 `zh`；v1.3 §2.4 已回写 |
| Q4 | `repo` 源批准是否用 `--approve` 脚本移动？ | **`--approve`**，保证 manifest/文件/status 一致 |
| Q5 | R-⑥3-02 索引产物加载是否并入 ⑥-6？ | **并入 ⑥-6d**；工作量失控可拆 ⑥-6f |
| Q6 | `RAG_WARMUP` 是否本批实现？ | **只接线开关**，后台线程可延后 |
| Q7 | 6 条 PDF 评测查询用 fixture 还是真实书籍？ | **fixture 进 CI**；真实书籍部署侧并入主集 |
| Q8 | `--approve` 的抽样门槛 | **已收口**：按 §8.1 校验比例 + 首/中/末页 + 10 个图注 + `pending_sha256`；不足 exit 4，`--waiver` 显式留痕 |

---

## 14. v1.3 → v1.4 回写清单（2026-12-01 已执行）

> 状态：W-01～W-12 已回写《知识检索设计文档 v1.4》；本节保留为修订对照表。
> 原则：不改 v1.3 的既有已评审内容，只把 v0.2 草案新增/更严口径登记进去；
> 后续如再改设计，按同一方式升版并同步矩阵/台账。

| 编号 | v1.3 位置 | 修订内容 | 触发 |
|---|---|---|---|
| W-01 | §2.4 `file` 字段 | external 一律相对 `data/knowledge_sources/`；绝对路径仅 `--file` 调试参数 | Q2/R-⑥6D-03 |
| W-02 | §2.4 字段表 | 新增 `schema_version`（顶层）、`source`、`language`（zh/en，CJK 门禁联动）、`review_notes`、`pending_sha256`（渲染稿 hash） | Q3/R-⑥6D-04/05 |
| W-03 | §3.4 注册表 | 删除 `"table": TableChunker` 或注明“表格切分由 PageChunker 承担” | R-⑥6D-06 |
| W-04 | §4.2 图像资产段 | 标“⑥-7 生效”，注明 ⑥-6 不做 `--extract-images` | Q1/R-⑥6D-02 |
| W-05 | §4.6 抽样审核 | 补“脚本输出 sample_plan；`--approve` 校验比例/首中末/图注样本/hash；waiver 留痕” | R-⑥6D-01 |
| W-06 | §5.3/§5.7 | 写死 chunk_id 首块 `#p<page>`、第 2 块起 `-2`；图注 `#p<page>-fig<n>` | R-⑥6D-07 |
| W-07 | §5.6 TableChunker | 标“并入 §5.3 PageChunker”或删除独立小节 | R-⑥6D-06 |
| W-08 | §6.5 指纹 | 明确“生成 Markdown hash（`pending_sha256`）”列入三元组，批准时校验 | R-⑥6D-05 |
| W-09 | §10 配置表 | `PDF_EXTRACT_IMAGES`/`PDF_IMAGE_MIN_PX` 标“⑥-7 生效”；`PDF_EXTRACTOR` 注明仅接受 `pypdf`（脚本校验） | Q1/R-⑥6D-09 |
| W-10 | §13 里程碑 | ⑥-6 行去掉图片导出；⑥-7 行补“内嵌图资产导出” | Q1/R-⑥6D-02 |
| W-11 | §12 测试表 | 补 `pending_sha256`、批准抽样门槛、chunk_id 首块、索引 list[dict] 加载用例 | R-⑥6D-05/07/08 |
| W-12 | §6.4 索引一致性 | 补“索引 JSON `chunks` 为 list[dict]；加载失败/损坏整体回退重建 + warning” | R-⑥6D-08 |

- 执行结果：Q1～Q7 已确认；W-01～W-12 已回写 v1.4；lint 通过后进入 ⑥-6a；
- 若某项不改（如保留 TableChunker），在回写时注明替代方案与理由。

---

## 15. 风险与限制（沿用 v1.3 §14）

- pypdf 对无 ToUnicode 的 CID/CFF 中文字体可能整页乱码：门禁拒绝，不做 OCR；
- 页眉页脚/多栏/表格/图注均为启发式，可能误删/错配；报告留痕 + 抽样复核；
- 页界分块会切断跨页段落；只标注不拼接；
- 扫描件需外部 OCR 后再摄取，本期不做；
- 版权书籍一律外置、不入库、不随部署分发、不用于训练；
- 质量阈值基于合成样本，真实书籍首轮摄取须以报告调参并留档。
