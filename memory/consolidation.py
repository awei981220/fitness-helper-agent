"""memory/consolidation.py —— 情景记忆巩固（存储文档 v1.1 §6.5，⑥-5）。

- `trend_digest`：最近 N 天的体重/打卡/训练/计划周次摘要，与周报共用
  同一计算函数（对话侧注入 `context["trends"]`，数字同时进入守卫 allowed）；
- `weekly_report_text`：确定性模板生成周报文案（不调用 LLM，Z2）；
- `consolidate_memories`：按 ISO 周写 `memory_entries(kind="fact",
  source="tools", confidence=1.0)`；`dedupe_key = weekly:<ISO 周>` 部分
  唯一索引幂等，重复执行不新增、不改写历史周报；数据不足（无体重且无
  打卡）不生成；单用户失败隔离，不影响其他用户。

本模块不读环境变量、不依赖编排层，便于单测与维护任务复用。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from storage import repository as repo
from storage.errors import ConflictError

logger = logging.getLogger(__name__)

DEFAULT_WEEKS_BACKFILL = 4


def _validate_days(days: int) -> int:
    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        raise ValueError(f"days 必须是正整数，实际: {days!r}")
    return days


def _coerce_today(value: date | datetime | None) -> date:
    if value is None:
        return date.today()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raise ValueError(f"today 必须是 date/datetime，实际: {value!r}")


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _weight_average(user_id: int, start: date, end: date, *,
                    factory=None) -> float | None:
    rows = repo.list_body_records(user_id, order="asc", since=start,
                                  until=end, factory=factory)
    weights = [float(row["weight_kg"]) for row in rows
               if row.get("weight_kg") is not None]
    return _mean(weights)


def trend_digest(user_id: int, days: int = 7, *,
                 today: date | datetime | None = None,
                 factory=None) -> dict:
    """最近 `days` 天的趋势摘要（含与上一等长周期的体重对比）。

    返回键：`days` / `avg_weight` / `delta_weight` / `delta_pct` /
    `checkin_rate` / `checkin_days` / `workouts` / `plan_week`。
    无数据时数值为 None（打卡计数/训练次数为 0），调用方按需展示。
    """
    days = _validate_days(days)
    end = _coerce_today(today)
    start = end - timedelta(days=days - 1)
    prev_end = start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=days - 1)

    avg_weight = _weight_average(user_id, start, end, factory=factory)
    prev_avg = _weight_average(user_id, prev_start, prev_end,
                               factory=factory)
    delta_weight = None
    delta_pct = None
    if avg_weight is not None and prev_avg is not None:
        delta_weight = round(avg_weight - prev_avg, 1)
        if prev_avg != 0:
            delta_pct = round((avg_weight - prev_avg) / prev_avg * 100, 2)

    checkins = repo.list_checkins(user_id, since=start, until=end,
                                  factory=factory)
    checkin_days = len(checkins)
    workouts = repo.list_workout_logs(user_id, since=start, until=end,
                                      factory=factory)
    plan = repo.get_active_plan(user_id, factory=factory)
    plan_week = None
    if isinstance(plan, dict):
        raw_week = plan.get("current_week")
        if isinstance(raw_week, int) and not isinstance(raw_week, bool):
            plan_week = raw_week

    return {
        "days": days,
        "avg_weight": (None if avg_weight is None
                       else round(avg_weight, 1)),
        "delta_weight": delta_weight,
        "delta_pct": delta_pct,
        "checkin_rate": round(checkin_days / days, 4),
        "checkin_days": checkin_days,
        "workouts": len({row["session_date"] for row in workouts}),
        "plan_week": plan_week,
    }


def week_label(week_start: date) -> str:
    """ISO 周标签，如 `2026-W49`（周一所在 ISO 年 + 周序号）。"""
    iso_year, iso_week, _ = week_start.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def weekly_report_text(digest: dict, *, week_start: date) -> str:
    """确定性周报模板（存储 §6.5 示例口径）。"""
    days = int(digest.get("days") or 7)
    parts: list[str] = []
    avg_weight = digest.get("avg_weight")
    if avg_weight is not None:
        weight = f"{days} 天平均体重 {avg_weight:.1f}kg"
        delta_weight = digest.get("delta_weight")
        delta_pct = digest.get("delta_pct")
        if delta_weight is not None and delta_pct is not None:
            weight += f"（较上周 {delta_weight:+.1f}kg，{delta_pct:+.2f}%）"
        parts.append(weight)
    checkin_days = int(digest.get("checkin_days") or 0)
    parts.append(f"打卡 {checkin_days}/{days} 天")
    parts.append(f"训练完成 {int(digest.get('workouts') or 0)} 次")
    plan_week = digest.get("plan_week")
    if plan_week is not None:
        parts.append(f"当前计划第 {int(plan_week)} 周")
    return f"{week_label(week_start)} 周报：" + "；".join(parts) + "。"


def recent_completed_weeks(today: date, count: int) -> list[tuple[date, date]]:
    """最近完成的 `count` 个 ISO 周（周一..周日），按时间升序。"""
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError(f"count 必须是正整数，实际: {count!r}")
    monday = today - timedelta(days=today.isoweekday() - 1)
    weeks: list[tuple[date, date]] = []
    for offset in range(count, 0, -1):
        start = monday - timedelta(weeks=offset)
        weeks.append((start, start + timedelta(days=6)))
    return weeks


def consolidate_memories(*, now: datetime | date | None = None,
                         factory=None,
                         weeks_backfill: int = DEFAULT_WEEKS_BACKFILL
                         ) -> dict:
    """为全部未删除用户生成最近若干完整 ISO 周的周报（幂等）。

    首次上线按 `weeks_backfill`（默认 4）回填历史周；每日调度重复
    执行时已存在的周命中 dedupe_key 唯一索引即跳过，不改写旧周报。
    单用户异常只计 `errors` 并继续下一个用户（与其他用户隔离）。
    """
    today = _coerce_today(now)
    weeks = recent_completed_weeks(today, weeks_backfill)
    created = 0
    skipped = 0
    errors = 0
    user_ids = repo.list_user_ids(factory=factory)
    for user_id in user_ids:
        try:
            user = repo.get_user(user_id, factory=factory)
            if user is None or user.deleted_at is not None:
                continue
            for week_start, week_end in weeks:
                digest = trend_digest(user_id, days=7, today=week_end,
                                      factory=factory)
                # 数据不足：无体重且无打卡 → 不生成噪声记忆
                if (digest["avg_weight"] is None
                        and digest["checkin_days"] == 0):
                    skipped += 1
                    continue
                text = weekly_report_text(digest, week_start=week_start)
                try:
                    repo.add_memory_entry(
                        user_id, kind="fact", content=text, source="tools",
                        confidence=1.0,
                        dedupe_key=f"weekly:{week_label(week_start)}",
                        factory=factory)
                except ConflictError:
                    # 幂等：同周周报已存在，视为成功且不更新历史
                    skipped += 1
                    continue
                created += 1
        except Exception as exc:  # noqa: BLE001——单用户失败隔离
            errors += 1
            logger.warning("情景记忆巩固失败 user=%s：%s", user_id, exc,
                           exc_info=True)
            continue
    return {"rows": created, "created": created, "skipped": skipped,
            "errors": errors, "users": len(user_ids), "weeks": len(weeks)}
