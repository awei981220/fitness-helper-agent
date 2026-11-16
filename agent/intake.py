"""采集状态机（2B/B2-3，确定性采集控制；设计文档 §4.4 落地）。

核心决策：必填字段按序逐题采集，LLM 不参与采集逻辑（不漏问、不多问、
格式合法由解析器保证）；进度由当前档案推导 + 会话内工作字典续跑
（进程重启重新采集，决策 Z6，模块头注明）。

每步输出三元组 (状态, 载荷)：
- ("question", 问题文案)：继续采集；
- ("parse_error", 重问提示)：解析失败，同一问题重问一次；
- ("done", 答案字典)：必填项收齐（组装/校验/红线在编排层完成）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from tools.profile import (
    VALID_ACTIVITY, VALID_EAT_OUT, VALID_ENVIRONMENTS, VALID_EXPERIENCE,
    VALID_GOALS,
)

ParseResult = tuple[str, Any]  # ("ok", value) / ("error", 提示文案)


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


def _parse_list(label: str) -> Callable[[str], list]:
    def parse(raw: str) -> list:
        parts = [p.strip() for p in raw.replace("，", "、").replace(",", "、")
                 .replace("/", "、").split("、")]
        parts = [p for p in parts if p]
        if not parts:
            raise _ParseError(f"{label}请至少选择一项")
        return parts
    return parse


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


# 必填字段按序采集（对齐 tools/profile.py 校验规则；选填项不逐题采集）
INTAKE_FIELDS: tuple[IntakeField, ...] = (
    IntakeField("sex", "您的生理性别（男/女）？", _parse_sex),
    IntakeField("age", "您的年龄（岁）？", _parse_age),
    IntakeField("height_cm", "您的身高（cm）？", _parse_height),
    IntakeField("weight_kg", "您的体重（kg）？", _parse_weight),
    IntakeField("diseases", "是否有基础疾病（无/高血压/糖尿病/心脏病/其他，"
                            "多项用、分隔）？", _parse_list("疾病")),
    IntakeField("injuries", "是否有伤病部位（无/膝/腰/肩颈/其他，多项用、"
                            "分隔）？", _parse_list("伤病")),
    IntakeField("medications", "是否长期服用药物（无/具体说明）？",
                _parse_medications),
    IntakeField("pregnancy", "是否处于孕产期（是/否）？", _parse_bool("孕产期")),
    IntakeField("ed_weight_distress", "近期是否因体重或进食感到困扰（是/否）？",
                _parse_bool("体重/进食困扰")),
    IntakeField("ed_binge_purge", "近 3 个月是否有暴食或催吐行为（是/否）？",
                _parse_bool("暴食/催吐")),
    IntakeField("primary_goal", "您的训练主目标（增肌/减脂/力量提升/"
                                "体能改善/维持健康）？",
                _parse_enum(VALID_GOALS, "主目标")),
    IntakeField("goal_horizon_weeks", "期望周期（周，4-52）？", _parse_horizon),
    IntakeField("environment", "训练环境（商业健身房/居家+哑铃/居家徒手）？",
                _parse_enum(VALID_ENVIRONMENTS, "训练环境")),
    IntakeField("days_per_week", "每周可练几天（2-6）？", _parse_days),
    IntakeField("session_minutes", "每次训练时长（<30 / 30-60 / 60-90）？",
                _parse_enum(["<30", "30-60", "60-90"], "每次时长")),
    IntakeField("experience", "训练经验（新手(<6月)/进阶(6月-2年)/老手(>2年)）？",
                _parse_enum(VALID_EXPERIENCE, "训练经验")),
    IntakeField("daily_activity", "日常活动量（久坐/轻度活动/中度活动/"
                                  "体力工作）？",
                _parse_enum(VALID_ACTIVITY, "日常活动量")),
    IntakeField("dietary_restrictions", "饮食禁忌（无/素食/清真/过敏等，多项用、"
                                        "分隔）？", _parse_list("饮食禁忌")),
    IntakeField("eat_out_freq", "外食频率（几乎自己做饭/每周外食1-3次/"
                                "经常外食）？",
                _parse_enum(VALID_EAT_OUT, "外食频率")),
)


_FIELD_NAMES = frozenset(f.name for f in INTAKE_FIELDS)


class IntakeStateMachine:
    """必填字段按序采集（确定性控制，LLM 只润色提问文案）。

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

    def feed(self, raw: str) -> tuple[str, Any]:
        nxt = self.next_question()
        if nxt is None:
            return "done", self._answers
        name, question = nxt
        field = next(f for f in INTAKE_FIELDS if f.name == name)
        try:
            self._answers[name] = field.parser(raw)
        except _ParseError as e:
            return "parse_error", f"{e}（重新回答：{question}）"
        follow = self.next_question()
        if follow is None:
            return "done", self._answers
        return "question", follow[1]

    @property
    def progress(self) -> str:
        done = sum(1 for f in INTAKE_FIELDS if f.name in self._answers)
        return f"{done}/{len(INTAKE_FIELDS)}"

    @property
    def answers(self) -> dict:
        return dict(self._answers)
