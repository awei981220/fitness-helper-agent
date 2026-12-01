"""输出校验器（2B/B2-3 item 4）：真实组件，非提示词自律。

校验维度：
1. 数字可溯——文本中的每个数字必须能在"允许数字集"中找到（容忍
   四舍五入 0.5）；允许数字集由编排层从工具结果与计划 JSON 收集
   （数字来自工具、来源可溯）；
2. 免责声明齐备——必须包含"非医疗建议"标记（require_disclaimer）。

失败返回原因列表（空 = 通过）；编排层据此执行"重写一次 → 仍失败
拒答并给出对应引导"（B2-3 item 4）。
"""

from __future__ import annotations

import re

DISCLAIMER_MARK = "非医疗建议"
_NUMBER_TOLERANCE = 0.51  # 工具结果多为整数，LLM 四舍五入容忍 ±0.5

_NUM_RE = re.compile(r"\d+(?:\.\d+)?")

# ⑥-3：知识引用完整性——输出 [K#] 必须命中本轮给定编号，越界/伪造硬失败。
_CITATION_RE = re.compile(r"\[K(\d+)\]")


def extract_citations(text: str) -> list[str]:
    """返回文本中出现的引用编号（去重、保持首次出现顺序），如 ``["K1"]``。"""
    seen: list[str] = []
    for match in _CITATION_RE.finditer(text or ""):
        key = f"K{match.group(1)}"
        if key not in seen:
            seen.append(key)
    return seen

# R-2B-19：中文数字须纳入可溯校验（"十二周"/"三组"不能只检阿拉伯数字）。
# 误报控制：裸数字字（一二两三四五六七八九）仅在紧跟常见量词时命中；
# 含十/百/千/万的序列本身即数值，直接命中。
_CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000}
_CN_QUANTIFIER_RE = re.compile(
    r"(?P<num>[零一二两三四五六七八九十百千万]+)"
    r"(?P<unit>周|星期|天|日|个月|月|年|组|次|餐|顿|个|分钟|小时|克|千卡|"
    r"公斤|千克|斤|步|公里|千米|杯|片|勺|碗|毫升)")
_CN_NUM_RE = re.compile(r"[零一二两三四五六七八九十百千万]{2,}")

# R-2B-19：免责声明防反向声明——含标记但被紧邻否定词掏空语义即失败。
_DISCLAIMER_NEG_RE = re.compile(
    r"(?:不是|并非|不构成|不属于|不能替代|不能视为)[^。；\n]{0,6}"
    + DISCLAIMER_MARK)


def _cn_to_int(s: str) -> int:
    """中文数字串转整数（支持十/百/千/万组合，"十二"=12、"三万"=30000）。"""
    section = 0
    num = 0
    for ch in s:
        if ch in _CN_DIGIT:
            num = _CN_DIGIT[ch]
        elif ch == "万":
            section = (section + num) * 10000
            num = 0
        else:  # 十百千：前无数字字视为 1（"十"=10、"十二"=12）
            section += (num or 1) * _CN_UNIT[ch]
            num = 0
    return section + num


def collect_allowed_numbers(payload: object) -> set[float]:
    """从 facts/plan JSON 载荷递归收集全部数值（含 bool 排除）。

    允许数字集 = 工具结果 + 计划 JSON 中出现过的所有数值——
    输出中出现的任何数字都必须与此集合匹配；字符串字段（如 reps
    "8-12"、日期）内嵌的数字一并收集。
    """
    allowed: set[float] = set()

    def walk(node: object) -> None:
        if isinstance(node, bool):
            return
        if isinstance(node, (int, float)):
            allowed.add(float(node))
        elif isinstance(node, str):
            allowed.update(extract_numbers(node))
        elif isinstance(node, dict):
            for v in node.values():
                walk(v)
        elif isinstance(node, (list, tuple)):
            for v in node:
                walk(v)

    walk(payload)
    return allowed


def extract_numbers(text: str) -> list[float]:
    found = [float(m) for m in _NUM_RE.findall(text)]
    covered: list[tuple[int, int]] = []
    for m in _CN_QUANTIFIER_RE.finditer(text):
        found.append(float(_cn_to_int(m.group("num"))))
        covered.append(m.span("num"))
    for m in _CN_NUM_RE.finditer(text):
        seq = m.group(0)
        if not any(u in seq for u in _CN_UNIT):  # 含位值单位的序列才是数值
            continue
        if any(a <= m.start() and m.end() <= b for a, b in covered):
            continue  # 已被量词分支命中，避免重复计数
        found.append(float(_cn_to_int(seq)))
    return found


def validate_output(text: str, allowed: set[float],
                    *, require_disclaimer: bool = True,
                    allowed_citations: set[str] | None = None) -> list[str]:
    """返回失败原因列表（空 = 通过）。

    `allowed_citations` 非 None 时校验 `[K#]` 引用完整性：输出中的每个
    引用编号都必须在本轮给定材料集合内，否则硬失败（重写一次 → 拒答）。
    """
    failures: list[str] = []
    # ⑤走查实证（staging 真实 MiniMax-M3）：模型可能把全部回答放进
    # 思考块导致剥除后为空——空输出直接判失败，触发重写/拒答，
    # 不得把"仅免责声明"的空文案发给用户
    if not text.strip():
        failures.append("输出为空（模型未给出可见回答）")
        return failures
    for value in set(extract_numbers(_CITATION_RE.sub("", text))):
        if not any(abs(value - ok) < _NUMBER_TOLERANCE for ok in allowed):
            failures.append(f"数字 {value:g} 无工具来源（须来自给定材料）")
    if allowed_citations is not None:
        for key in extract_citations(text):
            if key not in allowed_citations:
                failures.append(f"引用 [{key}] 无对应材料（越界或伪造）")
    if require_disclaimer:
        if DISCLAIMER_MARK not in text:
            failures.append(f"缺少免责声明（须包含「{DISCLAIMER_MARK}」）")
        elif _DISCLAIMER_NEG_RE.search(text):
            failures.append(
                f"免责声明被反向声明否定（「{DISCLAIMER_MARK}」前出现否定词）")
    return failures
