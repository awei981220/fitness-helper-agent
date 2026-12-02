"""FastAPI 应用组装（2B/B2-7）：CORS 白名单、异常映射、限流器、路由挂载。

- 生产缺失 JWT_SECRETS / JWT_SECRET（两者皆无）启动即报错
  （api.config.load_settings；JWT_SECRETS 优先，JWT_SECRET 兼容
  回退为 kid=k1 单密钥，G-04/G-15）；
- LLM 装配（③.5）：未注入时 build_llm_from_env——AGENT_API_KEY
  存在则 OpenAI 兼容真实适配器，缺省 ScriptedLLM 离线兜底（Z1）；
  联调/测试仍经 create_app(llm=...) 显式注入；
- 引擎工厂经 create_app(factory=...) 注入；缺省走默认工厂，
  测试用临时 SQLite 库实现进程内隔离。
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from agent.llm import LLMPort, build_llm_from_env
from knowledge.retriever import KnowledgeRetriever
from rag.embedders.minimax import MiniMaxEmbedder
from storage.engine import EngineFactory

logger = logging.getLogger(__name__)

from api.config import APP_VERSION, ApiSettings, load_settings
from api.deps import configure_limiters
from api.errors import register_exception_handlers
from api.privacy import (
    AI_DATA_FLOW_CLAUSE, EMBEDDING_CLAUSE, MESSAGE_RETENTION_CLAUSE,
    PRIVACY_POLICY_VERSION,
)
from api.routes import account, auth, body, chat, checkins, diet, export
from api.routes import memories, plans, profile, trends

_ALL_ROUTERS = (auth.router, profile.router, plans.router, checkins.router,
                body.router, diet.router, chat.router, trends.router,
                memories.router, export.router, account.router)


def create_app(settings: ApiSettings | None = None,
               factory: EngineFactory | None = None,
               llm: LLMPort | None = None,
               retriever: KnowledgeRetriever | None = None,
               embedder=None) -> FastAPI:
    """组装应用；settings/factory/llm/retriever/embedder 均可注入以便测试与联调。"""
    settings = settings or load_settings()

    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        yield
        # R-LLM-07：关闭 llm 持有的 httpx 连接池（真实适配器）
        closer = getattr(getattr(app.state, "llm", None), "aclose", None)
        if closer is not None:
            await closer()

    app = FastAPI(title="Fitness Helper API", version=APP_VERSION,
                  lifespan=_lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),   # 白名单，不用 "*"
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Session-Id"],   # R-2B-37：SPA 需读取会话头
    )
    register_exception_handlers(app)
    configure_limiters(settings)
    app.state.settings = settings
    app.state.factory = factory
    # ③.5：未注入 llm 时按环境变量装配——AGENT_API_KEY 存在 →
    # OpenAI 兼容真实适配器；缺省 ScriptedLLM 离线兜底（Z1）
    app.state.llm = llm or build_llm_from_env()
    # ⑥-4/R-⑥4-01：向量路默认关闭（EMBEDDING_ENABLED=0 → 纯 BM25）。
    # 显式开启后才构造嵌入器；开启但缺配置时记 error 并关闭；若
    # EMBEDDING_REQUIRED=1 则启动失败（生产 fail-closed）。
    if embedder is None and settings.embedding_enabled:
        api_key = (os.getenv("EMBEDDING_API_KEY")
                   or os.getenv("AGENT_API_KEY") or "").strip()
        if settings.embedding_base_url and api_key:
            embedder = MiniMaxEmbedder(
                base_url=settings.embedding_base_url,
                api_key=api_key,
                model=settings.embedding_model,
                dim=settings.embedding_dim,
                group_id=settings.embedding_group_id,
                timeout=settings.embedding_timeout_seconds)
        else:
            message = ("EMBEDDING_ENABLED=1 但缺少 EMBEDDING_BASE_URL/API_KEY，"
                       "向量路关闭（记忆与知识均走纯 BM25）")
            if settings.embedding_required:
                raise RuntimeError("启动失败：" + message)
            logger.error(message)
    elif embedder is None and settings.embedding_required:
        raise RuntimeError(
            "启动失败：EMBEDDING_REQUIRED=1 但 EMBEDDING_ENABLED=0 或未注入"
            "嵌入器，向量路不可用")
    app.state.embedder = embedder
    # ⑥-3/⑥-4：知识检索门面（惰性建索引；测试可注入 Fake）
    app.state.retriever = retriever or KnowledgeRetriever(
        extra_dirs=list(settings.knowledge_extra_dirs),
        index_dir=settings.rag_index_dir,
        space=(getattr(embedder, "space", f"text:{settings.embedding_model}")
               if embedder else "text:none"),
        embedder=embedder,
        top_k=settings.rag_top_k,
        min_bm25=settings.rag_min_bm25,
        min_cosine=settings.rag_min_cosine,
        warmup=settings.rag_warmup,
        readers=settings.rag_readers,
        chunker=settings.rag_chunker,
        store=settings.rag_store)
    # ⑥-4/R-⑥4-03：外置语料目录缺失/为空时启动告警，按仓库内语料继续
    for raw_dir in settings.knowledge_extra_dirs:
        extra = Path(raw_dir)
        if not extra.is_dir():
            logger.warning("KNOWLEDGE_EXTRA_DIRS 目录不存在，已忽略：%s", extra)
        elif not any(extra.rglob("*.md")):
            logger.warning("KNOWLEDGE_EXTRA_DIRS 目录为空（无 .md）：%s", extra)
    for router in _ALL_ROUTERS:
        app.include_router(router, prefix="/api/v1")

    @app.get("/healthz")
    async def healthz() -> dict:
        # R-FE-08：政策版本随健康检查下发，前后端单一事实源
        # （api.privacy.PRIVACY_POLICY_VERSION），前端不再硬编码
        # R-35-01：条款全文一并在 healthz 下发（公开信息），注册页在
        # 勾选同意前即可阅读外部 AI 处理条款，无需先注册登录
        # R-LLM-14：version 取 config.APP_VERSION 单一事实源
        return {"status": "ok", "version": APP_VERSION,
                "privacy_policy_version": PRIVACY_POLICY_VERSION,
                "privacy_clauses": {
                    "message_retention": MESSAGE_RETENTION_CLAUSE,
                    "ai_data_flow": AI_DATA_FLOW_CLAUSE,
                    "embedding": EMBEDDING_CLAUSE}}

    return app
