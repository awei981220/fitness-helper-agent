"""
健身代谢与营养素计算工具（第一层：确定性规则）

设计原则
--------
1. 所有公式均标注来源，便于审计与更新；
2. 所有区间均为循证指南的常用推荐范围，函数内不输出超出范围的建议值；
3. 输出为结构化 dict，供 Agent 编排层引用，LLM 不得自行编造数字。

知识来源
--------
- Mifflin-St Jeor 基础代谢公式：Mifflin MD et al., Am J Clin Nutr, 1990；
  被美国营养与饮食学会（AND,  formerly ADA）评为对现代人群误差较小的预测公式。
- 活动系数：1.2 / 1.375 / 1.55 / 1.725 / 1.9 为运动营养领域广泛使用的
  Harris-Benedict 活动分级（ACSM《运动营养与表现》相关章节常用取值）。
- 增肌盈余 +10%~+15%、减脂缺口 -15%~-25%：ISSN《营养与运动表现立场声明》
  及 ISSN 增肌/减脂综述（Iraki et al., 2019）中的常用范围。
- 蛋白质 1.6~2.2 g/kg/d：ISSN 蛋白质与运动立场声明（Jäger et al., 2017），
  指出 ~1.6 g/kg/d 为多数抗阻训练者的收益拐点，上限约 2.2 g/kg/d。
- 脂肪 ≥0.8 g/kg/d（常用 0.8~1.2）：参考 ISSN 立场声明与 ACSM 运动营养指南
  （运动员脂肪摄入通常不低于总热量 20%，约相当于 0.8 g/kg）。
- 碳水按热量余量分配：总热量 - 蛋白热量 - 脂肪热量，再除以 4 kcal/g。
- 安全减重速度 0.5%~1.0% 体重/周：Garthe et al. (2011) 与 ISSN 综述常用范围。

免责声明：本工具输出为一般健身营养估算，非医疗建议。
"""

from dataclasses import dataclass, asdict

# ---------------------------------------------------------------------------
# 常量与区间
# ---------------------------------------------------------------------------

ACTIVITY_FACTORS = {
    "sedentary": 1.2,      # 久坐，几乎不运动
    "light": 1.375,        # 每周 1-3 次轻度运动
    "moderate": 1.55,      # 每周 3-5 次中等强度运动
    "active": 1.725,       # 每周 6-7 次较高强度运动
    "very_active": 1.9,    # 体力职业或每日两练
}

BULK_SURPLUS = (0.10, 0.15)        # 增肌热量盈余 10%~15%
CUT_DEFICIT = (0.15, 0.25)         # 减脂热量缺口 15%~25%
PROTEIN_G_PER_KG = (1.6, 2.2)      # 蛋白质 g/kg/d（ISSN 2017）
FAT_G_PER_KG = (0.8, 1.2)          # 脂肪 g/kg/d（常用范围）
KCAL_PER_G_PROTEIN = 4.0
KCAL_PER_G_CARB = 4.0
KCAL_PER_G_FAT = 9.0
SAFE_WEEKLY_LOSS_RATE = (0.005, 0.01)  # 每周减重组占体重比例 0.5%~1.0%


class InfeasibleTargetError(ValueError):
    """目标热量无法容纳蛋白+脂肪（结构不可行），拒绝而非静默碳水归零（B1-10）。"""


# 2A/B2-5/D10：绝对热量下限 kcal/d——max(BMR, 女 1200 / 男 1500)
# （女性 1200 / 男性 1500 为常用临床安全下限；不得低于基础代谢）
KCAL_FLOOR_BY_SEX = {"female": 1200, "male": 1500}


@dataclass
class TDEEResult:
    bmr: float            # 基础代谢 kcal/d
    tdee: float           # 每日总消耗 kcal/d
    goal: str             # maintain / cut / bulk
    target_kcal: float    # 目标每日热量 kcal/d（已应用 D10 下限）
    source: str           # 公式出处说明
    floor_applied: bool = False  # 2A/D10：目标热量是否被绝对下限抬高


@dataclass
class MacrosResult:
    kcal: float
    protein_g: float
    fat_g: float
    carb_g: float
    protein_kcal_pct: float
    fat_kcal_pct: float
    carb_kcal_pct: float
    notes: list           # 边界情况提示
    source: str


# ---------------------------------------------------------------------------
# 基础代谢与 TDEE
# ---------------------------------------------------------------------------

def calc_bmr_mifflin(weight_kg: float, height_cm: float, age: int, sex: str) -> float:
    """Mifflin-St Jeor 基础代谢公式（1990）。

    男性：BMR = 10*体重(kg) + 6.25*身高(cm) - 5*年龄 + 5
    女性：BMR = 10*体重(kg) + 6.25*身高(cm) - 5*年龄 - 161
    """
    if not (20 <= weight_kg <= 300):
        raise ValueError("体重应在 20-300 kg 范围内")
    if not (100 <= height_cm <= 250):
        raise ValueError("身高应在 100-250 cm 范围内")
    if not (10 <= age <= 100):
        raise ValueError("年龄应在 10-100 范围内")
    base = 10 * weight_kg + 6.25 * height_cm - 5 * age
    if sex == "male":
        return base + 5
    if sex == "female":
        return base - 161
    raise ValueError("sex 应为 'male' 或 'female'")


def calc_tdee(weight_kg: float, height_cm: float, age: int, sex: str,
              activity: str, goal: str = "maintain") -> TDEEResult:
    """计算 TDEE 并给出目标热量。

    参数
    ----
    activity : 'sedentary' | 'light' | 'moderate' | 'active' | 'very_active'
    goal     : 'maintain' | 'cut'（减脂，缺口 15%-25%）| 'bulk'（增肌，盈余 10%-15%）

    返回值取舍规则：cut 取下限缺口（-25% 改为 -15%，即更保守的缺口），
    bulk 取上限盈余（+15%），均为常用推荐的中等偏保守值。

    2A/B2-5/D10：目标热量不得低于绝对下限 max(BMR, 女 1200 / 男 1500)，
    触发下限时 target_kcal 抬升至下限并置 floor_applied=True（需临床复核）。
    """
    if activity not in ACTIVITY_FACTORS:
        raise ValueError(f"activity 必须是 {list(ACTIVITY_FACTORS)} 之一")
    if goal not in ("maintain", "cut", "bulk"):
        raise ValueError("goal 必须是 maintain / cut / bulk")
    if sex not in KCAL_FLOOR_BY_SEX:
        raise ValueError("sex 应为 'male' 或 'female'")

    bmr = calc_bmr_mifflin(weight_kg, height_cm, age, sex)
    tdee = bmr * ACTIVITY_FACTORS[activity]

    if goal == "cut":
        target = tdee * (1 - CUT_DEFICIT[0])          # 保守缺口 15%
    elif goal == "bulk":
        target = tdee * (1 + BULK_SURPLUS[1])         # 中等偏保守盈余 15%
    else:
        target = tdee

    floor = max(bmr, KCAL_FLOOR_BY_SEX[sex])          # D10 绝对下限
    floor_applied = target < floor
    if floor_applied:
        target = floor

    return TDEEResult(
        bmr=round(bmr),
        tdee=round(tdee),
        goal=goal,
        target_kcal=round(target),
        source="Mifflin-St Jeor (1990) + Harris-Benedict 活动系数；"
               "增肌/减脂幅度参考 ISSN 立场声明与 Iraki et al. (2019)；"
               "绝对下限 max(BMR, 女1200/男1500)（2A/D10，需临床复核）",
        floor_applied=floor_applied,
    )


# ---------------------------------------------------------------------------
# 宏量营养素
# ---------------------------------------------------------------------------

def calc_macros(weight_kg: float, target_kcal: float,
                protein_per_kg: float = 1.8,
                fat_per_kg: float = 1.0) -> MacrosResult:
    """按目标热量与体重分配三大营养素。

    参数
    ----
    protein_per_kg : 蛋白质 g/kg/d，默认 1.8（ISSN 区间 1.6-2.2 的中值偏上），
                     减脂期可上调至 2.0-2.2 以保护瘦体重。
    fat_per_kg     : 脂肪 g/kg/d，默认 1.0（常用范围 0.8-1.2 的中值）。
    碳水            : 不单独设定，按热量余量分配（总热量 - 蛋白 - 脂肪）。

    边界保护
    --------
    - 蛋白/脂肪设定若超出推荐区间，会在 notes 中提示；
    - 若脂肪+蛋白热量占比超过 85%，提示热量设置可能过低。
    """
    notes = []

    # B1-10：输入硬校验（非法输入当场拒绝，不返回不可行结果）
    if weight_kg <= 0:
        raise ValueError("体重必须大于 0 kg")
    if target_kcal <= 0:
        raise ValueError("目标热量必须大于 0 kcal")

    if not (PROTEIN_G_PER_KG[0] <= protein_per_kg <= PROTEIN_G_PER_KG[1]):
        notes.append(
            f"蛋白质 {protein_per_kg} g/kg 超出 ISSN 推荐区间 "
            f"{PROTEIN_G_PER_KG[0]}-{PROTEIN_G_PER_KG[1]} g/kg，请确认依据。"
        )
    if not (FAT_G_PER_KG[0] <= fat_per_kg <= FAT_G_PER_KG[1]):
        notes.append(
            f"脂肪 {fat_per_kg} g/kg 超出常用范围 {FAT_G_PER_KG[0]}-{FAT_G_PER_KG[1]} g/kg。"
        )

    protein_g = round(protein_per_kg * weight_kg, 1)
    fat_g = round(fat_per_kg * weight_kg, 1)
    protein_kcal = protein_g * KCAL_PER_G_PROTEIN
    fat_kcal = fat_g * KCAL_PER_G_FAT

    if protein_kcal + fat_kcal > 0.85 * target_kcal:
        notes.append("蛋白+脂肪热量占比超过 85%，目标热量可能过低或设置不合理。")

    # B1-10：结构不可行硬拒绝（例：calc_macros(70, 1000) 会得出 1134 kcal、碳水 0）
    if protein_kcal + fat_kcal >= target_kcal:
        raise InfeasibleTargetError(
            f"蛋白({protein_kcal:.0f} kcal)+脂肪({fat_kcal:.0f} kcal) 已达到/超过"
            f"目标热量({target_kcal:.0f} kcal)，宏量结构不可行："
            "请提高目标热量或降低蛋白/脂肪系数。"
        )

    carb_kcal = max(target_kcal - protein_kcal - fat_kcal, 0)
    carb_g = round(carb_kcal / KCAL_PER_G_CARB, 1)

    return MacrosResult(
        kcal=round(target_kcal),
        protein_g=protein_g,
        fat_g=fat_g,
        carb_g=carb_g,
        protein_kcal_pct=round(protein_kcal / target_kcal * 100, 1),
        fat_kcal_pct=round(fat_kcal / target_kcal * 100, 1),
        carb_kcal_pct=round(carb_kcal / target_kcal * 100, 1),
        notes=notes,
        source="ISSN 蛋白质与运动立场声明 (Jäger et al., 2017)；"
               "脂肪范围参考 ISSN/ACSM 运动营养指南",
    )


# ---------------------------------------------------------------------------
# 辅助：BMI 与安全减重检查
# ---------------------------------------------------------------------------

def calc_bmi(weight_kg: float, height_cm: float) -> float:
    """BMI = 体重(kg) / 身高(m)^2，仅作粗略参考，不适用于肌肉量高人群的判断。"""
    # B1-10：输入硬校验（身高 0 原先直接除零）
    if weight_kg <= 0:
        raise ValueError("体重必须大于 0 kg")
    if height_cm <= 0:
        raise ValueError("身高必须大于 0 cm")
    h = height_cm / 100
    return round(weight_kg / (h * h), 1)


def weekly_loss_check(current_weight_kg: float, planned_weekly_loss_kg: float) -> dict:
    """校验计划减重速度是否在安全区间（每周 0.5%-1.0% 体重）。"""
    low = current_weight_kg * SAFE_WEEKLY_LOSS_RATE[0]
    high = current_weight_kg * SAFE_WEEKLY_LOSS_RATE[1]
    ok = low <= planned_weekly_loss_kg <= high
    return {
        "ok": ok,
        "safe_range_kg_per_week": (round(low, 2), round(high, 2)),
        "planned": planned_weekly_loss_kg,
        "advice": "在安全的减重速度范围内。" if ok else
                  "计划减重速度超出每周 0.5%-1.0% 体重的安全范围，建议调整。",
        "source": "Garthe et al. (2011)；ISSN 减脂综述常用范围",
    }


# ---------------------------------------------------------------------------
# 测试
# ---------------------------------------------------------------------------
# 自验证测试用例见 ../tests/test_metabolism.py（unittest）。
# 开发约定：任何代码改动须先通过全部测试方可推送。
