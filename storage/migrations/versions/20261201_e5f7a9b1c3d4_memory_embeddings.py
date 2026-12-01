"""⑥-4 记忆向量表 memory_embeddings

Revision ID: e5f7a9b1c3d4
Revises: d4e6f8a0b2c3
Create Date: 2026-12-01 15:45:00.000000

内容（依据 docs/存储与记忆模块设计文档 v1.1 §4.1/§5/§6.8）：
1. 新建 memory_embeddings：entry_id 主键（FK memory_entries ON DELETE
   CASCADE）；user_id 冗余自 memory_entries，作为 PG RLS 隔离键；
2. model/dim/vector(BLOB) 保存当前模型向量，维度 CHECK >0；
3. PostgreSQL：ENABLE + FORCE RLS，策略与 2B 同款 NULLIF 表达式
   （R-⑥0-11：空串占位下 ::integer 不报错）；
4. downgrade 成对（drop policy / table）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e5f7a9b1c3d4'
down_revision: Union[str, Sequence[str], None] = 'd4e6f8a0b2c3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "memory_embeddings",
        sa.Column("entry_id", sa.Integer(), sa.ForeignKey(
            "memory_entries.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey(
            "users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("model", sa.String(64), nullable=False),
        sa.Column("dim", sa.Integer(), nullable=False),
        sa.Column("vector", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("dim > 0", name="ck_mememb_dim"),
    )
    op.create_index("ix_mememb_user", "memory_embeddings", ["user_id"])

    if op.get_bind().dialect.name == "postgresql":
        _expr = ("user_id = NULLIF(current_setting('app.user_id', true),"
                 " '')::integer")
        op.execute("ALTER TABLE memory_embeddings ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE memory_embeddings FORCE ROW LEVEL SECURITY")
        op.execute(
            "CREATE POLICY memory_embeddings_isolation"
            " ON memory_embeddings AS PERMISSIVE FOR ALL TO PUBLIC"
            " USING (" + _expr + ") WITH CHECK (" + _expr + ")")


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP POLICY IF EXISTS memory_embeddings_isolation"
                   " ON memory_embeddings")
    op.drop_index("ix_mememb_user", table_name="memory_embeddings")
    op.drop_table("memory_embeddings")
