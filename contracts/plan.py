"""Plan 契约（2A/B2-1/B2-8）：训练计划的确定性结构。

设计要点：
- 计划由确定性代码生成（B2-1 item 3），本 Schema 只表达形状，LLM 不得改结构；
- slot 三级定位：week → day → slot_id，训练日志按 (plan_id, slot_id 语义)
  关联到周/天/动作槽位（B2-8 item 4）；
- current_week 随打卡推进，由确定性代码更新；
- 自定义动作 exercise_id=None，exercise_name 必填（展示快照）。
"""

from datetime import date

from pydantic import BaseModel, Field, model_validator

# B2-8：plan_json 载荷当前契约版本（与 workout_plans.schema_version 行同值）
PLAN_SCHEMA_VERSION = 1


def upcast_plan(d: dict) -> dict:
    """plan_json 载荷升级器（R-2A-01/B2-8：读取侧统一入口）。

    - schema_version 缺省按 1（2A 之前写入的旧 plan）；
    - 高于 PLAN_SCHEMA_VERSION 拒绝读取（响亮失败，防新数据被旧代码误读，
      与 upcast_profile 对齐）；
    - 版本内的字段迁移在此按链式追加（当前 v1 即最新，无迁移步骤）。
    形状校验（Plan.model_validate）是写入侧/API 层职责（R-2A-10，2B），
    读取侧只保证版本安全，不拒绝历史自由形状 JSON。
    """
    d = dict(d)
    version = d.get("schema_version", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ValueError(f"plan schema_version 非法: {version!r}")
    if version > PLAN_SCHEMA_VERSION:
        raise ValueError(
            f"plan schema_version {version} 高于当前支持的 "
            f"{PLAN_SCHEMA_VERSION}，请升级应用后读取")
    d.setdefault("schema_version", PLAN_SCHEMA_VERSION)  # 读取输出归一化
    return d


class ExerciseSlot(BaseModel):
    """一个动作槽位（某周某天的一个训练动作）。"""

    slot_id: str = Field(min_length=1, max_length=32)   # 稳定 id，如 w1d1s1
    exercise_id: str | None = Field(default=None, max_length=32)  # 目录 slug
    exercise_name: str = Field(min_length=1, max_length=64)  # 展示快照
    sets: int = Field(ge=1, le=30)
    reps: str = Field(min_length=1, max_length=16)      # "5" / "8-12" / "30秒"
    rest_sec: int | None = Field(default=None, ge=0)
    note: str | None = None


class DayPlan(BaseModel):
    """一周中的某天（day 为 1-7，周一=1）。"""

    day: int = Field(ge=1, le=7)
    focus: str | None = Field(default=None, max_length=32)  # 如 下肢/推/拉
    slots: list[ExerciseSlot] = Field(min_length=1)


class WeekPlan(BaseModel):
    """一周计划。week 从 1 连续编号（与 current_week 对齐）。"""

    week: int = Field(ge=1)
    days: list[DayPlan] = Field(min_length=1)


class Plan(BaseModel):
    """训练计划（存于 workout_plans.plan_json，schema_version 随契约演进）。"""

    schema_version: int = Field(default=1, ge=1)
    start_date: date
    end_date: date
    current_week: int = Field(default=1, ge=1)
    weeks: list[WeekPlan] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_shape(self):
        if self.end_date < self.start_date:
            raise ValueError("end_date 不得早于 start_date")
        weeks = sorted(w.week for w in self.weeks)
        if weeks != list(range(1, len(weeks) + 1)):
            raise ValueError("week 必须从 1 连续编号")
        if self.current_week > len(self.weeks):
            raise ValueError("current_week 超出计划周数")
        return self
