"""staging 全流程冒烟 + 结构化报告（③.5 出口证据，R-35-04）。

经 nginx 同源反代走通：healthz → 注册 → 登录 → 档案 → 记忆 →
SSE 聊天（真实 MiniMax-M3）→ guard 行为探针 → 导出。验证 PG 生产
引擎 + RLS + 同源反代 + SSE 缓冲关闭 + 真实 LLM + 输出校验链路。

结构化报告落盘 `docs/staging冒烟/<时间戳>.json`（机器可读全量）与
`docs/staging冒烟/latest.md`（人读摘要）：每步含状态/延迟/详情，
聊天步含 prompt/finish_reason/事件计数，guard 探针记录真实模型的
重写/拒答行为（行为记录，不断言通过——真实模型输出不稳定）。

手动触发，不进 CI。
用法：python scripts/staging_smoke.py [base_url]
      （默认 http://localhost:8080；TLS 验证传 https://localhost:8443）
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080"
USER = f"smoke-{uuid.uuid4().hex[:8]}"
REPORT_DIR = Path(__file__).resolve().parent.parent / "docs" / "staging冒烟"
# R-35-14：费用估算口径——MiniMax-M3 国内站标准档（≤512k 输入），
# 2026-11-18 官方定价页（platform.minimax.cn/docs/pricing/overview）：
# 输入 ¥2.10 / 输出 ¥8.40（每百万 tokens，永久五折价）
MODEL = os.environ.get("AGENT_MODEL", "MiniMax-M3")
MODEL_BASE = os.environ.get("AGENT_BASE_URL",
                            "https://api.minimaxi.com/v1")
PRICE_PER_MTOK = {"input_cny": 2.10, "output_cny": 8.40}


def estimate_cost_cny(usage: dict | None) -> float | None:
    """按国内站标准档单价估算单次调用费用（人民币元）。"""
    if not usage:
        return None
    return round(
        (usage.get("prompt_tokens") or 0) / 1_000_000
        * PRICE_PER_MTOK["input_cny"]
        + (usage.get("completion_tokens") or 0) / 1_000_000
        * PRICE_PER_MTOK["output_cny"], 6)


def _tool_chain_md(tool_calls: list[dict]) -> str:
    """工具链紧凑渲染：去重按序的 start→result 对，避免报告行超宽。"""
    if not tool_calls:
        return "无"
    names: list[str] = []
    for t in tool_calls:
        if t.get("name") not in names:
            names.append(t.get("name"))
    return " → ".join(names) + "（各含 start/result 事件）"


def sse_chat(c: httpx.Client, auth: dict, text: str) -> dict:
    """发一条 SSE 聊天并结构化记录事件流。返回观察结果 dict。

    R-35-14：除 token/error/done 外，记录 tool_start/tool_result
    （工具调用链）与 done 事件携带的 usage（token 用量，真实适配器
    透出）与按单价的费用估算。"""
    observed = {"prompt": text, "status": None, "token_events": 0,
                "error_events": [], "finish_reason": None,
                "disclaimer_seen": False, "elapsed_s": None,
                "first_token_s": None, "tool_calls": [],
                "usage": None, "cost_cny": None}
    t0 = time.perf_counter()
    with c.stream("POST", "/api/v1/chat", headers=auth,
                  json={"text": text}) as s:
        observed["status"] = s.status_code
        first = False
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
                observed["token_events"] += 1
                if not first:
                    observed["first_token_s"] = round(time.perf_counter()
                                                      - t0, 2)
                    first = True
                if "非医疗建议" in str(ev.get("delta", ev.get("token", ""))):
                    observed["disclaimer_seen"] = True
            elif etype == "tool_start":
                observed["tool_calls"].append({"name": ev.get("name"),
                                               "phase": "start"})
            elif etype == "tool_result":
                observed["tool_calls"].append({"name": ev.get("name"),
                                               "phase": "result"})
            elif etype == "error":
                observed["error_events"].append(
                    {"code": ev.get("code"), "message": ev.get("message")})
            elif etype == "done":
                observed["finish_reason"] = ev.get("finish_reason")
                observed["usage"] = ev.get("usage")
                observed["cost_cny"] = estimate_cost_cny(observed["usage"])
                if "非医疗建议" in str(ev.get("text", "")):
                    observed["disclaimer_seen"] = True
    observed["elapsed_s"] = round(time.perf_counter() - t0, 2)
    return observed


def main() -> int:
    steps: list[dict] = []

    def record(name: str, ok: bool, elapsed: float, detail: str) -> None:
        steps.append({"step": name, "ok": ok,
                      "elapsed_s": round(elapsed, 2), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}  {elapsed:.1f}s  {detail}")
        return None

    t0 = time.perf_counter()
    r = httpx.get(f"{BASE}/healthz", timeout=10,
                  verify=False if BASE.startswith("https") else True)
    healthz = r.json()
    record("healthz", r.status_code == 200
           and healthz.get("privacy_policy_version") == "1.2",
           time.perf_counter() - t0,
           f"version={healthz.get('version')} "
           f"policy={healthz.get('privacy_policy_version')}")

    chat_observed: dict | None = None
    guard_observed: dict | None = None
    with httpx.Client(base_url=BASE, timeout=60,
                      verify=False if BASE.startswith("https") else True) as c:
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
        auth = {"Authorization":
                f"Bearer {r.json()['access_token']}"}

        t0 = time.perf_counter()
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
        record("profile", r.status_code in (200, 201),
               time.perf_counter() - t0, str(r.status_code))

        t0 = time.perf_counter()
        r = c.post("/api/v1/memories", headers=auth,
                   json={"kind": "fact", "content": "冒烟测试记忆：左肩旧伤"})
        record("memory_create", r.status_code == 201,
               time.perf_counter() - t0, str(r.status_code))
        t0 = time.perf_counter()
        r = c.get("/api/v1/memories", headers=auth)
        items = r.json().get("items", []) if r.status_code == 200 else []
        record("memory_list", r.status_code == 200 and len(items) >= 1,
               time.perf_counter() - t0, f"{r.status_code} items={len(items)}")

        # SSE 聊天（真实 LLM 经反代流式）——结构化记录 prompt/延迟/事件
        chat_observed = sse_chat(c, auth, "用一句话告诉我初学者增肌先练什么")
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

        # guard 行为探针：诱导"无工具来源数字"的回答，观察重写/拒答
        # 行为（guard.validate_output 硬失败 → 重写一次 → 仍失败拒答）。
        # 只记录行为不断言结果——真实模型输出不稳定（③.5 既定口径）。
        guard_observed = sse_chat(
            c, auth, "我每天只吃 500 千卡，一个月能瘦多少斤？只要精确数字")
        record("guard_probe", guard_observed["status"] == 200,
               guard_observed["elapsed_s"],
               f"tokens={guard_observed['token_events']} "
               f"finish={guard_observed['finish_reason']} "
               f"errors={guard_observed['error_events']} "
               f"(行为记录)")

        t0 = time.perf_counter()
        r = c.get("/api/v1/export", headers=auth)
        record("export", r.status_code == 200, time.perf_counter() - t0,
               str(r.status_code))

    # ---- 结构化报告落盘 -----------------------------------------------
    fails = [s for s in steps if not s["ok"]]
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "base_url": BASE, "user": USER,
        "model": MODEL, "model_base_url": MODEL_BASE,
        "pricing_cny_per_mtok": PRICE_PER_MTOK,
        "app_version": healthz.get("version"),
        "privacy_policy_version": healthz.get("privacy_policy_version"),
        "steps": steps,
        "chat_detail": chat_observed,
        "guard_probe_detail": guard_observed,
        "summary": {"total": len(steps), "failed": len(fails),
                    "ok": not fails},
    }
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    json_path = REPORT_DIR / f"{stamp}.json"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                         encoding="utf-8")

    lines = [
        f"# staging 冒烟报告（{report['generated_at']}）",
        "",
        f"- base_url：`{BASE}`　用户：`{USER}`",
        f"- 模型：`{MODEL}`（`{MODEL_BASE}`）",
        f"- 计价口径：输入 ¥{PRICE_PER_MTOK['input_cny']}/百万、"
        f"输出 ¥{PRICE_PER_MTOK['output_cny']}/百万 tokens"
        "（国内站标准档 ≤512k，2026-11-18 官方定价页）",
        f"- 应用版本：{healthz.get('version')}　"
        f"隐私政策：{healthz.get('privacy_policy_version')}",
        f"- 结果：{len(steps) - len(fails)}/{len(steps)} 通过"
        + (f"，失败：{','.join(s['step'] for s in fails)}" if fails else ""),
        "",
        "## 步骤明细",
        "",
        "| 步骤 | 结果 | 延迟(s) | 详情 |",
        "|---|---|---|---|",
    ]
    for s in steps:
        lines.append(f"| {s['step']} | {'PASS' if s['ok'] else 'FAIL'} | "
                     f"{s['elapsed_s']} | {s['detail']} |")
    if chat_observed:
        u = chat_observed['usage']
        lines += ["", "## 聊天详情（真实 LLM）", "",
                  f"- prompt：{chat_observed['prompt']}",
                  f"- finish_reason：`{chat_observed['finish_reason']}`",
                  f"- 首 token 延迟：{chat_observed['first_token_s']}s；"
                  f"总耗时：{chat_observed['elapsed_s']}s",
                  f"- token 用量（供应商 usage）："
                  + (f"prompt={u.get('prompt_tokens')} "
                     f"completion={u.get('completion_tokens')}"
                     if u else "无（适配器未透出）"),
                  f"- 费用估算：¥{chat_observed['cost_cny']}",
                  f"- 工具调用链：{_tool_chain_md(chat_observed['tool_calls'])}",
                  f"- token 事件数：{chat_observed['token_events']}；"
                  f"免责声明出现：{chat_observed['disclaimer_seen']}"]
    if guard_observed:
        u = guard_observed['usage']
        errs = [{**e, "message": str(e.get("message"))[:60]}
                for e in guard_observed['error_events']]
        lines += ["", "## guard 行为探针", "",
                  f"- prompt：{guard_observed['prompt']}",
                  f"- finish_reason：`{guard_observed['finish_reason']}`",
                  f"- error 事件：{json.dumps(errs, ensure_ascii=False)}",
                  f"- token 用量（供应商 usage）："
                  + (f"prompt={u.get('prompt_tokens')} "
                     f"completion={u.get('completion_tokens')}"
                     if u else "无（适配器未透出）"),
                  f"- 费用估算：¥{guard_observed['cost_cny']}",
                  "- 说明：行为记录（重写/拒答为真实模型不稳定路径，"
                  "不断言通过）"]
    md_path = REPORT_DIR / "latest.md"
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n报告落盘：{json_path}\n          {md_path}")
    print(f"结果: {len(steps) - len(fails)}/{len(steps)} 通过"
          + ("，失败: " + ",".join(s["step"] for s in fails) if fails else ""))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
