"""Exercise 契约（2A/B2-1/D12）：动作目录条目。

与 storage.models.Exercise（exercises 表）字段一一对应；
id 为稳定 slug，与 knowledge/exercises/*.md 的 frontmatter exercise_id 一致。
"""

from pydantic import BaseModel, Field


class Exercise(BaseModel):
    """动作目录条目（全局只读，无用户维度）。"""

    id: str = Field(min_length=1, max_length=32)      # 稳定 slug，如 barbell_squat
    name: str = Field(min_length=1, max_length=64)    # 中文名，如 杠铃深蹲
    pattern: str = Field(min_length=1, max_length=32)  # 动作模式：squat/hinge/...
    primary_muscles: list[str] = Field(default_factory=list)
    equipment: str = Field(min_length=1, max_length=32)
    level: str = Field(min_length=1, max_length=16)   # 新手/初中级/中级/...
    contraindications: list[str] = Field(default_factory=list)  # 禁忌部位：膝/腰/肩
    aliases: list[str] = Field(default_factory=list)
    source_ref: str | None = Field(default=None, max_length=128)
