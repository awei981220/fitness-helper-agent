# RAG 知识库模块化与增量更新设计（v0.2）

- **状态**：设计提案（发起人决策已回写，待 DSH 评审）；本文件不改变现有代码契约
- **日期**：2026-12-02
- **范围**：`rag/` 检索内核、`knowledge/` 知识门面、知识资产生命周期、
  文档版本与增量更新、向量存储适配
- **非范围**：生成模型/提示词、前端、在线 OCR/ASR、多租户计费
- **关联文档**：《知识检索设计文档 v1.4》《PDF 摄取实现设计 v1.0》
  《部署与上线检查清单》§10

---

## 0. 结论摘要

1. 现有架构的**端口与依赖方向**足以支撑独立知识库模块：
   `agent → knowledge → rag`，`rag` 不反向依赖生成层，`StorePort` 可替换。
2. 但当前只做到**向量缓存复用**：`content_hash → vector` 可复用，
   文档、版本、块身份、增量 Store、原子切换都还没有。
3. 建议把目标拆成两层：
   - **知识库模块**（`knowledge/`）：资产、版本、增量编排、检索门面；
   - **RAG 内核**（`rag/`）：Reader/Chunker/Embedder/Store 端口与
     BM25/RRF 检索算法。
4. 增量更新采用 **文档版本 + 块级 diff + 内容寻址向量缓存 + 暂存/原子切换**：
   同一文档小改只重分块、重嵌入变化块；旧版本继续服务，切换失败可回滚。
5. 向量数据库确定为 **Milvus**；适配器放在 `knowledge/stores/milvus.py`，
   不把 Milvus SDK 带进 `rag/`；内存/JSON 继续作为开发与降级后端。
6. 旧版本默认**不参与检索**，但文档从创建、更新到删除的每次变更都要有
   不可变事件记录、唯一版本号、修改人/时间/变更类型/描述；关键文档保留
   全量历史快照，大体积文档保留“基线快照 + 版本 diff”，按需重建。
7. 分三期落地：先做版本模型 + 生命周期事件 + 块级 diff + 向量复用（不换存储），
   再做 Milvus 与蓝绿切换，最后补 Word（优先）/音频（最后，可不做）与可选服务边界。

---

## 1. 现状评估

### 1.1 已经具备的能力

| 能力 | 现状 | 位置 |
|---|---|---|
| 检索/生成解耦 | `rag` 不 import `agent`，Agent 只消费 `ScoredChunk` | `rag/__init__.py`、`agent/orchestrator.py` |
| 五端口 | Reader/Chunker/Enricher/Embedder/Store | `rag/ports.py` |
| 注册表 | readers=markdown/pdf、chunkers=heading/page | `rag/registry.py` |
| 离线/在线分离 | `build_index.py` 离线构建，`KnowledgeRetriever` 在线加载 | `scripts/build_index.py`、`knowledge/retriever.py` |
| 向量复用 | `VectorCache` 按 `content_hash` 复用，`embed_missing` 只算缺失 | `rag/cache.py`、`scripts/build_index.py` |
| 索引校验与回退 | space/版本/来源目录校验，损坏回退重建 | `knowledge/retriever.py` |
| 混合检索 | BM25 + 查询嵌入 + RRF + 阈值 + 多样性 | `rag/query.py`、`rag/fusion.py` |
| PDF 离线链路 | 读取/页界分块/门禁/批准/页码引用 | `rag/readers/pdf.py`、`scripts/ingest_pdf.py` |

### 1.2 关键缺口

| 缺口 | 影响 |
|---|---|
| 没有 `documents/document_versions` 模型 | 无法判断“同一文档的新版本”，只能整库重建 |
| `chunk_id` 不是跨版本稳定身份 | 小改可能导致后续块 ID 漂移，向量库无法 upsert |
| `StorePort.build` 是全量构建 | 没有 `upsert/delete`，无法增量写 |
| 索引是单个 `index-<space>.json` | 每次重建全量 JSON，文档多时写放大 |
| 运行时单例快照 | 重建后需重启/新进程，无法热切换 |
| `content_hash` 取 `embed_text` | 标题/章节路径变化会让整节块重嵌入 |
| 原始资产只有 `pdf_manifest.json` | Word/音频/通用资产无登记、无版本 |
| `rag` 只有 Markdown/PDF Reader | Word/音频无摄取路径 |
| `EnricherPort` 为空 | OCR/caption/ASR 增强未落地 |

### 1.3 约束（必须保持）

- `rag/` 纯 Python：不 import `storage/agent/api/knowledge/memory`，不读环境变量；
- `httpx` 仅在 `rag/embedders/`；`pypdf` 仅在 `rag/readers/pdf.py` 且函数级懒加载；
- 生成层不感知索引布局，只接收带 locator 的块；
- 版权/许可资产不入 git；原始资产与派生文本分离。

---

## 2. 目标架构

### 2.1 分层

```text
┌──────────────────────────────────────────────────────┐
│ 生成层（Agent/LLM）                                  │
│  只调用 KnowledgeService.search / search_for_plan    │
└───────────────────────┬──────────────────────────────┘
                        │ ScoredChunk + locator
┌───────────────────────▼──────────────────────────────┐
│ 知识库模块（knowledge/）                              │
│  资产清单｜版本管理｜增量摄取｜检索门面｜可选 HTTP 服务│
└───────────────────────┬──────────────────────────────┘
                        │ Reader/Chunker/Embedder/Store
┌───────────────────────▼──────────────────────────────┐
│ RAG 内核（rag/）                                      │
│  五端口｜Markdown/PDF Reader｜Heading/Page Chunker    │
│  BM25/RRF｜Embedder｜StorePort 实现                   │
└──────────────────────────────────────────────────────┘
```

### 2.2 建议目录

```text
knowledge/
  __init__.py
  service.py            # KnowledgeService：检索门面 + 版本参数
  retriever.py          # 现有门面，逐步收敛到 service
  assets.py             # 资产登记/哈希/路径解析
  manifest.py           # 通用 manifest（替代仅 PDF）
  versions.py           # documents/document_versions 访问
  diff.py               # block/chunk 级差异
  ingest.py             # 增量摄取编排
  jobs.py               # 摄取任务/锁/状态
  stores/
    __init__.py
    milvus.py           # StorePort 适配器（不在 rag 内）
  schemas.py            # DTO：SearchHit/Citation/版本摘要

rag/                    # 保持纯内核，不引入 DB 依赖
  ports.py              # 增加 MutableStorePort（可选）
  readers/ chunkers/ embedders/ stores/memory.py
  query.py bm25.py fusion.py cache.py
```

依赖方向：

```text
agent → knowledge → rag
knowledge.stores.milvus → Milvus SDK（不在 rag）
rag → 标准库 + 注入的 embedder/store 客户端
```

### 2.3 独立模块的两个层级

| 层级 | 形态 | 适用 |
|---|---|---|
| 包级独立 | `knowledge/` 作为独立 Python 包，Agent 注入调用 | 单体现阶段，推荐先做 |
| 服务级独立 | `knowledge/service.py` 暴露 HTTP/gRPC，生成侧只拿 DTO | 多语言/多消费者/独立扩缩容时 |

本设计先实现包级独立，接口按服务级可包装设计，不提前拆进程。

---

## 3. 领域模型

### 3.1 资产、文档、版本、块

```text
asset（原始文件）
  sha256, mime, size, storage_uri, license, created_at
      │
document（逻辑文档，跨版本稳定）
  doc_id, title, category, source_type, current_version_id, status
      │
document_version（一次内容快照）
  version_id, doc_id, version_no, sha256, parser_version,
  chunker_version, status(draft/active/archived/rejected),
  created_by, change_type, change_summary, storage_mode,
  base_version_id, diff_uri
      │
chunk（版本内的检索块）
  chunk_id, version_id, chunk_key, text, embed_text,
  locator, content_hash, embedding_hash, is_active
      │
document_event（只追加的生命周期审计）
  event_id, doc_id, version_id, event_type, actor, occurred_at, detail
```

### 3.2 核心表（目标态，PostgreSQL）

```sql
documents (
  doc_id            uuid primary key,
  source_type       text not null,      -- markdown/pdf/docx/audio/image
  title             text not null,
  category          text,
  license           text,
  status            text not null,      -- active/archived/deleted
  current_version_id uuid,
  created_by        text,
  created_at        timestamptz,
  updated_at        timestamptz
);

document_versions (
  version_id        uuid primary key,
  doc_id            uuid references documents(doc_id),
  version_no        int not null,       -- 文档内唯一，从 1 递增
  sha256            char(64) not null,
  source_uri        text not null,
  size_bytes        bigint,
  parser_version    text,
  chunker_version   text,
  status            text not null,      -- draft/active/archived/rejected/deleted
  created_by        text,               -- 本次修改人
  change_type       text,               -- create/update/delete/restore
  change_summary    text,               -- 变更描述
  storage_mode      text,               -- snapshot/diff
  base_version_id   uuid,               -- diff 的基线版本
  diff_uri          text,               -- diff 存储位置
  created_at        timestamptz,
  activated_at      timestamptz,
  unique (doc_id, version_no)
);

document_events (
  event_id          uuid primary key,
  doc_id            uuid not null,
  version_id        uuid,
  prev_version_id   uuid,
  event_type        text not null,      -- create/update/delete/restore/activate/reject/archive
  actor             text,
  occurred_at       timestamptz not null,
  detail            jsonb               -- 变更摘要、审批、失败原因
);

chunks (
  chunk_id          uuid primary key,
  doc_id            uuid not null,
  version_id        uuid not null,
  chunk_key         text not null,      -- 跨版本稳定身份
  ordinal           int not null,
  text              text not null,
  embed_text        text not null,
  heading_path      text,
  locator           jsonb not null,     -- page/figure/timecode/heading
  content_hash      char(64) not null,  -- 文本内容指纹
  embedding_hash    char(64) not null,  -- 模型+维度+embed_text
  embedding_model   text,
  embedding_dim     int,
  is_active         boolean not null,
  unique (version_id, chunk_key)
);

ingest_jobs (
  job_id            uuid primary key,
  doc_id            uuid,
  from_version_id   uuid,
  to_version_id     uuid,
  status            text,               -- queued/running/succeeded/failed
  stats             jsonb,              -- reused/embedded/deleted/ms
  error             text,
  created_at        timestamptz
);
```

> 向量列按 embedding space 分表或分区（如 `chunk_vectors_embo_01`），
> 避免不同模型维度混在一张表；具体见 §6。

### 3.3 三种身份不要混

| 标识 | 用途 | 稳定性 |
|---|---|---|
| `doc_id` | 同一逻辑文档 | 跨版本稳定 |
| `chunk_key` | 块在文档内的结构身份 | 跨版本尽量稳定 |
| `content_hash` | 文本内容指纹/去重 | 内容变则变 |
| `embedding_hash` | 实际送嵌入文本指纹 | 嵌入输入变则变 |
| `chunk_id` | 引用/存储主键 | 可以随版本变化 |

当前 `Chunk` 只有 `chunk_id/content_hash`，建议增加可选字段：
`doc_id/version_id/chunk_key/embedding_hash`，旧代码默认空值，保持兼容。

### 3.4 生命周期、版本号与可追溯

每次变更都写一条 **只追加** 的 `document_events`，不允许 UPDATE/DELETE
审计行；文档主体只做软删除：

| 事件 | 触发 | 必记字段 |
|---|---|---|
| `create` | 首次入库 | doc_id, version_id, actor, occurred_at, source_sha |
| `update` | 新版本内容变化 | from/to version, change_type, change_summary, actor |
| `activate` | 新版本切换为 current | version_id, approved_by, occurred_at |
| `reject` | 校验/审批失败 | version_id, reason |
| `delete` | 下架/删除 | doc_id, version_id, reason, actor |
| `restore` | 回滚/恢复 | from/to version, actor, reason |

约束：

- `version_no` 在 `doc_id` 内从 1 递增，`(doc_id, version_no)` 唯一；
  每次创建/更新/删除都产生新 `version_no`，删除也留下“墓碑版本”；
- `version_id` 为 UUID，引用/审计用；`version_no` 供人读；
- `change_type` / `change_summary` / `created_by` / `created_at` 必填
  （自动任务用 `system`）；
- 事件表与版本表只追加，回滚通过“新版本指向旧内容”或“重新激活旧版本”
  完成，不篡改历史；
- 任何“当前版本”变更必须同时写 `activate` 事件，保证可追溯。

### 3.5 版本存储策略：全量 vs 差异

`storage_mode` 二选一：

| 模式 | 存什么 | 适用 |
|---|---|---|
| `snapshot` | 该版本完整规范化文本 + 块 + 向量 | 关键文档；需要快速回滚/审计 |
| `diff` | 基线快照 + 结构化 block diff；按需重建 | 大体积文档；控制存储成本 |

建议默认阈值（可配置）：

- `size <= 20 MB` 且 `pages <= 300` → `snapshot`；
- 超过阈值 → `diff`，以当前版本为基线，记录
  `insert/delete/replace` 的 block 区间与文本；
- 每累计 10 个 diff 版本或 90 天，补一个全量 `snapshot` 作为新基线，
  避免无限回放；
- 原始资产本身按 `sha256` 只存一份，不随版本重复存；
- 旧版本默认不建索引、不保留向量；回滚时按需重建块和向量。

diff 存储使用**结构化 JSON**而不是纯文本 unified diff：

```json
{
  "base_version_id": "...",
  "ops": [
    {"op": "equal", "old": [0, 10], "new": [0, 10]},
    {"op": "replace", "old": [10, 12], "new": [10, 14],
     "blocks": [{"type": "paragraph", "text": "..."}]},
    {"op": "insert", "new": [14, 15], "blocks": ["..."]},
    {"op": "delete", "old": [12, 13]}
  ]
}
```

重建时从基线快照开始顺序 apply，校验每步 `sha256`；重建结果只用于
审计/回滚，不自动进入在线索引。

---

## 4. 资产与多格式摄取

### 4.1 资产层

- 原始资产按内容寻址存储：
  `data/knowledge_assets/<sha256[:2]>/<sha256>.<ext>`（gitignore）；
- `manifest.json` 记录：
  `asset_id/doc_id/source_type/mime/sha256/size/license/storage/
   original_name/created_at/status`；
- PDF 的 `pdf_manifest.json` 作为特例保留，逐步迁移到通用 manifest；
- 同一 `sha256` 只存一份，多个文档可引用同一资产（去重）。

### 4.2 Reader 扩展

| 类型 | Reader | 产出 | 备注 |
|---|---|---|---|
| Markdown | 现有 `MarkdownReader` | 标题/段落/表格/页标记 | 已支持 |
| PDF | 现有 `PdfReader` | 页/块/图注/表格 | 离线，运行时只读生成稿 |
| Word | 新增 `DocxReader` | 标题/段落/表格/列表 | `python-docx`；离线 |
| 音频 | 新增 `AudioReader` | 转写文本 + `timecode` | 离线 ASR；运行时只读文本 |
| 图片 | `EnricherPort` + OCR/caption | 文本投影 | ⑥-7 范围，按需 |

约束：

- 所有 Reader 输出同一个 `Document/Block` 结构；
- 音频/图片的耗时处理只在离线任务，不在请求线程；
- 原始资产与派生 Markdown 分离，删除资产时可级联删除版本。

### 4.3 Enricher

`EnricherPort` 保持可选链：

```text
Reader → Enricher(s) → Chunker
```

首批只做：

- `caption`：图注/表格标题归一化（PDF 已有启发式）；
- `ocr`/`asr`：作为 Reader 的离线前置，不放进在线检索。

---

## 5. 增量更新设计

### 5.1 目标

同一文档新版本只有少量删改时：

- 不重新解析/分块整本；
- 不重新嵌入未变化块；
- 不删除旧版本直到新版本可用；
- 查询在更新期间不中断；
- 每次 create/update/delete 都有事件与版本元数据，可追溯；
- 旧版本默认不检索，但可审计/回滚；
- 失败可回滚，旧库不受影响。

### 5.2 更新流程

```text
1. 资产入库：计算 sha256；分配 version_no（doc 内唯一）
   ├─ 与 current_version.sha256 相同 → no-op（幂等，不写新版本）
   └─ 不同 → 写 create/update 事件（draft，可追溯）
2. 解析新资产为 draft Document
3. 与 current_version 的 blocks 做 diff
4. 生成变更计划：
   - unchanged blocks → 复用旧 chunk_key / chunk_id
   - changed/inserted → 重新分块
   - deleted → 待失效 chunk
5. 新块计算 content_hash / embedding_hash
6. 查全局向量缓存（模型+维度+embedding_hash）
   ├─ 命中 → 复用向量
   └─ 未命中 → 批量 embed（只算变化块）
7. 写 draft version 的 chunks/vectors（暂存，不可见）；
   关键文档存全量快照，大体积文档存基线 + diff
8. 校验/抽样/评测；失败 → 写 reject 事件，旧版本继续
9. 原子激活：current_version_id → 新版本，写 activate 事件
10. 旧版本 archived；按保留策略异步清理，写 archive 事件
```

### 5.3 块级 diff 算法

```text
old_blocks = [b.hash for b in old_version.blocks]
new_blocks = [b.hash for b in new_version.blocks]
matcher = difflib.SequenceMatcher(a=old_blocks, b=new_blocks)

for opcode, i1, i2, j1, j2 in matcher.get_opcodes():
    if opcode == "equal":
        reuse block ids [i1:i2] → [j1:j2]
    elif opcode == "delete":
        mark chunks covering [i1:i2] for deactivation
    elif opcode in ("insert", "replace"):
        build chunks only for [j1:j2] with neighbor context
```

- 以 **block** 为最小 diff 单位，而不是字符；块来自 Markdown/PDF/Word 解析；
- 对 `replace` 区间：先按旧边界/新边界重分块，再用 `content_hash` 比对新旧块；
  完全相同的块直接复用向量；
- 对移动段落：`SequenceMatcher` 的 equal 段会自然匹配；若移动后 heading
  变化，`chunk_key` 可保留，只更新 `heading_path/locator`；
- 对超长段落，可在 block 内再用段落/句子做二级 diff，但首版不做。

### 5.4 chunk_key 的稳定策略

目标：小改不改变未受影响块的身份。

```text
chunk_key = doc_id + ":" + structural_anchor + ":" + block_id
```

- `block_id`：解析时为每个 block 分配；跨版本 diff 时 equal block 继承旧 ID，
  新 block 分配新 ID；replace 区间若相似度高也尽量继承；
- `structural_anchor`：标题路径/页码/列表层级，用于人工可读；
- 若 chunker 版本变化，块边界可能整体变化：
  - 标记 `chunker_version` 不一致；
  - 对该文档全量重分块；
  - 仍按 `embedding_hash` 复用向量；
- 兜底：无法稳定匹配时使用 `content_hash + 出现序号`，允许少量 ID 漂移。

### 5.5 嵌入复用

```text
embedding_hash = sha256(
  embedding_model + "|" + embedding_dim + "|" + normalize(embed_text)
)
```

- 全局 `VectorCache`/Milvus 按 `embedding_hash` 查，而不是只按 `chunk_id`；
- 同一段内容跨文档、跨版本只嵌入一次；
- 只改正文：`embed_text` 变 → 该块重嵌入；
- 只改标签/许可/页码：`embed_text` 不变 → 复用向量，只更新 BM25
  元数据与 locator；
- 只改标题/章节名：默认 `embed_text` 含 `title + heading_path`，
  因此该节块会重嵌入；组成写入 `embed_text_spec`，后续可按评测决定
  是否把标题从嵌入输入中移除（D-07）。

### 5.6 最小影响与一致性

| 机制 | 作用 |
|---|---|
| `draft` 版本 | 新内容先写草稿，查询不可见 |
| 当前版本指针 | 查询只读 `current_version_id` |
| 原子事务/切换 | 全部块就绪后一次激活，失败回滚 |
| 按文档锁 | 同一 `doc_id` 串行更新，避免并发写 |
| 幂等 sha | 重复任务直接跳过 |
| 旧版本保留 | 回滚/审计；默认不参与检索 |
| 蓝绿索引 | 新旧索引并存，切换指针，零停机 |
| 失败隔离 | 解析/嵌入/校验失败不影响旧版本 |

### 5.7 删除、回滚与保留

- 删除文档：写 `delete` 事件 + 生成墓碑 `version_no`，
  `documents.status=deleted`，当前版本失效，chunks 标记 `is_active=false`；
- **旧版本默认不参与检索**：`KnowledgeService` 只查
  `current_version_id` 且 `is_active=true`；历史版本仅审计/回滚接口可读；
- 回滚：重新激活旧版本或生成一个“内容等于旧版本”的新版本，
  都必须写 `activate/restore` 事件，不篡改历史；
- 旧版本保留策略：默认保留 3 个版本或 90 天（可配置）；
  关键文档（`snapshot`）保留全量快照，大体积文档（`diff`）保留基线 + diff；
- 清理任务删除过期版本的 chunks/vectors，但保留 `document_events` 与
  版本元数据；版权/隐私删除按 `asset_id/doc_id` 级联，先下线再物理清理。

---

## 6. 存储与向量数据库

### 6.1 端口演进

当前 `StorePort`：

```python
build(chunks, vectors)
lexical(query, k, filters)
vector(vector, k, filters)
```

目标态增加可变接口（建议独立 `MutableStorePort`，避免破坏只读实现）：

```python
build_snapshot(version_id, chunks, vectors)
upsert(chunks, vectors)
delete(chunk_ids)
search_lexical(query, k, filters, version_id)
search_vector(vector, k, filters, version_id)
activate(version_id)
```

`InMemoryStore` 可以先实现 `build_snapshot` + 指针替换；
`MilvusStore` 实现 `upsert/delete/search/activate`。

### 6.2 Milvus 方案（已选型）

选型：**Milvus**。理由是大规模向量检索、独立扩缩容、HNSW/IVF 索引成熟；
代价是多一个分布式组件（etcd/MinIO/对象存储）和运维成本，因此只在
生产/预发启用，开发/CI 继续用 InMemory/JSON。

**集合按 embedding space 隔离**：`kb_chunks_<model>_<dim>`，
不同模型/维度不混在一个 collection。

```text
Collection: kb_chunks_text_embo_01
  chunk_id        VARCHAR(64)   primary key
  doc_id          VARCHAR(64)
  version_id      VARCHAR(64)
  chunk_key       VARCHAR(128)
  locator         JSON          # page/figure/timecode/heading
  is_active       BOOL
  embedding       FLOAT_VECTOR(dim=1536)
  # 可选动态字段：category/tags/modality
Index: HNSW (metric=COSINE, M=16, efConstruction=200)
Search: filter = (version_id == current_version and is_active == true)
```

- 全量文本、标题、BM25 字段仍存 PostgreSQL/现有 `chunks` 表；
  Milvus 只负责向量召回，BM25 继续用应用层 `rag.bm25`；
- 写入按 `version_id` **批量 insert/upsert**；新版本行先写入 Milvus，
  但查询按 `version_id == current_version` 过滤，指针未切换前不可见；
  `is_active` 用于软删除/清理，不承担“暂存可见性”；
- **激活**以关系库的 `current_version_id` 事务为准：新版本行全部写入
  并 flush 成功后，再切换指针；旧版本即使还在 Milvus 也不会被检索；
- 任一批写入失败：按 `version_id` 清理新版本行，旧指针不变；
- 删除：按 `chunk_id`/`version_id` 批量 delete，定期 compact；
- Milvus 没有跨行事务，**不能把“切换”只放在 Milvus 里**；关系库指针是
  唯一真相，Milvus 是派生索引；
- 备份/恢复：Milvus 快照 + 关系库版本表；丢失时可从 chunks 重建向量。

### 6.3 其他后端

| 后端 | 适用 | 说明 |
|---|---|---|
| InMemory + JSON | 开发/CI/小语料/降级 | 现有；按文档分片或快照切换 |
| **Milvus** | 生产/预发，大规模向量 | **已选型**；适配 `MutableStorePort` |
| pgvector | 单库、已有 PG、低运维 | 备选/过渡；不作为首选 |
| Qdrant | 中等规模、独立服务 | 同类适配器，可替换 |
| OpenSearch/ES | 已有全文检索栈 | BM25+向量一体，但运维重 |

### 6.4 当前 JSON 方案的过渡

在未接 Milvus 前：

- 把 `index-<space>.json` 拆成按 `doc_id` 的分片 `shards/<doc_id>.json`；
- 更新只重写变化文档的分片；
- 加载时合并/按需加载；`current_version` 指针存 `manifest`；
- 全量 `build_index` 保留为 bootstrap/重建命令；
- 这是低成本过渡，不解决跨进程一致性，最终切到 Milvus。

---

## 7. 检索门面与生成解耦

### 7.1 KnowledgeService 接口

```python
class KnowledgeService:
    def search(self, query: str, *, k: int = 4,
               filters: Filters | None = None,
               version: str = "current") -> list[ScoredChunk]: ...

    def search_for_plan(self, exercise_id: str, *,
                        version: str = "current") -> list[Chunk]: ...

    def get_chunk(self, chunk_id: str) -> Chunk | None: ...

    def list_versions(self, doc_id: str) -> list[VersionSummary]: ...
```

- 默认 `version="current"`，只返回当前版本；
- 审计/回滚可传 `version_id`；
- 生成层只依赖 `ScoredChunk` 与 `locator`，不感知 Store 后端；
- `search_for_plan` 继续按 `exercise_id` 精确取块，不做语义检索。

### 7.2 引用与版本

`ScoredChunk.locator` 增加：

```json
{
  "doc_id": "...",
  "version_id": "...",
  "page": 88,
  "figure": "图 3-2",
  "timecode": "00:12:30"
}
```

- `DoneEvent.citations` 透传 `doc_id/version_id`，回答可复现；
- 前端仍按 `page/figure/timecode` 渲染，未知字段透明；
- 生成层不拼接版本信息，由知识服务提供。

### 7.3 可选服务化

```text
POST /internal/knowledge/search
  {query, k, filters, version}
  → {items: [{chunk_id, doc_id, version_id, text, locator, score}]}
```

- 仅内网/服务间，带认证；
- 不在检索服务内调用 LLM；
- 生成层通过客户端接口调用，可替换为本地实现。

---

## 8. 评测与可观测性

### 8.1 更新验收

每次激活新版本前：

- 全量 golden 30 条 recall/MRR 不低于基线 - 0.02；
- PDF fixture 6 条门槛保持；
- 负样本误召回不升高；
- 变更文档的定向查询（按标题/图注/页码）抽检；
- 失败则 `draft → rejected`，旧版本继续。

### 8.2 指标

```text
kb_update_docs_total
kb_update_chunks_reused / embedded / deleted
kb_update_embedding_tokens
kb_update_duration_seconds
kb_index_active_version
kb_search_mode{bm25|hybrid}
kb_search_zero_hits_total
```

### 8.3 日志

- 每次更新记录 `job_id/doc_id/from_version/to_version`；
- 记录复用/新嵌入/删除块数、耗时、失败原因；
- 不记录原文、密钥、用户隐私。

---

## 9. 安全、版权与保留

- 原始资产按许可存储，`license` 必填；无许可不得入库；
- 含人像/声音素材默认不收录，遵循多模态隐私规则；
- 原始资产/派生文本/向量分权限：知识服务只读，摄取任务可写；
- 删除请求级联：资产 → 版本 → chunks/vectors；
- 旧版本默认不检索，保留期到后物理清理；
- 向量库连接串/密钥走环境变量，不进代码/日志。

---

## 10. 分阶段落地

### 阶段 0：版本模型 + 增量摄取（不换存储）

**目标**：先拿到“只嵌入变化块”的收益。

- 新增 `documents/document_versions/document_events/chunks` 元数据
  （可先 SQLite/PG）；
- `Chunk` 增加可选 `doc_id/version_id/chunk_key/embedding_hash`；
- 新增 `knowledge/diff.py`、`knowledge/ingest.py`、版本生命周期服务；
- `VectorCache` 按 `embedding_hash` 复用；
- 索引按文档分片，`current_version` 指针存 manifest；
- 关键文档 `snapshot`、大体积文档 `diff` 的存储策略先落一版；
- 保留现有 `build_index` 作为全量 bootstrap；
- `KnowledgeRetriever` 支持 `version=current`。

**验收**：300 页文档改 1 段，只重嵌入变化块；旧版本查询不中断；
重启后加载新版本。

### 阶段 1：Milvus + 蓝绿切换

- 新增 `MutableStorePort` 与 `knowledge/stores/milvus.py`；
- Alembic 迁移：`documents/document_versions/document_events/chunks`；
- Milvus 集合按 embedding space 创建，批量 insert/upsert/delete；
- 关系库 `current_version_id` 为唯一真相，Milvus 是派生索引；
- `KnowledgeService` 支持热切换/回滚；
- 旧 JSON/InMemory 后端作为 fallback。

**验收**：更新期间零停机；失败回滚；更新只写变化行；
Milvus 暂存行可按 `version_id` 清理。

### 阶段 2：Word/音频/独立服务

- `DocxReader` 优先（Word 优先级高于音频）；
- `AudioReader` + ASR + `TranscriptChunker` 最后落地，按需可不做；
- 通用 manifest 替代 PDF 专用；
- 可选 HTTP 服务与独立扩缩容（服务化时机见 D-04）；
- `Enricher` 接 caption/OCR（按需）。

---

## 11. 决策与待确认项

| ID | 问题 | 结论/建议 |
|---|---|---|
| D-01 | 向量库选型 | **已定 Milvus**；开发/CI 用 InMemory，JSON 仅过渡/降级 |
| D-02 | 旧版本是否可检索 | **已定：默认不允许**；历史版本仅审计/回滚接口可读 |
| D-03 | 版本保留 | 3 个版本或 90 天，可配置；审计事件长期保留 |
| D-04 | 独立服务时机 | **暂不服务化**：先包级接口；出现第二消费者/独立扩缩容/独立发布节奏时再拆 |
| D-05 | Word/音频优先级 | **Word 先于音频**；音频最后，甚至可不做 |
| D-06 | 文档身份 | `doc_id` 由 manifest 分配，路径仅作别名；sha 去重 |
| D-07 | embed_text 是否拆分 | **建议拆字段、不强行拆语义**（详见 §11.2） |
| D-08 | 增量范围 | 先做“同文档新版本”，跨文档去重后置 |
| D-09 | 生命周期/审计 | **已定**：create/update/delete/restore 全事件，只追加 |
| D-10 | 版本存储 | 关键文档全量快照；大体积文档基线 + diff；定期补快照 |

### 11.1 “何时服务化”是什么意思

“服务化”指把 `knowledge/` 从**同进程 Python 包**变成**独立部署的服务**
（HTTP/gRPC），生成侧通过网络调用，而不是 `import` 后直接调用。

现在：

```text
Agent 进程 ──import──▶ knowledge.KnowledgeService ──▶ rag/Store
```

服务化后：

```text
Agent 进程 ──HTTP/gRPC──▶ 知识服务进程 ──▶ rag/Store
```

- **先不服务化**的理由：当前只有一个消费者（Agent），同进程调用最简单，
  没有网络、认证、序列化、超时、版本协商成本；
- **需要服务化**的信号：出现第二个消费者（其他服务/语言）、知识检索需要
  独立扩缩容、独立发布/回滚、摄取任务与在线查询资源隔离；
- 本设计先做**包级独立**，`KnowledgeService` 的接口按可服务化设计；
  真正拆进程放到阶段 2 之后，不阻塞增量更新。

### 11.2 “embed_text 是否拆分”是什么意思

当前 `Chunk` 有两个文本：

- `text`：展示/BM25 的正文；
- `embed_text`：实际送嵌入模型的文本，通常包含
  `title + heading_path + text`。

问题在于：`content_hash` 当前哈希的是 `embed_text`。  
如果只改了标题或章节名，`embed_text` 变了 → **整节块都要重新嵌入**，
即使正文完全没变。

“拆分”指把三种用途显式分开：

```text
display_text  # 引用展示
lexical_text  # BM25（标题/标签/正文可分别加权）
embed_text    # 向量模型输入
```

并分别计算：

```text
content_hash   = hash(规范化正文)
embedding_hash = hash(model|dim|embed_text)
```

这样：

- 只改标签/许可/页码 → 不重嵌入；
- 只改标题 → 若 `embed_text` 包含标题，仍需重嵌入；若选择不包含，
  可只更新 BM25 字段；
- 只改正文 → 只重嵌入受影响块。

**建议**：字段拆分是必须的（否则无法判断“到底变了什么”）；
但 `embed_text` 的**语义组成**不强行去掉标题/章节——它们对检索有帮助。
默认保持 `title + heading_path + text`，把组成记录到 `embed_text_spec`，
后续可按评测决定是否去掉标题。

---

## 12. 风险与缓解

| 风险 | 缓解 |
|---|---|
| 块边界变化导致 ID 漂移 | block_id 继承 + `chunk_key` 兜底；允许少量重嵌入 |
| 向量库 upsert/delete 索引抖动 | 批量写、延迟清理、维护窗口 reindex |
| 旧版本占用空间 | 保留策略 + 异步清理 + 审计 |
| 解析器/分块器升级 | 记录 `parser_version/chunker_version`；不一致全量重分块，但复用向量 |
| 更新期间读到半成品 | draft + 指针切换 + 事务 |
| 版权/隐私 | license 必填、资产隔离、级联删除 |
| 评测退化 | 激活前 golden 门槛 + 定向抽检 |

---

## 13. 与现有代码的兼容改造点

| 现有位置 | 改造 |
|---|---|
| `rag/models.py::Chunk` | 增加可选 `doc_id/version_id/chunk_key/embedding_hash` |
| `rag/ports.py` | 新增 `MutableStorePort`（不破坏 `StorePort`） |
| `rag/stores/memory.py` | 实现 `build_snapshot/upsert/delete`（或快照替换） |
| `knowledge/retriever.py` | 支持 `version`、Store 后端、热加载 |
| `scripts/build_index.py` | 保留全量；新增 `scripts/ingest_update.py` |
| `knowledge/pdf_manifest.json` | 泛化为 `knowledge/manifest.json`，PDF 兼容 |
| `agent/orchestrator.py` | 只改注入的 `KnowledgeService`，引用加 `doc_id/version_id` |
| `api/main.py` | 按 `STORE_BACKEND=milvus|memory` 组装知识服务 |

---

## 14. 一句话总结

**把 `rag/` 保持为可替换的检索内核，把 `knowledge/` 提升为资产/版本/增量编排的
独立模块；用“文档版本 + 稳定 chunk_key + 块级 diff + embedding_hash 复用 +
draft/原子切换”实现小改只重嵌入变化块，旧版本继续服务、失败可回滚；
向量库已定 Milvus，内存/JSON 保留为开发与降级后端。**
