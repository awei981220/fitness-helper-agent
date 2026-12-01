"""记忆路由（2B/B2-7 资源集：memories；数据权利接口）。

- GET /memories：列出（默认不含作废/已删除）；
- GET /memories/recall?q=：检索；
- POST /memories（① 记忆写入 A）：用户显式保存——kind 白名单 +
  长度上限（协议层）；全空白拒绝、同内容查重 409、幂等键重放
  （复用 api.idempotency，同键不同体 409，R-2B-31 同款）；
  source/confidence 服务端固定（user/1.0，审计语义不接受客户端输入）；
  归属只取会话 user_id（五道防线 §6.1 item 3），写入后共享快照失效
  （R-2B-17 模块级缓存，同 DELETE 语义）；
- DELETE /memories/{id}：墓碑删除（B2-4，跨用户拒绝在仓储层收口）；
- GET /memories/candidates（④ 记忆写入 B）：待确认候选列表；
- POST /memories/candidates/{id}/accept：确认写入——查重命中已有
  条目则关联该 entry_id 置 accepted（幂等友好，不 409），新写入
  source="agent"/confidence=候选值；成功后共享快照失效；
- POST /memories/candidates/{id}/decline：拒绝（204）。
  归属/重复决选收口在仓储层 decide_memory_candidate（行锁）。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request

from memory.manager import MEMORY_ACTIVE_CAP, MemoryManager, recall
from storage import repository as repo
from storage.engine import EngineFactory
from storage.errors import ConflictError, DomainError

from api.deps import get_factory, rate_limit, rls_context
from api.idempotency import body_fingerprint, idempotency_run
from api.privacy import PRIVACY_POLICY_VERSION
from api.schemas import MemoryCreateRequest, MemorySupersedeRequest

router = APIRouter(prefix="/memories", tags=["memories"],
                   dependencies=[Depends(rate_limit("api"))])  # R-2B-34


@router.get("")
def list_memories(user=Depends(rls_context),
                  kind: str | None = Query(default=None),
                  factory: EngineFactory | None = Depends(get_factory)):
    return {"items": repo.list_memory_entries(user.id, kind=kind,
                                              factory=factory)}


@router.get("/recall")
def recall_memories(request: Request,
                    q: str = Query(min_length=1),
                    top_k: int = Query(default=5, ge=1),
                    user=Depends(rls_context),
                    factory: EngineFactory | None = Depends(get_factory)):
    # ⑥-4：同意覆盖当前版本的登录用户才允许触发记忆嵌入；
    # 未同意者只走 BM25（不把内容送外部嵌入服务）。
    embedder = getattr(request.app.state, "embedder", None)
    allow_embeddings = user.consent_version == PRIVACY_POLICY_VERSION
    hits = recall(user.id, q, top_k=top_k, factory=factory,
                  embedder=embedder, allow_embeddings=allow_embeddings)
    return {"items": [{"entry_id": h.entry_id, "kind": h.kind,
                       "content": h.content, "source": h.source,
                       "score": h.score, "confidence": h.confidence,
                       "components": h.components}
                      for h in hits]}


@router.post("", status_code=201)
def create_memory(payload: MemoryCreateRequest, request: Request,
                  user=Depends(rls_context),
                  factory: EngineFactory | None = Depends(get_factory)):
    content = payload.content.strip()
    if not content:
        raise DomainError("记忆内容不能为空白")
    key = payload.idempotency_key or request.headers.get("Idempotency-Key")
    fingerprint = body_fingerprint({"kind": payload.kind,
                                    "content": content})

    def _business() -> dict:
        manager = MemoryManager(factory=factory)
        # 同内容查重（UX 防线）：同用户同 kind 同内容的有效条目已存在
        # 则 409，提示已存在而非静默双写；不同 kind 是不同事实，不互相
        # 拦截。精确匹配语义（大小写/内部空白不折叠）见
        # repository.find_active_memory_by_content 注释。
        existing = repo.find_active_memory_by_content(
            user.id, payload.kind, content, factory=factory)
        if existing is not None:
            raise ConflictError(
                f"相同内容的记忆已存在（entry_id={existing}），"
                "请勿重复保存")
        # ⑥-5/存储 §6.3：近重复（同 kind、token Jaccard ≥ 0.85）不静默双写
        near = manager.find_near_duplicate(user.id, payload.kind, content)
        if near is not None:
            raise ConflictError(
                f"已有相近记忆（entry_id={near['id']}），请勿重复保存")
        entry_id = repo.add_memory_entry(user.id, kind=payload.kind,
                                         content=content, source="user",
                                         confidence=1.0, factory=factory)
        # R-2B-17：写入影响 active_memories（在快照内），共享缓存按用户
        # 失效；跨进程由 5s TTL 兜底（memory/manager.py 模块头注）。
        manager.invalidate_user(user.id)
        # ⑥-5：用户显式保存不受容量限制，但超软上限时响应提示（供前端
        # 提醒整理；不做自动删除/归档）。
        count = manager.active_memory_count(user.id)
        if count > MEMORY_ACTIVE_CAP:
            return {"entry_id": entry_id,
                    "capacity_warning": (
                        f"当前有效记忆 {count} 条，已超过软上限 "
                        f"{MEMORY_ACTIVE_CAP} 条，建议整理")}
        return {"entry_id": entry_id}

    # 幂等命名空间 "memories"（R-M1-01）；同键并发串行（R-M1-02）
    return idempotency_run("memories", user.id, key, fingerprint, _business)


@router.post("/{entry_id}/supersede", status_code=201)
def supersede_memory(entry_id: int, payload: MemorySupersedeRequest,
                     user=Depends(rls_context),
                     factory: EngineFactory | None = Depends(get_factory)):
    """⑥-4 纠错：作废旧记忆并写入新内容（单事务、旧条目留痕）。

    404 = 不存在/他人条目（同文案防枚举）；409 = 已作废（重复纠错）。
    新条目由后续召回懒回填向量。
    """
    content = payload.content.strip()
    if not content:
        raise DomainError("记忆内容不能为空白")
    new_id = repo.supersede_memory(user.id, entry_id, content,
                                   source="user", factory=factory)
    MemoryManager().invalidate_user(user.id)
    return {"entry_id": new_id}


@router.delete("/{entry_id}", status_code=204)
def delete_memory(entry_id: int,
                  user=Depends(rls_context),
                  factory: EngineFactory | None = Depends(get_factory)):
    repo.delete_memory(user.id, entry_id, deleted_by="user", factory=factory)
    # R-2B-17：删除走模块级共享缓存失效，否则 orchestrstrator 实例内的
    # 快照仍含已删记忆（TTL 前用户可感知）。
    MemoryManager().invalidate_user(user.id)


# ---------------------------------------------------------------------------
# ④ 记忆写入 B：候选确认（编排器提取 → 用户确认/拒绝后收口）
# ---------------------------------------------------------------------------


def _candidate_payload(row) -> dict:
    return {"candidate_id": row.id, "session_id": row.session_id,
            "kind": row.kind, "content": row.content,
            "confidence": row.confidence, "created_at": row.created_at}


@router.get("/candidates")
def list_candidates(user=Depends(rls_context),
                    factory: EngineFactory | None = Depends(get_factory)):
    return {"items": [_candidate_payload(r) for r in
                      repo.list_pending_candidates(user.id, factory=factory)]}


@router.post("/candidates/{candidate_id}/accept", status_code=201)
def accept_candidate(candidate_id: int,
                     user=Depends(rls_context),
                     factory: EngineFactory | None = Depends(get_factory)):
    # R-M2-01/R-M2-03：单事务原子收口（行锁→pending 校验→查重/建条目
    # →置 accepted），并发/已决场景在仓储层响亮失败，绝不残留孤儿条目
    entry_id = repo.accept_memory_candidate(user.id, candidate_id,
                                            factory=factory)
    MemoryManager().invalidate_user(user.id)
    return {"entry_id": entry_id}


@router.post("/candidates/{candidate_id}/decline", status_code=204)
def decline_candidate(candidate_id: int,
                      user=Depends(rls_context),
                      factory: EngineFactory | None = Depends(get_factory)):
    repo.decide_memory_candidate(user.id, candidate_id, "declined",
                                 factory=factory)
