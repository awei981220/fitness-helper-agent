"""确定性计划生成与写入口校验（2B/B2-3 + 2A 残留 R-2A-10/R-2A-14）。

- build_plan_json：计划 JSON 由确定性代码生成（contracts/plan.py 头注
  决策）——按档案（天数/经验/环境/伤病禁忌）从动作目录选材排期，
  LLM 只负责文案，不改结构；
- validate_plan_for_write：写入口统一校验（R-2A-10 API 层收口 +
  R-2A-14 slot 归属）——Plan.model_validate 形状校验、exercise_id
  对照目录、slot_id 计划内唯一。agent 与 api 层共用本入口。
"""

from __future__ import annotations

from datetime import date, timedelta

from contracts.plan import PLAN_SCHEMA_VERSION, Plan
from storage import repository as repo
from storage.engine import EngineFactory
from storage.errors import DomainError
from tools.profile import Profile

# 环境 → 允许的器械（目录 Exercise.equipment 取值）
_ENV_EQUIPMENT = {
    "商业健身房": None,  # 不限
    "居家+哑铃": {"哑铃", "自重"},
    "居家徒手": {"自重"},
}

# 每周训练日的主项动作模式轮转（推/拉/腿/核心 + 辅助）
_DAY_PATTERNS = (
    ("squat", "core"),
    ("horizontal_push", "core"),
    ("hinge", "horizontal_pull"),
    ("vertical_push", "vertical_pull"),
    ("squat", "hinge"),
    ("horizontal_pull", "core"),
)


def _pick_exercise(catalog: list[dict], pattern: str,
                   allowed_equipment: set | None,
                   used: set[str]) -> dict | None:
    """确定性选材：模式匹配 + 器械过滤 + 未用优先 + id 升序首取。"""
    candidates = [e for e in catalog
                  if e["pattern"] == pattern
                  and (allowed_equipment is None
                       or e["equipment"] in allowed_equipment)
                  and e["id"] not in used]
    candidates.sort(key=lambda e: e["id"])
    return candidates[0] if candidates else None


def build_plan_json(profile: Profile, catalog: list[dict],
                    start: date | None = None) -> dict:
    """生成确定性训练计划（contract Plan 形状，schema_version=1）。

    - 周数 = min(goal_horizon_weeks, 12)，week 从 1 连续编号；
    - 每周 days_per_week 个训练日，主项按 _DAY_PATTERNS 轮转，
      伤病禁忌动作已由调用方按 contraindications 过滤目录；
    - 自定义动作为 None（本构建器全部来自目录）；同动作不重复出现于
      同一周（used 集合），目录不足时该槽位用剩余任意模式补齐。
    """
    weeks_n = max(1, min(profile.goal_horizon_weeks, 12))
    days_n = profile.days_per_week
    allowed = _ENV_EQUIPMENT.get(profile.environment)
    start = start or date.today()

    weeks = []
    for w in range(1, weeks_n + 1):
        used: set[str] = set()
        days = []
        for d in range(1, days_n + 1):
            main_pat, aux_pat = _DAY_PATTERNS[(d - 1) % len(_DAY_PATTERNS)]
            slots = []
            for s, pat in enumerate((main_pat, aux_pat), start=1):
                ex = _pick_exercise(catalog, pat, allowed, used)
                if ex is None and s == 2:
                    continue  # 辅助槽无可用动作则省略（主项必须保留）
                if ex is None:
                    ex = _pick_exercise(catalog, pat, allowed, set())
                if ex is None:
                    raise DomainError(
                        f"动作目录中无可用的 {pat} 模式动作"
                        f"（环境 {profile.environment}），无法生成计划")
                used.add(ex["id"])
                slots.append({
                    "slot_id": f"w{w}d{d}s{s}",
                    "exercise_id": ex["id"],
                    "exercise_name": ex["name"],
                    "sets": 4 if s == 1 else 3,
                    "reps": "8-12" if ex["pattern"] not in ("core",)
                    else "30秒",
                    "rest_sec": 120 if s == 1 else 90,
                    "note": None,
                })
            if slots:
                days.append({"day": d,
                             "focus": {"squat": "下肢", "hinge": "髋铰链",
                                       "horizontal_push": "推",
                                       "horizontal_pull": "拉",
                                       "vertical_push": "推",
                                       "vertical_pull": "拉",
                                       "core": "核心"}.get(main_pat),
                             "slots": slots})
        weeks.append({"week": w, "days": days})

    return {
        "schema_version": PLAN_SCHEMA_VERSION,
        "start_date": start.isoformat(),
        "end_date": (start + timedelta(weeks=weeks_n)).isoformat(),
        "current_week": 1,
        "weeks": weeks,
    }


def _iter_slots(plan: Plan):
    for week in plan.weeks:
        for day in week.days:
            for slot in day.slots:
                yield slot


def validate_plan_for_write(user_id: int, plan_json: dict,
                            factory: EngineFactory | None = None) -> Plan:
    """计划写入口统一校验（R-2A-10/R-2A-14），返回校验后的 Plan 对象。

    - Plan.model_validate 形状校验（契约层 ValueError 映射 DomainError，
      与仓储层错误约定一致，R-2A-12）；
    - R-2A-10：slot 的 exercise_id 非空时须命中动作目录；
    - R-2A-14：slot_id 在计划内唯一（日志经 (plan_id, slot_id) 反查
      槽位的前提）；计划引用须属本人由 create_plan 归属收口。
    """
    try:
        plan = Plan.model_validate(plan_json)
    except ValueError as e:
        raise DomainError(f"计划形状校验未通过：{e}") from e
    seen: set[str] = set()
    for slot in _iter_slots(plan):
        if slot.slot_id in seen:
            raise DomainError(
                f"slot_id {slot.slot_id!r} 在计划内重复（R-2A-14）")
        seen.add(slot.slot_id)
        if slot.exercise_id is not None:
            if repo.get_exercise(slot.exercise_id, factory=factory) is None:
                raise DomainError(
                    f"动作 {slot.exercise_id!r} 不在目录中（R-2A-10），"
                    "写入被拒绝")
    return plan
