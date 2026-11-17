"""
memory/manager.py —— 记忆管理器（四层记忆的统一入口）

职责（对应设计文档 §6.2 接口设计）：
- 短期：get_context / append_message（经 storage 会话表，归属校验在 storage 层）；
- 长期：recall（关键词检索）/ remember / supersede（作废留痕）；
- 画像：get_user_snapshot（TTL 缓存 + LRU 上限，见 B1-5）。

快照缓存语义（B1-5，决策 D1 = B + 保留 remember 失效）：
- key 为 (factory URL, user_id, weight_days)，不同库/天数互不串数据
  （R-2B-29）；OrderedDict LRU 上限
  SNAPSHOT_CACHE_MAX_ENTRIES（256），超限淘汰最久未用；
- 本模块写操作主动失效：`remember`/`supersede` 影响 active_memories
  （在快照内），`append_message` 只写 messages（不在快照内），不再失效缓存；
- 外部三类写（save_profile/upsert_body_record/create_plan，不经本模块）
  靠 TTL（SNAPSHOT_TTL_SECONDS = 5s）兜底收敛；
- 跨进程说明：缓存是进程内对象，多 worker（多 FastAPI 进程）各自持有副本，
  TTL 是外部写的唯一收敛机制，主动失效只在单进程内生效。

检索策略（2B/B2-6）：中文 char-bigram + 英文词命中计数排序；低置信条目
（confidence < 0.5）不召回；内容去重；top_k 有上限。后续评估升级为
向量检索（只改本文件）。

上下文窗口（2B/B2-6）：get_context 支持 token 预算——超预算时从最旧
消息裁剪，确定性规则摘要写入会话 summary/ended_at（归档边界 =
保留窗口最早一条消息的时间，非会话终止），不引入额外 LLM 调用。
"""

from __future__ import annotations

import re
import time
from collections import OrderedDict
from dataclasses import dataclass

from storage import repository as repo
from storage.engine import EngineFactory, get_database_url
from memory.snapshot import UserSnapshot

SNAPSHOT_TTL_SECONDS = 5
SNAPSHOT_CACHE_MAX_ENTRIES = 256

# 2B/R-2B-17：快照缓存提升为模块级单例，跨 MemoryManager 实例共享。
# 原因：orchestrator 持有自己的实例，API 删除记忆路由若只失效临时
# 实例的缓存，对 orchestrstrator 实例毫无作用；共享后任何实例的
# invalidate_user 都对全体生效（单进程内）。
# 2B/R-2B-29：缓存键首元素为 factory 的数据库 URL——不同库（生产库 /
# 测试临时库）各自持有快照，互不串数据；invalidate_user 按用户跨
# 全部库键失效。
_SNAPSHOT_CACHE: OrderedDict[tuple[str, int, int],
                              tuple[float, UserSnapshot]] = OrderedDict()

# 2B/B2-6：召回置信阈值（0.5 起）与 top_k 上限
RECALL_CONFIDENCE_THRESHOLD = 0.5
RECALL_TOP_K_MAX = 20
# 2B/B2-6：上下文 token 预算（估算口径见 _estimate_tokens）
CONTEXT_TOKEN_BUDGET_DEFAULT = 4000


@dataclass
class MemoryHit:
    entry_id: int
    kind: str
    content: str
    source: str
    score: float
    confidence: float = 1.0  # 2B/B2-6：随 hit 透出条目置信度


def _query_ngrams(text: str) -> list[str]:
    """2B/B2-6：查询侧 n-gram——CJK 取字 bigram（单字取其本身），
    英文/数字取词（小写）。bigram 比单字命中更抗噪声。"""
    lowered = text.lower()
    grams: list[str] = []
    grams.extend(re.findall(r"[a-z0-9]+", lowered))
    cjk_chars = re.findall(r"[\u4e00-\u9fff]", lowered)
    if len(cjk_chars) == 1:
        grams.extend(cjk_chars)
    else:
        grams.extend("".join(pair) for pair in zip(cjk_chars, cjk_chars[1:]))
    return [g for g in grams if g.strip()]


def recall(user_id: int, query: str, top_k: int = 5,
           factory=None) -> list[MemoryHit]:
    """长期记忆检索（2B/B2-6：bigram + 置信过滤 + 去重 + top_k 上限）。

    无命中返回空列表（Agent 须明说未覆盖，不编造）；低置信条目
    （confidence < RECALL_CONFIDENCE_THRESHOLD）不参与召回。
    """
    if (isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1):
        raise ValueError(f"top_k 必须是正整数，实际: {top_k!r}")
    top_k = min(top_k, RECALL_TOP_K_MAX)
    grams = _query_ngrams(query)
    if not grams:
        return []
    entries = repo.list_memory_entries(user_id, factory=factory)
    # 默认排除作废与墓碑
    hits: list[MemoryHit] = []
    seen_contents: set[str] = set()  # 内容去重（B2-6 item 5）
    for e in entries:
        if e["confidence"] < RECALL_CONFIDENCE_THRESHOLD:
            continue
        content_lower = e["content"].lower()
        score = float(sum(1 for g in set(grams) if g in content_lower))
        if score > 0 and content_lower not in seen_contents:
            seen_contents.add(content_lower)
            hits.append(MemoryHit(entry_id=e["id"], kind=e["kind"],
                                  content=e["content"], source=e["source"],
                                  score=score, confidence=e["confidence"]))
    hits.sort(key=lambda h: (h.score, h.entry_id), reverse=True)
    return hits[:top_k]


def _estimate_tokens(text: str) -> int:
    """2B/B2-6：确定性 token 估算（不引入 tokenizer 依赖）——
    CJK 字 ≈ 1 token，英文/数字词 ≈ 1 token，其余字符 ≈ 1/4 token。"""
    if not text:
        return 0
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    words = re.findall(r"[a-zA-Z0-9]+", text)
    other = len(text) - cjk - sum(len(w) for w in words)
    return cjk + len(words) + other // 4


def _trim_to_budget(messages: list[dict], budget: int) -> tuple[list[dict], int]:
    """从最新消息往回累计，取估算 token 不超限的后缀；至少保留最新一条。

    返回 (保留窗口, 被裁剪条数)。"""
    kept: list[dict] = []
    used = 0
    dropped = 0
    for msg in reversed(messages):
        cost = _estimate_tokens(msg.get("content") or "")
        if kept and used + cost > budget:
            break  # 保留窗口必须是连续后缀：这条放不下，更旧的全部归档
        kept.append(msg)
        used += cost
    dropped = len(messages) - len(kept)
    kept.reverse()
    return kept, dropped


class MemoryManager:
    """记忆分层入口。所有方法强制 user_id（延续隔离约定）。"""

    def __init__(self, factory: EngineFactory | None = None) -> None:
        self._factory = factory  # 注入工厂贯通（R-2B-18）；None = 默认工厂

    # ------------------------------------------------------------------
    # 短期记忆
    # ------------------------------------------------------------------

    def create_session(self, user_id: int) -> int:
        return repo.create_session(user_id)

    def append_message(self, user_id: int, session_id: int,
                       role: str, content: str) -> int:
        return repo.append_message(session_id, user_id, role, content)

    def get_context(self, user_id: int, session_id: int,
                    token_budget: int | None = None) -> list[dict]:
        """返回会话消息序列（2B/B2-6 支持 token 预算滑动窗口）。

        - token_budget=None：返回全部（兼容旧调用）；
        - 超预算：从最旧消息裁剪出连续后缀（估算口径见 _estimate_tokens），
          确定性规则摘要写入会话 summary、归档边界写入 ended_at
          （保留窗口最早一条消息的时间，非会话终止）——不引入额外
          LLM 调用；重放（重复调用）幂等：摘要内容只依赖被裁剪集合。

        归属校验在 storage 层：会话不存在或属于他人时统一抛 NotFoundError
        （同文案，防止枚举会话是否存在，B1-2/R-1A-09）。
        """
        if token_budget is None:
            return repo.list_messages(session_id, user_id,
                                      factory=self._factory)
        if (isinstance(token_budget, bool) or not isinstance(token_budget, int)
                or token_budget < 1):
            raise ValueError(f"token_budget 必须是正整数，实际: {token_budget!r}")
        messages = repo.list_messages(session_id, user_id, include_meta=True,
                                      factory=self._factory)
        kept, dropped = _trim_to_budget(messages, token_budget)
        if dropped:
            boundary = kept[0]["created_at"]
            trimmed = messages[:dropped]
            role_counts: dict[str, int] = {}
            for m in trimmed:
                role_counts[m["role"]] = role_counts.get(m["role"], 0) + 1
            first_excerpt = (trimmed[0]["content"] or "")[:40]
            last_excerpt = (trimmed[-1]["content"] or "")[:40]
            summary = (
                f"已按 token 预算归档较早的 {dropped} 条消息"
                f"（角色分布 {role_counts}）。"
                f"首条摘录：{first_excerpt}……；末条摘录：{last_excerpt}……")
            # G-24 前置合并 + B2-6 重放幂等兼顾：既有 summary 已以本条
            # 摘要开头（同裁剪集合的重放，或其后已追加归档说明）时跳过
            # 写入——不重复追加；新窗口（裁剪集合不同）则前置合并且
            # 归档说明条目原样保留在后。
            existing = repo.get_session_summary(session_id, user_id,
                                                factory=self._factory)
            if existing is None or not (existing == summary
                                        or existing.startswith(summary)):
                repo.archive_session_summary(session_id, user_id, summary,
                                             boundary, factory=self._factory)
        return [{"role": m["role"], "content": m["content"]}
                for m in kept]

    # ------------------------------------------------------------------
    # 长期记忆
    # ------------------------------------------------------------------

    def remember(self, user_id: int, kind: str, content: str,
                 source: str = "agent", confidence: float = 1.0) -> int:
        entry_id = repo.add_memory_entry(user_id, kind=kind, content=content,
                                         source=source, confidence=confidence)
        self.invalidate_snapshot(user_id)
        return entry_id

    def recall(self, user_id: int, query: str, top_k: int = 5) -> list[MemoryHit]:
        return recall(user_id, query, top_k)

    def supersede(self, user_id: int, old_entry_id: int, new_content: str,
                  source: str = "agent") -> int:
        """旧结论作废并记录替代关系（留痕，不物理删除）。返回新条目 id。

        单事务原子完成（B1-4）：新条目继承旧条目的 kind；
        旧条目已作废时抛 ConflictError，不留双有效、不断链。"""
        new_id = repo.supersede_memory(user_id, old_entry_id, new_content, source)
        self.invalidate_snapshot(user_id)
        return new_id

    def list_memories(self, user_id: int, kind: str | None = None) -> list[dict]:
        """用户查看自己的记忆（数据权利接口；默认不含作废与已删除条目）。"""
        return repo.list_memory_entries(user_id, kind=kind)

    def delete_memory(self, user_id: int, entry_id: int,
                      deleted_by: str = "user") -> None:
        """2B/B2-4：墓碑删除——召回/快照/列表即刻不可见，行留痕可审计。

        删除影响 active_memories（在快照内），主动失效缓存
        （跨进程语义同 remember，见模块头注）。
        """
        repo.delete_memory(user_id, entry_id, deleted_by=deleted_by)
        self.invalidate_user(user_id)

    # ------------------------------------------------------------------
    # 画像快照
    # ------------------------------------------------------------------

    def get_user_snapshot(self, user_id: int,
                          weight_days: int = 7) -> UserSnapshot:
        """取画像快照。缓存 key 为 (factory URL, user_id, weight_days)，
        不同库/不同天数互不串（R-2B-29）。

        LRU：命中/写入均 move_to_end，超 SNAPSHOT_CACHE_MAX_ENTRIES 淘汰最久未用。

        weight_days 须为正整数（R-1C-03）：0/负数经 repository 的 limit
        校验抛 DomainError（响亮失败）。旧实现 days=0 返回全部的行为不再保留。
        """
        now = time.monotonic()
        factory_key = (self._factory.url if self._factory is not None
                       else get_database_url())
        key = (factory_key, user_id, weight_days)
        cached = _SNAPSHOT_CACHE.get(key)
        if cached and now - cached[0] < SNAPSHOT_TTL_SECONDS:
            _SNAPSHOT_CACHE.move_to_end(key)
            return cached[1]

        snapshot = UserSnapshot(
            profile=repo.get_current_profile(user_id, factory=self._factory),
            # R-2B-36：近期趋势取最近 N 条（desc+limit 后反转升序），
            # 与 R-2B-06 的 trends 口径一致；factory 贯通（R-2B-29 部分）
            recent_weight_trend=list(reversed(
                repo.list_body_records(user_id, order="desc",
                                       limit=weight_days,
                                       factory=self._factory))),
            active_memories=repo.list_memory_entries(user_id,
                                                     factory=self._factory),
            active_plan=repo.get_active_plan(user_id,
                                             factory=self._factory),
        )
        _SNAPSHOT_CACHE[key] = (now, snapshot)
        _SNAPSHOT_CACHE.move_to_end(key)
        while len(_SNAPSHOT_CACHE) > SNAPSHOT_CACHE_MAX_ENTRIES:
            _SNAPSHOT_CACHE.popitem(last=False)
        return snapshot

    def invalidate_user(self, user_id: int) -> None:
        """删除该用户全部 factory / weight_days 变体的快照。"""
        for key in [k for k in _SNAPSHOT_CACHE if k[1] == user_id]:
            _SNAPSHOT_CACHE.pop(key, None)

    # 兼容别名：旧名按"单个快照"失效，语义已扩展为按用户全部失效。
    invalidate_snapshot = invalidate_user
