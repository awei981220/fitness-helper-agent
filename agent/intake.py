"""采集状态机（2B/B2-3，确定性采集控制；设计文档 §4.4 落地）。

核心决策：必填字段按序逐题采集，LLM 不参与采集逻辑（不漏问、不多问、
格式合法由解析器保证）；进度由当前档案推导 + 会话内工作字典续跑
（进程重启重新采集，决策 Z6，模块头注明）。

采集智能化设计（2026-12-09，v0.8 评审收口）扩展：
- IntakeField 携带元数据（options/multi/aliases），extract 契约按
  元数据校验（原始字符串进 parser，类型边界清晰）；
- diseases/injuries 解析时归一 + 枚举校验，存标准名（根因一修复：
  字段级与档案级校验对齐，"胃病"类输入当场重问）；
- 新增 feed_parsed（逐字段独立采用）与 retract（恢复路径撤回字段）；
- pregnancy 跨字段校验（male+孕产当场重问，R-IL-20）；
- 白名单枚举模糊匹配（difflib ≥0.6 且与次高差 >0.1，健康枚举禁用，
  R-IL-07/21）。

每步输出三元组 (状态, 载荷)：
- ("question", 问题文案)：继续采集；
- ("parse_error", 重问提示)：解析失败，同一问题重问一次；
- ("done", 答案字典)：必填项收齐（组装/校验/红线在编排层完成）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, Callable

from tools.profile import (
    VALID_ACTIVITY, VALID_DISEASES, VALID_EAT_OUT, VALID_ENVIRONMENTS,
    VALID_EXPERIENCE, VALID_GOALS, VALID_INJURIES, normalize_diseases,
    normalize_injuries,
)

ParseResult = tuple[str, Any]  # ("ok", value) / ("error", 提示文案)

# 模糊匹配白名单（设计 §9，低风险枚举）；diseases/injuries 禁用。
FUZZY_FIELDS = frozenset({
    "primary_goal", "environment", "session_minutes", "experience",
    "daily_activity", "eat_out_freq",
})
FUZZY_RATIO_MIN = 0.6
FUZZY_MARGIN = 0.1  # 与次高候选差须严格大于


class _ParseError(ValueError):
    pass


def _parse_enum(options: list[str], label: str) -> Callable[[str], Any]:
    def parse(raw: str) -> str:
        v = raw.strip()
        if v in options:
            return v
        raise _ParseError(f"{label}请输入以下之一：{' / '.join(options)}")
    return parse


def _parse_sex(raw: str) -> str:
    v = raw.strip().lower()
    if v in ("男", "男性", "male", "m"):
        return "male"
    if v in ("女", "女性", "female", "f"):
        return "female"
    raise _ParseError("性别请输入：男 / 女")


def _parse_age(raw: str) -> int:
    try:
        v = int(raw.strip())
    except ValueError:
        raise _ParseError("年龄请输入数字（岁）")
    if not 18 <= v <= 100:
        raise _ParseError("年龄须在 18-100 范围内（D7）")
    return v


def _parse_height(raw: str) -> float:
    try:
        v = float(raw.strip())
    except ValueError:
        raise _ParseError("身高请输入数字（cm）")
    if not 100 <= v <= 250:
        raise _ParseError("身高应在 100-250 cm 范围内")
    return v


def _parse_weight(raw: str) -> float:
    try:
        v = float(raw.strip())
    except ValueError:
        raise _ParseError("体重请输入数字（kg）")
    if not 20 <= v <= 300:
        raise _ParseError("体重应在 20-300 kg 范围内")
    return v


def _split_list(raw: str) -> list[str]:
    parts = [p.strip() for p in raw.replace("，", "、").replace(",", "、")
             .replace("/", "、").split("、")]
    return [p for p in parts if p]


def _parse_list(label: str) -> Callable[[str], list]:
    def parse(raw: str) -> list:
        parts = _split_list(raw)
        if not parts:
            raise _ParseError(f"{label}请至少选择一项")
        return parts
    return parse


def _parse_diseases(raw: str) -> list:
    """疾病解析：切分 → 同义词归一 → 枚举校验（未知名称当场重问，
    存归一后的标准名，与 validate_profile / 红线判定口径一致）。"""
    parts = _split_list(raw)
    if not parts:
        raise _ParseError("疾病请至少选择一项")
    norm = normalize_diseases(parts)
    for name in norm:
        if name not in VALID_DISEASES:
            raise _ParseError(
                f"疾病请从以下选择：{' / '.join(VALID_DISEASES)}"
                "（多项用、分隔）")
    return norm


def _parse_injuries(raw: str) -> list:
    """伤病解析：切分 → 同义归一（R-IL-79，"膝盖"→"膝"直接入档，不靠
    扫描兜底）→ 枚举校验（存标准值，未知名称当场重问）。"""
    parts = _split_list(raw)
    if not parts:
        raise _ParseError("伤病请至少选择一项")
    norm = normalize_injuries(parts)
    for name in norm:
        if name not in VALID_INJURIES:
            raise _ParseError(
                f"伤病请从以下选择：{' / '.join(VALID_INJURIES)}"
                "（多项用、分隔）")
    return norm


def _parse_medications(raw: str) -> str | None:
    v = raw.strip()
    if v in ("无", "否", "没有", "无药物", ""):
        return None
    return v


def _parse_bool(label: str) -> Callable[[str], bool]:
    def parse(raw: str) -> bool:
        v = raw.strip().lower()
        if v in ("是", "有", "y", "yes", "true", "1"):
            return True
        if v in ("否", "无", "没有", "n", "no", "false", "0"):
            return False
        raise _ParseError(f"{label}请回答：是 / 否")
    return parse


def _parse_horizon(raw: str) -> int:
    try:
        v = int(raw.strip())
    except ValueError:
        raise _ParseError("期望周期请输入数字（周）")
    if not 4 <= v <= 52:
        raise _ParseError("期望周期应在 4-52 周范围内")
    return v


def _parse_days(raw: str) -> int:
    try:
        v = int(raw.strip())
    except ValueError:
        raise _ParseError("每周可练天数请输入数字")
    if not 2 <= v <= 6:
        raise _ParseError("每周可练天数应在 2-6 天范围内")
    return v


@dataclass(frozen=True)
class IntakeField:
    name: str
    question: str
    parser: Callable[[str], Any]
    options: tuple[str, ...] = ()        # 枚举字段合法选项（元数据契约）
    multi: bool = False                  # 是否多选（值以字符串数组进入）
    aliases: dict[str, str] = field(     # 唯一同义表：口语别名 → 标准值
        default_factory=dict)            # （歧义口语不设别名，走确认槽）


# 必填字段按序采集（对齐 tools/profile.py 校验规则；选填项不逐题采集）
INTAKE_FIELDS: tuple[IntakeField, ...] = (
    IntakeField("sex", "您的生理性别（男/女）？", _parse_sex),
    IntakeField("age", "您的年龄（岁）？", _parse_age),
    IntakeField("height_cm", "您的身高（cm）？", _parse_height),
    IntakeField("weight_kg", "您的体重（kg）？", _parse_weight),
    IntakeField("diseases", "是否有基础疾病（无/高血压/糖尿病/心脏病/其他，"
                            "多项用、分隔）？", _parse_diseases,
                options=tuple(VALID_DISEASES), multi=True),
    IntakeField("injuries", "是否有伤病部位（无/膝/腰/肩颈/其他，多项用、"
                            "分隔）？", _parse_injuries,
                options=tuple(VALID_INJURIES), multi=True),
    IntakeField("medications", "是否长期服用药物（无/具体说明）？",
                _parse_medications),
    IntakeField("pregnancy", "是否处于孕产期（是/否）？", _parse_bool("孕产期")),
    IntakeField("ed_weight_distress", "近期是否因体重或进食感到困扰（是/否）？",
                _parse_bool("体重/进食困扰")),
    IntakeField("ed_binge_purge", "近 3 个月是否有暴食或催吐行为（是/否）？",
                _parse_bool("暴食/催吐")),
    IntakeField("primary_goal", "您的训练主目标（增肌/减脂/力量提升/"
                                "体能改善/维持健康）？",
                _parse_enum(VALID_GOALS, "主目标"), options=tuple(VALID_GOALS),
                aliases={"练肌肉": "增肌", "长肌肉": "增肌", "减肥": "减脂",
                         "瘦身": "减脂", "降体脂": "减脂", "涨力量": "力量提升",
                         "提升体能": "体能改善", "保持健康": "维持健康"}),
    IntakeField("goal_horizon_weeks", "期望周期（周，4-52）？", _parse_horizon),
    IntakeField("environment", "训练环境（商业健身房/居家+哑铃/居家徒手）？",
                _parse_enum(VALID_ENVIRONMENTS, "训练环境"),
                options=tuple(VALID_ENVIRONMENTS),
                aliases={"健身房": "商业健身房", "商健": "商业健身房",
                         "家里哑铃": "居家+哑铃", "在家徒手": "居家徒手",
                         "家里徒手": "居家徒手"}),
    IntakeField("days_per_week", "每周可练几天（2-6）？", _parse_days),
    IntakeField("session_minutes", "每次训练时长（<30 / 30-60 / 60-90）？",
                _parse_enum(["<30", "30-60", "60-90"], "每次时长"),
                options=("<30", "30-60", "60-90"),
                aliases={"半小时": "30-60", "半小时以内": "<30",
                         "一小时": "60-90", "一小时左右": "60-90"}),
    IntakeField("experience", "训练经验（新手(<6月)/进阶(6月-2年)/老手(>2年)）？",
                _parse_enum(VALID_EXPERIENCE, "训练经验"),
                options=tuple(VALID_EXPERIENCE),
                aliases={"新手": "新手(<6月)", "刚开始练": "新手(<6月)",
                         "入门": "新手(<6月)", "进阶": "进阶(6月-2年)",
                         "练过": "进阶(6月-2年)",
                         "老手": "老手(>2年)", "练了很多年": "老手(>2年)"}),
    IntakeField("daily_activity", "日常活动量（久坐/轻度活动/中度活动/"
                                  "体力工作）？",
                _parse_enum(VALID_ACTIVITY, "日常活动量"),
                options=tuple(VALID_ACTIVITY),
                aliases={"坐办公室": "久坐", "天天坐着": "久坐",
                         "偶尔走动": "轻度活动", "经常走动": "中度活动",
                         "体力活": "体力工作", "干体力活": "体力工作"}),
    IntakeField("dietary_restrictions", "饮食禁忌（无/素食/清真/过敏等，多项用、"
                                        "分隔）？", _parse_list("饮食禁忌"),
                multi=True),
    IntakeField("eat_out_freq", "外食频率（几乎自己做饭/每周外食1-3次/"
                                "经常外食）？",
                _parse_enum(VALID_EAT_OUT, "外食频率"),
                options=tuple(VALID_EAT_OUT),
                aliases={"基本自己做": "几乎自己做饭", "都自己做": "几乎自己做饭",
                         "偶尔外食": "每周外食1-3次", "天天外卖": "经常外食",
                         "常点外卖": "经常外食"}),
)


_FIELD_NAMES = frozenset(f.name for f in INTAKE_FIELDS)
_BY_NAME = {f.name: f for f in INTAKE_FIELDS}

# 自由文本字段（v0.9 R-IL-81）：parser 接受任意非空文本，确认槽的
# 精确确认词必须先于试解析判定，防止"确认"被当答案写入档案
FREE_TEXT_FIELDS = frozenset(("medications", "dietary_restrictions"))


def alias_lookup(field_name: str, raw: str) -> str | None:
    """唯一同义表精确命中 → 标准值；未配置或无命中返回 None。"""
    aliases = _BY_NAME[field_name].aliases
    return aliases.get(raw.strip())


def fuzzy_resolve(field_name: str, raw: str) -> str | None:
    """白名单枚举模糊匹配（设计 §9）：ratio ≥0.6 且与次高差 >0.1
    （唯一最优）才命中；并列/低分返回 None（走重问）。健康枚举不在
    白名单内（FUZZY_FIELDS），调用方传入即返回 None。"""
    if field_name not in FUZZY_FIELDS:
        return None
    options = _BY_NAME[field_name].options
    if not options:
        return None
    needle = raw.strip()
    scored = sorted(
        ((SequenceMatcher(None, needle, opt).ratio(), opt)
         for opt in options), reverse=True)
    best_score, best_opt = scored[0]
    second = scored[1][0] if len(scored) > 1 else 0.0
    if best_score >= FUZZY_RATIO_MIN and best_score - second > FUZZY_MARGIN:
        return best_opt
    return None


class IntakeStateMachine:
    """必填字段按序采集（确定性控制，LLM 只负责 extract/phrase 辅助）。

    工作字典从既有档案续跑（档案字段只增不减，旧档案可直接续采
    新增必填项）；非采集字段（如 schema_version）一律忽略；
    feed 返回 (status, payload) 三元语义见模块头注。
    """

    def __init__(self, existing_profile: dict | None = None) -> None:
        self._answers: dict[str, Any] = {
            k: v for k, v in (existing_profile or {}).items()
            if k in _FIELD_NAMES
        }

    def next_question(self) -> tuple[str, str] | None:
        """(字段名, 问题文案)；None = 采集完成。"""
        for f in INTAKE_FIELDS:
            if f.name not in self._answers:
                return f.name, f.question
        return None

    def _check_cross_field(self, name: str, value: Any) -> None:
        """跨字段校验（R-IL-20）：parser 保持单字段纯函数，跨字段
        规则在此收口——male + 孕产"是"当场重问，不滞留到最终校验。"""
        if (name == "pregnancy" and value is True
                and self._answers.get("sex") == "male"):
            raise _ParseError("孕产期仅适用于女性档案，请重新确认")

    def feed(self, raw: str) -> tuple[str, Any]:
        nxt = self.next_question()
        if nxt is None:
            return "done", self._answers
        name, question = nxt
        field = _BY_NAME[name]
        try:
            value = field.parser(raw)
            self._check_cross_field(name, value)
        except _ParseError as e:
            return "parse_error", f"{e}（重新回答：{question}）"
        self._answers[name] = value
        follow = self.next_question()
        if follow is None:
            return "done", self._answers
        return "question", follow[1]

    def feed_parsed(self, parsed: dict[str, Any]) -> dict:
        """逐字段独立采用（设计 §5/§8/§17）：每个字段独立过 parser +
        跨字段校验，任一失败不影响其余；已答字段忽略；未知键丢弃。

        parsed 值为原始字符串（多选字段可传字符串数组，经 "、" join）。
        返回 {"adopted": [字段名...], "failed": {字段名: 提示}}。
        """
        adopted: list[str] = []
        failed: dict[str, str] = {}
        for f in INTAKE_FIELDS:  # 按采集顺序，推进确定性
            if f.name not in parsed or f.name in self._answers:
                continue
            raw = parsed[f.name]
            if f.multi and isinstance(raw, (list, tuple)):
                raw = "、".join(str(p) for p in raw)
            try:
                value = f.parser(str(raw))
                self._check_cross_field(f.name, value)
            except _ParseError as e:
                failed[f.name] = str(e)
                continue
            self._answers[f.name] = value
            adopted.append(f.name)
        return {"adopted": adopted, "failed": failed}

    def retract(self, field: str) -> None:
        """恢复路径撤回字段（仅内存，不写库）；未知字段静默忽略。"""
        self._answers.pop(field, None)

    def set_answer(self, field: str, value: Any) -> None:
        """扫描确认/预填直接写档（设计 §6.4 step 3，R-IL-45）：value 是
        已过本地校验的标准值，跳过 parser；未知字段静默忽略。"""
        if field in _FIELD_NAMES:
            self._answers[field] = value

    def try_parse(self, raw: str) -> bool:
        """无副作用试解析当前题（v0.9 R-IL-62）：parser + 跨字段校验
        试跑，不写状态。无当前题（已收齐）返回 False。"""
        nxt = self.next_question()
        if nxt is None:
            return False
        field = _BY_NAME[nxt[0]]
        try:
            value = field.parser(raw)
            self._check_cross_field(nxt[0], value)
        except _ParseError:
            return False
        return True

    @property
    def progress(self) -> str:
        done = sum(1 for f in INTAKE_FIELDS if f.name in self._answers)
        return f"{done}/{len(INTAKE_FIELDS)}"

    @property
    def answers(self) -> dict:
        return dict(self._answers)
