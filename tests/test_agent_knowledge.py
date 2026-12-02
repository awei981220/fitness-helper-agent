"""⑥-3：知识接入编排层测试（chat/plan 的 <knowledge> 与 citations）。"""

import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent import FitnessAgent, ScriptedLLM
from agent.events import DoneEvent
from test_agent import (
    AgentTestBase, DISCLAIMER, INTAKE_ANSWERS, _plan_text, _valid_profile,
)
from rag.models import Chunk, ScoredChunk


def _chunk(entry_id: str, title: str, heading: str) -> Chunk:
    return Chunk(
        chunk_id=f"{entry_id}#{heading}",
        entry_id=entry_id,
        modality="text",
        title=title,
        heading_path=f"{title} › {heading}",
        text="动作要领：保持背部中立，膝盖方向与脚尖一致。",
        embed_text=f"{title} {heading} 动作要领",
        locator={"heading": heading},
        tags=("训练",),
        source=f"knowledge/exercises/{entry_id}.md",
        content_hash="0" * 64,
        meta={"category": "exercise", "exercise_id": entry_id},
    )


class _FakeRetriever:
    """固定返回命中；`chunks_for` 按 exercise_id 动态生成。"""

    def __init__(self) -> None:
        self.chat_chunk = _chunk("barbell_squat", "杠铃深蹲", "动作要领")

    def search(self, query, *, k=4, filters=None):
        return [ScoredChunk(self.chat_chunk, 0.9, {"mode": "bm25"})]

    def chunks_for(self, filters):
        if filters.exercise_id:
            return [_chunk(filters.exercise_id, filters.exercise_id, "动作要领")]
        if filters.entry_id:
            return [_chunk(filters.entry_id, filters.entry_id, "动作要领")]
        return []


class _LongRetriever:
    """每个动作返回 2 个 600 字块，用于验证 1200 token 计划上限。"""

    def search(self, query, *, k=4, filters=None):
        return []

    def chunks_for(self, filters):
        entry_id = filters.exercise_id or filters.entry_id or "x"
        return [_chunk_with_text(entry_id) for _ in range(2)]


def _chunk_with_text(entry_id: str) -> Chunk:
    return Chunk(
        chunk_id=f"{entry_id}#动作要领",
        entry_id=entry_id,
        modality="text",
        title=entry_id,
        heading_path=f"{entry_id} › 动作要领",
        text="动" * 600,
        embed_text=f"{entry_id} 动作要领",
        locator={"heading": "动作要领"},
        tags=("训练",),
        source=f"knowledge/exercises/{entry_id}.md",
        content_hash="1" * 64,
        meta={"category": "exercise", "exercise_id": entry_id},
    )


class TestKnowledgeIntegration(AgentTestBase):
    def _agent(self, llm: ScriptedLLM) -> FitnessAgent:
        return FitnessAgent(llm, retriever=_FakeRetriever())

    def _reach_plan(self, llm: ScriptedLLM) -> FitnessAgent:
        agent = self._agent(llm)
        self.run_agent(agent, "你好")
        for answer in INTAKE_ANSWERS:
            events = self.run_agent(agent, answer)
        self.assertEqual(self.finish(events).finish_reason, "plan")
        return agent

    def test_plan_citations_and_knowledge_block(self):
        llm = ScriptedLLM([_plan_text(_valid_profile())])
        agent = self._agent(llm)
        self.run_agent(agent, "你好")
        for answer in INTAKE_ANSWERS:
            events = self.run_agent(agent, answer)
        done = self.finish(events)
        self.assertEqual(done.finish_reason, "plan")
        self.assertTrue(any("<knowledge>" in call["system"] for call in llm.calls))
        self.assertTrue(done.citations)
        self.assertFalse(any(item["cited"] for item in done.citations))

    def test_chat_injects_knowledge_and_citations(self):
        llm = ScriptedLLM([
            _plan_text(_valid_profile()),
            f"深蹲时膝盖对准脚尖 [K1]。{DISCLAIMER}",
        ])
        agent = self._reach_plan(llm)
        events = self.run_agent(agent, "深蹲膝盖怎么放")
        done = self.finish(events)
        self.assertEqual(done.finish_reason, "chat")
        self.assertTrue(any("<knowledge>" in call["system"] for call in llm.calls))
        self.assertEqual(len(done.citations), 1)
        self.assertEqual(done.citations[0]["key"], "K1")
        self.assertTrue(done.citations[0]["cited"])

    def test_invalid_citation_is_refused(self):
        bad = f"[K9] 深蹲时膝盖对准脚尖。{DISCLAIMER}"
        llm = ScriptedLLM([_plan_text(_valid_profile()), bad, bad])
        agent = self._reach_plan(llm)
        done = self.finish(self.run_agent(agent, "深蹲膝盖怎么放"))
        self.assertEqual(done.finish_reason, "refused")
        self.assertEqual(done.citations, [])

    def test_plan_knowledge_token_cap(self):
        from rag.text import estimate_tokens
        agent = FitnessAgent(ScriptedLLM(), retriever=_LongRetriever())
        plan = {"weeks": [{"days": [{"slots": [
            {"exercise_id": f"e{index}"} for index in range(4)]}]}]}
        chunks = asyncio.run(agent._plan_knowledge(plan))
        self.assertLessEqual(len(chunks), 6)
        self.assertLessEqual(
            sum(estimate_tokens(chunk.text) for chunk in chunks), 1200)

    def test_knowledge_block_includes_page_and_figure(self):
        chunk = _chunk("strength_guide", "力量训练指南", "动作要领")
        chunk.locator = {"page": 88, "figure": "图 3-2"}
        blocks, citations, items = FitnessAgent._format_knowledge([chunk])
        self.assertIn("p.88", blocks[0])
        self.assertIn("图 3-2", blocks[0])
        self.assertEqual(citations[0]["locator"]["page"], 88)
        self.assertEqual(items[0]["locator"]["figure"], "图 3-2")


if __name__ == "__main__":
    unittest.main()
