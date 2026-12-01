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

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from agent.llm import LLMPort, build_llm_from_env
from knowledge.retriever import KnowledgeRetriever
from storage.engine import EngineFactory

from api.config import APP_VERSION, ApiSettings, load_settings
from api.deps import configure_limiters
from api.errors import register_exception_handlers
from api.privacy import (
    AI_DATA_FLOW_CLAUSE, MESSAGE_RETENTION_CLAUSE, PRIVACY_POLICY_VERSION,
)
from api.routes import account, auth, body, chat, checkins, diet, export
from api.routes import memories, plans, profile, trends

_ALL_ROUTERS = (auth.router, profile.router, plans.router, checkins.router,
                body.router, diet.router, chat.router, trends.router,
                memories.router, export.router, account.router)


def create_app(settings: ApiSettings | None = None,
               factory: EngineFactory | None = None,
               llm: LLMPort | None = None,
               retriever: KnowledgeRetriever | None = None) -> FastAPI:
    """组装应用；settings/factory/llm/retriever 均可注入以便测试与联调。"""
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
    # ⑥-3：知识检索门面（惰性建索引；测试可注入 Fake）
    app.state.retriever = retriever or KnowledgeRetriever()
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
                    "ai_data_flow": AI_DATA_FLOW_CLAUSE}}

    return app
