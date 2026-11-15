"""1B：部分唯一索引 + 幂等键 + 索引清理（B1-3/B1-7/B1-11）

Revision ID: 9e3f1b2a7c4d
Revises: 4d821b2af0c9
Create Date: 2026-11-15 19:20:00.000000

内容（依赖 baseline 4d821b2af0c9）：
1. B1-3 数据清理：每用户按主键 id 最大保留唯一 is_current / active
   （只翻标记不删历史行）；plan_version 按 id 顺序重排 1..N
   ——重排必须在建唯一索引之前、同一事务内完成；
2. B1-3 部分唯一索引：user_profiles(user_id) WHERE is_current、
   workout_plans(user_id) WHERE status='active'，
   同时给 sqlite_where / postgresql_where（双引擎行为一致）；
   UNIQUE(user_id, plan_version)（唯一索引形式，与 models.py 签名一致）；
3. B1-11：workout_logs 加可空 idempotency_key VARCHAR(64)
   + UNIQUE(user_id, idempotency_key)（多 NULL 可共存，双引擎一致）；
4. B1-7 索引清理：删 6 表冗余 user_id 单列索引 + messages 的
   session_id 单列索引（models.py 的 index=True 已同步移除，
   防 alembic check 漂移）；conversation_sessions.user_id 保留
   （无复合索引兜底）；删除均显式命名；
5. downgrade 成对：删列用 batch_alter_table（SQLite 兼容），
   并恢复被删的单列索引。

不可逆说明：upgrade 的数据清理（is_current/active 翻转、plan_version
重排）是数据迁移，downgrade 不回滚数据（与 baseline 的 runbook 约定一致）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '9e3f1b2a7c4d'
down_revision: Union[str, Sequence[str], None] = '4d821b2af0c9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _boolean_predicates() -> tuple[str, str]:
    """返回 (is_current 为真谓词, 布尔假字面量)，按方言区分。"""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        return "is_current IS TRUE", "FALSE"
    # SQLite：布尔存 0/1
    return "is_current = 1", "0"


def upgrade() -> None:
    """Upgrade schema."""
    cur, false_lit = _boolean_predicates()

    # --- 1. B1-3 数据清理（只翻标记不删历史行；与建索引同一事务）---
    # 每用户至多一个 is_current：仅主键 id 最大者保留
    op.execute(
        f"UPDATE user_profiles SET is_current = {false_lit} "
        f"WHERE {cur} AND id NOT IN ("
        f"SELECT MAX(id) FROM user_profiles WHERE {cur} GROUP BY user_id)")
    # 每用户至多一个 active 计划：仅主键 id 最大者保留，其余归档
    op.execute(
        "UPDATE workout_plans SET status = 'archived' "
        "WHERE status = 'active' AND id NOT IN ("
        "SELECT MAX(id) FROM workout_plans WHERE status = 'active' "
        "GROUP BY user_id)")
    # plan_version 按 id 顺序重排 1..N（必须在建唯一索引之前完成）
    op.execute(
        "UPDATE workout_plans SET plan_version = ("
        "SELECT rn FROM ("
        "SELECT id, ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY id) AS rn"
        " FROM workout_plans) AS t WHERE t.id = workout_plans.id)")

    # --- 2. B1-11：workout_logs 加可空幂等键列 ---
    op.add_column('workout_logs',
                  sa.Column('idempotency_key', sa.String(length=64),
                            nullable=True))

    # --- 3. 唯一索引（B1-3 部分唯一 + 版本唯一；B1-11 幂等键唯一）---
    op.create_index('uq_profiles_user_current', 'user_profiles', ['user_id'],
                    unique=True,
                    sqlite_where=sa.text('is_current = 1'),
                    postgresql_where=sa.text('is_current IS TRUE'))
    op.create_index('uq_plans_user_active', 'workout_plans', ['user_id'],
                    unique=True,
                    sqlite_where=sa.text("status = 'active'"),
                    postgresql_where=sa.text("status = 'active'"))
    op.create_index('uq_plans_user_version', 'workout_plans',
                    ['user_id', 'plan_version'], unique=True)
    op.create_index('uq_logs_user_idemkey', 'workout_logs',
                    ['user_id', 'idempotency_key'], unique=True)

    # --- 4. B1-7 索引清理（显式命名删除）---
    op.drop_index('ix_body_records_user_id', table_name='body_records')
    op.drop_index('ix_checkins_user_id', table_name='checkins')
    op.drop_index('ix_memory_entries_user_id', table_name='memory_entries')
    op.drop_index('ix_user_profiles_user_id', table_name='user_profiles')
    op.drop_index('ix_workout_plans_user_id', table_name='workout_plans')
    op.drop_index('ix_workout_logs_user_id', table_name='workout_logs')
    op.drop_index('ix_messages_session_id', table_name='messages')


def downgrade() -> None:
    """Downgrade schema.

    与 upgrade 成对：删列走 batch_alter_table（SQLite 无 DROP COLUMN，
    batch 模式重建表；PG 下 batch 退化为直接执行）；恢复被删的单列索引。
    数据清理（is_current/active/plan_version）不回滚（见模块 docstring）。
    """
    # 先删唯一索引（batch 重建表前须清除引用该列的索引）
    op.drop_index('uq_logs_user_idemkey', table_name='workout_logs')
    op.drop_index('uq_plans_user_version', table_name='workout_plans')
    op.drop_index('uq_plans_user_active', table_name='workout_plans')
    op.drop_index('uq_profiles_user_current', table_name='user_profiles')

    # 删列（SQLite 兼容）
    with op.batch_alter_table('workout_logs') as batch_op:
        batch_op.drop_column('idempotency_key')

    # 恢复 B1-7 删除的单列索引
    op.create_index('ix_body_records_user_id', 'body_records', ['user_id'],
                    unique=False)
    op.create_index('ix_checkins_user_id', 'checkins', ['user_id'],
                    unique=False)
    op.create_index('ix_memory_entries_user_id', 'memory_entries', ['user_id'],
                    unique=False)
    op.create_index('ix_user_profiles_user_id', 'user_profiles', ['user_id'],
                    unique=False)
    op.create_index('ix_workout_plans_user_id', 'workout_plans', ['user_id'],
                    unique=False)
    op.create_index('ix_workout_logs_user_id', 'workout_logs', ['user_id'],
                    unique=False)
    op.create_index('ix_messages_session_id', 'messages', ['session_id'],
                    unique=False)
