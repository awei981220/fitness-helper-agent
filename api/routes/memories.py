"""记忆路由（2B/B2-7 资源集：memories；数据权利接口）。

- GET /memories：列出（默认不含作废/已删除）；
- GET /memories/recall?q=：检索；
- DELETE /memories/{id}：墓碑删除（B2-4，跨用户拒绝在仓储层收口）。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from memory.manager import MemoryManager, recall
from storage import repository as repo
from storage.engine import EngineFactory

from api.deps import get_factory, rate_limit, rls_context

router = APIRouter(prefix="/memories", tags=["memories"],
                   dependencies=[Depends(rate_limit("api"))])  # R-2B-34


@router.get("")
def list_memories(user=Depends(rls_context),
                  kind: str | None = Query(default=None),
                  factory: EngineFactory | None = Depends(get_factory)):
    return {"items": repo.list_memory_entries(user.id, kind=kind,
                                              factory=factory)}


@router.get("/recall", dependencies=[Depends(rate_limit("api"))])
def recall_memories(q: str = Query(min_length=1),
                    top_k: int = Query(default=5, ge=1),
                    user=Depends(rls_context),
                    factory: EngineFactory | None = Depends(get_factory)):
    hits = recall(user.id, q, top_k=top_k, factory=factory)
    return {"items": [{"entry_id": h.entry_id, "kind": h.kind,
                       "content": h.content, "source": h.source,
                       "score": h.score, "confidence": h.confidence}
                      for h in hits]}


@router.delete("/{entry_id}", status_code=204)
def delete_memory(entry_id: int,
                  user=Depends(rls_context),
                  factory: EngineFactory | None = Depends(get_factory)):
    repo.delete_memory(user.id, entry_id, deleted_by="user", factory=factory)
    # R-2B-17：删除走模块级共享缓存失效，否则 orchestrstrator 实例内的
    # 快照仍含已删记忆（TTL 前用户可感知）。
    MemoryManager().invalidate_user(user.id)
