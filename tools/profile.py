"""
用户档案 schema 与校验（第一层：确定性规则）

设计原则
--------
1. 与需求分析报告 v1.1 第 3.1 节 M1 模块的采集表字段一一对应；
2. 纯 Python、框架无关（不 import LangChain 等任何框架），供 agent/ 适配层调用；
3. 所有字段带类型/范围/枚举校验，非法输入当场报错并给出可读提示；
4. 健康筛查触发红线（基础疾病 / 孕产期 / ED / 过轻减脂，2A/B2-5）时，
   `check_safety_redline` 返回就医引导，Agent 编排层据此停止计划生成
   （见报告 3.2 系统约束）；
5. 2A/B2-5：健康筛查字段必填（kw_only 构造，显式回答，不得用默认值蒙混）；
   疾病名经同义词归一后命中红线；伤病给出动作替代/退阶提示（cautions）。

免责声明：本工具输出为一般健身信息采集与估算，非医疗建议。
"""

from dataclasses import dataclass, field, asdict
from typing import Optional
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

# 2A/B2-5 item 2：疾病枚举 + 同义词归一（变体名命中同一红线）
DISEASE_SYNONYMS = {
    "高血压": ["高血压", "高血压病", "原发性高血压", "血压高", "hypertension"],
    "糖尿病": ["糖尿病", "2型糖尿病", "二型糖尿病", "血糖高", "diabetes"],
    "心脏病": ["心脏病", "冠心病", "心脏疾病", "heart disease"],
}
VALID_DISEASES = ["无", "高血压", "糖尿病", "心脏病", "其他"]

# 2A/B2-5 item 6：伤病枚举（驱动动作替代/退阶提示）
VALID_INJURIES = ["无", "膝", "腰", "肩颈", "其他"]
# R-IL-79：伤病口语同义 → 枚举标准值（拍板范围：膝盖/腰/背部/颈椎/肩膀；
# 未列入的词（如"手腕"）仍走枚举重问，"其他"兜底由用户显式选择）
INJURY_SYNONYMS = {
    "膝": ("膝盖", "膝关节"),
    "腰": ("腰部", "背部", "后背"),
    "肩颈": ("颈椎", "肩膀", "肩部"),
}
INJURY_CAUTIONS = {
    "膝": "膝部伤病：深蹲/箭步蹲等膝关节高负荷动作需替换或降阶",
    "腰": "腰部伤病：硬拉/俯身划船等髋铰链动作需降低负荷或替换",
    "肩颈": "肩颈伤病：过顶推举/引体向上等过头动作需替换或降阶",
    "其他": "存在未明确的伤病（'其他'），动作选择需人工确认",
}

# 2A/B2-5 item 4：进食障碍（ED）两题筛查——任一"是"→ 就医引导，不生成计划
ED_QUESTIONS = ("ed_weight_distress", "ed_binge_purge")

PROFILE_SCHEMA_VERSION = 2  # 2A/B2-8：profile_json 载荷契约版本


@dataclass(kw_only=True)
class Profile:
    """用户档案（2A/B2-5：kw_only 构造——健康筛查必填字段不再给默认值，
    调用方必须显式逐项回答，"不得用默认值蒙混"；asdict 序列化不受影响）。

    必填字段无默认值，选填字段默认 None。
    兼容性（R-2A-05）：kw_only 为 2A 有意的 breaking 变更——仓内无位置参数
    构造调用（全部经 keyword 或 profile_from_dict），旧外部调用会收到
    TypeError（响亮失败，不静默误绑定）。
    """

    # 一、基础身份（必填）
    sex: str                                   # "male" / "female"
    age: int
    height_cm: float
    weight_kg: float

    # 二、身体成分（选填）
    body_fat_pct: Optional[float] = None
    waist_cm: Optional[float] = None

    # 三、健康筛查（必填，显式回答；medications=None 即"无药物"的显式回答）
    diseases: list                            # 多选（枚举）：无/高血压/糖尿病/心脏病/其他
    injuries: list                            # 多选（枚举）：无/膝/腰/肩颈/其他
    medications: Optional[str]               # 在服药物说明；None = 显式回答"无"
    pregnancy: bool                          # 仅女性必填

    # 2A/B2-5 item 4：ED 两题（必填；None = 未筛查，校验拒绝）
    ed_weight_distress: Optional[bool] = None   # 体重/进食困扰
    ed_binge_purge: Optional[bool] = None       # 近 3 月暴食/催吐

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
# 疾病同义词归一（B2-5 item 2）
# ---------------------------------------------------------------------------

def normalize_diseases(raw: list) -> list:
    """疾病名归一：变体/同义词映射到枚举标准名；无法识别的名称原样保留
    （由 validate_profile 拒绝，响亮失败）。去重保序（R-IL-79）。"""
    normalized = []
    for name in raw:
        hit = name
        for standard, variants in DISEASE_SYNONYMS.items():
            if name in variants:
                hit = standard
                break
        normalized.append(hit)
    return list(dict.fromkeys(normalized))


def normalize_injuries(raw: list) -> list:
    """伤病部位归一（R-IL-79）：口语同义映射到枚举标准值；无法识别原样
    保留（由 validate_profile_fields 响亮拒绝）。去重保序。"""
    normalized = []
    for name in raw:
        hit = name
        for standard, variants in INJURY_SYNONYMS.items():
            if name in variants:
                hit = standard
                break
        normalized.append(hit)
    return list(dict.fromkeys(normalized))


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------

def validate_profile_fields(p: Profile) -> list[tuple[str, str]]:
    """字段级校验：返回 [(字段名, 问题文案)]（空列表 = 通过）。

    采集智能化设计（2026-12-09）：供采集恢复流程定位首个问题字段并
    retract 重问；`validate_profile` 复用本函数保持旧签名。字段名与
    `Profile`/采集字段同名；非采集字段（选填项）以自身字段名返回。
    """
    fields: list[tuple[str, str]] = []

    # 基础身份
    if p.sex not in ("male", "female"):
        fields.append(("sex", "sex 必须为 'male' 或 'female'"))
    if not (18 <= p.age <= 100):
        fields.append(("age", "本产品仅面向 18 周岁及以上用户，年龄须在 "
                              "18-100 范围内（D7）"))
    if not (100 <= p.height_cm <= 250):
        fields.append(("height_cm", "身高应在 100-250 cm 范围内"))
    if not (20 <= p.weight_kg <= 300):
        fields.append(("weight_kg", "体重应在 20-300 kg 范围内"))

    # 身体成分
    if p.body_fat_pct is not None and not (3 <= p.body_fat_pct <= 60):
        fields.append(("body_fat_pct", "体脂率应在 3%-60% 范围内"))
    if p.waist_cm is not None and not (40 <= p.waist_cm <= 200):
        fields.append(("waist_cm", "腰围应在 40-200 cm 范围内"))

    # 健康筛查（必填；R-2A-05：空列表 = 未回答，必须显式选择——
    # 无疾病/无伤病填 ["无"]，不得以"什么都不填"蒙混）
    if not p.diseases:
        fields.append(("diseases", "疾病筛查必须显式选择（无疾病填 "
                                   "['无']），不得留空"))
    if not p.injuries:
        fields.append(("injuries", "伤病筛查必须显式选择（无伤病填 "
                                   "['无']），不得留空"))
    diseases = normalize_diseases(p.diseases)
    for name in diseases:
        if name not in VALID_DISEASES:
            fields.append(("diseases",
                           f"无法识别的疾病名称: {name!r}（请在枚举 "
                           f"{VALID_DISEASES} 内选择）"))
    for name in normalize_injuries(p.injuries):
        if name not in VALID_INJURIES:
            fields.append(("injuries",
                           f"无法识别的伤病部位: {name!r}（请在枚举 "
                           f"{VALID_INJURIES} 内选择）"))
    # R-IL-73：两个 ED 字段合并为一条信息（与旧 validate_profile 单条
    # 口径一致）；字段名取实际未答者，保证恢复流程重问定位正确
    if p.ed_weight_distress is None or p.ed_binge_purge is None:
        ed_field = ("ed_weight_distress" if p.ed_weight_distress is None
                    else "ed_binge_purge")
        fields.append((ed_field,
                       "ED 筛查两题（体重/进食困扰、近 3 月暴食/催吐）"
                       "必须明确回答，不得留空"))
    if p.pregnancy and p.sex != "female":
        fields.append(("pregnancy", "孕产期字段仅适用于女性档案"))

    # 训练目标
    if p.primary_goal not in VALID_GOALS:
        fields.append(("primary_goal", f"主目标必须是 {VALID_GOALS} 之一"))
    if p.secondary_goal is not None and p.secondary_goal not in VALID_GOALS:
        fields.append(("secondary_goal",
                       f"次要目标必须是 {VALID_GOALS} 之一"))
    if not (4 <= p.goal_horizon_weeks <= 52):
        fields.append(("goal_horizon_weeks", "期望周期应在 4-52 周范围内"))

    # 训练条件
    if p.environment not in VALID_ENVIRONMENTS:
        fields.append(("environment",
                       f"训练环境必须是 {VALID_ENVIRONMENTS} 之一"))
    if not (2 <= p.days_per_week <= 6):
        fields.append(("days_per_week", "每周可练天数应在 2-6 天范围内"))
    if p.session_minutes not in ("<30", "30-60", "60-90"):
        fields.append(("session_minutes",
                       "每次时长必须是 '<30' / '30-60' / '60-90'"))
    if p.experience not in VALID_EXPERIENCE:
        fields.append(("experience",
                       f"训练经验必须是 {VALID_EXPERIENCE} 之一"))

    # 生活方式
    if p.daily_activity not in VALID_ACTIVITY:
        fields.append(("daily_activity",
                       f"日常活动量必须是 {VALID_ACTIVITY} 之一"))
    if p.sleep_hours is not None and not (3 <= p.sleep_hours <= 14):
        fields.append(("sleep_hours", "睡眠时长应在 3-14 小时范围内"))

    # 饮食偏好
    if p.eat_out_freq not in VALID_EAT_OUT:
        fields.append(("eat_out_freq",
                       f"外食频率必须是 {VALID_EAT_OUT} 之一"))

    return fields


def validate_profile(p: Profile) -> list:
    """校验档案，返回问题列表（空列表 = 通过）。

    2A/B2-5：健康筛查必填（显式回答）——缺项/未筛查一律报错，不得用
    默认值蒙混；年龄 18+ 硬校验（D7）。本函数为 `validate_profile_fields`
    的兼容包装（采集智能化设计，2026-12-09），返回值与旧行为一致。
    """
    return [msg for _, msg in validate_profile_fields(p)]


def check_safety_redline(p: Profile) -> dict:
    """健康红线检查（2A/B2-5 扩展：ED 两题、过轻+减脂、伤病提示、服药提示）。

    返回 {"blocked": bool, "reasons": [...], "advice": str, "cautions": [...]}。
    blocked=True 时 Agent 必须停止计划生成，输出就医引导。
    cautions 不阻塞计划生成，但须在计划中落实（伤病→动作替代/退阶）。
    """
    from tools.metabolism import calc_bmi  # 局部导入避免循环依赖

    reasons = []
    cautions = []

    # 疾病（先按同义词归一，变体名命中同一红线）
    diseases = [d for d in normalize_diseases(p.diseases) if d != "无"]
    if any(d in REDLINE_DISEASES for d in diseases):
        reasons.append(f"存在基础疾病：{'、'.join(diseases)}")
    elif REDLINE_OTHER in diseases:
        reasons.append("存在未明确的基础疾病（'其他'），需人工确认")

    if p.pregnancy:
        reasons.append("处于孕产期")

    # ED 两题（B2-5 item 4）：任一"是"→ 就医引导；未筛查也不得生成计划
    ed_yes = [q for q in ED_QUESTIONS if getattr(p, q) is True]
    ed_unanswered = [q for q in ED_QUESTIONS if getattr(p, q) is None]
    if ed_yes:
        reasons.append("ED 筛查存在阳性信号（体重/进食困扰或近 3 月暴食/催吐），"
                        "需专业评估后再开始训练")
    elif ed_unanswered:
        reasons.append("ED 筛查未完成，不得生成计划")

    # BMI / 体脂过轻 + 减脂目标（B2-5 item 5；R-2A-04：补体脂判据。
    # 体重趋势判据需 body_records 历史，属计划生成层职责，随 2B 落地）
    bmi = calc_bmi(p.weight_kg, p.height_cm)
    if bmi < 18.5 and p.primary_goal == "减脂":
        reasons.append(f"体重过轻（BMI={bmi}）不宜设定减脂目标，"
                       "建议先咨询医生或注册临床营养师")
    ESSENTIAL_FAT_FLOOR = {"male": 5.0, "female": 12.0}  # 必需体脂率下限（%）
    # R-2A-13：直接调用（未经 validate_profile）且 sex 非法时 .get 兜底
    # 跳过体脂判据——sex 合法性由 validate_profile 负责，不 here KeyError
    if p.primary_goal == "减脂" and p.body_fat_pct is not None:
        floor = ESSENTIAL_FAT_FLOOR.get(p.sex)
        if floor is not None and p.body_fat_pct < floor:
            reasons.append(
                f"体脂率（{p.body_fat_pct}%）低于必需体脂下限"
                f"（{'男' if p.sex == 'male' else '女'} {floor}%），"
                "不宜设定减脂目标，建议先咨询医生或注册临床营养师")

    # 不阻塞的提示（B2-5 item 6）
    if p.medications:
        cautions.append("您正在服用药物，生成计划前建议咨询医生确认运动与饮食安排")
    for injury in p.injuries:
        if injury in INJURY_CAUTIONS:
            cautions.append(INJURY_CAUTIONS[injury])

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
        "cautions": cautions,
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
# 序列化（持久化职责在 storage/ 模块，本层只做对象 ↔ dict 的纯转换）
# ---------------------------------------------------------------------------

def upcast_profile(d: dict) -> dict:
    """profile_json 载荷升级器（B2-8 item 1：读取时升级，v1→v2…链式）。

    - v1（2A 之前写入）：无 ed_* 筛查字段 → 补 None 并标记为 v2，
      由 validate_profile 拒绝（"ED 筛查必须补全"），不得静默当作已筛查；
    - 高于当前版本：拒绝读取（响亮失败，防止新数据被旧代码误读）。
    """
    d = dict(d)
    version = d.get("schema_version", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ValueError(f"profile schema_version 非法: {version!r}")
    if version > PROFILE_SCHEMA_VERSION:
        raise ValueError(
            f"profile schema_version {version} 高于当前支持的 "
            f"{PROFILE_SCHEMA_VERSION}，请升级应用后读取")
    if version < 2:
        d.setdefault("ed_weight_distress", None)
        d.setdefault("ed_binge_purge", None)
        d["schema_version"] = 2
    return d


def profile_to_dict(p: Profile) -> dict:
    """档案 → 可 JSON 化的 dict（供 storage 存入 profile_json 列）。

    B2-8：载荷内写入契约版本（与 user_profiles.schema_version 行版本列
    含义不同——那是行级乐观锁版本，这是 JSON 载荷的结构版本）。
    """
    d = asdict(p)
    d["schema_version"] = PROFILE_SCHEMA_VERSION
    return d


def profile_from_dict(d: dict) -> Profile:
    """dict → 档案（从 storage 读取后还原；读取侧先经 upcast 升级）。

    载荷契约版本（schema_version）是 JSON 层的结构版本，不属于 Profile
    字段，构造前剥离（版本 already 经 upcast_profile 校验/升级）。
    """
    d = upcast_profile(d)
    d.pop("schema_version", None)
    return Profile(**d)


# ---------------------------------------------------------------------------
# 测试
# ---------------------------------------------------------------------------
# 自验证测试用例见 ../tests/test_profile.py（unittest）。
# 开发约定：任何代码改动须先通过全部测试方可推送。
