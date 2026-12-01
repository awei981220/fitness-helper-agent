"""maintenance/embeddings.py —— 记忆向量全量回填（⑥-4/R-⑥0-04）。

- 只处理 `consent_version == PRIVACY_POLICY_VERSION` 的未删除用户；
  未同意 v1.3 的存量用户跳过并计入 `skipped`（不得以批处理绕过同意门禁）；
- 只回填 active 条目（未作废/未删除），按 `MemoryEmbeddings.ensure`
  分批 50 条/次循环，单条失败下轮重试；
- 模型/维度变化时旧向量视为缺失，由 ensure 重写；
- ⑥-5（R-⑥4 观察项 2）：单用户异常失败隔离——计 `errors` 后继续
  下一个用户，不中断整轮回填。
"""

from __future__ import annotations

import logging

from api.privacy import PRIVACY_POLICY_VERSION
from memory.embeddings import MemoryEmbeddings
from storage import repository as repo

logger = logging.getLogger(__name__)

_MAX_ROUNDS = 100  # 防御性上限：每用户至多 5000 条/轮


def backfill_memory_embeddings(*, embedder, now=None,
                               factory=None) -> dict:
    """为已同意 v1.3 的用户补齐记忆向量；返回结构化统计。"""
    embeddings = MemoryEmbeddings(embedder)
    user_ids = repo.list_user_ids(factory=factory)
    embedded = 0
    skipped = 0
    errors = 0
    for user_id in user_ids:
        try:
            user = repo.get_user(user_id, factory=factory)
            if (user is None or user.deleted_at is not None
                    or user.consent_version != PRIVACY_POLICY_VERSION):
                skipped += 1
                continue
            entries = repo.list_memory_entries(user_id, factory=factory)
            if not entries:
                continue
            for _ in range(_MAX_ROUNDS):
                saved = embeddings.ensure(user_id, entries, factory=factory,
                                          limit=50)
                embedded += saved
                if saved == 0:
                    break
        except Exception as exc:  # noqa: BLE001——单用户失败隔离（⑥-5）
            errors += 1
            logger.warning("记忆向量回填失败 user=%s：%s", user_id, exc,
                           exc_info=True)
            continue
    return {
        "users": len(user_ids),
        "embedded": embedded,
        "skipped": skipped,
        "errors": errors,
        "model": embeddings.model,
        "dim": embeddings.dim,
    }
