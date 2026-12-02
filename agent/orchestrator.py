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
import uuid
from dataclasses import asdict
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
)

from agent import guard, plan_builder, safety
from agent.context import assemble
from agent.events import (
    AgentEvent, CancelledEvent, DoneEvent, ErrorEvent, MemoryCandidateEvent,
    TokenEvent, ToolResultEvent, ToolStartEvent,
)
from agent.intake import IntakeStateMachine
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


class _Cancelled(Exception):
    """会话取消信号（编排层内部）。"""


class FitnessAgent:
    """AgentPort 实现：确定性流水线 + 可替换 LLM（LLMPort）。"""

    def __init__(self, llm: LLMPort, *,
                 factory: EngineFactory | None = None,
                 token_budget: int = CONTEXT_TOKEN_BUDGET_DEFAULT,
                 extract_memory_candidates: bool = False,
                 retriever=None, embedder=None) -> None:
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
        self._intakes: dict[tuple[int, int], IntakeStateMachine] = {}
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
        """采集分支。返回 (events, Profile|None, just_completed|None)：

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
            self._intakes.pop(key, None)
            await self._run(repo.deactivate_current_profile, user_id,
                            factory=self._factory)
            sm = IntakeStateMachine(None)
            self._intakes[key] = sm
            first = sm.next_question()
            guide = ("已为你重置档案采集，之前的档案版本仍保留在历史记录中。"
                     "我们从第一个问题重新开始：")
            await self._run(repo.append_message, session_id, user_id,
                            "assistant", guide + str(first[1]),
                            factory=self._factory)
            events.append(TokenEvent(token=guide))
            events.append(TokenEvent(token=str(first[1])))
            events.append(DoneEvent(finish_reason="intake_question",
                                    trace_id=trace_id))
            return events, None, None
        sm = self._intakes.get(key)
        if sm is None:
            # R-2B-01：采集起点（含进程重启后 Z6 约定的重新采集）——
            # 首轮主动下发第一个问题，不消费首条用户消息
            sm = IntakeStateMachine(raw_profile)
            self._intakes[key] = sm
            first = sm.next_question()
            if first is None:
                # R-2B-33：字段齐全但校验未过——给可修复引导而非 500
                guide = ("档案信息校验未通过，请检查已填写的健康信息后"
                         "重新输入，或回复「重置」从头重新采集。")
                await self._run(repo.append_message, session_id, user_id,
                                "assistant", guide, factory=self._factory)
                events.append(TokenEvent(token=guide))
                events.append(DoneEvent(finish_reason="intake_retry",
                                        trace_id=trace_id))
                return events, None, None
            # R-2B-33：首问落 assistant 消息，对话历史完整可续
            await self._run(repo.append_message, session_id, user_id,
                            "assistant", str(first[1]),
                            factory=self._factory)
            events.append(TokenEvent(token=str(first[1])))
            events.append(DoneEvent(finish_reason="intake_question",
                                    trace_id=trace_id))
            return events, None, None
        status, payload = sm.feed(text)
        if status == "parse_error":
            events.append(TokenEvent(token=payload))
            events.append(DoneEvent(finish_reason="intake_retry",
                                    trace_id=trace_id))
            return events, None, None
        if status == "question":
            await self._run(repo.append_message, session_id, user_id,
                            "assistant", str(payload), factory=self._factory)
            events.append(TokenEvent(token=str(payload)))
            events.append(DoneEvent(finish_reason="intake_question",
                                    trace_id=trace_id))
            return events, None, None
        # done：收齐必填项 → 组装校验落库
        try:
            profile = Profile(**payload)
        except TypeError as e:
            events.append(ErrorEvent(code="profile_invalid",
                                     message=str(e), trace_id=trace_id))
            events.append(DoneEvent(finish_reason="error",
                                    trace_id=trace_id))
            return events, None, None
        errors = validate_profile(profile)
        if errors:
            events.append(ErrorEvent(code="profile_invalid",
                                     message="；".join(errors),
                                     trace_id=trace_id))
            events.append(DoneEvent(finish_reason="error",
                                    trace_id=trace_id))
            return events, None, None
        events.append(ToolStartEvent(
            name="save_user_profile",
            args={"schema_version": PROFILE_SCHEMA_VERSION}))
        await self._run(repo.save_profile, user_id,
                        profile_to_dict(profile), factory=self._factory)
        events.append(ToolResultEvent(name="save_user_profile",
                                      result={"ok": True}))
        return events, profile, True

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
        context = {"facts": facts, "plan": plan_json,
                   "cautions": assessed["cautions"],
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
