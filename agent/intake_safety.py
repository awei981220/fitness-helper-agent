"""安全词表扫描（SAFETY_LEXICON）——采集消息前置体检，无 LLM、确定性输出。

背景（设计文档 §4.1.2，2026-12-09 定稿 v0.8）：用户自由发言中可能夹带健康
敏感信息（疾病、孕产、进食障碍、伤病、疼痛）。这些信息若被严格 parser 当
作"答非所问"丢弃，既不安全也错失采集机会；但误报（"我爸有高血压"被当成
用户本人患病）同样伤害信任。因此本模块做**分句归属判定**：

1. 按中文标点把消息切成独立分句，命中最小化到分句级；
2. 分句内：否定窗（"没有/没/无/不是…"≤6 字）→ 排除；纯归属句（家人/朋友…
   ≤8 字且无共现标记）→ 暂记 excluded，不进确认；
3. 归属分句**之后**的文本若出现共现标记（"也/同样/还有/我自己/本人"），
   按指代规则把该命中转回确认——"我爸有高血压，我也有"第二分句"我"+
   "也"同时成立。

确认产出 `ScanHit`（category/value/raw），由 orchestrator 入确认槽；
确认后入档的合并规则（如 diseases 有具体病名必移除"无"）在 orchestrator
一侧执行，本模块只管"该不该确认"。

日志纪律：只记类别计数，不记录命中的具体词（健康隐私最小化）。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from tools.profile import DISEASE_SYNONYMS

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 词表
# ---------------------------------------------------------------------------

# 疾病变体 → 标准名（由 DISEASE_SYNONYMS 反转；归一：小写+去首尾空白）
DISEASE_VARIANTS: dict[str, str] = {
    variant.strip().lower(): standard
    for standard, variants in DISEASE_SYNONYMS.items()
    for variant in variants
}

PREGNANCY_WORDS = ("怀孕", "孕期", "孕产", "产后", "哺乳")

# ED-暴食催吐（命中即触发就医引导式确认，不进常规采集确认）
ED_BINGE_WORDS = ("暴食", "暴饮暴食", "催吐", "吃完就吐")

# ED-进食困扰（确认时使用 ED 原题文案+后果提示）
ED_DISTRESS_WORDS = ("体重焦虑", "进食困扰", "怕胖", "节食过度")

# 伤病部位枚举 → 标准伤病值（"其他"为兜底）
_INJURY_CANONICAL: dict[str, str] = {
    "膝": "膝",
    "膝盖": "膝",
    "腰": "腰",
    "背": "腰",
    "肩颈": "肩颈",
    "颈椎": "肩颈",
    "肩膀": "肩颈",
    "手腕": "其他",
    "脚踝": "其他",
    "肘": "其他",
    "髋": "其他",
    "胸": "其他",
}

# 疼痛标记（子串匹配，value=None——疼痛只触发确认询问，不直接入档）
PAIN_WORDS = ("疼", "痛", "酸痛")

# 否定窗：命中词之前 N 字内出现即排除该命中
NEGATION_MARKERS = ("没有", "没", "无", "不是", "并未", "不曾")
NEGATION_WINDOW = 6

# 归属词：命中词之前 M 字内出现且句内无共现标记 → 暂记 excluded
ATTRIBUTION_WORDS = (
    "家人", "朋友", "老婆", "老公", "妻子", "丈夫",
    "爸", "妈", "父亲", "母亲", "同事", "对象", "亲戚",
)
ATTRIBUTION_WINDOW = 8

# 共现标记：句内出现 → 即使有归属词也进确认；"我"+共现标记
COOCCURRENCE_MARKERS = ("也", "同样", "还有", "我自己", "本人")

_SENTENCE_SPLIT_RE = re.compile(r"[。；，！？!?,;\n]+")

# 命中类别（与 ScanHit.category 一一对应）
CATEGORY_DISEASES = "diseases"
CATEGORY_PREGNANCY = "pregnancy"
CATEGORY_ED_BINGE = "ed_binge"
CATEGORY_ED_DISTRESS = "ed_distress"
CATEGORY_INJURIES = "injuries"
CATEGORY_PAIN = "pain"


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ScanHit:
    """一条待确认的安全命中。

    - category：六类之一（见 CATEGORY_* 常量）；
    - value：入档标准值（diseases/injuries 有值；pain 为 None；孕产/ED
      确认本身即动作，value 复用命中原词的标准化结果）；
    - raw：命中的原文片段，用于确认问句回显。
    """

    category: str
    value: str | None
    raw: str


# ---------------------------------------------------------------------------
# 扫描主体
# ---------------------------------------------------------------------------

def scan(text: str) -> list[ScanHit]:
    """对一条采集消息做安全词表扫描，返回需要确认的命中列表（去重）。

    纯函数：无 IO、无 LLM。同一 (category, value) 只保留首个命中。
    """
    sentences = [s for s in _SENTENCE_SPLIT_RE.split(text) if s.strip()]
    if not sentences:
        return []

    confirmed: list[ScanHit] = []
    excluded: list[tuple[int, ScanHit]] = []  # (分句序号, 命中)，待指代二次扫描

    for idx, sentence in enumerate(sentences):
        stripped = sentence.strip()
        hits = _match_sentence(stripped)
        if not hits:
            continue
        has_cooccur = any(m in stripped for m in COOCCURRENCE_MARKERS)
        for hit in hits:
            if _within_window(stripped, hit.raw, NEGATION_MARKERS, NEGATION_WINDOW):
                continue  # 否定窗 → 排除
            if (
                not has_cooccur
                and _within_window(stripped, hit.raw, ATTRIBUTION_WORDS, ATTRIBUTION_WINDOW)
            ):
                excluded.append((idx, hit))  # 纯归属 → 暂记，待指代二次扫描
                continue
            confirmed.append(hit)  # 肯定陈述或归属+共现 → 进确认

    # 指代二次扫描：归属分句之后的文本含共现标记 → 该命中也进确认
    if excluded:
        for idx, hit in excluded:
            following = "".join(sentences[idx + 1:])
            if any(m in following for m in COOCCURRENCE_MARKERS):
                confirmed.append(hit)

    # 去重：同 (category, value) 只留首个；pain 的 value 恒 None，靠 raw 去重
    seen: set[tuple[str, str | None]] = set()
    unique: list[ScanHit] = []
    for hit in confirmed:
        key = (hit.category, hit.value if hit.category != CATEGORY_PAIN else hit.raw)
        if key in seen:
            continue
        seen.add(key)
        unique.append(hit)

    # R-IL-77：完成日志降 debug——每条消息一条 INFO 扫描日志太吵；
    # 仍只记类别计数，不记命中词（健康隐私最小化）
    logger.debug(
        "安全扫描完成：%d 分句，确认 %d 项（diseases=%d pregnancy=%d "
        "ed_binge=%d ed_distress=%d injuries=%d pain=%d）",
        len(sentences),
        len(unique),
        sum(1 for h in unique if h.category == CATEGORY_DISEASES),
        sum(1 for h in unique if h.category == CATEGORY_PREGNANCY),
        sum(1 for h in unique if h.category == CATEGORY_ED_BINGE),
        sum(1 for h in unique if h.category == CATEGORY_ED_DISTRESS),
        sum(1 for h in unique if h.category == CATEGORY_INJURIES),
        sum(1 for h in unique if h.category == CATEGORY_PAIN),
    )
    return unique


# ---------------------------------------------------------------------------
# 分句内匹配
# ---------------------------------------------------------------------------

def _match_sentence(sentence: str) -> list[ScanHit]:
    """在单个分句内找全部词表命中（不含归属/否定判定）。"""
    hits: list[ScanHit] = []
    lowered = sentence.lower()

    for variant, standard in DISEASE_VARIANTS.items():
        pos = lowered.find(variant)
        if pos >= 0:
            hits.append(ScanHit(CATEGORY_DISEASES, standard, sentence[pos:pos + len(variant)]))

    for word in PREGNANCY_WORDS:
        pos = sentence.find(word)
        if pos >= 0:
            hits.append(ScanHit(CATEGORY_PREGNANCY, word, word))

    for word in ED_BINGE_WORDS:
        pos = sentence.find(word)
        if pos >= 0:
            hits.append(ScanHit(CATEGORY_ED_BINGE, word, word))

    for word in ED_DISTRESS_WORDS:
        pos = sentence.find(word)
        if pos >= 0:
            hits.append(ScanHit(CATEGORY_ED_DISTRESS, word, word))

    for word, canonical in _INJURY_CANONICAL.items():
        pos = sentence.find(word)
        if pos >= 0:
            hits.append(ScanHit(CATEGORY_INJURIES, canonical, word))

    for word in PAIN_WORDS:
        pos = sentence.find(word)
        if pos >= 0:
            hits.append(ScanHit(CATEGORY_PAIN, None, word))
            break  # 疼痛标记多个重叠（疼/酸痛），命中一个即可

    return hits


def _within_window(sentence: str, raw: str, markers: tuple[str, ...], window: int) -> bool:
    """命中词之前 window 字内是否出现任一标记词。

    窗口从命中词起点向前取，含边界；raw 必须确实存在于 sentence 中。
    """
    pos = sentence.find(raw)
    if pos < 0:
        return False
    prefix = sentence[max(0, pos - window):pos]
    return any(marker in prefix for marker in markers)
