"""开发服务器入口（路线图 ② 批：前端 SPA 本地联调专用，禁止生产使用）。

- 注入 DevLLM（LLMPort 实现，Z1 联调前的离线兜底增强版）：
  按 system 提示词区分"计划文案生成"与"问答"，返回不含任何未授权
  数字的模板文案——输出校验的数字纪律天然通过（文本零数字）；
- 缺省 DATABASE_URL=sqlite:///data/dev.db；JWT 用开发固定密钥
  （dev-only，绝不进生产）；cookie_secure=False（本地 http）；
- CORS 白名单默认含 http://localhost:5173（api.config 缺省值）。

启动：
    python scripts/dev_server.py            # 默认 127.0.0.1:8000
    python scripts/dev_server.py --port 9000
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# 项目根目录入路径（scripts/ 下运行）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("DATABASE_URL", "sqlite:///data/dev.db")
os.environ.setdefault("APP_ENV", "development")

# R-FE-09/12：开发服务器硬 fail——生产环境启动直接退出，避免固定开发
# 密钥 / 非 secure Cookie 绕开 config fail-closed 进入生产。
# 大小写不敏感（Production/PRODUCTION 同样拦截）。
if os.environ.get("APP_ENV", "").strip().lower() == "production":
    sys.exit("拒绝启动：scripts/dev_server.py 仅允许开发环境"
             "（APP_ENV 不得为 production；生产请走 api.main 正式入口"
             " + 密钥托管）。")


class DevLLM:
    """开发用假模型：可无限应答（区别于测试用 ScriptedLLM 的有耗尽
    响亮失败），文案不含数字，guard 校验恒过。"""

    async def complete(self, system: str, messages: list[dict],
                       *, context: dict | None = None) -> str:
        context = context or {}
        plan = context.get("plan")
        if ("计划文案" in system and isinstance(plan, dict)
                and plan.get("weeks")):
            weeks = plan["weeks"]
            return (f"已为你生成 {len(weeks)} 周渐进训练计划"
                    "（覆盖力量与有氧，含热身与放松安排）。请按计划打卡，"
                    "疲劳或不适时降低强度；本建议非医疗意见。")
        memory = context.get("memory") or []
        if memory:
            return ("结合你的长期记忆，我建议保持当前节奏：优先动作质量，"
                    "再谈负荷递进。若想细化安排，告诉我最近的打卡与体重"
                    "变化即可。")
        return ("收到。基于你的档案，建议以稳定习惯为先：按计划训练、"
                "记录体重趋势、保证睡眠与蛋白质摄入。还有什么想细聊的？")


def main() -> None:
    parser = argparse.ArgumentParser(description="健身助手开发服务器")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    import uvicorn

    from api.main import create_app
    from api.secrets import SecretStore
    from api.config import ApiSettings
    from storage.engine import init_db

    init_db()
    origins = tuple(
        o.strip() for o in os.environ.get(
            "CORS_ORIGINS",
            "http://localhost:5173,http://localhost:7100").split(",")
        if o.strip())
    settings = ApiSettings(
        secrets=SecretStore.single("dev-only-secret-do-not-use-in-prod"),
        cookie_secure=False,
        cors_origins=origins,
    )
    app = create_app(settings=settings, llm=DevLLM())
    print(f"开发服务器 http://{args.host}:{args.port} "
          f"(数据库 {os.environ['DATABASE_URL']})")
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
