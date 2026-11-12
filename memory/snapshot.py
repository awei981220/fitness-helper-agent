"""
memory/snapshot.py —— 用户画像快照定义

UserSnapshot 是 Agent 系统提示注入的只读视图：
当前档案 + 近期体重趋势 + 活跃长期记忆 + 当前训练计划指针。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class UserSnapshot:
    profile: dict | None                     # 当前档案（无档案则为 None）
    recent_weight_trend: list[dict] = field(default_factory=list)
    active_memories: list[dict] = field(default_factory=list)
    active_plan: dict | None = None

    def to_prompt_block(self) -> str:
        """渲染为可注入系统/上下文提示的文本块。"""
        lines = ["【用户画像快照】"]
        lines.append(f"档案：{self.profile or '（未建档）'}")
        if self.active_plan is not None:
            lines.append(f"当前训练计划：{self.active_plan}")
        if self.recent_weight_trend:
            trend = " → ".join(
                f"{r['date']}:{r['weight_kg']}kg" for r in self.recent_weight_trend)
            lines.append(f"近期体重：{trend}")
        if self.active_memories:
            lines.append("长期记忆（可引用，注明来源）：")
            for m in self.active_memories:
                lines.append(f"- [{m['source']}/{m['kind']}] {m['content']}")
        return "\n".join(lines)
