"""确定性安全编排（2B/B2-3）：FitnessAgent 实现 AgentPort。

编排顺序硬编码（B2-3 item 1）：
    采集 → 红线(落库评估) → 计算(工具) → 生成 → 输出校验
- user_id 只从认证上下文进入本类，工具参数/事件 args 不出现 user_id
  （B2-3 item 2）；
- 同步仓储统一经 asyncio.to_thread 桥接（B2-3 item 5 的 stdlib 等价，
  不引入 starlette 依赖；FastAPI 层可整体替换为 run_in_threadpool）；
- 输出校验失败 → 重写一次 → 仍失败拒答并给出引导 + trace_id；
  红线失败不重写，直接拒答；禁止循环重写（B2-3 item 4）；
- 采集状态机按 (user_id, session_id) 进程内保存（决策 Z6：
  进程重启后未完成采集的用户重新采集，模块头注明）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from dataclasses import asdict, dataclass
from typing import AsyncIterator, Protocol

from memory.manager import (
    CONTEXT_TOKEN_BUDGET_DEFAULT, MEMORY_ACTIVE_CAP, MemoryManager, recall,
)
from storage import repository as repo
from storage.engine import EngineFactory
from tools.metabolism import calc_bmi, calc_macros, calc_tdee
from tools.profile import (
    PROFILE_SCHEMA_VERSION, Profile, goal_to_calc_params,
    profile_from_dict, profile_to_dict, validate_profile,
    validate_profile_fields,
)

from agent import guard, intake, intake_llm, intake_safety, plan_builder, safety
from agent.context import assemble
from agent.events import (
    AgentEvent, CancelledEvent, DoneEvent, ErrorEvent, MemoryCandidateEvent,
    TokenEvent, ToolResultEvent, ToolStartEvent,
)
from agent.intake import INTAKE_FIELDS, IntakeStateMachine
from agent.llm import (
    LLMAuthenticationError, LLMBudgetExceededError, LLMPort,
    LLMRateLimitedError, LLMUnavailableError,
)
from agent.prompts import (
    CANONICAL_DISCLAIMER, CANDIDATE_EXTRACTION_SYSTEM, CHAT_SYSTEM,
    KNOWLEDGE_BLOCK_NOTE, MEMORY_BLOCK_NOTE, PLAN_SYSTEM, REWRITE_SUFFIX,
)
from rag.ports import Filters
from rag.text import estimate_tokens

logger = logging.getLogger(__name__)

# B2-6 item 3：记忆注入的防御说明随块下发
_REFUSAL_GUIDE = ("暂时无法生成合规的回复，请稍后重试或联系支持。")

# ---------------- 采集智能化（设计 2026-12-09 定稿 v0.8） ----------------
_INTAKE_REPLY_MAX = 800  # R-IL-61：单条采集回复总长上限
_INQUIRY_WORDS = ("吗", "么", "呢", "好不好", "行不行", "要不要", "能不能",
                  "可不可以", "可以吗", "安全吗", "为什么", "怎么", "如何", "咋")


def _is_meta_question(text: str) -> bool:
    """元问题判定（v0.9 R-IL-76，零 LLM）：询问采集问题本身用意的话
    （"为什么问这个/问这个干嘛"）——固定口径回答，不进知识检索/模型。"""
    if "为什么" in text and "问" in text:
        return True
    return any(p in text for p in ("问这个干嘛", "问这个干什么",
                                   "问这些干嘛", "问这些干什么",
                                   "问这个有什么用", "为什么要采集",
                                   "为什么要填"))
_SCAN_MERGE_CAP = 5  # §6.4 step 2：合并后确认项上限（每类一项，
# v0.9 R-IL-72：ED 拆 binge/distress 两类后共 5 类，cap 同步 4→5）

# scan 槽词表（R-IL-55 + v0.9 R-IL-62 修订）：去掉 是/否——"否"首先是
# 孕产/ED 采集题的合法答案，不能被 scan 槽吞掉
_SCAN_YES = ("确认", "本人")
_SCAN_NO = ("取消", "家人")
_VALUE_YES_ALL = ("确认", "是", "y", "Y", "yes", "YES")
_VALUE_NO_ALL = ("取消", "否", "n", "N", "no", "NO")
# §8.3：待采为孕产/ED（是/否题）时 value 槽只给 确认/取消，避免与采集题争夺
_BOOL_FIELDS = ("pregnancy", "ed_weight_distress", "ed_binge_purge")
# scan 类别 → 档案字段（done 前复核/撤回用，§6.4 step 5）
_SCAN_FIELD = {"diseases": "diseases", "injuries": "injuries",
               "pregnancy": "pregnancy", "ed_binge": "ed_binge_purge",
               "ed_distress": "ed_weight_distress"}
_FIELDS_BY_NAME = {f.name: f for f in INTAKE_FIELDS}


@dataclass
class _ConfirmState:
    """确认槽（§8.3）：同一时刻仅一项；value 类排队上限 1（R-IL-59）。"""

    slot: dict | None = None
    queue: dict | None = None


# 字段固定标签表（v0.9 R-IL-69）：回显/待确认文案用，不再从题面截取
# （旧实现回显"您的生理性别=男"）；新字段进 INTAKE_FIELDS 时缺表项回退
# 字段名，不报错
_FIELD_LABELS = {
    "sex": "性别", "age": "年龄", "height_cm": "身高", "weight_kg": "体重",
    "diseases": "基础疾病", "injuries": "伤病部位", "medications": "药物",
    "pregnancy": "孕产期", "ed_weight_distress": "体重/进食困扰",
    "ed_binge_purge": "暴食/催吐", "primary_goal": "训练主目标",
    "goal_horizon_weeks": "期望周期", "environment": "训练环境",
    "days_per_week": "每周天数", "session_minutes": "每次时长",
    "experience": "训练经验", "daily_activity": "日常活动",
    "dietary_restrictions": "饮食禁忌", "eat_out_freq": "外食频率",
}


def _field_label(field) -> str:
    """回显/待确认标签：字段固定标签表（R-IL-69），缺表项回退字段名。"""
    return _FIELD_LABELS.get(field.name, field.name)


def _scan_question(items: list[dict]) -> str:
    """按类别生成扫描确认问句（R-IL-55/61），多项用「；」连接。"""
    parts: list[str] = []
    for it in items:
        cat = it["category"]
        values = it.get("values") or []
        if cat == "diseases":
            parts.append("你提到了" + "、".join(values) + "，"
                           + intake_llm.SCAN_CONFIRM_PROMPT_SELF)
        elif cat == "injuries":
            disp = {"膝": "膝部", "腰": "腰部", "肩颈": "肩颈",
                    "其他": "其他部位"}
            parts.append("你提到" + "、".join(disp.get(v, v) for v in values)
                           + "有伤病情况，"
                           + intake_llm.SCAN_CONFIRM_PROMPT_SELF)
        elif cat == "pregnancy":
            parts.append("你提到了孕产相关情况，"
                           + intake_llm.SCAN_CONFIRM_PROMPT_SELF)
        elif cat == "ed_binge":
            parts.append("你近期是否有暴食或催吐行为？"
                           + intake_llm.ED_CONSEQUENCE_NOTE
                           + "（请回复「确认」或「取消」）")
        elif cat == "ed_distress":
            parts.append("近期你是否因体重或进食感到困扰？"
                           + intake_llm.ED_CONSEQUENCE_NOTE
                           + "（请回复「确认」或「取消」）")
    return "；".join(parts)


def _merge_scan_items(hits: list[intake_safety.ScanHit]
                      ) -> tuple[list[dict], bool]:
    """扫描命中按类别合并为确认项（§6.4 step 2），上限 5 类。

    返回 (确认项, pain_only)：疼痛不单独确认——与伤病部位同现时随
    injuries 入档；单独出现仅触发安全话术（不入档、不进确认槽）。
    """
    has_part = any(h.category == intake_safety.CATEGORY_INJURIES
                   for h in hits)
    pain_only = (
        not has_part
        and any(h.category == intake_safety.CATEGORY_PAIN for h in hits))
    merged: dict[str, dict] = {}
    for h in hits:
        if h.category == intake_safety.CATEGORY_PAIN:
            continue
        item = merged.setdefault(
            h.category, {"category": h.category, "values": []})
        if h.value and h.value not in item["values"]:
            item["values"].append(h.value)
    items = list(merged.values())
    if len(items) > _SCAN_MERGE_CAP:
        logger.warning("scan 确认项超上限丢弃 %d 项",
                       len(items) - _SCAN_MERGE_CAP)
        items = items[:_SCAN_MERGE_CAP]
    return items, pain_only


def _p(text: str, *, side: bool = False) -> tuple[str, str]:
    """采集回复部件（v0.9 R-IL-70）：side=True 的副回答可截断；
    固定部件（回显/确认问句/回采题/重置提示等）永不截断。"""
    return ("side" if side else "fixed", text)


def _fit_reply(parts: list[tuple[str, str]]) -> list[str]:
    """按 R-IL-49 顺序拼装采集回复，返回 1..N 条消息（v0.9 R-IL-70/85）。

    规则：仅 kind="side" 部件可截断；总长 ≤800（_INTAKE_REPLY_MAX）→
    单条原样；超限时把 side 截到预算内（预算<0 = 固定部件合计已超
    800，side 截无可截）；固定部件仍超 → side 整段回落固定话术，再按
    顺序拆多条 assistant 消息（每条 ≤800；单部件本身超长也不截断）。
    """
    items = [(k, t) for k, t in parts if t]
    if not items:
        return [""]
    sep = len("\n\n")

    def total(ps: list[tuple[str, str]]) -> int:
        return sum(len(t) for _, t in ps) + sep * (len(ps) - 1)

    if total(items) <= _INTAKE_REPLY_MAX:
        return ["\n\n".join(t for _, t in items)]
    fixed_len = sum(len(t) for k, t in items if k == "fixed")
    side_budget = _INTAKE_REPLY_MAX - fixed_len - sep * (len(items) - 1)
    if side_budget >= 0:
        fitted = [(k, t[:side_budget] if k == "side" and len(t) > side_budget
                   else t) for k, t in items]
        if total(fitted) <= _INTAKE_REPLY_MAX:
            return ["\n\n".join(t for _, t in fitted)]
    # 固定部件合计超 800：side 整段回落固定话术，仍超则拆多条消息
    replaced = [(k, intake_llm.SIDE_ANSWER_FALLBACK if k == "side" else t)
                for k, t in items]
    messages: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    for item in replaced:
        if current and total(current + [item]) > _INTAKE_REPLY_MAX:
            messages.append(current)
            current = [item]
        else:
            current = current + [item]
    messages.append(current)
    return ["\n\n".join(t for _, t in m) for m in messages]


def _side_parts(side_part: str, pain_wording: str,
                scan_confirm_part: str) -> list[tuple[str, str]]:
    """通用前置部件（R-IL-70 类型标记）：仅 side_part 可截断，疼痛安全
    话术与扫描确认问句永不截断。"""
    tagged: list[tuple[str, str]] = []
    if side_part:
        tagged.append(_p(side_part, side=True))
    if pain_wording:
        tagged.append(_p(pain_wording))
    if scan_confirm_part:
        tagged.append(_p(scan_confirm_part))
    return tagged


class _Cancelled(Exception):
    """会话取消信号（编排层内部）。"""


class FitnessAgent:
    """AgentPort 实现：确定性流水线 + 可替换 LLM（LLMPort）。"""

    def __init__(self, llm: LLMPort, *,
                 factory: EngineFactory | None = None,
                 token_budget: int = CONTEXT_TOKEN_BUDGET_DEFAULT,
                 extract_memory_candidates: bool = False,
                 retriever=None, embedder=None,
                 intake_llm=None) -> None:
        self._llm = llm
        self._factory = factory
        self._token_budget = token_budget
        # ④ 记忆写入 B：候选提取开关——关闭时 _chat 完全不触发提取
        # （不额外消耗 LLM 响应），测试默认关、生产经 ApiSettings 开启
        self._extract_candidates = extract_memory_candidates
        # ⑥-3：知识检索门面（create_app 注入；None 时纯本地规则回答）
        self._retriever = retriever
        # ⑥-4：记忆嵌入器（create_app 依配置构造；None 时记忆纯 BM25）
        self._embedder = embedder
        self._memory = MemoryManager(factory=factory,
                                     embedder=embedder)  # R-2B-18 注入贯通
        # 采集 LLM 辅助层（设计 §4：默认 None=关闭 → 纯严格解析零 LLM；
        # 生产经 create_app 注入独立适配器实例）
        self._intake_llm = intake_llm
        self._intakes: dict[tuple[int, int], IntakeStateMachine] = {}
        # 采集伴随状态（与 _intakes 同生命周期）：首轮扫描缓冲（§6.4
        # step 4）、确认槽（§8.3）、同字段重问计数（§10）
        self._pending_scan: dict[tuple[int, int],
                                 list[intake_safety.ScanHit]] = {}
        self._confirm_states: dict[tuple[int, int], _ConfirmState] = {}
        self._retry_counters: dict[tuple[int, int], dict[str, int]] = {}
        self._cancelled: set[tuple[int, int]] = set()
        self._active: set[tuple[int, int]] = set()  # R-2B-27 在途编排 key

    def _llm_usage(self) -> dict | None:
        """R-35-14：取最近一次 LLM 调用的 token 用量（真实适配器经
        last_usage 透出；离线实现返回 None），写入 DoneEvent.usage。"""
        return getattr(self._llm, "last_usage", None)

    # ------------------------------------------------------------------
    # 取消（B2-3 item 6）
    # ------------------------------------------------------------------

    def cancel(self, user_id: int, session_id: int) -> None:
        """请求取消该会话正在进行的编排（在步骤间生效）。

        R-2B-27：仅当该会话有在途编排任务时才置取消标志——空闲取消
        为 no-op，不得污染下一条消息（旧实现空闲 cancel 后，下一条
        消息在 _check_cancelled 被误判取消）。
        """
        key = (user_id, session_id)
        if key in self._active:
            self._cancelled.add(key)

    def _check_cancelled(self, key: tuple[int, int]) -> None:
        if key in self._cancelled:
            raise _Cancelled()

    # ------------------------------------------------------------------
    # 同步仓储桥接（B2-3 item 5）
    # ------------------------------------------------------------------

    async def _run(self, fn, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    # ------------------------------------------------------------------
    # AgentPort
    # ------------------------------------------------------------------

    async def handle_message(self, user_id: int, session_id: int,
                             text: str) -> AsyncIterator[AgentEvent]:
        trace_id = uuid.uuid4().hex
        key = (user_id, session_id)
        self._active.add(key)
        try:
            await self._run(repo.append_message, session_id, user_id,
                            "user", text, factory=self._factory)
            raw_profile = await self._run(repo.get_current_profile, user_id,
                                          factory=self._factory)
            # 采集分支先收集子事件，再统一吐出（保证事件顺序）
            intake_events, profile, just_completed = \
                await self._ensure_profile(user_id, session_id, raw_profile,
                                           text, trace_id)
            for ev in intake_events:
                yield ev
            if just_completed is None:  # 采集问答中/已回复错误，本轮结束
                return
            self._check_cancelled(key)

            # 红线评估（落库，blocked 直接拒答——不重写）
            yield ToolStartEvent(name="check_health_redline", args={})
            assessed = await self._run(
                safety.assess_and_record, user_id, profile,
                "intake" if just_completed else "agent",
                factory=self._factory)
            yield ToolResultEvent(name="check_health_redline",
                                  result={"blocked": assessed["blocked"]})
            if assessed["blocked"]:
                refusal = (assessed["advice"] + "（"
                           + "；".join(assessed["reasons"]) + "）")
                logger.warning("红线拒绝生成 user=%s trace=%s reasons=%s",
                               user_id, trace_id, assessed["reasons"])
                yield TokenEvent(token=refusal)
                await self._run(repo.append_message, session_id, user_id,
                                "assistant", refusal, factory=self._factory)
                yield DoneEvent(finish_reason="refused", text=refusal,
                                trace_id=trace_id)
                return
            self._check_cancelled(key)

            # 计算（工具事实）
            fact_events, facts = await self._compute_facts(profile)
            for ev in fact_events:
                yield ev
            plan = await self._run(repo.get_active_plan, user_id,
                                   factory=self._factory)

            if plan is None:
                async for ev in self._generate_plan(
                        user_id, session_id, text, profile, facts, assessed,
                        trace_id, key):
                    yield ev
            else:
                async for ev in self._chat(
                        user_id, session_id, text, facts, plan, trace_id, key):
                    yield ev
        except _Cancelled:
            yield CancelledEvent(trace_id=trace_id)
        except LLMRateLimitedError as e:
            # R-LLM-05：LLM 类型化错误映射为可行动事件码，
            # 前端按码分支（429 稍后重试/配置错误找运营/预算找发起人）
            yield ErrorEvent(code="llm_rate_limited", message=str(e),
                             trace_id=trace_id)
            yield DoneEvent(finish_reason="error", trace_id=trace_id)
        except LLMUnavailableError as e:
            yield ErrorEvent(code="llm_unavailable", message=str(e),
                             trace_id=trace_id)
            yield DoneEvent(finish_reason="error", trace_id=trace_id)
        except LLMAuthenticationError as e:
            yield ErrorEvent(code="llm_auth_error", message=str(e),
                             trace_id=trace_id)
            yield DoneEvent(finish_reason="error", trace_id=trace_id)
        except LLMBudgetExceededError as e:
            yield ErrorEvent(code="llm_budget_exceeded", message=str(e),
                             trace_id=trace_id)
            yield DoneEvent(finish_reason="error", trace_id=trace_id)
        except Exception as e:  # noqa: BLE001——编排层统一收口为 error 事件
            yield ErrorEvent(code="internal_error", message=str(e),
                             trace_id=trace_id)
            yield DoneEvent(finish_reason="error", trace_id=trace_id)
        finally:
            self._active.discard(key)
            self._cancelled.discard(key)

    # ------------------------------------------------------------------
    # 内部步骤
    # ------------------------------------------------------------------

    async def _ensure_profile(self, user_id: int, session_id: int,
                              raw_profile: dict | None, text: str,
                              trace_id: str):
        """采集分支（设计 §5 管道 0~6 步）。返回 (events, Profile|None,
        just_completed|None)：

        - just_completed=True：本轮收齐档案（已落库）；
        - just_completed=False：档案早已完整（未走采集）；
        - just_completed=None：已对本回合做出回复（提问/错误），
          编排应结束——此时返回 (events, None, None)。
        """
        events: list[AgentEvent] = []
        profile = self._to_valid_profile(raw_profile)
        if profile is not None:
            return events, profile, False

        key = (user_id, session_id)

        # R-2B-33 余项（P3）：字段齐全但非法的旧档案会反复引导、无出口——
        # 显式重置入口：作废当前档案版本（历史留痕不删除），清空采集
        # 状态后从第一问重新开始。仅采集语境（档案未过校验）生效，
        # 档案有效时的聊天不受"重置"字样影响。
        if text.strip() in ("重置", "重置采集"):
            self._clear_intake_state(key)
            await self._run(repo.deactivate_current_profile, user_id,
                            factory=self._factory)
            sm = IntakeStateMachine(None)
            self._intakes[key] = sm
            first = sm.next_question()
            assert first is not None
            guide = ("已为你重置档案采集，之前的档案版本仍保留在历史记录中。"
                     "我们从第一个问题重新开始：")
            return await self._emit_intake(
                events, session_id, user_id,
                [_p(guide), _p(str(first[1])), _p(intake_llm.RESET_HINT)],
                trace_id)

        # ---- 第 1 步：确定性安全扫描（任何路径都执行，含 intake_llm=None，
        # 结果先入会话级缓冲——首轮状态机未建也有处可落，R-IL-45） ----
        hits = intake_safety.scan(text)
        if hits:
            self._pending_scan.setdefault(key, []).extend(hits)
        state = self._state(key)
        sm = self._intakes.get(key)

        # ---- 第 0 步：裸确认词本地拦截（零 LLM，v0.9 R-IL-62/81/86） ----
        if state.slot is not None and sm is not None:
            slot = state.slot
            nxt = sm.next_question()
            cur_name = nxt[0] if nxt else None
            verdict = None
            if (cur_name is not None
                    and cur_name not in intake.FREE_TEXT_FIELDS
                    and sm.try_parse(text)):
                # 当前题合法答案（试解析无副作用）→ 走正常采集管道，
                # 不消费为确认词；scan 槽按 §6.4 step 3 覆盖校验结案
                pass
            else:
                if slot["kind"] == "scan":
                    verdict = self._resolve_lexicon(
                        text, _SCAN_YES, _SCAN_NO)
                elif (cur_name in _BOOL_FIELDS
                      or cur_name in intake.FREE_TEXT_FIELDS):
                    # 是/否题与自由文本字段都只给 确认/取消（R-IL-81）
                    verdict = self._resolve_lexicon(text, ("确认",),
                                                    ("取消",))
                else:
                    verdict = self._resolve_lexicon(
                        text, _VALUE_YES_ALL, _VALUE_NO_ALL)
            if verdict is not None:
                return await self._resolve_confirmation(
                    user_id, session_id, key, sm, state, verdict, trace_id)

        # 扫描命中转确认槽（scan 优先插队，§6.4 step 2）
        scan_confirm_part = ""
        restate_part = ""
        pain_wording = ""
        buffered = self._pending_scan.pop(key, [])
        if buffered:
            items, pain_only = _merge_scan_items(buffered)
            if items:
                scan_touched = self._offer_scan(key, items)
                if (scan_touched and state.slot is not None
                        and state.slot["kind"] == "scan"):
                    scan_confirm_part = state.slot["question"]
            if pain_only:
                pain_wording = (intake_llm.HEALTH_GATE_FALLBACK
                                + "\n\n" + CANONICAL_DISCLAIMER)
        elif state.slot is not None:
            # 槽仍在且本轮未结案：结束后复述待确认项（§6.5，插话不清槽）
            restate_part = state.slot["question"]

        # ---- 首轮：建状态机（注入首轮缓冲已完成），phrase 首问 ----
        if sm is None:
            # R-2B-01：采集起点（含进程重启后 Z6 约定的重新采集）——
            # 首轮主动下发第一个问题，不消费首条用户消息
            sm = IntakeStateMachine(raw_profile)
            self._intakes[key] = sm
            first = sm.next_question()
            if first is None:
                # R-2B-33 + v0.9 R-IL-68：字段齐全但校验未过——复用
                # _finish_intake 恢复流程（定位首个问题字段并复述重问），
                # 不再走"请检查…"通用引导
                return await self._finish_intake(
                    sm, user_id, session_id, key, trace_id)
            # 首轮拼接顺序（R-IL-54）：扫描确认问句 → 首问 phrase 文案 →
            # 常驻重置提示
            if self._intake_llm is not None:
                first_q = await intake_llm.phrase(
                    self._intake_llm, _FIELDS_BY_NAME[first[0]], [],
                    trace_id=trace_id)
            else:
                first_q = first[1]
            # R-2B-33：首问落 assistant 消息，对话历史完整可续
            return await self._emit_intake(
                events, session_id, user_id,
                [_p(scan_confirm_part), _p(pain_wording), _p(first_q),
                 _p(intake_llm.RESET_HINT)],
                trace_id)

        # ---- 第 2/3 步：LLM 提取管道（intake_llm=None → 零 LLM 严格解析） ----
        extract_result = None
        side_part = ""
        knowledge_blocks: list[str] = []
        knowledge_items: list[dict] = []
        knowledge_keys: set[str] = set()
        if self._intake_llm is not None:
            # R-IL-34/46：疑问词预筛后才检索（k=4），零补全调用；
            # R-IL-76：元问题跳过检索（固定口径，不耗 search）
            if not _is_meta_question(text) and (
                    any(w in text for w in _INQUIRY_WORDS)
                    or "？" in text or "?" in text):
                knowledge_hits = await self._search_knowledge(text)
                (knowledge_blocks, citations,
                 knowledge_items) = self._format_knowledge(
                    [hit.chunk for hit in knowledge_hits])
                knowledge_keys = {c["key"] for c in citations}
            self._check_cancelled(key)
            pending_fields = [f for f in INTAKE_FIELDS
                              if f.name not in sm.answers]
            extract_result = await intake_llm.extract(
                self._intake_llm, text, pending_fields,
                knowledge_blocks or None, trace_id=trace_id)
            self._check_cancelled(key)

        # 逐字段独立判定（R-IL-17）：本地解析 + evidence 强度 + 关联校验
        adopted_echo: list[str] = []
        if extract_result and extract_result.fields:
            resolved: dict[str, str] = {}
            supported_candidates: dict[str, str] = {}
            for fname, payload in extract_result.fields.items():
                raw = payload["value"]
                ev = payload["evidence"]
                raw_str = "、".join(raw) if isinstance(raw, list) else raw
                alias_hit = intake.alias_lookup(fname, raw_str)
                fuzzy_hit = intake.fuzzy_resolve(fname, raw_str)
                candidate = alias_hit or fuzzy_hit or raw_str
                supported = (
                    intake_llm.evidence_supports(raw_str, ev)
                    or (alias_hit is not None
                        and intake_llm.evidence_supports(alias_hit, ev))
                    or (fuzzy_hit is not None
                        and intake_llm.evidence_supports(fuzzy_hit, ev)))
                if not supported:
                    # 推断值不进采用集，进确认槽（§8.1/§8.3）
                    self._offer_value_confirm(key, fname, candidate)
                    continue
                supported_candidates[fname] = candidate
                resolved[fname] = candidate
            if resolved:
                result = sm.feed_parsed(resolved)
                for fname in result["adopted"]:
                    self._retry_counters.get(key, {}).pop(fname, None)
                    adopted_echo.append(
                        f"已记录：{_field_label(_FIELDS_BY_NAME[fname])}="
                        f"{resolved[fname]}")
                for fname, reason in result["failed"].items():
                    logger.info("extract 字段未采用（field=%s）：%s",
                                fname, reason)
                    # R-IL-65：parser 失败但 evidence 有字面支撑（歧义
                    # 口语，如"在家练"）→ 进确认槽，不直接丢弃
                    cand = supported_candidates.get(fname)
                    if cand is not None:
                        self._offer_value_confirm(key, fname, cand)
                self._prune_confirm_slots(key, sm)

        # side_q 回答（§6.2/6.3，只作用 side_answer，R-IL-28）
        if extract_result and extract_result.side_q.strip():
            side_part = self._build_side_answer(
                extract_result, knowledge_blocks, knowledge_items,
                knowledge_keys)

        # 槽文案统一收口（§6.5）：本轮已展示 scan 确认问句的不再复述；
        # 未展示而槽仍存在（既有未结案 / extract 新推断出的 value 槽）→
        # 复述最新问句；槽已被管道结案/清理 → 同步失效
        if scan_confirm_part:
            if state.slot and state.slot["kind"] == "scan":
                scan_confirm_part = state.slot["question"]
            else:
                scan_confirm_part = ""
        elif state.slot is not None:
            restate_part = state.slot["question"]
        else:
            restate_part = ""

        # ---- 采用集 A 非空（R-IL-31 定序） ----
        if adopted_echo:
            tagged = [_p(x) for x in adopted_echo]
            if side_part:
                tagged.append(_p(side_part, side=True))
            if pain_wording:
                tagged.append(_p(pain_wording))
            if scan_confirm_part:
                tagged.append(_p(scan_confirm_part))
            tagged.append(_p(intake_llm.TRANSITION_SIDE if side_part
                               else intake_llm.TRANSITION_ADOPTED))
            if sm.next_question() is None:
                # 提取采用可能直接收齐 → done 流程
                return await self._finish_intake(
                    sm, user_id, session_id, key, trace_id,
                    prefix=tagged)
            tagged.append(_p(f"（继续采集：{sm.next_question()[1]}）"))
            if restate_part:
                tagged.append(_p(restate_part))
            return await self._emit_intake(
                events, session_id, user_id,
                [*tagged, _p(intake_llm.RESET_HINT)], trace_id)

        # ---- A 为空：整条消息走严格解析 feed ----
        fed_field = sm.next_question()
        fed_name = fed_field[0] if fed_field else None
        status, payload = sm.feed(text)
        if status == "done":
            self._prune_confirm_slots(key, sm)
            prefix = _side_parts(side_part, pain_wording,
                               scan_confirm_part)
            return await self._finish_intake(
                sm, user_id, session_id, key, trace_id,
                prefix=prefix or None)
        if status == "question":
            self._prune_confirm_slots(key, sm)
            if fed_name:
                self._retry_counters.get(key, {}).pop(fed_name, None)
            tagged = _side_parts(side_part, pain_wording,
                                 scan_confirm_part)
            tagged.append(_p(intake_llm.TRANSITION_SIDE if side_part
                             else intake_llm.TRANSITION_CONTINUE))
            tagged.append(_p(f"（继续采集：{payload}）"))
            if restate_part:
                tagged.append(_p(restate_part))
            return await self._emit_intake(
                events, session_id, user_id,
                [*tagged, _p(intake_llm.RESET_HINT)], trace_id)
        # parse_error → §9 模糊兜底（白名单字段）→ 仍失败友好重问
        cur_name, cur_question = sm.next_question()
        fuzzy_hit = intake.fuzzy_resolve(cur_name, text)
        if fuzzy_hit is not None:
            logger.info("模糊匹配命中（field=%s）", cur_name)
            status2, payload2 = sm.feed(fuzzy_hit)
            echo = (f"已记录：{_field_label(_FIELDS_BY_NAME[cur_name])}="
                    f"{fuzzy_hit}")
            self._retry_counters.get(key, {}).pop(cur_name, None)
            if status2 == "done":
                return await self._finish_intake(
                    sm, user_id, session_id, key, trace_id,
                    prefix=[_p(echo)])
            tagged = [_p(echo),
                      *_side_parts(side_part, pain_wording,
                                   scan_confirm_part),
                      _p(intake_llm.TRANSITION_CONTINUE),
                      _p(f"（继续采集：{payload2}）")]
            if restate_part:
                tagged.append(_p(restate_part))
            return await self._emit_intake(
                events, session_id, user_id,
                [*tagged, _p(intake_llm.RESET_HINT)], trace_id)
        # side_q 非空且 A 为空：先答后采，待采字段不变（§5 step 3）
        if extract_result and extract_result.side_q.strip():
            tagged = _side_parts(side_part, pain_wording,
                                 scan_confirm_part)
            tagged.extend([_p(intake_llm.TRANSITION_SIDE),
                           _p(f"（回到刚才的问题：{cur_question}）")])
            if restate_part:
                tagged.append(_p(restate_part))
            return await self._emit_intake(
                events, session_id, user_id,
                [*tagged, _p(intake_llm.RESET_HINT)], trace_id)
        # 同字段重问计数（§10）：2 次未过 → 重置引导
        counters = self._retry_counters.setdefault(key, {})
        counters[cur_name] = counters.get(cur_name, 0) + 1
        tagged = [_p(p) for p in (pain_wording, scan_confirm_part) if p]
        if restate_part:
            # §6.5：插话/误答不清槽，复述待确认项
            tagged.append(_p(restate_part))
        if counters[cur_name] >= 2:
            tagged.append(_p("同一问题连续两次未能处理。"
                             "建议回复「重置」从头重新采集。"))
        tagged.append(_p(str(payload)))
        return await self._emit_intake(events, session_id, user_id,
                                     [*tagged, _p(intake_llm.RESET_HINT)],
                                     trace_id, finish="intake_retry")

    # ------------------------------------------------------------------
    # 采集伴随状态（设计 §6.4/§8.3/§10）
    # ------------------------------------------------------------------

    def _clear_intake_state(self, key: tuple[int, int]) -> None:
        """「重置」/恢复时清空采集伴随状态（与 _intakes 同生命周期）。"""
        self._intakes.pop(key, None)
        self._pending_scan.pop(key, None)
        self._confirm_states.pop(key, None)
        self._retry_counters.pop(key, None)

    def _state(self, key: tuple[int, int]) -> _ConfirmState:
        return self._confirm_states.setdefault(key, _ConfirmState())

    def _offer_scan(self, key: tuple[int, int], items: list[dict]) -> bool:
        """扫描确认项入槽（§6.4 step 2）：scan 优先于 value 槽。

        返回本轮是否新建/更新了 scan 槽（决定问句是否进本轮确认位）。
        """
        state = self._state(key)
        if state.slot is None:
            state.slot = {"kind": "scan", "items": items,
                          "question": _scan_question(items)}
            return True
        if state.slot["kind"] == "scan":
            existing = {it["category"]: it for it in state.slot["items"]}
            touched = False
            for it in items:
                target = existing.get(it["category"])
                if target is not None:
                    for v in it["values"]:
                        if v not in target["values"]:
                            target["values"].append(v)
                            touched = True
                elif len(state.slot["items"]) < _SCAN_MERGE_CAP:
                    state.slot["items"].append(it)
                    existing[it["category"]] = it
                    touched = True
                else:
                    logger.warning(
                        "scan 确认项超上限丢弃（category=%s）", it["category"])
            if touched:
                state.slot["question"] = _scan_question(state.slot["items"])
            return touched
        # value 槽被占：scan 插队，value 转排队（上限 1，保留先到项）
        if state.queue is None:
            state.queue = state.slot
        else:
            # 防御分支（正常流中 queue 非空时 slot 必为 scan，到不了这里）：
            # 保留当前确认位 slot 中的先到项，丢弃排队槽中的后到项
            logger.warning("value 排队槽已满，丢弃后到项（field=%s），"
                           "保留先到项（field=%s）",
                           state.queue.get("field"),
                           state.slot.get("field"))
            state.queue = state.slot
        state.slot = {"kind": "scan", "items": items,
                      "question": _scan_question(items)}
        return True

    def _offer_value_confirm(self, key: tuple[int, int], field_name: str,
                             candidate: str) -> bool:
        """推断值进确认槽（§8.3）；槽占用按 §6.4 step 2 规则处理。"""
        state = self._state(key)
        question = (f"（待确认：{_field_label(_FIELDS_BY_NAME[field_name])}="
                    f"{candidate}，回复「确认」或「取消」）")
        item = {"kind": "value", "field": field_name, "value": candidate,
                "question": question}
        if state.slot is None:
            state.slot = item
            return True
        if state.slot["kind"] == "value":
            if state.slot["field"] == field_name:
                state.slot.update(value=candidate, question=question)
                return True
            logger.info("value 槽被占，丢弃后到项（field=%s）", field_name)
            return False
        if state.queue is None:
            state.queue = item
            return True
        logger.info("value 排队槽已满，丢弃后到项（field=%s）", field_name)
        return False

    @staticmethod
    def _scan_covered(sm, item: dict) -> bool:
        """覆盖校验（v0.9 R-IL-63）：scan 项仅在答案**覆盖**其值时结案。

        diseases/injuries：采用集合包含全部 scan 值且不含"无"；
        pregnancy/ed 两题：采用值为 True。未答/冲突（如自述高血压后
        又答"无"）→ 保留 scan 项并复述确认问句，不得静默结案。
        """
        field = _SCAN_FIELD[item["category"]]
        if field not in sm.answers:
            return False
        value = sm.answers[field]
        if item["category"] in ("diseases", "injuries"):
            values = item.get("values") or []
            return ("无" not in value
                    and all(v in value for v in values))
        return value is True

    def _prune_confirm_slots(self, key: tuple[int, int], sm) -> None:
        """槽清理（§8.3 + §6.4 step 3/5，v0.9 R-IL-63）：scan 项只按
        覆盖校验结案（确认/取消在 _resolve_confirmation 显式处理，不经
        此处静默移除）；value 槽/队列在绑定字段已答时清除。"""
        state = self._confirm_states.get(key)
        if state is None:
            return
        slot = state.slot
        if slot is not None and slot["kind"] == "scan":
            remaining = [it for it in slot["items"]
                         if not self._scan_covered(sm, it)]
            dropped = len(slot["items"]) - len(remaining)
            if dropped:
                logger.info("scan 项按覆盖校验结案 %d 项", dropped)
            if not remaining:
                state.slot = None
                if state.queue is not None:
                    state.slot = state.queue
                    state.queue = None
            else:
                slot["items"] = remaining
                slot["question"] = _scan_question(remaining)
        slot = state.slot
        if (slot is not None and slot["kind"] == "value"
                and slot["field"] in sm.answers):
            state.slot = None
            if state.queue is not None:
                state.slot = state.queue
                state.queue = None
        if state.queue is not None and state.queue["field"] in sm.answers:
            state.queue = None

    @staticmethod
    def _resolve_lexicon(text: str, yes: tuple[str, ...],
                         no: tuple[str, ...]) -> bool | None:
        """裸确认词判定（§5 第 0 步，零 LLM）：精确命中，或 ≤8 字短句
        内含词表词且无否定词（"不想取消"不误判）。"""
        stripped = text.strip()
        negated = any(m in stripped for m in ("不", "别", "没有"))
        for w in yes:
            if stripped == w or (not negated and w in stripped
                                 and len(stripped) <= 8):
                return True
        for w in no:
            if stripped == w or (not negated and w in stripped
                                 and len(stripped) <= 8):
                return False
        return None

    @staticmethod
    def _apply_scan_items(sm, items: list[dict]) -> list[str]:
        """扫描确认「是」→ 入档合并（§6.4 step 3，R-IL-45/50），返回回显行。"""
        echoes: list[str] = []
        for it in items:
            cat = it["category"]
            values = it.get("values") or []
            if cat == "diseases":
                cur = [d for d in (sm.answers.get("diseases") or [])
                       if d != "无"]
                for v in values:
                    if v not in cur:
                        cur.append(v)
                sm.set_answer("diseases", cur)
                echoes.append("已记录：基础疾病=" + "、".join(cur))
            elif cat == "injuries":
                cur = [i for i in (sm.answers.get("injuries") or [])
                       if i != "无"]
                for v in values:
                    if v not in cur:
                        cur.append(v)
                sm.set_answer("injuries", cur)
                echoes.append("已记录：伤病部位=" + "、".join(cur))
            elif cat == "pregnancy":
                sm.set_answer("pregnancy", True)
                echoes.append("已记录：孕产期=是")
            elif cat == "ed_binge":
                sm.set_answer("ed_binge_purge", True)
                echoes.append("已记录：近 3 个月暴食/催吐=是")
            elif cat == "ed_distress":
                sm.set_answer("ed_weight_distress", True)
                echoes.append("已记录：体重/进食困扰=是")
        return echoes

    async def _resolve_confirmation(self, user_id: int, session_id: int,
                                    key: tuple[int, int], sm, state,
                                    verdict: bool, trace_id: str):
        """裸确认词结案（§5 第 0 步）：入档/丢弃 → 回复并回到采集。"""
        events: list[AgentEvent] = []
        slot = state.slot
        assert slot is not None
        adopted = False
        reply_parts: list[str] = []
        if slot["kind"] == "scan":
            if verdict:
                reply_parts.extend(self._apply_scan_items(sm, slot["items"]))
                adopted = True
            else:
                logger.info("scan 确认被取消（仅类别计数）")
        else:
            field_name = slot["field"]
            if verdict:
                result = sm.feed_parsed({field_name: slot["value"]})
                if field_name in result["adopted"]:
                    adopted = True
                    self._retry_counters.get(key, {}).pop(field_name, None)
                    reply_parts.append(
                        f"已记录：{_field_label(_FIELDS_BY_NAME[field_name])}="
                        f"{slot['value']}")
                else:
                    reply_parts.append(
                        result["failed"].get(field_name, "校验未通过"))
            else:
                logger.info("value 确认被取消（field=%s）", field_name)
        state.slot = None
        if state.queue is not None:
            state.slot = state.queue
            state.queue = None
        self._prune_confirm_slots(key, sm)
        # 确认入档可能直接收齐档案 → done 流程
        if sm.next_question() is None:
            return await self._finish_intake(
                sm, user_id, session_id, key, trace_id,
                prefix=[_p(x) for x in reply_parts])
        reply_parts.append(intake_llm.TRANSITION_ADOPTED if adopted
                           else intake_llm.TRANSITION_CONTINUE)
        nq = sm.next_question()
        assert nq is not None
        prefix = (intake_llm.RESUME_PREFIX_ADOPTED if adopted
                  else intake_llm.RESUME_PREFIX_BACK)
        reply_parts.append(f"{prefix}{nq[1]}）")
        if state.slot is not None:
            reply_parts.append(state.slot["question"])
        return await self._emit_intake(
            events, session_id, user_id,
            [_p(x) for x in reply_parts] + [_p(intake_llm.RESET_HINT)],
            trace_id)

    async def _finish_intake(self, sm, user_id: int, session_id: int,
                             key: tuple[int, int], trace_id: str,
                             prefix: list[tuple[str, str]] | None = None):
        """收齐后终检落库（§10 恢复流程 + §6.4 step 5 入档前复核）。

        prefix 为带部件类型的回复部件（_p 构造，R-IL-70）。"""
        events: list[AgentEvent] = []
        try:
            profile = Profile(**sm.answers)
        except TypeError as e:
            events.append(ErrorEvent(code="profile_invalid",
                                     message=str(e), trace_id=trace_id))
            events.append(DoneEvent(finish_reason="error",
                                    trace_id=trace_id))
            return events, None, None
        errors = validate_profile_fields(profile)
        if errors:
            field_name, msg = errors[0]
            counters = self._retry_counters.setdefault(key, {})
            counters[field_name] = counters.get(field_name, 0) + 1
            sm.retract(field_name)
            self._prune_confirm_slots(key, sm)
            if counters[field_name] >= 2:
                tail = (f"{msg}。同一问题连续两次校验未通过，"
                        "建议回复「重置」从头重新采集。")
            else:
                tail = (f"{msg}（重新回答："
                        f"{_FIELDS_BY_NAME[field_name].question}）")
            return await self._emit_intake(
                events, session_id, user_id,
                [*(prefix or []), _p(tail), _p(intake_llm.RESET_HINT)],
                trace_id, finish="intake_retry")
        self._check_cancelled(key)
        # done 前复核（§6.4 step 5 + v0.9 R-IL-64，自述必入档不变式）：
        # 扫描确认未结案 → **不清槽**——原样复述确认问句，确认/取消后
        # 再走完成或撤回；不得把槽清空后把用户回答当普通题解析
        state = self._confirm_states.get(key)
        if state and state.slot is not None \
                and state.slot["kind"] == "scan":
            return await self._emit_intake(
                events, session_id, user_id,
                [*(prefix or []), _p(state.slot["question"]),
                 _p("完成档案前请先确认上面的健康信息"
                    "（回复「确认」或「取消」）。"),
                 _p(intake_llm.RESET_HINT)],
                trace_id)
        if prefix:
            for echo in _fit_reply(prefix):
                await self._run(repo.append_message, session_id, user_id,
                                "assistant", echo, factory=self._factory)
                events.append(TokenEvent(token=echo))
        events.append(ToolStartEvent(
            name="save_user_profile",
            args={"schema_version": PROFILE_SCHEMA_VERSION}))
        await self._run(repo.save_profile, user_id,
                        profile_to_dict(profile), factory=self._factory)
        events.append(ToolResultEvent(name="save_user_profile",
                                      result={"ok": True}))
        return events, profile, True

    def _build_side_answer(self, extract_result, knowledge_blocks,
                           knowledge_items, knowledge_keys) -> str:
        """side_q → side_answer（§6.2/6.3，R-IL-28/30/35/40/41）。"""
        side_q = extract_result.side_q.strip()
        # 元问题固定口径（v0.9 R-IL-76）：不进健康门/检索/守卫/引用校验
        if _is_meta_question(side_q):
            return intake_llm.META_ANSWER
        # 健康敏感词门（R-IL-30/40）：不生成实质回答，固定安全引导+免责
        if intake_safety.scan(side_q):
            return (intake_llm.HEALTH_GATE_FALLBACK + "\n\n"
                    + CANONICAL_DISCLAIMER)
        # 无知识命中不调模型回答（R-IL-30），直接用固定话术
        if not knowledge_blocks:
            return intake_llm.SIDE_ANSWER_FALLBACK
        cand = extract_result.side_answer.strip()
        if not cand:
            return intake_llm.SIDE_ANSWER_FALLBACK
        allowed = guard.collect_allowed_numbers({"knowledge": knowledge_items})
        failures = guard.validate_output(
            cand, allowed, allowed_citations=knowledge_keys,
            require_disclaimer=False)
        # R-IL-41：守卫只查越界不查存在——显式要求至少一个合法引用
        if failures or not guard.extract_citations(cand):
            logger.info("side_answer 守卫未过回落固定话术（failures=%d）",
                        len(failures))
            return intake_llm.SIDE_ANSWER_FALLBACK
        # R-IL-35：[K#] 下发前剥离（采集气泡不展示来源列表）
        stripped = re.sub(r"\[K\d+\]", "", cand).strip()
        return stripped + "\n\n" + CANONICAL_DISCLAIMER

    async def _emit_intake(self, events: list[AgentEvent], session_id: int,
                           user_id: int, parts: list[tuple[str, str]],
                           trace_id: str, *,
                           finish: str = "intake_question"):
        """采集回复统一出口（R-IL-70/85）：部件拼装（可能拆多条消息）
        → 逐条落 assistant 消息 → 气泡 → done。"""
        for msg in _fit_reply(parts):
            await self._run(repo.append_message, session_id, user_id,
                            "assistant", msg, factory=self._factory)
            events.append(TokenEvent(token=msg))
        events.append(DoneEvent(finish_reason=finish, trace_id=trace_id))
        return events, None, None

    @staticmethod
    def _to_valid_profile(raw: dict | None) -> Profile | None:
        if not raw:
            return None
        try:
            profile = profile_from_dict(raw)
        except (TypeError, ValueError):
            return None
        return profile if not validate_profile(profile) else None

    async def _compute_facts(self, profile: Profile
                             ) -> tuple[list[AgentEvent], dict]:
        events: list[AgentEvent] = []
        events.append(ToolStartEvent(name="map_goal_to_params", args={}))
        params = goal_to_calc_params(profile)
        events.append(ToolResultEvent(name="map_goal_to_params",
                                      result=params))
        events.append(ToolStartEvent(
            name="calc_daily_energy",
            args={"activity": params["activity"],
                  "goal": params["calc_goal"]}))
        tdee = calc_tdee(profile.weight_kg, profile.height_cm, profile.age,
                         profile.sex, params["activity"], params["calc_goal"])
        events.append(ToolResultEvent(name="calc_daily_energy",
                                      result=asdict(tdee)))
        events.append(ToolStartEvent(
            name="calc_daily_macros",
            args={"protein_per_kg": params["protein_per_kg"],
                  "fat_per_kg": params["fat_per_kg"]}))
        macros = calc_macros(profile.weight_kg, tdee.target_kcal,
                             params["protein_per_kg"], params["fat_per_kg"])
        events.append(ToolResultEvent(name="calc_daily_macros",
                                      result=asdict(macros)))
        bmi = calc_bmi(profile.weight_kg, profile.height_cm)
        return events, {"bmi": bmi, "tdee": asdict(tdee),
                        "macros": asdict(macros), "params": params}

    # ------------------------------------------------------------------
    # ⑥-3 知识检索接入
    # ------------------------------------------------------------------

    _CHAT_KNOWLEDGE_K = 4
    _PLAN_KNOWLEDGE_MAX = 6
    _PLAN_KNOWLEDGE_PER_EXERCISE = 2
    _PLAN_KNOWLEDGE_TOKEN_BUDGET = 1200
    _PLAN_HEADING_PRIORITY = ("动作要领", "常见错误", "安全提示")

    async def _search_knowledge(self, text: str) -> list:
        if self._retriever is None:
            return []
        try:
            return await self._run(self._retriever.search, text,
                                   k=self._CHAT_KNOWLEDGE_K)
        except Exception as exc:  # noqa: BLE001——检索失败不阻断回答
            logger.warning("知识检索失败，按未覆盖处理：%s", exc)
            return []

    async def _plan_knowledge(self, plan_json: dict) -> list:
        """按计划选中的 exercise_id 精确取块（§8.2，不走语义检索）。"""
        if self._retriever is None:
            return []
        chunks: list = []
        for exercise_id in self._plan_exercise_ids(plan_json):
            if len(chunks) >= self._PLAN_KNOWLEDGE_MAX:
                break
            try:
                candidates = await self._run(
                    self._retriever.chunks_for, Filters(exercise_id=exercise_id))
                if not candidates:
                    candidates = await self._run(
                        self._retriever.chunks_for, Filters(entry_id=exercise_id))
            except Exception as exc:  # noqa: BLE001
                logger.warning("计划知识取材失败 exercise_id=%s：%s",
                               exercise_id, exc)
                continue
            chunks.extend(self._pick_plan_chunks(candidates))
        return self._cap_plan_knowledge(chunks)

    @classmethod
    def _cap_plan_knowledge(cls, chunks: list) -> list:
        """§8.2：最多 6 块、1200 token；超限停止（不截断、不跳块）。"""
        selected: list = []
        used = 0
        for chunk in chunks:
            if len(selected) >= cls._PLAN_KNOWLEDGE_MAX:
                break
            tokens = estimate_tokens(chunk.text)
            if selected and used + tokens > cls._PLAN_KNOWLEDGE_TOKEN_BUDGET:
                break
            selected.append(chunk)
            used += tokens
        return selected

    @staticmethod
    def _plan_exercise_ids(plan_json) -> list[str]:
        found: list[str] = []

        def walk(node) -> None:
            if isinstance(node, dict):
                value = node.get("exercise_id")
                if isinstance(value, str) and value and value not in found:
                    found.append(value)
                for item in node.values():
                    walk(item)
            elif isinstance(node, (list, tuple)):
                for item in node:
                    walk(item)

        walk(plan_json)
        return found

    @classmethod
    def _pick_plan_chunks(cls, chunks: list) -> list:
        """每个动作优先「动作要领/常见错误/安全提示」，最多 2 块。"""
        selected: list = []
        for heading in cls._PLAN_HEADING_PRIORITY:
            for chunk in chunks:
                if chunk in selected:
                    continue
                path = f"{chunk.heading_path} {chunk.locator.get('heading', '')}"
                if heading in path:
                    selected.append(chunk)
                    break
            if len(selected) >= cls._PLAN_KNOWLEDGE_PER_EXERCISE:
                break
        if not selected and chunks:
            selected.append(chunks[0])
        return selected[:cls._PLAN_KNOWLEDGE_PER_EXERCISE]

    @staticmethod
    def _format_knowledge(chunks: list) -> tuple[list[str], list[dict], list[dict]]:
        block_lines: list[str] = []
        citations: list[dict] = []
        items: list[dict] = []
        for index, chunk in enumerate(chunks, start=1):
            key = f"K{index}"
            heading = chunk.heading_path or str(chunk.locator.get("heading", ""))
            locator = dict(chunk.locator or {})
            page = locator.get("page")
            figure = locator.get("figure")
            location = ""
            if page:
                location = f" p.{page}"
                if figure:
                    location += f" {figure}"
            block_lines.append(
                f"[{key}] {chunk.title}{location} › {heading}"
                f"（id: {chunk.chunk_id}，来源：{chunk.source}）\n{chunk.text}")
            citations.append({
                "key": key,
                "chunk_id": chunk.chunk_id,
                "title": chunk.title,
                "source": chunk.source,
                "locator": locator,
                "cited": False,
            })
            items.append({"key": key, "chunk_id": chunk.chunk_id,
                          "title": chunk.title, "heading": heading,
                          "text": chunk.text, "locator": locator})
        return block_lines, citations, items

    @staticmethod
    def _mark_citations(text: str, citations: list[dict]) -> list[dict]:
        used = set(guard.extract_citations(text))
        for item in citations:
            item["cited"] = item["key"] in used
        return citations

    async def _generate_with_guard(self, system: str, user_content: str,
                                   context: dict,
                                   allowed: set[float],
                                   trace_id: str,
                                   *, allowed_citations: set[str] | None = None
                                   ) -> tuple[str | None, str]:
        """生成 + 校验 + 至多重写一次。返回 (text|None, failure_msg)。

        text=None 表示两次均未通过（调用方输出拒答引导）。
        """
        draft = await self._llm.complete(
            system, [{"role": "user", "content": user_content}],
            context=context)
        # ⑤走查实证（staging 真实 MiniMax-M3）：模型系统性漏带免责
        # 声明——缺标记属文案遗漏而非内容违规，确定性代码直接补齐
        # （合规由代码收口，与 Z 架构一致），不构成重写/拒答理由；
        # 免责声明被反向声明否定不属于本分支，仍为硬失败。
        failures = guard.validate_output(
            draft, allowed, allowed_citations=allowed_citations)
        hard = [f for f in failures if not f.startswith("缺少免责声明")]
        if not hard:
            if failures:
                draft = draft.rstrip() + "\n\n" + CANONICAL_DISCLAIMER
            return draft, ""
        rewrite = (draft + "\n\n"
                   + REWRITE_SUFFIX.format(reasons="；".join(hard)))
        draft2 = await self._llm.complete(
            system, [{"role": "user", "content": rewrite}], context=context)
        failures2 = guard.validate_output(
            draft2, allowed, allowed_citations=allowed_citations)
        hard2 = [f for f in failures2
                 if not f.startswith("缺少免责声明")]
        if not hard2:
            if failures2:
                draft2 = draft2.rstrip() + "\n\n" + CANONICAL_DISCLAIMER
            return draft2, ""
        return None, "；".join(hard2)

    async def _generate_plan(self, user_id, session_id, text, profile,
                             facts, assessed, trace_id, key):
        # R-2B-05：硬查询比对"当前档案行 revision"（档案变更后旧评估失效）
        revision = await self._run(repo.get_current_profile_revision,
                                   user_id, factory=self._factory)
        try:
            safety.assert_can_generate_plan(
                user_id, revision if revision is not None else 0,
                factory=self._factory)
        except safety.SafetyGateError as e:
            refusal = assessed["advice"] + f"（{e}）"
            logger.warning("红线硬查询拒绝 trace=%s err=%s", trace_id, e)
            yield TokenEvent(token=refusal)
            yield DoneEvent(finish_reason="refused", text=refusal,
                            trace_id=trace_id)
            return
        self._check_cancelled(key)

        injuries = [i for i in profile.injuries if i != "无"]
        # R-IL-57：injuries 含"其他"（未明确部位）→ 排除全部已知禁忌
        # 并集保守选材，cautions 注明（不再只是一句提示）
        conservative = "其他" in injuries
        if conservative:
            injuries = sorted(set(injuries) | {"膝", "腰", "肩颈"})
        yield ToolStartEvent(name="list_exercises",
                             args={"exclude_contraindications": injuries})
        catalog = await self._run(repo.list_exercises,
                                  exclude_contraindications=injuries,
                                  factory=self._factory)
        yield ToolResultEvent(name="list_exercises",
                              result={"count": len(catalog)})
        plan_json = plan_builder.build_plan_json(profile, catalog)
        plan_obj = plan_builder.validate_plan_for_write(
            user_id, plan_json, factory=self._factory)
        self._check_cancelled(key)

        knowledge_chunks = await self._plan_knowledge(plan_json)
        knowledge_blocks, citations, knowledge_items = self._format_knowledge(
            knowledge_chunks)
        knowledge_text = "\n\n".join(knowledge_blocks)
        system = PLAN_SYSTEM
        if knowledge_text:
            system += ("\n\n" + KNOWLEDGE_BLOCK_NOTE
                       + "\n<knowledge>\n" + knowledge_text + "\n</knowledge>")
        plan_cautions = list(assessed["cautions"])
        if conservative:
            plan_cautions.append(
                "存在未明确伤病，已按保守方案选材，建议咨询专业人士")
        context = {"facts": facts, "plan": plan_json,
                   "cautions": plan_cautions,
                   "knowledge": knowledge_items,
                   "progress_note": "训练计划已由确定性代码生成，"
                                    "请将其整理为易读文案"}
        allowed = guard.collect_allowed_numbers(
            {"facts": facts, "plan": plan_json, "knowledge": knowledge_items})
        draft, failure = await self._generate_with_guard(
            system, text, context, allowed, trace_id,
            allowed_citations={item["key"] for item in citations})
        if draft is None:
            out = _REFUSAL_GUIDE + f"（输出校验未通过：{failure}）"
            logger.warning("计划文案校验失败 trace=%s failure=%s",
                           trace_id, failure)
            yield ErrorEvent(code="guard_failed", message=failure,
                             trace_id=trace_id)
            yield TokenEvent(token=out)
            await self._run(repo.append_message, session_id, user_id,
                            "assistant", out, factory=self._factory)
            yield DoneEvent(finish_reason="refused", text=out,
                            trace_id=trace_id, usage=self._llm_usage())
            return
        # R-2B-25：文案校验通过后才落库——拒答时不留下"已生成"状态
        yield ToolStartEvent(name="create_plan",
                             args={"weeks": len(plan_obj.weeks)})
        await self._run(repo.create_plan, user_id, plan_json,
                        factory=self._factory)
        yield ToolResultEvent(name="create_plan", result={"ok": True})
        self._check_cancelled(key)
        yield TokenEvent(token=draft)
        await self._run(repo.append_message, session_id, user_id,
                        "assistant", draft, factory=self._factory)
        self._mark_citations(draft, citations)
        yield DoneEvent(finish_reason="plan", text=draft,
                        trace_id=trace_id, usage=self._llm_usage(),
                        citations=citations)

    async def _chat(self, user_id, session_id, text, facts, plan,
                    trace_id, key):
        # R-2B-09：会话历史经 get_context（token 预算滑动窗口 + 确定性
        # 摘要归档）注入；R-2B-18：recall 传 factory 并经 to_thread 桥接
        history = await self._run(self._memory.get_context, user_id,
                                  session_id,
                                  token_budget=self._token_budget)
        summary = await self._run(repo.get_session_summary, session_id,
                                  user_id, factory=self._factory)
        hits = await self._run(self._memory.recall, user_id, text, top_k=5,
                               allow_embeddings=self._embedder is not None)
        memory_blocks = [
            f"- [{h.kind}] {h.content}（来源：{h.source}）" for h in hits]
        knowledge_hits = await self._search_knowledge(text)
        knowledge_blocks, citations, knowledge_items = self._format_knowledge(
            [hit.chunk for hit in knowledge_hits])
        # ⑥-5：情景记忆趋势摘要（与周报共用确定性计算）——注入
        # context["trends"]，其数字一并进入守卫 allowed；计算失败不阻断回答。
        trends: dict = {}
        try:
            trends = await self._run(self._memory.trend_digest, user_id, 7)
        except Exception:  # noqa: BLE001——趋势非关键路径
            logger.warning("趋势摘要计算失败，跳过注入 trace=%s",
                           trace_id, exc_info=True)
        # ⑥-4：统一预算组装（知识 800 / 记忆 600 / 历史剩余；超限停止）；
        # 头部余量使单块按 700 字判定，正文仍受 ≤600 字约束。
        # ⑥-5：早前对话摘要纳入同一预算记账（assemble 内挂到 system 末尾）。
        assembled = assemble(
            CHAT_SYSTEM, facts=facts, plan=plan,
            knowledge_blocks=knowledge_blocks,
            memory_blocks=memory_blocks,
            history=list(history), budget=self._token_budget,
            knowledge_note=KNOWLEDGE_BLOCK_NOTE,
            memory_note=MEMORY_BLOCK_NOTE,
            knowledge_item_char_max=700,
            history_summary=summary or "")
        system = assembled.system
        context = {"facts": facts, "memory": [asdict(h) for h in hits],
                   "plan": plan, "knowledge": knowledge_items,
                   "trends": trends}
        self._check_cancelled(key)
        # R-2B-10：允许数字集含计划与记忆数字——聊计划引用计划内数字
        # 不得被判无来源；⑥-3：知识块数字同样进入 allowed（§8.4.1）；
        # ⑥-5：趋势摘要数字同样可溯。
        allowed = guard.collect_allowed_numbers(
            {"facts": facts, "plan": plan,
             "memory": [asdict(h) for h in hits],
             "knowledge": knowledge_items,
             "trends": trends})
        allowed_citations = {item["key"] for item in citations}
        # handle_message 入口已落库本轮用户消息——history 末尾即当前消息，
        # 直接续接，不再重复追加；预算裁剪由 assemble 统一执行。
        messages = assembled.messages
        draft = failure = None
        for attempt in range(2):
            response = await self._llm.complete(system, messages,
                                                context=context)
            failures = guard.validate_output(
                response, allowed, allowed_citations=allowed_citations)
            # 与 _generate_with_guard 同口径（⑤走查实证）：缺免责声明
            # 不构成重写/拒答理由，确定性补齐；硬失败才重写一次。
            hard = [f for f in failures
                    if not f.startswith("缺少免责声明")]
            if not hard:
                if failures:
                    response = (response.rstrip() + "\n\n"
                                + CANONICAL_DISCLAIMER)
                draft, failure = response, ""
                break
            failure = "；".join(hard)
            messages = messages + [
                {"role": "assistant", "content": response},
                {"role": "user",
                 "content": REWRITE_SUFFIX.format(reasons=failure)}]
        if draft is None:
            out = _REFUSAL_GUIDE + f"（输出校验未通过：{failure}）"
            logger.warning("聊天输出校验失败 trace=%s failure=%s",
                           trace_id, failure)
            yield ErrorEvent(code="guard_failed", message=failure,
                             trace_id=trace_id)
            yield TokenEvent(token=out)
            await self._run(repo.append_message, session_id, user_id,
                            "assistant", out, factory=self._factory)
            yield DoneEvent(finish_reason="refused", text=out,
                            trace_id=trace_id, usage=self._llm_usage())
            return
        yield TokenEvent(token=draft)
        await self._run(repo.append_message, session_id, user_id,
                        "assistant", draft, factory=self._factory)
        # ④ 记忆写入 B：回答落库后提取记忆候选（失败降级跳过，不
        # 阻断本轮回答——候选确认入口在记忆页；开关关闭时完全跳过）
        candidates = []
        if self._extract_candidates:
            candidates = await self._extract_memory_candidates(
                user_id, session_id, text, trace_id)
        if candidates:
            yield MemoryCandidateEvent(candidates=candidates)
        self._mark_citations(draft, citations)
        yield DoneEvent(finish_reason="chat", text=draft,
                        trace_id=trace_id, usage=self._llm_usage(),
                        citations=citations)

    # ------------------------------------------------------------------
    # ④ 记忆写入 B：对话后候选提取（LLM 提取 → 去重 → pending 落库）
    # ------------------------------------------------------------------

    _CANDIDATE_MAX_CONTENT = 200      # 候选内容上限（R-M2-04：候选策略——
    # 提取的是一句话短事实/偏好，按 prompt ≤60 字产出；与用户显式
    # 保存的 2000 字上限不同口径，截断在此是兜底防超长，静默截断
    # 属可接受——候选需用户确认，语义不完整可被拒绝）
    _CANDIDATE_TRANSCRIPT_TURNS = 8   # 提取输入的最近消息条数（约 4 轮）

    async def _extract_memory_candidates(self, user_id: int, session_id: int,
                                         text: str, trace_id: str
                                         ) -> list[dict]:
        """从本轮对话提取记忆候选并落库 pending，返回可下发的事件载荷。

        降级口径：LLM 调用失败/输出非 JSON/校验全不过——一律跳过
        （记 warning 日志），绝不让候选提取影响本轮回答。确认/拒绝
        由用户在记忆页经 API 收口（未经确认不得注入上下文）。

        ⑥-5 治理（存储 §6.3）：active 条目达软上限（200）后不再新增
        Agent 候选；与已有记忆 token 集合 Jaccard ≥ 0.85 的近重复
        候选直接跳过（不静默双写）。
        """
        try:
            at_capacity = await self._run(self._memory.is_at_capacity,
                                          user_id)
        except Exception:  # noqa: BLE001——容量检查失败不阻断回答
            at_capacity = False
        if at_capacity:
            logger.info("候选提取：user=%s 记忆已达软上限 %d，本轮跳过",
                        user_id, MEMORY_ACTIVE_CAP)
            return []
        try:
            messages = await self._run(
                repo.list_messages, session_id, user_id,
                factory=self._factory)
        except Exception:   # 读历史失败同样降级（候选非关键路径）
            logger.warning("候选提取：读取会话消息失败 trace=%s",
                           trace_id, exc_info=True)
            return []
        transcript = messages[-self._CANDIDATE_TRANSCRIPT_TURNS:]
        user_text = "\n".join(f"[{m['role']}] {m['content']}"
                              for m in transcript)
        try:
            raw = await self._llm.complete(
                CANDIDATE_EXTRACTION_SYSTEM,
                [{"role": "user", "content": user_text}])
        except (LLMAuthenticationError, LLMBudgetExceededError):
            raise               # 认证/预算失败向上暴露（与主链路同口径）
        except Exception:
            logger.warning("候选提取：LLM 调用失败 trace=%s",
                           trace_id, exc_info=True)
            return []
        parsed = self._parse_candidates(raw)
        saved: list[dict] = []
        for kind, content in parsed:
            content = content.strip()[:self._CANDIDATE_MAX_CONTENT]
            if not content:
                continue
            # 三道去重：有效记忆已有 / 同内容 pending 已有 / 本轮已存
            if repo.find_active_memory_by_content(
                    user_id, kind, content,
                    factory=self._factory) is not None:
                continue
            if repo.find_pending_candidate_by_content(
                    user_id, kind, content,
                    factory=self._factory) is not None:
                continue
            if any(c["content"] == content and c["kind"] == kind
                   for c in saved):
                continue
            # ⑥-5：近重复（同 kind、token Jaccard ≥ 0.85）不静默双写
            try:
                near = await self._run(
                    self._memory.find_near_duplicate, user_id, kind, content)
            except Exception:  # noqa: BLE001——治理检查失败不阻断主链路
                near = None
            if near is not None:
                logger.info("候选提取：与已有记忆近重复（entry_id=%s），跳过",
                            near.get("id"))
                continue
            try:
                cid = await self._run(
                    repo.add_memory_candidate, user_id, session_id, kind,
                    content, factory=self._factory)
            except Exception:
                logger.warning("候选提取：落库失败 trace=%s",
                               trace_id, exc_info=True)
                continue
            saved.append({"candidate_id": cid, "kind": kind,
                          "content": content})
        if saved:
            logger.info("候选提取：user=%s trace=%s 新增候选 %d 条",
                        user_id, trace_id, len(saved))
        return saved

    @staticmethod
    def _parse_candidates(raw: str) -> list[tuple[str, str]]:
        """解析 LLM 输出的候选 JSON（数组或 {"candidates": [...]}），
        逐条校验 kind 白名单与 content 非空；任何解析/形状问题返回
        已收集的合法项（部分合法即利用，不整批丢弃）。"""
        try:
            data = json.loads(raw)
        except ValueError:
            return []
        if isinstance(data, dict):
            data = data.get("candidates", [])
        if not isinstance(data, list):
            return []
        out: list[tuple[str, str]] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind", "")).strip()
            content = str(item.get("content", "")).strip()
            if kind not in ("profile", "fact", "preference"):
                continue
            if content:
                out.append((kind, content))
        return out


class AgentPort(Protocol):
    """对外协议（B2-3 接口）：异步消息 → 事件流。

    R-2B-24：typing.Protocol 形态——静态检查与运行期结构化替换一致。
    """

    async def handle_message(self, user_id: int, session_id: int,
                             text: str) -> AsyncIterator[AgentEvent]: ...
