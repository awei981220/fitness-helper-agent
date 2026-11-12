"""
memory/manager.py —— 记忆管理器（四层记忆的统一入口）

职责（对应设计文档 §6.2 接口设计）：
- 短期：get_context / append_message（经 storage 会话表，归属校验在 storage 层）；
- 长期：recall（关键词检索）/ remember / supersede（作废留痕）；
- 画像：get_user_snapshot（带 TTL 缓存，本模块写操作主动失效）。

检索策略（MVP）：分词命中计数排序；阶段 2 后评估升级为向量检索（只改本文件）。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

from storage import repository as repo
from memory.snapshot import UserSnapshot

SNAPSHOT_TTL_SECONDS = 30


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
        self._snapshot_cache: dict[tuple[int, str], tuple[float, UserSnapshot]] = {}

    # ------------------------------------------------------------------
    # 短期记忆
    # ------------------------------------------------------------------

    def create_session(self, user_id: int) -> int:
        return repo.create_session(user_id)

    def append_message(self, user_id: int, session_id: int,
                       role: str, content: str) -> int:
        entry_id = repo.append_message(session_id, user_id, role, content)
        self.invalidate_snapshot(user_id)
        return entry_id

    def get_context(self, user_id: int, session_id: int) -> list[dict]:
        """返回会话消息序列（归属校验在 storage 层，越权抛 PermissionError）。"""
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
        新条目继承旧条目的 kind。"""
        old_entries = repo.list_memory_entries(user_id, include_superseded=True)
        old = next((e for e in old_entries if e["id"] == old_entry_id), None)
        if old is None:
            raise PermissionError("记忆条目不存在或不属于该用户")
        new_id = repo.add_memory_entry(user_id, kind=old["kind"],
                                       content=new_content, source=source)
        repo.mark_superseded(user_id, old_entry_id, new_id)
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
        now = time.monotonic()
        cached = self._snapshot_cache.get((user_id, "snapshot"))
        if cached and now - cached[0] < SNAPSHOT_TTL_SECONDS:
            return cached[1]

        snapshot = UserSnapshot(
            profile=repo.get_current_profile(user_id),
            recent_weight_trend=repo.list_body_records(user_id, days=weight_days),
            active_memories=repo.list_memory_entries(user_id),
            active_plan=repo.get_active_plan(user_id),
        )
        self._snapshot_cache[(user_id, "snapshot")] = (now, snapshot)
        return snapshot

    def invalidate_snapshot(self, user_id: int) -> None:
        self._snapshot_cache.pop((user_id, "snapshot"), None)
