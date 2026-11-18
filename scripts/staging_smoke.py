"""staging 全流程冒烟（③.5 出口证据）：经 nginx 同源反代（:8080）走通

healthz → 注册 → 登录 → 档案 → 记忆 → SSE 聊天（真实 MiniMax-M3）
→ 导出。验证 PG 生产引擎 + RLS + 同源反代 + SSE 缓冲关闭 + 真实 LLM。
手动触发，不进 CI。

用法：python scripts/staging_smoke.py [base_url]
"""

from __future__ import annotations

import sys
import uuid

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080"
USER = f"smoke-{uuid.uuid4().hex[:8]}"


def main() -> int:
    fails: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}  {detail}")
        if not ok:
            fails.append(name)

    # 1. healthz 经反代
    r = httpx.get(f"{BASE}/healthz", timeout=10)
    body = r.json()
    check("healthz", r.status_code == 200 and body.get("version") == "1.0.0-rc",
          f"version={body.get('version')}")

    with httpx.Client(base_url=BASE, timeout=30) as c:
        # 2. 注册（含隐私政策同意）
        r = c.post("/api/v1/auth/register", json={
            "username": USER, "password": "smoke-pass-123",
            "consent_version": body["privacy_policy_version"]})
        check("register", r.status_code == 200, f"{r.status_code}")

        # 3. 登录（httpOnly refresh cookie + access token）
        r = c.post("/api/v1/auth/login", json={
            "username": USER, "password": "smoke-pass-123"})
        check("login", r.status_code == 200, f"{r.status_code}")
        tokens = r.json()
        auth = {"Authorization": f"Bearer {tokens['access_token']}"}

        # 4. 档案 upsert（19 必填字段，形状与 tools.profile.Profile 对齐）
        r = c.put("/api/v1/profile", headers=auth, json={
            "profile": {
                "sex": "male", "age": 30, "height_cm": 175,
                "weight_kg": 70.0, "diseases": ["无"], "injuries": ["无"],
                "medications": "无", "pregnancy": False,
                "ed_weight_distress": False, "ed_binge_purge": False,
                "primary_goal": "增肌", "goal_horizon_weeks": 12,
                "environment": "商业健身房", "days_per_week": 3,
                "session_minutes": "30-60",
                "experience": "新手(<6月)", "daily_activity": "轻度活动",
                "dietary_restrictions": [], "eat_out_freq": "几乎自己做饭"}})
        check("profile", r.status_code in (200, 201), f"{r.status_code}")

        # 5. 记忆写入 A（POST /memories）
        r = c.post("/api/v1/memories", headers=auth,
                   json={"kind": "fact", "content": "冒烟测试记忆：左肩旧伤"})
        check("memory_create", r.status_code == 201, f"{r.status_code}")
        r = c.get("/api/v1/memories", headers=auth)
        items = r.json().get("items", []) if r.status_code == 200 else []
        check("memory_list", r.status_code == 200 and len(items) >= 1,
              f"{r.status_code} items={len(items)}")

        # 6. SSE 聊天（真实 LLM 经反代流式）——事件在 data 行 JSON 里
        # （token=增量 / error=失败 / done=收尾），流以 data: [DONE] 结束。
        # 注意 model_dump_json 为紧凑格式（冒号后无空格），按 JSON 解析
        import json
        tokens = 0
        done_reason = None
        error_seen = False
        with c.stream("POST", "/api/v1/chat", headers=auth,
                      json={"text": "用一句话告诉我初学者增肌先练什么"},
                      ) as s:
            status = s.status_code
            for line in s.iter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    continue
                try:
                    ev = json.loads(data)
                except ValueError:
                    continue
                etype = ev.get("type")
                if etype == "token":
                    tokens += 1
                elif etype == "error":
                    error_seen = True
                elif etype == "done":
                    done_reason = ev.get("finish_reason")
        check("chat_sse", status == 200 and tokens >= 1 and done_reason
              and not error_seen,
              f"{status} tokens={tokens} finish={done_reason} "
              f"err={error_seen}")

        # 7. 导出（GDPR 数据可携带）
        r = c.get("/api/v1/export", headers=auth)
        check("export", r.status_code == 200, f"{r.status_code}")

    print(f"\n结果: {7 - len(fails)}/7 通过" + ("，失败: " + ",".join(fails)
                                               if fails else ""))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
