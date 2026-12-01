"""⑥-5 记忆巩固幂等键 memory_entries.dedupe_key

Revision ID: f6a8c0d2e4b5
Revises: e5f7a9b1c3d4
Create Date: 2026-12-01 18:10:00.000000

内容（依据 docs/存储与记忆模块设计文档 v1.1 §4.1/§4.2/§6.5）：
1. memory_entries 加可空 dedupe_key（巩固任务幂等键，如 weekly:2026-W49）；
2. 建部分唯一索引 UNIQUE(user_id, dedupe_key) WHERE dedupe_key IS NOT NULL
   （SQLite 与 PostgreSQL 同形状）——重复执行巩固任务命中约束，不产生
   重复周报；普通记忆 dedupe_key 为 NULL，不受唯一性约束；
3. downgrade 成对（删索引 / 删列）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f6a8c0d2e4b5'
down_revision: Union[str, Sequence[str], None] = 'e5f7a9b1c3d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("memory_entries",
                  sa.Column("dedupe_key", sa.String(64), nullable=True))
    op.create_index(
        "uq_memory_user_dedupe", "memory_entries",
        ["user_id", "dedupe_key"], unique=True,
        sqlite_where=sa.text("dedupe_key IS NOT NULL"),
        postgresql_where=sa.text("dedupe_key IS NOT NULL"))


def downgrade() -> None:
    op.drop_index("uq_memory_user_dedupe", table_name="memory_entries")
    # 直接 DROP COLUMN：SQLite 3.35+ 与 PostgreSQL 均支持；避免 batch
    # 重建 memory_entries 时 memory_embeddings 的外键指向改名表。
    op.drop_column("memory_entries", "dedupe_key")
