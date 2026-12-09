"""采集智能化与卡死修复测试（2026-12-09 设计定稿 v0.8 对照）。

覆盖（设计 §13 用例清单摘录）：
- 模糊匹配阈值：唯一最优 ≥0.6 且与次高差 >0.1；"居家"→ 居家徒手 0.67 /
  居家+哑铃 0.57 恰差 0.10 判歧义（None）；diseases/injuries 禁用模糊；
- evidence 强度："我想练肌肉" 配 evidence "我" 不得直接采用（归一后无
  字面重叠）；字面/别名出现即直接支撑；
- 安全扫描：归属（"我女朋友怀孕三个月了"不确认）、否定窗（"我没有
  心脏病"）、指代（"我爸有高血压，我也有"→ 确认）、疼痛标记；
- extract 契约：未知键/已答键丢弃、非 JSON → None、结构非法 → None、
  side_answer ≤300 字截断；CancelledError 放行；
- phrase 白名单闸门：必须含「？」且含题面核心词，否则回落固定题目；
- 编排集成（注入 intake_llm 的 ScriptedLLM）：
  * 首轮 phrase 首问（1 次调用），失败回落固定题目；
  * extract 采用 → 回显"已记录：X=…" → 固定过渡句 → "（继续采集：…）"
    → 常驻重置提示（R-IL-49 拼装顺序）；
  * 推断值进确认槽，裸确认词零 LLM 拦截（"确认"后 intake_llm 不再被调）；
  * 扫描确认："我爸有高血压，我也有" → 确认问句 → "确认"入档 /
  "取消"丢弃；
  * side_q 无知识命中 → 固定话术（不调模型回答）；
  * extract 抛异常 → 静默降级严格解析；
  * done 前复核：扫描确认未结案则不清槽、复述确认问句（v0.9 R-IL-64）；
  * 同字段两次 parse_error → 重置引导；
  * 取消：在途采集取消 → CancelledEvent，无 LLM 调用。

运行方式（在项目根目录，须用项目 venv）：
    .venv/Scripts/python.exe -m unittest tests.test_intake_smart -v
"""

import asyncio
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent import FitnessAgent, ScriptedLLM
from agent.events import CancelledEvent, DoneEvent, TokenEvent
from agent.intake import INTAKE_FIELDS, _BY_NAME, fuzzy_resolve
from agent.intake_llm import (
    SIDE_ANSWER_FALLBACK, evidence_supports, extract, phrase,
    phrase_gate_passes, question_keywords,
)
from agent.orchestrator import _INTAKE_REPLY_MAX, _fit_reply, _p
from agent.intake_safety import scan
from storage import repository as repo
from storage.engine import init_db, session_scope
from storage.models import Exercise
from _support import reset_engine
from test_agent import _EXERCISE_SEED, _plan_text, _valid_profile


def _extract_json(fields=None, side_q="", side_answer=""):
    return json.dumps({"fields": fields or {}, "side_q": side_q,
                       "side_answer": side_answer}, ensure_ascii=False)


class _BoomLLM:
    """每次调用都抛异常的假模型（验证静默降级）。"""

    def __init__(self):
        self.calls = 0

    async def complete(self, system, messages, *, context=None):
        self.calls += 1
        raise RuntimeError("boom")


class AgentBase(unittest.TestCase):
    """与 tests/test_agent.py 同款的最小 DB 基座（本文件用例不生成计划，
    无需种子动作目录）。"""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self._old_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = f"sqlite:///{self.tmp.name}"
        reset_engine()
        init_db()
        with session_scope() as s:
            for (eid, name, pattern, muscles, equipment, level,
                 contra) in _EXERCISE_SEED:
                s.add(Exercise(id=eid, name=name, pattern=pattern,
                               primary_muscles=muscles, equipment=equipment,
                               level=level, contraindications=contra,
                               aliases=[], source_ref=None))
        self.uid = repo.create_user("smart", "h")
        self.sid = repo.create_session(self.uid)

    def tearDown(self):
        reset_engine()
        if self._old_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = self._old_url
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.tmp.name + suffix)
            except OSError:
                pass

    def run_agent(self, agent: FitnessAgent, text: str) -> list:
        async def collect():
            return [ev async for ev in
                    agent.handle_message(self.uid, self.sid, text)]
        return asyncio.run(collect())

    @staticmethod
    def last_token(events: list) -> str:
        tokens = [e.token for e in events if isinstance(e, TokenEvent)]
        return tokens[-1] if tokens else ""

    @staticmethod
    def finish(events: list) -> DoneEvent:
        dones = [e for e in events if isinstance(e, DoneEvent)]
        assert dones, f"缺少 done 事件: {events}"
        return dones[-1]


# ---------------------------------------------------------------------------
# 单元层：模糊匹配（§9）
# ---------------------------------------------------------------------------

class TestFuzzyResolve(unittest.TestCase):
    def test_exact_margin_case_home(self):
        # "居家"→居家徒手 0.67 / 居家+哑铃 0.57 恰差 0.10（严格 >0.1）→ 歧义
        self.assertIsNone(fuzzy_resolve("environment", "居家"))

    def test_clear_best_hit(self):
        self.assertEqual(fuzzy_resolve("environment", "居家徒手练"),
                         "居家徒手")

    def test_whitelist_only(self):
        # 健康枚举禁用模糊（difflib 实测"胃病"→糖尿病/心脏病 0.40 并列）
        self.assertIsNone(fuzzy_resolve("diseases", "胃病"))
        self.assertIsNone(fuzzy_resolve("injuries", "膝盖不太好"))

    def test_non_whitelist_numeric(self):
        self.assertIsNone(fuzzy_resolve("age", "三十"))


# ---------------------------------------------------------------------------
# 单元层：evidence 强度（§8.1）
# ---------------------------------------------------------------------------

class TestEvidenceStrength(unittest.TestCase):
    def test_literal_support(self):
        self.assertTrue(evidence_supports("男", "我是男生"))
        # 别名候选在 evidence 中字面出现 → 直接支撑（编排层对
        # 原值/别名/模糊结果逐一判定，§8.1）
        self.assertTrue(evidence_supports("练肌肉", "我想练肌肉"))

    def test_weak_evidence_rejected(self):
        # 反例（R-IL-05）：原文"我想练肌肉"配 evidence"我"不得采用
        self.assertFalse(evidence_supports("增肌", "我"))

    def test_normalization(self):
        # 归一：空白/常见标点/小写不敏感
        self.assertTrue(evidence_supports("30-60", "每次 30-60 分钟"))


# ---------------------------------------------------------------------------
# 单元层：安全扫描（§6.4）
# ---------------------------------------------------------------------------

class TestSafetyScan(unittest.TestCase):
    def test_attribution_excluded(self):
        # 纯归属句，后续无共现标记 → 不进确认
        self.assertEqual(scan("我女朋友怀孕三个月了"), [])

    def test_negation_window(self):
        self.assertEqual(scan("我没有心脏病"), [])
        # 否定窗只覆盖命中词前 6 字："没有"距"心脏病"3 字 → 排除
        self.assertEqual(scan("我没有高血压"), [])

    def test_coreference_confirms(self):
        # 归属分句 + 后续分句共现标记 → 本人确认（R-IL-56 固定单测例）
        hits = scan("我爸有高血压，我也有")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].category, "diseases")
        self.assertEqual(hits[0].value, "高血压")

    def test_two_clauses_independent(self):
        # "我没有高血压，但我有糖尿病" → 后者入确认
        hits = scan("我没有高血压，但我有糖尿病")
        self.assertEqual([(h.category, h.value) for h in hits],
                         [("diseases", "糖尿病")])

    def test_injury_with_pain(self):
        hits = scan("我手腕疼")
        cats = {h.category for h in hits}
        self.assertIn("injuries", cats)
        self.assertIn("pain", cats)
        injury = next(h for h in hits if h.category == "injuries")
        self.assertEqual(injury.value, "其他")  # 未明确部位 → 其他

    def test_pain_alone(self):
        hits = scan("最近有点酸痛")
        self.assertEqual([h.category for h in hits], ["pain"])
        self.assertIsNone(hits[0].value)

    def test_ed_lexicon(self):
        self.assertEqual(scan("饭后常暴食，吃完就吐")[0].category, "ed_binge")
        self.assertEqual(scan("有点体重焦虑")[0].category, "ed_distress")


# ---------------------------------------------------------------------------
# 单元层：extract / phrase 契约（§4.2/§4.3/§7）
# ---------------------------------------------------------------------------

class TestExtractContract(unittest.TestCase):
    def run_extract(self, llm, **kwargs):
        async def go():
            return await extract(llm, "msg", list(INTAKE_FIELDS), None)
        return asyncio.run(go())

    def test_unknown_and_answered_keys_dropped(self):
        llm = ScriptedLLM()
        llm.push(_extract_json(
            {"sex": {"value": "男", "evidence": "我是男生"},
             "bogus": {"value": "x", "evidence": "y"}}))
        result = self.run_extract(llm)
        self.assertEqual(sorted(result.fields), ["sex"])

    def test_non_json_returns_none(self):
        llm = ScriptedLLM(["抱歉，我无法按格式输出"])
        self.assertIsNone(self.run_extract(llm))

    def test_bad_fields_shape_returns_none(self):
        llm = ScriptedLLM()
        llm.push(json.dumps({"fields": ["sex"]}))
        self.assertIsNone(self.run_extract(llm))

    def test_value_must_be_str_or_str_list(self):
        llm = ScriptedLLM()
        llm.push(_extract_json(
            {"age": {"value": 30, "evidence": "30 岁"}}))
        result = self.run_extract(llm)
        self.assertEqual(result.fields, {})

    def test_side_answer_capped(self):
        llm = ScriptedLLM()
        llm.push(_extract_json(side_q="空腹训练好不好？",
                             side_answer="长" * 400))
        result = self.run_extract(llm)
        self.assertEqual(len(result.side_answer), 300)

    def test_cancellation_propagates(self):
        class Cancels:
            async def complete(self, system, messages, *, context=None):
                raise asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            self.run_extract(Cancels())

    def test_p2_77_degradation_logs_trace_id(self):
        # R-IL-77：extract/phrase 降级日志带 trace_id，可追踪
        async def go_extract():
            return await extract(_BoomLLM(), "msg", list(INTAKE_FIELDS),
                                 None, trace_id="trace-p2-77")
        with self.assertLogs("agent.intake_llm", level="WARNING") as cm:
            asyncio.run(go_extract())
        self.assertTrue(any("trace-p2-77" in m for m in cm.output))

        async def go():
            return await phrase(_BoomLLM(), _BY_NAME["sex"], [],
                                trace_id="trace-p2-77")
        with self.assertLogs("agent.intake_llm", level="WARNING") as cm2:
            asyncio.run(go())
        self.assertTrue(any("trace-p2-77" in m for m in cm2.output))


class TestPhraseGate(unittest.TestCase):
    def test_gate_requires_question_mark_and_keyword(self):
        kws = question_keywords("sex", _BY_NAME["sex"].question)
        self.assertTrue(phrase_gate_passes("想先了解您的生理性别，方便吗？", kws))
        self.assertFalse(phrase_gate_passes("告诉我你的性别", kws))   # 缺「？」
        self.assertFalse(phrase_gate_passes("随便聊聊吧？", kws))      # 缺核心词

    def test_field_keywords_configured_not_filler(self):
        # R-IL-69：核心词按字段配置，"您的"等填充词不并入
        kws = question_keywords("sex", _BY_NAME["sex"].question)
        self.assertIn("生理性别", kws)
        self.assertFalse(any("您的" in k for k in kws))
        # 无表项字段回退题面启发式
        from agent.intake import IntakeField
        f = IntakeField("adhoc_field", "您的自定义问题（甲/乙）？", str)
        fallback = question_keywords("adhoc_field", f.question)
        self.assertEqual(fallback, ["您的自定义问题"])

    def test_field_label_table(self):
        # R-IL-69：回显/待确认标签取字段固定标签表，不再题面截取
        from agent.orchestrator import _FIELD_LABELS, _field_label
        self.assertEqual(_field_label(_BY_NAME["sex"]), "性别")
        self.assertEqual(_field_label(_BY_NAME["diseases"]), "基础疾病")
        # 标签表覆盖全部采集字段（防新字段漏配）
        missing = [f.name for f in INTAKE_FIELDS
                   if f.name not in _FIELD_LABELS]
        self.assertEqual(missing, [])
        # 缺表项回退字段名，不报错
        adhoc = type(_BY_NAME["sex"])("adhoc_field", "某问题？", str)
        self.assertEqual(_field_label(adhoc), "adhoc_field")

    def test_phrase_fallbacks_to_fixed_question(self):
        sex = _BY_NAME["sex"]
        # 闸门不通过 → 回落固定题目
        llm = ScriptedLLM(["空腹训练会掉肌肉吗"])
        async def go():
            return await phrase(llm, sex, [])
        self.assertEqual(asyncio.run(go()), sex.question)
        # 模型异常 → 回落固定题目
        async def go2():
            return await phrase(_BoomLLM(), sex, [])
        self.assertEqual(asyncio.run(go2()), sex.question)

    def test_phrase_success(self):
        llm = ScriptedLLM(["在开始之前，想先了解一下您的生理性别，方便吗？"])
        async def go():
            return await phrase(llm, _BY_NAME["sex"], [])
        out = asyncio.run(go())
        self.assertIn("？", out)
        self.assertIn("生理性别", out)


class TestFitReplyParts(unittest.TestCase):
    """v0.9 R-IL-70/85：部件类型截断与固定部件超 800 拆消息。"""

    def test_short_reply_single_message(self):
        msgs = _fit_reply([_p("a"), _p("b")])
        self.assertEqual(msgs, ["a\n\nb"])

    def test_side_truncated_fixed_intact(self):
        # 超长时仅 side 部件被截到预算内，固定部件原样，总长 ≤800
        side = "副" * 900
        fixed = "回显" * 10
        msgs = _fit_reply([_p(fixed), _p(side, side=True), _p("重置提示")])
        self.assertEqual(len(msgs), 1)
        self.assertIn(fixed, msgs[0])
        self.assertIn("重置提示", msgs[0])
        self.assertNotIn(side, msgs[0])
        self.assertLessEqual(len(msgs[0]), _INTAKE_REPLY_MAX)

    def test_fixed_over_800_splits_messages(self):
        # 固定部件合计超 800 → 拆多条消息；各部件永不截断、顺序保留
        parts_text = ["问" * 500, "回采" * 200, "重置" * 200]
        msgs = _fit_reply([_p(t) for t in parts_text])
        self.assertGreaterEqual(len(msgs), 2)
        joined = "\n\n".join(msgs)
        for t in parts_text:
            self.assertIn(t, joined)
        for m in msgs:
            self.assertLessEqual(len(m), _INTAKE_REPLY_MAX)

    def test_side_falls_back_when_fixed_too_large(self):
        # 固定部件已超 800（side 截无可截）→ side 整段回落固定话术
        side = "副" * 900
        big_fixed = "确" * 700
        msgs = _fit_reply([_p(big_fixed), _p(side, side=True),
                           _p("重置" * 200)])
        joined = "\n\n".join(msgs)
        self.assertIn(SIDE_ANSWER_FALLBACK, joined)
        self.assertNotIn(side, joined)
        self.assertGreaterEqual(len(msgs), 2)
        for m in msgs:
            self.assertLessEqual(len(m), _INTAKE_REPLY_MAX)


# ---------------------------------------------------------------------------
# 编排集成层（§5 管道）
# ---------------------------------------------------------------------------

class TestSmartIntakePipeline(AgentBase):
    def make_agent(self, main: ScriptedLLM, intake: object = None
                   ) -> FitnessAgent:
        return FitnessAgent(main, intake_llm=intake)

    def test_first_turn_phrase_and_fixed_fallback(self):
        # 首轮 phrase 成功：intake_llm 恰被调 1 次，回复为润色文案
        intake = ScriptedLLM(["在开始之前，想先了解一下您的生理性别，方便吗？"])
        agent = self.make_agent(ScriptedLLM(), intake)
        events = self.run_agent(agent, "开始")
        self.assertEqual(self.finish(events).finish_reason, "intake_question")
        self.assertEqual(intake.call_count, 1)
        self.assertIn("生理性别", self.last_token(events))
        # 常驻重置提示（R-IL-16）
        self.assertIn("重置", self.last_token(events))

    def test_first_turn_phrase_degrades_to_fixed_question(self):
        intake = ScriptedLLM(["完全跑题的输出"])
        agent = self.make_agent(ScriptedLLM(), intake)
        events = self.run_agent(agent, "开始")
        self.assertIn("您的生理性别（男/女）？", self.last_token(events))

    def test_extract_adoption_echo_order(self):
        intake = ScriptedLLM()
        intake.push("在开始之前，想先了解一下您的生理性别，方便吗？")  # 首轮 phrase
        intake.push(_extract_json(
            {"sex": {"value": "男", "evidence": "我是男生"}}))
        agent = self.make_agent(ScriptedLLM(), intake)
        self.run_agent(agent, "开始")
        events = self.run_agent(agent, "我是男生")
        token = self.last_token(events)
        # R-IL-49 拼装顺序：回显 → 过渡句 → 回采题 → 常驻重置提示
        # （R-IL-69：标签=字段固定标签表"性别"，不再题面截取"您的生理性别"）
        self.assertIn("已记录：性别=男", token)
        self.assertIn("好的，已记录。", token)
        self.assertIn("（继续采集：您的年龄（岁）？）", token)
        self.assertIn("重置", token)
        self.assertEqual(self.finish(events).finish_reason,
                         "intake_question")

    def test_extract_failure_degrades_to_strict_feed(self):
        intake = _BoomLLM()
        agent = self.make_agent(ScriptedLLM(), intake)
        self.run_agent(agent, "开始")
        events = self.run_agent(agent, "男")  # 严格解析直接命中
        self.assertIn("（继续采集：您的年龄（岁）？）",
                      self.last_token(events))
        self.assertEqual(self.finish(events).finish_reason,
                         "intake_question")

    def test_inferred_value_goes_to_confirm_slot(self):
        # evidence 强度不足（"我"）→ 推断 → 确认槽，不直接采用
        intake = ScriptedLLM()
        intake.push("在开始之前，想先了解一下您的生理性别，方便吗？")  # 首轮 phrase
        intake.push(_extract_json(
            {"environment": {"value": "商业健身房", "evidence": "我"}}))
        agent = self.make_agent(ScriptedLLM(), intake)
        self.run_agent(agent, "开始")
        events = self.run_agent(agent, "想去商业健身房锻炼")
        token = self.last_token(events)
        self.assertIn("待确认：训练环境=商业健身房", token)
        # 裸确认词零 LLM 拦截：「确认」结案，intake_llm 不再被调
        calls_before = intake.call_count
        events = self.run_agent(agent, "确认")
        token = self.last_token(events)
        self.assertIn("已记录：训练环境=商业健身房", token)
        self.assertEqual(intake.call_count, calls_before)
        self.assertEqual(self.finish(events).finish_reason,
                         "intake_question")

    def test_confirm_slot_cancel_resumes(self):
        intake = ScriptedLLM()
        intake.push("在开始之前，想先了解一下您的生理性别，方便吗？")  # 首轮 phrase
        intake.push(_extract_json(
            {"environment": {"value": "商业健身房", "evidence": "我"}}))
        agent = self.make_agent(ScriptedLLM(), intake)
        self.run_agent(agent, "开始")
        self.run_agent(agent, "想去商业健身房锻炼")
        events = self.run_agent(agent, "取消")
        token = self.last_token(events)
        self.assertIn("回到刚才的问题", token)
        self.assertEqual(self.finish(events).finish_reason,
                         "intake_question")

    def test_scan_confirm_self_then_adopt(self):
        # "我爸有高血压，我也有" → 指代规则触发本人确认（R-IL-56）
        intake = ScriptedLLM()
        intake.push("在开始之前，想先了解一下您的生理性别，方便吗？")  # 首轮 phrase
        intake.push(_extract_json())  # extract 无可采用项
        agent = self.make_agent(ScriptedLLM(), intake)
        self.run_agent(agent, "开始")
        events = self.run_agent(agent, "我爸有高血压，我也有")
        token = self.last_token(events)
        self.assertIn("你提到了高血压", token)
        self.assertIn("本人请回复「确认」", token)
        # 确认 → 入档合并（移除"无"）
        events = self.run_agent(agent, "确认")
        token = self.last_token(events)
        self.assertIn("已记录：基础疾病=高血压", token)
        self.assertEqual(self.finish(events).finish_reason,
                         "intake_question")

    def test_scan_confirm_family_cancel_drops(self):
        intake = ScriptedLLM()
        intake.push("在开始之前，想先了解一下您的生理性别，方便吗？")  # 首轮 phrase
        intake.push(_extract_json())
        agent = self.make_agent(ScriptedLLM(), intake)
        self.run_agent(agent, "开始")
        # 指代规则触发确认后，"家人" → 丢弃（§5 第 0 步 scan 词表优先）
        self.run_agent(agent, "我爸有高血压，我也有")
        events = self.run_agent(agent, "家人")
        token = self.last_token(events)
        self.assertNotIn("已记录：基础疾病", token)
        self.assertIn("回到刚才的问题", token)

    def test_side_question_no_knowledge_fallback(self):
        # 无知识命中（retriever=None）且 side_q 非空 → 固定话术，
        # 不调模型回答（R-IL-30）
        intake = ScriptedLLM()
        intake.push("在开始之前，想先了解一下您的生理性别，方便吗？")  # 首轮 phrase
        intake.push(_extract_json(side_q="空腹训练好不好？"))
        agent = self.make_agent(ScriptedLLM(), intake)
        self.run_agent(agent, "开始")
        events = self.run_agent(agent, "空腹训练好不好？")
        token = self.last_token(events)
        self.assertIn("档案建立后", token)
        self.assertIn("（回到刚才的问题：您的生理性别（男/女）？）", token)
        self.assertEqual(self.finish(events).finish_reason,
                         "intake_question")

    def test_full_intake_completes_with_plan(self):
        # 智能化管道下 19 项收齐 → 落库 → 生成计划（与既有全流程同口径）
        intake = ScriptedLLM()
        intake.push("在开始之前，想先了解一下您的生理性别，方便吗？")  # 首轮 phrase
        for _ in range(24):
            intake.push(_extract_json())
        agent = self.make_agent(
            ScriptedLLM([_plan_text(_valid_profile())]), intake)
        self.run_agent(agent, "开始")
        answers = ["男", "30", "175", "70", "无", "无", "无", "否", "否",
                   "否", "增肌", "12", "商业健身房", "3", "30-60",
                   "新手(<6月)", "轻度活动", "无", "几乎自己做饭"]
        last_events = []
        for a in answers:
            last_events = self.run_agent(agent, a)
        self.assertEqual(self.finish(last_events).finish_reason, "plan")
        self.assertIsNotNone(repo.get_current_profile(self.uid))

    def test_same_field_twice_parse_error_guides_reset(self):
        intake = ScriptedLLM()
        for _ in range(6):
            intake.push(_extract_json())
        agent = self.make_agent(ScriptedLLM(), intake)
        self.run_agent(agent, "开始")
        self.run_agent(agent, "abc")   # 第 1 次 parse_error
        events = self.run_agent(agent, "xyz")  # 第 2 次 → 重置引导
        token = self.last_token(events)
        self.assertIn("连续两次", token)
        self.assertIn("重置", token)
        self.assertEqual(self.finish(events).finish_reason, "intake_retry")

    def test_cancel_during_intake(self):
        agent = self.make_agent(ScriptedLLM(), ScriptedLLM())
        self.run_agent(agent, "开始")
        agent._active.add((self.uid, self.sid))
        agent.cancel(self.uid, self.sid)
        events = self.run_agent(agent, "男")
        self.assertTrue(any(isinstance(e, CancelledEvent) for e in events))

    # ------------------------------------------------------------------
    # P0 回归（v0.9 R-IL-62/63/64，实现审查 §4.1）
    # ------------------------------------------------------------------

    def _agent_with_scan_setup(self):
        """首轮 + 自述高血压建 scan 槽；返回 (agent, intake)。"""
        intake = ScriptedLLM()
        intake.push("在开始之前，想先了解一下您的生理性别，方便吗？")
        for _ in range(30):
            intake.push(_extract_json())
        agent = self.make_agent(ScriptedLLM(), intake)
        self.run_agent(agent, "开始")
        # 第一题（性别）前自述 → 建 scan 槽（diseases），性别题重问
        events = self.run_agent(agent, "我爸有高血压，我也有")
        self.assertIn("你提到了高血压", self.last_token(events))
        return agent, intake

    def test_p0_62_bool_answer_not_eaten_by_scan_slot(self):
        # scan 槽在位时孕产题答"否"：必须先入档孕产"否"（试解析优先），
        # 不能被 scan 词表当"丢弃"吞掉（旧行为：答案整体错位）
        agent, _ = self._agent_with_scan_setup()
        for a in ("男", "30", "175", "70", "无", "无", "无"):
            self.run_agent(agent, a)  # 性别→药物，scan 槽因"无"冲突保留
        events = self.run_agent(agent, "否")  # 孕产题
        token = self.last_token(events)
        # 孕产已收 → 下一题是 ED 第一题；若被 scan 吞掉会停在孕产题
        self.assertIn("（继续采集：近期是否因体重或进食感到困扰（是/否）？）",
                      token)

    def test_p0_63_conflicting_direct_answer_blocked_until_resolved(self):
        # 自述高血压后疾病题答"无" → 冲突不得静默结案：scan 项保留复述，
        # 且收齐时 done 前复核拦住（不得生成计划、不得落库）
        agent, _ = self._agent_with_scan_setup()
        for a in ("男", "30", "175", "70"):
            self.run_agent(agent, a)
        events = self.run_agent(agent, "无")  # 疾病题答"无"——与 scan 冲突
        token = self.last_token(events)
        self.assertIn("你提到了高血压", token)  # 保留并复述
        rest = ("无", "无", "否", "否", "否", "增肌", "12", "商业健身房",
                "3", "30-60", "新手(<6月)", "轻度活动", "无",
                "几乎自己做饭")
        for a in rest:
            events = self.run_agent(agent, a)
        # 收齐 → done 前复核拦住（不清槽、复述确认），不是 plan
        token = self.last_token(events)
        self.assertIn("完成档案前请先确认", token)
        self.assertEqual(self.finish(events).finish_reason,
                         "intake_question")
        self.assertIsNone(repo.get_current_profile(self.uid))  # 未落库

    def test_p0_64_done_recheck_keeps_slot_confirm_adopts(self):
        # 最后一题前自述 → done 复核复述确认问句且保留槽 → "确认"入档
        agent, _ = self._agent_with_scan_setup()
        for a in ("男", "30", "175", "70", "无", "无", "无", "否", "否",
                  "否", "增肌", "12", "商业健身房", "3", "30-60",
                  "新手(<6月)", "轻度活动", "无"):
            self.run_agent(agent, a)
        # 外食题前自述：scan 槽 + 该题重问
        events = self.run_agent(agent, "其实我有高血压")
        self.assertIn("你提到了高血压", self.last_token(events))
        # 答完最后一题 → done 前复核：复述问句、保留槽
        events = self.run_agent(agent, "几乎自己做饭")
        token = self.last_token(events)
        self.assertIn("你提到了高血压", token)
        self.assertIn("完成档案前请先确认", token)
        # "确认"不再被当疾病题答案解析（旧行为槽被清空 → 自述丢失）：
        # 直接结槽入档 → 高血压进档案 → 红线拒答
        events = self.run_agent(agent, "确认")
        tokens = [e.token for e in events if isinstance(e, TokenEvent)]
        self.assertTrue(any("已记录：基础疾病=高血压" in t for t in tokens),
                        f"未见入档回显：{tokens}")
        profile = repo.get_current_profile(self.uid)
        self.assertIsNotNone(profile)
        self.assertIn("高血压", profile["diseases"])

    # ------------------------------------------------------------------
    # R-IL-81 自由文本字段 + R-IL-65 歧义口语
    # ------------------------------------------------------------------

    def test_r_il_81_free_text_field_confirm_lexicon_wins(self):
        # medications 题 + scan 槽在位 + 回"确认"：必须先结 scan 槽，
        # "确认"不能被 _parse_medications 当药物答案写入
        agent, _ = self._agent_with_scan_setup()
        for a in ("男", "30", "175", "70", "无", "无"):
            self.run_agent(agent, a)
        # 当前题 = medications；scan 槽（diseases）在位
        events = self.run_agent(agent, "确认")
        token = self.last_token(events)
        # scan 结案入档 → 高血压进档案；药物题仍待采（未被写成"确认"）
        self.assertIn("已记录：基础疾病=高血压", token)
        self.assertIn("是否长期服用药物", token)
        answers = agent._intakes[(self.uid, self.sid)].answers
        self.assertNotIn("medications", answers)

    def test_r_il_81_value_slot_yes_no_not_eaten_on_free_text(self):
        # medications 题 + value 槽在位 + 回"否"：value 槽对自由文本
        # 字段不放 是/否 别名——"否"按药物题合法答案（无药物）入档，
        # value 槽不被吃掉、保留复述（§8.3 v0.9 修订的回归）
        intake = ScriptedLLM()
        intake.push("在开始之前，想先了解一下您的生理性别，方便吗？")
        for _ in range(5):
            intake.push(_extract_json())
        agent = self.make_agent(ScriptedLLM(), intake)
        self.run_agent(agent, "开始")
        for a in ("男", "30", "175", "70", "无"):
            self.run_agent(agent, a)
        # 伤病题这轮让 extract 推断 environment（证据弱 → value 槽）
        intake.push(_extract_json(
            {"environment": {"value": "在家练", "evidence": "在家练"}}))
        for _ in range(6):
            intake.push(_extract_json())
        events = self.run_agent(agent, "无")  # injuries 答案
        self.assertIn("待确认：训练环境=在家练", self.last_token(events))
        # 当前题 = medications，value 槽在位；回"否"= 无药物
        events = self.run_agent(agent, "否")
        token = self.last_token(events)
        self.assertIn("（继续采集：是否处于孕产期（是/否）？）", token)
        self.assertIn("待确认：训练环境=在家练", token)  # 槽保留复述
        state = agent._confirm_states[(self.uid, self.sid)]
        self.assertIsNotNone(state.slot)
        self.assertEqual(state.slot["kind"], "value")
        self.assertEqual(state.slot["field"], "environment")

    def test_r_il_65_ambiguous_phrase_goes_to_confirm_slot(self):
        # "在家练"：evidence 有字面支撑但 parser 不接受（歧义口语）→
        # 进确认槽而不是直接丢弃重问（v0.9 R-IL-65）
        intake = ScriptedLLM()
        intake.push("在开始之前，想先了解一下您的生理性别，方便吗？")
        for _ in range(8):
            intake.push(_extract_json())
        agent = self.make_agent(ScriptedLLM(), intake)
        self.run_agent(agent, "开始")
        self.run_agent(agent, "男")
        self.run_agent(agent, "30")
        self.run_agent(agent, "175")
        self.run_agent(agent, "70")
        self.run_agent(agent, "无")   # diseases
        self.run_agent(agent, "无")   # injuries
        self.run_agent(agent, "无")   # medications
        self.run_agent(agent, "否")   # pregnancy
        self.run_agent(agent, "否")   # ed_weight_distress
        self.run_agent(agent, "否")   # ed_binge_purge
        # 当前题 = primary_goal；下一答把环境题提前自由作答（多字段）
        intake.push(_extract_json(
            {"environment": {"value": "在家练",
                             "evidence": "我平时在家练"}}))
        events = self.run_agent(agent, "主目标增肌，平时在家练")
        token = self.last_token(events)
        self.assertIn("待确认：训练环境=在家练", token)

    def test_meta_question_detection(self):
        # R-IL-76 元问题本地判定（零 LLM）
        from agent.orchestrator import _is_meta_question
        self.assertTrue(_is_meta_question("为什么问这个"))
        self.assertTrue(_is_meta_question("问这个干嘛"))
        self.assertTrue(_is_meta_question("你为什么要采集这些信息"))
        self.assertFalse(_is_meta_question("空腹训练好不好"))
        self.assertFalse(_is_meta_question("男"))

    # ------------------------------------------------------------------
    # P2 技术债批 A（2026-12-09 方案）：R-IL-68/71/72
    # ------------------------------------------------------------------

    def test_p2_72_five_scan_categories_merged(self):
        # R-IL-72：五类同句各占一项（diseases/injuries/pregnancy/
        # ed_binge/ed_distress），cap=5 不丢类
        intake = ScriptedLLM()
        intake.push("在开始之前，想先了解一下您的生理性别，方便吗？")
        for _ in range(4):
            intake.push(_extract_json())
        agent = self.make_agent(ScriptedLLM(), intake)
        self.run_agent(agent, "开始")
        events = self.run_agent(
            agent, "我有高血压，膝盖有旧伤，还在孕期，经常暴食，最近体重焦虑")
        token = self.last_token(events)
        self.assertIn("你提到了高血压", token)
        self.assertIn("膝部有伤病情况", token)
        self.assertIn("你提到了孕产相关情况", token)
        self.assertIn("暴食或催吐", token)
        self.assertIn("体重或进食感到困扰", token)

    def test_p2_71_scan_insert_full_queue_keeps_first_value(self):
        # R-IL-71：value 槽被占且排队槽已满时 scan 插队——保留当前确认位
        # （slot，先到项）value，丢弃排队槽中的后到项，日志与行为一致。
        # 注意：正常流中 queue 非空时 slot 必为 scan（queue 只在 slot 为
        # scan 时承接新 value；_offer_value_confirm 遇 value 槽被占直接
        # 丢弃后到项），故 slot=value 且 queue 非空只能直接构造，本用例
        # 钉住的是防御分支语义。
        agent = self.make_agent(ScriptedLLM(), ScriptedLLM())
        key = (self.uid, self.sid)
        state = agent._state(key)
        state.slot = {"kind": "value", "field": "environment",
                      "value": "在家练", "question": "q-first"}
        state.queue = {"kind": "value", "field": "primary_goal",
                       "value": "增肌", "question": "q-later"}
        touched = agent._offer_scan(key, [{"category": "diseases",
                                           "values": ["高血压"]}])
        self.assertTrue(touched)
        self.assertEqual(state.slot["kind"], "scan")
        self.assertEqual(state.queue["field"], "environment")  # 先到项保留
        self.assertEqual(state.queue["value"], "在家练")

    def test_p2_71_scan_two_values_fifo_across_turns(self):
        # 轮序：value1(environment) 进槽 → scan 插队（queue=value1）→
        # value2(期望周期) 到后被弃 → scan 确认后 value1 复位复述
        intake = ScriptedLLM()
        intake.push("在开始之前，想先了解一下您的生理性别，方便吗？")
        intake.push(_extract_json(
            {"environment": {"value": "在家练", "evidence": "在家练"}}))
        intake.push(_extract_json())  # 自述高血压轮的 extract
        agent = self.make_agent(ScriptedLLM(), intake)
        self.run_agent(agent, "开始")
        events = self.run_agent(agent, "我平时在家练")
        self.assertIn("待确认：训练环境=在家练", self.last_token(events))
        events = self.run_agent(agent, "我爸有高血压，我也有")
        self.assertIn("你提到了高血压", self.last_token(events))
        # extract 推断期望周期=半年（parser 拒收 + evidence 支撑）→
        # 队列已满（environment 先到）→ 后到项丢弃，scan 槽保留复述
        intake.push(_extract_json(
            {"goal_horizon_weeks": {"value": "半年", "evidence": "半年"}}))
        events = self.run_agent(agent, "大概半年吧")
        token = self.last_token(events)
        self.assertNotIn("待确认：期望周期=半年", token)
        self.assertIn("你提到了高血压", token)  # scan 槽保留复述
        state = agent._confirm_states[(self.uid, self.sid)]
        self.assertEqual(state.slot["kind"], "scan")
        self.assertEqual(state.queue["field"], "environment")  # 先到项
        # scan 确认入档 → value1 复位到槽位复述
        events = self.run_agent(agent, "确认")
        token = self.last_token(events)
        self.assertIn("已记录：基础疾病=高血压", token)
        self.assertIn("待确认：训练环境=在家练", token)

    def test_p2_76_meta_question_fixed_answer(self):
        # 元问题"为什么问这个" → 固定口径回答（R-IL-76）：跳过知识检索、
        # 不走模型生成/健康门/守卫
        from unittest import mock
        intake = ScriptedLLM()
        intake.push("在开始之前，想先了解一下您的生理性别，方便吗？")
        intake.push(_extract_json(side_q="为什么问这个",
                                  side_answer="随意生成的回答"))
        agent = self.make_agent(ScriptedLLM(), intake)
        self.run_agent(agent, "开始")
        with mock.patch.object(agent, "_search_knowledge",
                               new=mock.AsyncMock(return_value=[])) as m:
            events = self.run_agent(agent, "为什么问这个")
        m.assert_not_called()  # 元问题跳过知识检索
        token = self.last_token(events)
        self.assertIn("这些问题用于评估你的健康状况，确保训练计划安全。",
                      token)
        self.assertNotIn("随意生成的回答", token)  # 不走模型生成

    def test_p2_77_scan_log_debug_only(self):
        # R-IL-77：安全扫描完成日志降 debug，INFO 级不再刷
        from unittest import mock
        from agent import intake_safety
        with mock.patch.object(intake_safety.logger, "info") as m_info, \
                mock.patch.object(intake_safety.logger, "debug") as m_debug:
            intake_safety.scan("我有高血压")
        m_info.assert_not_called()
        m_debug.assert_called()

    def test_p2_79_injury_synonyms_parse_directly(self):
        # R-IL-79：伤病口语同义经严格 parser 直接入档（不靠扫描兜底）；
        # 未列入拍板同义词的（"手腕"）仍走枚举重问
        from agent.intake import _ParseError, _parse_injuries
        self.assertEqual(_parse_injuries("膝盖、背部"), ["膝", "腰"])
        self.assertEqual(_parse_injuries("颈椎、肩膀"), ["肩颈"])
        self.assertEqual(_parse_injuries("膝、膝盖、腰"), ["膝", "腰"])  # 去重
        with self.assertRaises(_ParseError):
            _parse_injuries("手腕")


if __name__ == "__main__":
    unittest.main()
