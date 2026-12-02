"""API 配置（2B/B2-7）：环境变量 → 配置对象。

生产缺失关键项启动即报错（对齐 B1-6 的启动体验约定）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv  # R-2B-28：与 storage/engine 对齐 .env 加载

from api.secrets import SecretConfigError, SecretStore

# R-LLM-14：应用版本单一事实源——FastAPI 元数据与 /healthz
# 均从这里取，避免两处漂移
APP_VERSION = "1.0.0-rc"


@dataclass(frozen=True)
class ApiSettings:
    # G-17：JWT 密钥不存 dataclass 普通字段，经非 dataclass 的
    # SecretStore 持有——asdict 对非 dataclass 字段走 deepcopy，
    # SecretStore.__deepcopy__ 返回自身，asdict/日志路径无 secret 值
    # （R-2D-02：原"只按引用复制"表述已勘误）
    secrets: SecretStore
    access_token_ttl_seconds: int = 15 * 60        # 15 分钟（B2-7 item 1）
    refresh_token_ttl_seconds: int = 30 * 24 * 3600  # 30 天滑动（B2-7 item 1）
    jwt_algorithm: str = "HS256"
    # CORS 白名单（B2-7 item 6）；逗号分隔，默认仅本机开发前端
    cors_origins: tuple[str, ...] = ("http://localhost:5173",)
    cookie_secure: bool = True                       # 生产 https
    # 限流（B2-7 item 6）：窗口秒数与窗口内最大请求数
    rate_limit_window_seconds: int = 60
    rate_limit_max_requests: int = 60
    auth_rate_limit_max_requests: int = 10           # 认证端点更严
    csrf_cookie_name: str = "csrf_token"
    refresh_cookie_name: str = "refresh_token"
    # R-2B-03：找回密码开发通道——仅在显式开启时把重置令牌随响应返回
    # （MVP 无邮件/短信网关）；生产绝不回传，走网关投递
    password_reset_dev_channel: bool = False
    # ④ 记忆写入 B：对话后由 LLM 提取记忆候选（每轮多一次 LLM 调用）。
    # 默认关闭——存量测试按轮次精确推入 ScriptedLLM 响应，开关关闭时
    # 提取链路完全不触发；staging/生产经环境变量显式开启
    memory_candidate_extraction: bool = False
    # ⑥-4：嵌入配置（key 不入 settings，create_app 从环境读取）。
    # 向量路默认关闭（EMBEDDING_ENABLED=0 = 纯 BM25）；显式开启才构造
    # 嵌入器。EMBEDDING_REQUIRED=1 时缺配置/未开启启动即失败（生产
    # fail-closed），避免"以为开了向量路实际静默降级"。
    embedding_enabled: bool = False
    embedding_required: bool = False
    embedding_base_url: str | None = None
    embedding_model: str = "embo-01"
    embedding_dim: int = 1536
    embedding_timeout_seconds: float = 3.0
    embedding_group_id: str | None = None
    # ⑥-4：外置知识目录（版权书籍/内部资料，逗号分隔）
    knowledge_extra_dirs: tuple[str, ...] = ()
    # ⑥-6d：RAG_* 配置（R-⑥4-04）；默认值与知识文档 §10 一致
    rag_top_k: int = 4
    rag_min_bm25: float = 1.0
    rag_min_cosine: float = 0.30
    rag_warmup: bool = False
    rag_readers: tuple[str, ...] = ("markdown",)
    rag_chunker: str = "auto"
    rag_store: str = "memory"
    rag_index_dir: str | None = None


def load_settings() -> ApiSettings:
    # R-2B-28：先加载 .env（不覆盖已导出变量），保证仅配置 .env 时
    # JWT_SECRETS / JWT_SECRET / APP_ENV / PASSWORD_RESET_DEV_CHANNEL
    # 一致生效
    load_dotenv()
    env = os.getenv("APP_ENV", "").strip().lower()
    if not os.getenv("JWT_SECRETS") and not os.getenv("JWT_SECRET"):
        # R-2B-15：fail-closed——仅显式声明 development/test 才允许开发
        # 缺省密钥；其余（含 APP_ENV 未设置的部署）一律启动失败，
        # 防"忘配 APP_ENV=production"落入已知密钥
        if env in ("development", "dev", "test", "ci"):
            store = SecretStore.single("dev-only-insecure-secret-change-me")
        else:
            raise RuntimeError(
                "启动失败，缺少必需配置：JWT_SECRETS 或 JWT_SECRET"
                f"（当前 APP_ENV={env or '未设置'}；"
                "开发环境请显式设置 APP_ENV=development）")
    else:
        # G-15：配置非法（坏 JSON/kid 重复/多 active/缺字段）启动即
        # 报错，消息只含 kid 与结构信息，不含 secret
        try:
            store = SecretStore.from_env()
        except SecretConfigError as e:
            raise RuntimeError(f"启动失败，JWT 密钥配置非法：{e}") from e
    origins = tuple(o.strip() for o in os.getenv(
        "CORS_ORIGINS", "http://localhost:5173").split(",") if o.strip())
    extra_dirs = tuple(
        item.strip() for item in os.getenv(
            "KNOWLEDGE_EXTRA_DIRS", "").split(",") if item.strip())
    rag_readers = tuple(
        item.strip() for item in os.getenv(
            "RAG_READERS", "markdown").split(",") if item.strip())
    return ApiSettings(
        secrets=store,
        cors_origins=origins or ("http://localhost:5173",),
        cookie_secure=env == "production",
        password_reset_dev_channel=_env_flag(
            "PASSWORD_RESET_DEV_CHANNEL"),
        memory_candidate_extraction=_env_flag(
            "MEMORY_CANDIDATE_EXTRACTION"),
        embedding_enabled=_env_flag("EMBEDDING_ENABLED"),
        embedding_required=_env_flag("EMBEDDING_REQUIRED"),
        embedding_base_url=(
            os.getenv("EMBEDDING_BASE_URL")
            or os.getenv("AGENT_BASE_URL") or "").strip() or None,
        embedding_model=os.getenv("EMBEDDING_MODEL", "embo-01").strip()
        or "embo-01",
        embedding_dim=int(os.getenv("EMBEDDING_DIM", "1536")),
        embedding_timeout_seconds=float(
            os.getenv("EMBEDDING_TIMEOUT_SECONDS", "3")),
        embedding_group_id=(
            os.getenv("EMBEDDING_GROUP_ID") or "").strip() or None,
        knowledge_extra_dirs=extra_dirs,
        rag_top_k=int(os.getenv("RAG_TOP_K", "4")),
        rag_min_bm25=float(os.getenv("RAG_MIN_BM25", "1.0")),
        rag_min_cosine=float(os.getenv("RAG_MIN_COSINE", "0.30")),
        rag_warmup=_env_flag("RAG_WARMUP"),
        rag_readers=rag_readers or ("markdown",),
        rag_chunker=os.getenv("RAG_CHUNKER", "auto").strip() or "auto",
        rag_store=os.getenv("RAG_STORE", "memory").strip() or "memory",
        rag_index_dir=(
            os.getenv("KNOWLEDGE_INDEX_DIR") or "").strip() or None,
    )


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")
