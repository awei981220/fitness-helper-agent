"""
memory/manager.py —— 记忆管理器（四层记忆的统一入口）

职责（对应设计文档 §6.2 接口设计）：
- 短期：get_context / append_message（经 storage 会话表，归属校验在 storage 层）；
- 长期：recall（关键词检索）/ remember / supersede（作废留痕）；
- 画像：get_user_snapshot（TTL 缓存 + LRU 上限，见 B1-5）。

快照缓存语义（B1-5，决策 D1 = B + 保留 remember 失效）：
- key 为 (user_id, weight_days)，不同天数互不串数据；OrderedDict LRU 上限
  SNAPSHOT_CACHE_MAX_ENTRIES（256），超限淘汰最久未用；
- 本模块写操作主动失效：`remember`/`supersede` 影响 active_memories
  （在快照内），`append_message` 只写 messages（不在快照内），不再失效缓存；
- 外部三类写（save_profile/upsert_body_record/create_plan，不经本模块）
  靠 TTL（SNAPSHOT_TTL_SECONDS = 5s）兜底收敛；
- 跨进程说明：缓存是进程内对象，多 worker（多 FastAPI 进程）各自持有副本，
  TTL 是外部写的唯一收敛机制，主动失效只在单进程内生效。

检索策略（MVP）：分词命中计数排序；阶段 2 后评估升级为向量检索（只改本文件）。
"""

from __future__ import annotations

import re
import time
from collections import OrderedDict
from dataclasses import dataclass

from storage import repository as repo
from memory.snapshot import UserSnapshot

SNAPSHOT_TTL_SECONDS = 5
SNAPSHOT_CACHE_MAX_ENTRIES = 256


@dataclass
class MemoryHit:
    entry_id: int
    kind: str
    content: str
    source: str
    score: float


def _tokenize(text: str) -> list[str]:
    """中英文混合分词：中文按单字（MVP 粒度），英文按词。"""
    tokens = re.findall(r"[a-zA-Z]+|[\u4e00-\u9fff]", text.lower())
    return [t for t in tokens if t.strip()]


def recall(user_id: int, query: str, top_k: int = 5) -> list[MemoryHit]:
    """长期记忆关键词检索。无命中返回空列表（Agent 须明说未覆盖，不编造）。"""
    tokens = _tokenize(query)
    if not tokens:
        return []
    entries = repo.list_memory_entries(user_id)
    hits = []
    for e in entries:
        content_lower = e["content"].lower()
        score = sum(content_lower.count(t) for t in tokens)
        if score > 0:
            hits.append(MemoryHit(entry_id=e["id"], kind=e["kind"],
                                  content=e["content"], source=e["source"],
                                  score=score))
    hits.sort(key=lambda h: h.score, reverse=True)
    return hits[:top_k]


class MemoryManager:
    """记忆分层入口。所有方法强制 user_id（延续隔离约定）。"""

    def __init__(self) -> None:
        self._snapshot_cache: OrderedDict[tuple[int, int],
                                          tuple[float, UserSnapshot]] = OrderedDict()

    # ------------------------------------------------------------------
    # 短期记忆
    # ------------------------------------------------------------------

    def create_session(self, user_id: int) -> int:
        return repo.create_session(user_id)

    def append_message(self, user_id: int, session_id: int,
                       role: str, content: str) -> int:
        return repo.append_message(session_id, user_id, role, content)

    def get_context(self, user_id: int, session_id: int) -> list[dict]:
        """返回会话消息序列。

        归属校验在 storage 层：会话不存在或属于他人时统一抛 NotFoundError
        （同文案，防止枚举会话是否存在，B1-2/R-1A-09）。
        """
        return repo.list_messages(session_id, user_id)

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
        """用户查看自己的记忆（数据权利接口）。"""
        return repo.list_memory_entries(user_id, kind=kind)

    # ------------------------------------------------------------------
    # 画像快照
    # ------------------------------------------------------------------

    def get_user_snapshot(self, user_id: int,
                          weight_days: int = 7) -> UserSnapshot:
        """取画像快照。缓存 key 为 (user_id, weight_days)，不同天数互不串。

        LRU：命中/写入均 move_to_end，超 SNAPSHOT_CACHE_MAX_ENTRIES 淘汰最久未用。

        weight_days 须为正整数（R-1C-03）：0/负数经 repository 的 limit
        校验抛 DomainError（响亮失败）。旧实现 days=0 返回全部的行为不再保留。
        """
        now = time.monotonic()
        key = (user_id, weight_days)
        cached = self._snapshot_cache.get(key)
        if cached and now - cached[0] < SNAPSHOT_TTL_SECONDS:
            self._snapshot_cache.move_to_end(key)
            return cached[1]

        snapshot = UserSnapshot(
            profile=repo.get_current_profile(user_id),
            recent_weight_trend=repo.list_body_records(user_id, order="asc",
                                                       limit=weight_days),
            active_memories=repo.list_memory_entries(user_id),
            active_plan=repo.get_active_plan(user_id),
        )
        self._snapshot_cache[key] = (now, snapshot)
        self._snapshot_cache.move_to_end(key)
        while len(self._snapshot_cache) > SNAPSHOT_CACHE_MAX_ENTRIES:
            self._snapshot_cache.popitem(last=False)
        return snapshot

    def invalidate_user(self, user_id: int) -> None:
        """删除该用户全部 weight_days 变体的快照。"""
        for key in [k for k in self._snapshot_cache if k[0] == user_id]:
            self._snapshot_cache.pop(key, None)

    # 兼容别名：旧名按"单个快照"失效，语义已扩展为按用户全部失效。
    invalidate_snapshot = invalidate_user
