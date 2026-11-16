"""NutritionPlan / MealLog 契约（2A/B2-1/B2-8）。

NutritionPlan 为饮食计划（宏量目标 + 餐次模板），存于 profile/plan 域 JSON；
MealLog 为单餐记录（摄入明细），当前由打卡与摄入查询消费，后续可落表。
所有重量单位 g，热量 kcal。
"""

from datetime import date

from pydantic import BaseModel, Field

# B2-8：nutrition_json 载荷当前契约版本
NUTRITION_SCHEMA_VERSION = 1


def upcast_nutrition(d: dict) -> dict:
    """nutrition_json 载荷升级器（R-2A-01/B2-8，语义同 upcast_plan）：
    缺省按 1；高于当前版本拒绝读取；版本内字段迁移按链式追加。"""
    d = dict(d)
    version = d.get("schema_version", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ValueError(f"nutrition schema_version 非法: {version!r}")
    if version > NUTRITION_SCHEMA_VERSION:
        raise ValueError(
            f"nutrition schema_version {version} 高于当前支持的 "
            f"{NUTRITION_SCHEMA_VERSION}，请升级应用后读取")
    d.setdefault("schema_version", NUTRITION_SCHEMA_VERSION)
    return d


class MealItem(BaseModel):
    """单种食物条目。"""

    name: str = Field(min_length=1, max_length=64)
    portion: str | None = Field(default=None, max_length=32)   # 如 "150g"
    kcal: float | None = Field(default=None, ge=0)
    protein_g: float | None = Field(default=None, ge=0)


class MealSlot(BaseModel):
    """一餐（早餐/午餐/晚餐/加餐）。"""

    meal: str = Field(min_length=1, max_length=16)
    items: list[MealItem] = Field(min_length=1)


class NutritionPlan(BaseModel):
    """饮食计划：宏量目标 + 每日餐次模板（schema_version 随契约演进）。"""

    schema_version: int = Field(default=1, ge=1)
    target_kcal: float = Field(gt=0)
    protein_g: float = Field(gt=0)
    fat_g: float = Field(gt=0)
    carb_g: float = Field(ge=0)
    meals_template: list[MealSlot] = Field(min_length=1)


class MealLog(BaseModel):
    """单餐实际摄入记录（eaten_at 为客户端本地日期，D11 服务端范围校验）。"""

    schema_version: int = Field(default=1, ge=1)
    meal: str = Field(min_length=1, max_length=16)
    items: list[MealItem] = Field(min_length=1)
    eaten_at: date
    kcal_total: float | None = Field(default=None, ge=0)
