"""采集 LLM 辅助层（extract / phrase）——设计文档 §4.2/§4.3/§7/§8。

职责边界：
- 本模块**只做**"调一次模型 → 解析/清洗契约 JSON"，输出强度校验由
  orchestrator 按 §8 执行；非 JSON / 结构非法 / 任何非取消异常 → 返回
  None（§7 静默降级，不抛给编排层）；仅 CancelledError 放行。
- 每轮至多 1 次 LLM 调用（R-IL-02）；重试只存在于适配器层。
- 固定过渡句/回采前缀/常驻提示全部收敛为本模块常量（R-IL-42/43），
  LLM 无旁路通道。

日志纪律（§11/§7）：只记错误类型/字段名/耗时，不记用户原文与提取值。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field as dc_field
from typing import Any

from agent.intake import IntakeField
from agent.llm import LLMPort

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 固定文案（服务端唯一权威，R-IL-42/43/49）
# ---------------------------------------------------------------------------

TRANSITION_ADOPTED = "好的，已记录。"
TRANSITION_CONTINUE = "收到，我们继续。"
TRANSITION_SIDE = "好的，来看你的问题。"
TRANSITION_CONFIRM = "好的，请确认一下。"

RESUME_PREFIX_ADOPTED = "（继续采集："
RESUME_PREFIX_BACK = "（回到刚才的问题："

RESET_HINT = "（如需修改已填内容，回复「重置」）"

SIDE_ANSWER_FALLBACK = (
    "这个问题等你的档案建立后，我再结合你的情况详细解答"
)
# 元问题固定口径（v0.9 R-IL-76）："为什么问这个"类问题不检索不生成，
# 直接固定说明
META_ANSWER = "这些问题用于评估你的健康状况，确保训练计划安全。"
HEALTH_GATE_FALLBACK = (
    "你提到的内容涉及健康状况，我先帮你记录，具体情况建议咨询医生，"
    "档案建立后我会结合你的情况给出更稳妥的建议。"
)

SCAN_CONFIRM_PROMPT_SELF = (
    "是你本人还是家人的情况？本人请回复「确认」，家人请回复「取消」"
)
ED_CONSEQUENCE_NOTE = (
    "（注意：确认「是」后将无法生成训练计划，建议先咨询专业人士）"
)

SIDE_ANSWER_MAX_CHARS = 300
PHRASE_MAX_CHARS = 200


# ---------------------------------------------------------------------------
# extract 输出契约（§4.2）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ExtractResult:
    """清洗后的 extract 契约。fields 只含待采字段（未知键/已答键已丢弃）。"""

    fields: dict[str, dict[str, Any]] = dc_field(default_factory=dict)
    side_q: str = ""
    side_answer: str = ""


_EXTRACT_SYSTEM = """你是健身助手档案采集的信息提取器。用户正在按字段建立健身档案，可能一条消息里同时回答当前题目、提前回答后续题目、或插入一个与采集无关的问题。

只输出 JSON（不要 markdown 代码块，不要任何其他文字），结构：
{
  "fields": {
    "<字段名>": {"value": "<原始字符串或字符串数组>", "evidence": "<用户原文中支持该取值的片段>"}
  },
  "side_q": "<插话问题文本，无则空串>",
  "side_answer": "<插话回答，可空，不超过300字，仅依据给定材料>"
}

规则：
- 只能填写以下待采字段（含别名解释），其余内容忽略：
{field_table}
- value 一律是原始字符串（多选字段给字符串数组），不要换算单位、不要改写。
- evidence 必须是用户原文里能直接看到该取值的片段；推断/猜测的值 evidence 会支撑不住，宁可不填。
- side_answer 只依据 <knowledge> 中的材料回答；材料未覆盖则留空串（服务端有固定话术）。
- 不要把采集题目写进 side_answer。
{knowledge_section}"""


def _field_table(fields: list[IntakeField]) -> str:
    lines = []
    for f in fields:
        parts = [f"问题：{f.question}"]
        if f.options:
            parts.append("合法选项：" + "、".join(f.options))
        if f.aliases:
            parts.append("别名：" + "、".join(
                f"{k}→{v}" for k, v in f.aliases.items()))
        if f.multi:
            parts.append("多选字段（数组）")
        lines.append(f"- {f.name}：" + "；".join(parts))
    return "\n".join(lines)


def _strip_code_fence(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _coerce_fields(raw: Any, pending_names: set[str]
                   ) -> dict[str, dict[str, Any]] | None:
    """fields 清洗：结构非法返回 None（整体降级）；未知键丢弃。"""
    if not isinstance(raw, dict):
        return None
    cleaned: dict[str, dict[str, Any]] = {}
    for name, payload in raw.items():
        if name not in pending_names:
            continue
        if not isinstance(payload, dict):
            continue
        value = payload.get("value")
        evidence = payload.get("evidence")
        if isinstance(value, (list, tuple)):
            if not all(isinstance(v, str) for v in value):
                continue
            value = list(value)
        elif not isinstance(value, str):
            continue
        if not isinstance(evidence, str):
            continue
        cleaned[name] = {"value": value, "evidence": evidence}
    return cleaned


async def extract(llm: LLMPort,
                  text: str,
                  pending_fields: list[IntakeField],
                  knowledge_blocks: list[str] | None = None,
                  *, trace_id: str | None = None,
                  ) -> ExtractResult | None:
    """抽取一轮采集消息。失败（含非 JSON/结构非法/LLM 错误）返回 None。

    每轮至多 1 次 LLM 调用；CancelledError 放行，其余异常静默降级
    （降级日志记 trace_id，R-IL-77）。
    """
    if not pending_fields:
        return ExtractResult()
    pending_names = {f.name for f in pending_fields}
    knowledge_section = ""
    if knowledge_blocks:
        knowledge_section = (
            "\n<knowledge>\n" + "\n\n".join(knowledge_blocks)
            + "\n</knowledge>\n回答插话只能引用上述材料，并在文中标注 [K1]/[K2]… 来源。"
        )
    system = (_EXTRACT_SYSTEM
              .replace("{field_table}", _field_table(pending_fields))
              .replace("{knowledge_section}", knowledge_section))
    try:
        raw = await llm.complete(
            system, [{"role": "user", "content": text}])
        payload = json.loads(_strip_code_fence(raw))
    except asyncio.CancelledError:
        raise
    except Exception as e:  # LLMError 与非 JSON/结构非法统一静默降级（§7）
        logger.warning("extract 降级：%s（trace_id=%s）",
                       type(e).__name__, trace_id)
        return None
    if not isinstance(payload, dict):
        return None
    fields = _coerce_fields(payload.get("fields", {}), pending_names)
    if fields is None:
        return None
    side_q = payload.get("side_q", "")
    side_answer = payload.get("side_answer", "")
    if not isinstance(side_q, str):
        side_q = ""
    if not isinstance(side_answer, str):
        side_answer = ""
    if len(side_answer) > SIDE_ANSWER_MAX_CHARS:
        side_answer = side_answer[:SIDE_ANSWER_MAX_CHARS]
    return ExtractResult(fields=fields, side_q=side_q.strip(),
                         side_answer=side_answer.strip())


# ---------------------------------------------------------------------------
# phrase 输出契约（§4.3，仅新会话首问一次）
# ---------------------------------------------------------------------------

_PHRASE_SYSTEM = """你是健身助手的话术润色器。把下面的档案采集首问改写得更自然、友好，要求：
- 仍是同一个问题，含义与合法选项不变；
- 不超过 200 字，结尾必须是中文问号「？」；
- 必须保留题面核心词（见下方「核心词」至少其一）；
- 只输出改写后的问句本身，不要解释、不要加其他内容。

待问字段：{name}
原题：{question}
合法选项：{options}
核心词：{keywords}
已收集：{collected}"""


_KEYWORD_FILLER = (
    "您的", "是否", "请问", "一下", "多少", "什么", "几个", "几项",
)
_KEYWORD_RE = re.compile(r"[一-鿿]+")


# 字段核心词表（v0.9 R-IL-69）：phrase 白名单闸门用；按字段配置避免把
# "您的"等填充词整段并入关键词（旧实现对"您的生理性别是"整段判重，
# 闸门过严）；无表项字段回退题面启发式
_FIELD_KEYWORDS: dict[str, tuple[str, ...]] = {
    "sex": ("生理性别", "性别"),
    "age": ("年龄",),
    "height_cm": ("身高",),
    "weight_kg": ("体重",),
    "diseases": ("基础疾病", "疾病"),
    "injuries": ("伤病", "伤病部位"),
    "medications": ("药物", "服药"),
    "pregnancy": ("孕产期", "孕产"),
    "ed_weight_distress": ("体重", "进食"),
    "ed_binge_purge": ("暴食", "催吐"),
    "primary_goal": ("训练主目标", "目标"),
    "goal_horizon_weeks": ("周期", "周"),
    "environment": ("训练环境", "环境"),
    "days_per_week": ("天数", "每周"),
    "session_minutes": ("时长", "每次"),
    "experience": ("训练经验", "经验"),
    "daily_activity": ("日常活动", "活动量"),
    "dietary_restrictions": ("饮食禁忌", "禁忌"),
    "eat_out_freq": ("外食频率", "外食"),
}


def question_keywords(name: str, question: str) -> list[str]:
    """字段核心词（白名单闸门用，R-IL-51/58/69）：优先查字段配置表，
    无表项回退题面启发式（整段中文 run，剔除填充词）。"""
    configured = _FIELD_KEYWORDS.get(name)
    if configured is not None:
        return list(configured)
    words: list[str] = []
    for run in _KEYWORD_RE.findall(question):
        if len(run) < 2 or run in _KEYWORD_FILLER:
            continue
        words.append(run)
    return words


def phrase_gate_passes(output: str, keywords: list[str]) -> bool:
    """白名单闸门：必须含「？」且含至少一个题面核心词。"""
    return ("？" in output
            and any(k in output for k in keywords))


async def phrase(llm: LLMPort,
                 next_field: IntakeField,
                 collected_labels: list[str] | None = None,
                 *, trace_id: str | None = None,
                 ) -> str:
    """生成首问自然文案；任何失败/闸门不通过 → 回落固定题目
    （降级日志记 trace_id，R-IL-77）。"""
    keywords = question_keywords(next_field.name, next_field.question)
    system = _PHRASE_SYSTEM.format(
        name=next_field.name,
        question=next_field.question,
        options="、".join(next_field.options) if next_field.options else "（开放作答）",
        keywords="、".join(keywords) if keywords else next_field.name,
        collected="、".join(collected_labels or []) or "（暂无）",
    )
    try:
        raw = await llm.complete(
            system, [{"role": "user",
                      "content": f"请改写这条采集首问：{next_field.question}"}])
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("phrase 降级：%s（trace_id=%s）",
                       type(e).__name__, trace_id)
        return next_field.question
    output = raw.strip()
    if not output or len(output) > PHRASE_MAX_CHARS:
        return next_field.question
    if not phrase_gate_passes(output, keywords):
        logger.info("phrase 闸门未通过，回落固定题目：%s", next_field.name)
        return next_field.question
    return output


# ---------------------------------------------------------------------------
# §8 证据强度（orchestrator 判定用）
# ---------------------------------------------------------------------------

_EVIDENCE_NOISE_RE = re.compile(r"[\s，。；、！？!?,;·…~～]+")


def normalize_evidence_text(s: str) -> str:
    """evidence 归一：去空白/常见标点、小写（§8.1）。"""
    return _EVIDENCE_NOISE_RE.sub("", s).lower()


def evidence_supports(candidate: str, evidence: str) -> bool:
    """归一后 candidate 字面出现在 evidence 中 → 直接支撑（自动采用）。"""
    if not candidate:
        return False
    return normalize_evidence_text(candidate) in normalize_evidence_text(evidence)
