"""④ 记忆写入 B：记忆候选表 memory_candidates

Revision ID: d4e6f8a0b2c3
Revises: c3d5e7f9a1b2
Create Date: 2026-11-19 09:30:00.000000

内容（依据 docs/后续开发路线-前端融合与发布.md ④ 批）：
1. 新建 memory_candidates：Agent 从对话提取的记忆候选，
   pending → accepted|declined 一次性状态机；
2. kind/status 白名单 CheckConstraint 落库（与 memory_entries 同口径）；
   (user_id, status) 索引支撑待确认列表；
3. entry_id 自引用 memory_entries.id（accepted 回填，不加 ondelete——
   账号级硬删 CASCADE 由 users 侧承担）；
4. downgrade 成对（drop table）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd4e6f8a0b2c3'
down_revision: Union[str, Sequence[str], None] = 'c3d5e7f9a1b2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "memory_candidates",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey(
            "users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("session_id", sa.Integer(), sa.ForeignKey(
            "conversation_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False, default=0.7),
        sa.Column("status", sa.String(16), nullable=False, default="pending"),
        sa.Column("entry_id", sa.Integer(), sa.ForeignKey(
            "memory_entries.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("decided_by", sa.String(16), nullable=True),
        sa.CheckConstraint("kind IN ('profile', 'fact', 'preference')",
                           name="ck_memcand_kind"),
        sa.CheckConstraint(
            "status IN ('pending', 'accepted', 'declined')",
            name="ck_memcand_status"),
        sa.Index("ix_memcand_user_status", "user_id", "status"),
    )
    # R-M2-07：pending 内容部分唯一索引——并发提取/并发决选重开下，同
    # (user, kind, content) 至多一条 pending；已决候选不占位（审计可
    # 共存多条历史）。SQLite/PG 均支持部分索引。
    op.create_index(
        "uq_memcand_pending_content", "memory_candidates",
        ["user_id", "kind", "content"], unique=True,
        sqlite_where=sa.text("status = 'pending'"),
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("uq_memcand_pending_content",
                  table_name="memory_candidates")
    op.drop_table("memory_candidates")
