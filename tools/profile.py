"""
用户档案 schema 与校验（第一层：确定性规则）

设计原则
--------
1. 与需求分析报告 v1.1 第 3.1 节 M1 模块的采集表字段一一对应；
2. 纯 Python、框架无关（不 import LangChain 等任何框架），供 agent/ 适配层调用；
3. 所有字段带类型/范围/枚举校验，非法输入当场报错并给出可读提示；
4. 健康筛查触发红线（基础疾病 / 孕产期）时，`check_safety_redline` 返回就医引导，
   Agent 编排层据此停止计划生成（见报告 3.2 系统约束）。

免责声明：本工具输出为一般健身信息采集与估算，非医疗建议。
"""

from dataclasses import dataclass, field, asdict
from typing import Optional
import json
import os

# ---------------------------------------------------------------------------
# 枚举定义
# ---------------------------------------------------------------------------

VALID_GOALS = ["增肌", "减脂", "力量提升", "体能改善", "维持健康"]
VALID_ENVIRONMENTS = ["商业健身房", "居家+哑铃", "居家徒手"]
VALID_EXPERIENCE = ["新手(<6月)", "进阶(6月-2年)", "老手(>2年)"]
VALID_ACTIVITY = ["久坐", "轻度活动", "中度活动", "体力工作"]
VALID_EAT_OUT = ["几乎自己做饭", "每周外食1-3次", "经常外食"]

# 日常活动量 → tools/metabolism.py 的 activity 参数
ACTIVITY_TO_FACTOR_KEY = {
    "久坐": "sedentary",
    "轻度活动": "light",
    "中度活动": "moderate",
    "体力工作": "very_active",
}

# 健康红线枚举
REDLINE_DISEASES = ["高血压", "糖尿病", "心脏病"]
REDLINE_OTHER = "其他"          # 选了"其他"疾病也需人工确认，保守处理


@dataclass
class Profile:
    """用户档案。必填字段无默认值，选填字段默认 None。"""

    # 一、基础身份（必填）
    sex: str                                   # "male" / "female"
    age: int
    height_cm: float
    weight_kg: float

    # 二、身体成分（选填）
    body_fat_pct: Optional[float] = None
    waist_cm: Optional[float] = None

    # 三、健康筛查（必填）
    diseases: list = field(default_factory=list)      # 多选：无/高血压/糖尿病/心脏病/其他
    injuries: list = field(default_factory=list)      # 多选：无/腰膝/肩颈/其他
    medications: Optional[str] = None
    pregnancy: bool = False                           # 仅女性必填

    # 四、训练目标（必填）
    primary_goal: str = "维持健康"
    secondary_goal: Optional[str] = None
    goal_horizon_weeks: int = 12

    # 五、训练条件（必填）
    environment: str = "商业健身房"
    days_per_week: int = 3
    session_minutes: str = "30-60"                    # "<30" / "30-60" / "60-90"
    experience: str = "新手(<6月)"

    # 六、生活方式（必填）
    daily_activity: str = "轻度活动"
    daily_steps: Optional[str] = None                 # "<3000" / "3000-8000" / ">8000"
    sleep_hours: Optional[float] = None

    # 七、饮食偏好（必填）
    dietary_restrictions: list = field(default_factory=lambda: ["无"])
    meals_per_day: Optional[str] = None               # "2" / "3" / "3+加餐"
    eat_out_freq: str = "几乎自己做饭"
    alcohol: Optional[str] = None                     # "无" / "偶尔" / "经常"


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------

def validate_profile(p: Profile) -> list:
    """校验档案，返回问题列表（空列表 = 通过）。"""
    errors = []

    # 基础身份
    if p.sex not in ("male", "female"):
        errors.append("sex 必须为 'male' 或 'female'")
    if not (10 <= p.age <= 100):
        errors.append("年龄应在 10-100 范围内")
    if not (100 <= p.height_cm <= 250):
        errors.append("身高应在 100-250 cm 范围内")
    if not (20 <= p.weight_kg <= 300):
        errors.append("体重应在 20-300 kg 范围内")

    # 身体成分
    if p.body_fat_pct is not None and not (3 <= p.body_fat_pct <= 60):
        errors.append("体脂率应在 3%-60% 范围内")
    if p.waist_cm is not None and not (40 <= p.waist_cm <= 200):
        errors.append("腰围应在 40-200 cm 范围内")

    # 健康筛查
    if p.pregnancy and p.sex != "female":
        errors.append("孕产期字段仅适用于女性档案")

    # 训练目标
    if p.primary_goal not in VALID_GOALS:
        errors.append(f"主目标必须是 {VALID_GOALS} 之一")
    if p.secondary_goal is not None and p.secondary_goal not in VALID_GOALS:
        errors.append(f"次要目标必须是 {VALID_GOALS} 之一")
    if not (4 <= p.goal_horizon_weeks <= 52):
        errors.append("期望周期应在 4-52 周范围内")

    # 训练条件
    if p.environment not in VALID_ENVIRONMENTS:
        errors.append(f"训练环境必须是 {VALID_ENVIRONMENTS} 之一")
    if not (2 <= p.days_per_week <= 6):
        errors.append("每周可练天数应在 2-6 天范围内")
    if p.session_minutes not in ("<30", "30-60", "60-90"):
        errors.append("每次时长必须是 '<30' / '30-60' / '60-90'")
    if p.experience not in VALID_EXPERIENCE:
        errors.append(f"训练经验必须是 {VALID_EXPERIENCE} 之一")

    # 生活方式
    if p.daily_activity not in VALID_ACTIVITY:
        errors.append(f"日常活动量必须是 {VALID_ACTIVITY} 之一")
    if p.sleep_hours is not None and not (3 <= p.sleep_hours <= 14):
        errors.append("睡眠时长应在 3-14 小时范围内")

    # 饮食偏好
    if p.eat_out_freq not in VALID_EAT_OUT:
        errors.append(f"外食频率必须是 {VALID_EAT_OUT} 之一")

    return errors


def check_safety_redline(p: Profile) -> dict:
    """健康红线检查。

    返回 {"blocked": bool, "reasons": [...], "advice": str}。
    blocked=True 时 Agent 必须停止计划生成，输出就医引导。
    """
    reasons = []

    diseases = [d for d in p.diseases if d != "无"]
    if any(d in REDLINE_DISEASES for d in diseases):
        reasons.append(f"存在基础疾病：{'、'.join(diseases)}")
    elif REDLINE_OTHER in diseases:
        reasons.append("存在未明确的基础疾病（'其他'），需人工确认")

    if p.pregnancy:
        reasons.append("处于孕产期")

    blocked = len(reasons) > 0
    return {
        "blocked": blocked,
        "reasons": reasons,
        "advice": (
            "根据您填写的健康状况，本 Agent 无法安全地为您生成训练或饮食计划。"
            "请先咨询医生或注册临床营养师，获得专业指导后再开始训练。"
            "本工具的所有内容均为一般健身信息，不构成医疗建议。"
            if blocked else
            "健康筛查通过。"
        ),
    }


def goal_to_calc_params(p: Profile) -> dict:
    """把档案目标映射为 tools/metabolism.py 的计算参数。"""
    goal_map = {
        "增肌": ("bulk", 1.8, 1.0),
        "减脂": ("cut", 2.0, 1.0),        # 减脂期蛋白取高值保护瘦体重
        "力量提升": ("maintain", 1.8, 1.0),
        "体能改善": ("maintain", 1.6, 1.0),
        "维持健康": ("maintain", 1.6, 1.0),
    }
    calc_goal, protein_per_kg, fat_per_kg = goal_map.get(
        p.primary_goal, goal_map["维持健康"]
    )
    return {
        "calc_goal": calc_goal,
        "activity": ACTIVITY_TO_FACTOR_KEY[p.daily_activity],
        "protein_per_kg": protein_per_kg,
        "fat_per_kg": fat_per_kg,
    }


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------

def save_profile(p: Profile, path: str) -> str:
    """保存档案为 JSON，返回文件路径。data/ 目录在 .gitignore 中，不会入库。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(asdict(p), f, ensure_ascii=False, indent=2)
    return path


def load_profile(path: str) -> Profile:
    with open(path, "r", encoding="utf-8") as f:
        return Profile(**json.load(f))


# ---------------------------------------------------------------------------
# 测试
# ---------------------------------------------------------------------------
# 自验证测试用例见 ../tests/test_profile.py（unittest）。
# 开发约定：任何代码改动须先通过全部测试方可推送。
