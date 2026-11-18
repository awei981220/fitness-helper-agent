"""FastAPI 应用组装（2B/B2-7）：CORS 白名单、异常映射、限流器、路由挂载。

- 生产缺失 JWT_SECRETS / JWT_SECRET（两者皆无）启动即报错
  （api.config.load_settings；JWT_SECRETS 优先，JWT_SECRET 兼容
  回退为 kid=k1 单密钥，G-04/G-15）；
- LLM 默认注入 ScriptedLLM 离线兜底（Z1：真实客户端留联调批），
  联调时经 create_app(llm=...) 注入真实 LLMPort 实现；
- 引擎工厂经 create_app(factory=...) 注入；缺省走默认工厂，
  测试用临时 SQLite 库实现进程内隔离。
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from agent.llm import LLMPort, ScriptedLLM
from storage.engine import EngineFactory

from api.config import ApiSettings, load_settings
from api.deps import configure_limiters
from api.errors import register_exception_handlers
from api.privacy import PRIVACY_POLICY_VERSION
from api.routes import account, auth, body, chat, checkins, diet, export
from api.routes import memories, plans, profile, trends

_ALL_ROUTERS = (auth.router, profile.router, plans.router, checkins.router,
                body.router, diet.router, chat.router, trends.router,
                memories.router, export.router, account.router)


def create_app(settings: ApiSettings | None = None,
               factory: EngineFactory | None = None,
               llm: LLMPort | None = None) -> FastAPI:
    """组装应用；settings/factory/llm 均可注入以便测试与联调。"""
    settings = settings or load_settings()
    app = FastAPI(title="Fitness Helper API", version="0.6.0")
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
    app.state.llm = llm or ScriptedLLM()           # 离线兜底（Z1）
    for router in _ALL_ROUTERS:
        app.include_router(router, prefix="/api/v1")

    @app.get("/healthz")
    async def healthz() -> dict:
        # R-FE-08：政策版本随健康检查下发，前后端单一事实源
        # （api.privacy.PRIVACY_POLICY_VERSION），前端不再硬编码
        return {"status": "ok", "version": "0.6.0",
                "privacy_policy_version": PRIVACY_POLICY_VERSION}

    return app
