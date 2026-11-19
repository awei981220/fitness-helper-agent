"""④ 记忆写入 B 专项冒烟：真实 LLM 提取记忆候选链路（staging）。

经 nginx 同源反代走通：注册 → 登录 → 档案 → SSE 聊天（陈述个人
事实/偏好，真实 MiniMax-M3）→ GET /memories/candidates（编排器
提取落库的 pending 候选）→ accept 写入正式记忆（source=agent）→
decline 剩余候选 → 校验记忆列表。报告落盘
`docs/staging冒烟/memory-candidates-<时间戳>.json` 与
`docs/staging冒烟/memory-candidates-latest.md`。

行为记录口径：真实模型输出不稳定——候选条数/内容不做硬断言，
只记录观察值；链路硬断言仅限 HTTP 状态与状态机收口（accept 后
候选消失、decline 后 pending 清空、正式记忆 source=agent）。

手动触发，不进 CI。
用法：python scripts/memory_candidate_smoke.py [base_url]
      （默认 http://localhost:8080；TLS 验证传 https://localhost:8443）
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from staging_smoke import sse_chat  # 复用 SSE 事件流结构化记录

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080"
USER = f"smoke-mc-{uuid.uuid4().hex[:8]}"
REPORT_DIR = Path(__file__).resolve().parent.parent / "docs" / "staging冒烟"

CHAT_PROMPT = ("我左肩有旧伤，做推举类动作会不舒服；我偏好晚上八点"
               "以后训练，每周只能练三次。基于这些给我一句建议。")


def main() -> int:
    steps: list[dict] = []

    def record(name: str, ok: bool, elapsed: float, detail: str) -> None:
        steps.append({"step": name, "ok": ok,
                      "elapsed_s": round(elapsed, 2), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}  {elapsed:.1f}s  {detail}")

    verify = BASE.startswith("https")
    r = httpx.get(f"{BASE}/healthz", timeout=10, verify=not verify)
    healthz = r.json()
    record("healthz", r.status_code == 200, 0,
           f"version={healthz.get('version')} "
           f"policy={healthz.get('privacy_policy_version')}")

    chat_observed: dict | None = None
    candidates: list[dict] = []
    accepted_entry: int | None = None
    with httpx.Client(base_url=BASE, timeout=120,
                      verify=not verify) as c:
        t0 = time.perf_counter()
        r = c.post("/api/v1/auth/register", json={
            "username": USER, "password": "smoke-pass-123",
            "consent_version": healthz["privacy_policy_version"]})
        record("register", r.status_code == 200, time.perf_counter() - t0,
               str(r.status_code))

        t0 = time.perf_counter()
        r = c.post("/api/v1/auth/login", json={
            "username": USER, "password": "smoke-pass-123"})
        record("login", r.status_code == 200, time.perf_counter() - t0,
               str(r.status_code))
        auth = {"Authorization": f"Bearer {r.json()['access_token']}"}

        t0 = time.perf_counter()
        r = c.put("/api/v1/profile", headers=auth, json={
            "profile": {
                "sex": "male", "age": 30, "height_cm": 175,
                "weight_kg": 70.0, "diseases": ["无"], "injuries": ["肩颈"],
                "medications": "无", "pregnancy": False,
                "ed_weight_distress": False, "ed_binge_purge": False,
                "primary_goal": "增肌", "goal_horizon_weeks": 12,
                "environment": "商业健身房", "days_per_week": 3,
                "session_minutes": "30-60",
                "experience": "新手(<6月)", "daily_activity": "轻度活动",
                "dietary_restrictions": [], "eat_out_freq": "几乎自己做饭"}})
        record("profile", r.status_code in (200, 201),
               time.perf_counter() - t0, str(r.status_code))

        # 陈述个人事实/偏好的聊天 → 编排器提取候选（真实 LLM，两轮）。
        # 首轮可能落入计划生成（finish=plan）——补一轮自由聊天进入
        # _chat 主链路（提取挂在回答落库后）
        chat_observed = sse_chat(c, auth, CHAT_PROMPT)
        record("chat_sse",
               chat_observed["status"] == 200
               and chat_observed["token_events"] >= 1
               and chat_observed["finish_reason"] is not None
               and not chat_observed["error_events"],
               chat_observed["elapsed_s"],
               f"{chat_observed['status']} "
               f"tokens={chat_observed['token_events']} "
               f"finish={chat_observed['finish_reason']} "
               f"ttft={chat_observed['first_token_s']}s "
               f"err={chat_observed['error_events']}")

        if chat_observed["finish_reason"] != "chat":
            chat_observed = sse_chat(c, auth, CHAT_PROMPT)
            record("chat_sse_round2",
                   chat_observed["status"] == 200
                   and chat_observed["token_events"] >= 1
                   and chat_observed["finish_reason"] is not None
                   and not chat_observed["error_events"],
                   chat_observed["elapsed_s"],
                   f"{chat_observed['status']} "
                   f"tokens={chat_observed['token_events']} "
                   f"finish={chat_observed['finish_reason']} "
                   f"ttft={chat_observed['first_token_s']}s "
                   f"err={chat_observed['error_events']}")

        t0 = time.perf_counter()
        r = c.get("/api/v1/memories/candidates", headers=auth)
        ok = r.status_code == 200
        candidates = r.json().get("items", []) if ok else []
        # 条数/内容只记录不硬断言（真实模型输出不稳定）
        record("candidates_list", ok, time.perf_counter() - t0,
               f"{r.status_code} pending={len(candidates)} "
               f"kinds={[x.get('kind') for x in candidates]}")

        if candidates:
            # accept 第一条：写入正式记忆（source=agent）
            cid = candidates[0]["candidate_id"]
            t0 = time.perf_counter()
            r = c.post(f"/api/v1/memories/candidates/{cid}/accept",
                       headers=auth)
            ok = r.status_code == 201
            accepted_entry = r.json().get("entry_id") if ok else None
            record("candidate_accept", ok, time.perf_counter() - t0,
                   f"{r.status_code} entry_id={accepted_entry}")

            t0 = time.perf_counter()
            r = c.get("/api/v1/memories/candidates", headers=auth)
            rest = r.json().get("items", []) if r.status_code == 200 else []
            record("candidates_after_accept",
                   r.status_code == 200
                   and all(x["candidate_id"] != cid for x in rest),
                   time.perf_counter() - t0,
                   f"{r.status_code} pending={len(rest)}")

            # 正式记忆中存在 source=agent 条目（内容来自候选）
            t0 = time.perf_counter()
            r = c.get("/api/v1/memories", headers=auth)
            items = r.json().get("items", []) if r.status_code == 200 else []
            agent_items = [m for m in items if m.get("source") == "agent"]
            record("agent_memory_visible",
                   r.status_code == 200 and len(agent_items) >= 1,
                   time.perf_counter() - t0,
                   f"{r.status_code} agent_sourced={len(agent_items)}")

            # 幂等口径：重复 accept 同一候选 → 409（状态机响亮失败）
            t0 = time.perf_counter()
            r = c.post(f"/api/v1/memories/candidates/{cid}/accept",
                       headers=auth)
            record("double_accept_conflict", r.status_code == 409,
                   time.perf_counter() - t0, str(r.status_code))

            # decline 剩余候选
            for x in rest:
                t0 = time.perf_counter()
                r = c.post(
                    f"/api/v1/memories/candidates/{x['candidate_id']}/decline",
                    headers=auth)
                record(f"candidate_decline_{x['candidate_id']}",
                       r.status_code == 204, time.perf_counter() - t0,
                       str(r.status_code))

            t0 = time.perf_counter()
            r = c.get("/api/v1/memories/candidates", headers=auth)
            record("candidates_empty_after_decide",
                   r.status_code == 200
                   and r.json().get("items", []) == [],
                   time.perf_counter() - t0,
                   f"{r.status_code} "
                   f"pending={len(r.json().get('items', []))}")
        else:
            # R-M2-09：无候选时整体不宣称 accept 链通过——标注未验证
            record("candidate_flow_exercised", False, 0.0,
                   "真实模型未产出候选——accept/decline 链本次未验证"
                   "（行为记录，链路由确定性测试覆盖）")

    ok_all = all(s["ok"] for s in steps)
    flow = any(s["step"] == "candidate_flow_exercised" and not s["ok"]
               for s in steps)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    report = {"base": BASE, "user": USER, "ok": ok_all,
              "candidate_flow_exercised": not flow,
              "chat_prompt": CHAT_PROMPT,
              "chat_detail": chat_observed,
              "candidates_observed": candidates,
              "accepted_entry_id": accepted_entry,
              "steps": steps,
              "generated_at": ts}
    (REPORT_DIR / f"memory-candidates-{ts}.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    flow_label = ("已验证（真实模型产出候选并完成决选）" if not flow
                  else "未验证（真实模型无候选，accept 链未走通）")
    lines = [f"# ④ 记忆候选冒烟（{ts}）", "",
             f"- 目标：{BASE}", f"- 用户：{USER}",
             f"- 总体：{'PASS' if ok_all else 'FAIL'}",
             f"- 候选链路验证：{flow_label}",
             "", "## 步骤", ""]
    lines += [f"- {'✅' if s['ok'] else '❌'} {s['step']}（{s['elapsed_s']}s）："
              f"{s['detail']}" for s in steps]
    if chat_observed:
        lines += ["", "## 聊天观察", "",
                  f"- prompt：{chat_observed['prompt']}",
                  f"- finish_reason：`{chat_observed['finish_reason']}`",
                  f"- 事件：token×{chat_observed['token_events']}，"
                  f"error={chat_observed['error_events']}",
                  f"- usage：{chat_observed['usage'] and {k: v for k, v in chat_observed['usage'].items() if k in ('prompt_tokens', 'completion_tokens', 'total_tokens')}}",
                  f"- 费用估算：{chat_observed['cost_cny']} 元"]
    if candidates:
        lines += ["", "## 候选观察（真实模型产出，行为记录）", ""]
        lines += [f"- #{x['candidate_id']} [{x['kind']}] "
                  f"{x['content'][:60]}"
                  + ("……" if len(x["content"]) > 60 else "")
                  + f"（置信 {x['confidence']}）"
                  for x in candidates]
    (REPORT_DIR / "memory-candidates-latest.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n报告：docs/staging冒烟/memory-candidates-{ts}.json / "
          f"memory-candidates-latest.md")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
