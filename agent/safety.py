"""健康红线评估编排（2B/B2-3 item 3 + 2A 残留 R-2A-04）。

- assess_and_record：validate_profile → check_safety_redline →
  体重趋势判据（R-2A-04）→ 落库 safety_assessments；
- assert_can_generate_plan：生成计划前硬查询（B2-3 item 3）——
  无评估 / blocked / 档案版本过期，一律拒绝生成。
"""

from __future__ import annotations

from datetime import date

from storage import repository as repo
from storage.engine import EngineFactory
from tools.profile import (
    Profile, check_safety_redline, validate_profile,
)

# R-2A-04 体重趋势判据（Z5）：近 14 天体重降幅阈值（占总体重 %）。
# 参考 ISSN/ACSM 安全减重速率 0.5-1% 体重/周——14 天降 3% 约合
# 1.5%/周，已达上限 1.5 倍 → blocked；1.5%-3% → caution 提示。
TREND_WINDOW_DAYS = 14
TREND_MIN_SPAN_DAYS = 7
TREND_BLOCK_PCT = 3.0
TREND_CAUTION_PCT = 1.5


class SafetyGateError(Exception):
    """生成计划前的红线硬门禁拒绝（编排层据此输出就医引导/重筛引导）。"""


def weight_trend_pct(user_id: int, today: date | None = None,
                     factory: EngineFactory | None = None) -> float | None:
    """近 TREND_WINDOW_DAYS 天体重降幅（%，正数 = 下降）；数据不足返回 None。

    取窗口内最早与最新两条体重记录，跨度须 ≥ TREND_MIN_SPAN_DAYS
    （同日两记录不构成趋势）；体重上升返回 0.0（不判降幅）。
    """
    today = today or date.today()
    window_start = date.fromordinal(today.toordinal() - TREND_WINDOW_DAYS)
    records = [r for r in repo.list_body_records(user_id, order="asc",
                                                 factory=factory)
               if r["date"] >= window_start]
    if len(records) < 2:
        return None
    span = (records[-1]["date"] - records[0]["date"]).days
    if span < TREND_MIN_SPAN_DAYS:
        return None
    old, new = records[0]["weight_kg"], records[-1]["weight_kg"]
    if new >= old:
        return 0.0
    return (old - new) / old * 100.0


def assess_and_record(user_id: int, profile: Profile,
                      source: str = "agent",
                      factory: EngineFactory | None = None) -> dict:
    """完整评估并落库（B2-3 item 3 + R-2A-04）。

    返回 {"blocked", "reasons", "cautions", "advice"}；档案形状错误
    （validate_profile 非空）按 blocked 处理（不得带病生成）。
    """
    shape_errors = validate_profile(profile)
    red = check_safety_redline(profile)
    reasons = list(red["reasons"])
    cautions = list(red["cautions"])
    if shape_errors:
        reasons.extend(f"档案校验未通过：{e}" for e in shape_errors)

    trend = weight_trend_pct(user_id, factory=factory)
    if trend is not None and profile.primary_goal == "减脂":
        if trend >= TREND_BLOCK_PCT:
            reasons.append(
                f"近 {TREND_WINDOW_DAYS} 天体重下降 {trend:.1f}%"
                f"（≥ {TREND_BLOCK_PCT}% 红线），降幅过快，"
                "建议先就医或咨询注册临床营养师")
        elif trend >= TREND_CAUTION_PCT:
            cautions.append(
                f"近 {TREND_WINDOW_DAYS} 天体重下降 {trend:.1f}%，"
                "接近安全速率上限，计划中须安排饮食缓冲与监控")

    blocked = bool(reasons) or red["blocked"]
    advice = red["advice"] if blocked else "健康筛查通过。"
    # R-2B-05：评估绑定"当前档案行 revision"（非载荷契约常量），
    # 档案任何变更都会使 revision +1 → 旧评估自动失效
    revision = repo.get_current_profile_revision(user_id, factory=factory)
    repo.record_safety_assessment(
        user_id, blocked=blocked, reasons=reasons,
        profile_version=revision if revision is not None else 0,
        source=source, factory=factory)
    return {"blocked": blocked, "reasons": reasons, "cautions": cautions,
            "advice": advice}


def assert_can_generate_plan(user_id: int, current_profile_revision: int,
                             factory: EngineFactory | None = None) -> None:
    """生成计划前硬查询（B2-3 item 3）：最近一条评估必须存在、未阻塞、
    且评估时档案 revision 与当前档案行 revision 一致（R-2B-05：档案
    变更后旧评估失效，须重新评估）。"""
    latest = repo.get_latest_safety_assessment(user_id, factory=factory)
    if latest is None:
        raise SafetyGateError("无红线评估记录，须先完成健康筛查")
    if latest["blocked"]:
        raise SafetyGateError(
            "健康红线未通过：" + "；".join(latest["reasons"]))
    if latest["profile_version"] != current_profile_revision:
        raise SafetyGateError(
            f"档案已变更（评估时 revision v{latest['profile_version']}，"
            f"当前 v{current_profile_revision}），须重新评估后再生成计划")
