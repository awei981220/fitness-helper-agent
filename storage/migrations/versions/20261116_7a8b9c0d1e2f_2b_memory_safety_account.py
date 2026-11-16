"""2B：记忆墓碑、安全评估、账户与令牌（B2-3/B2-4/B2-7，B2-9 item 4）

Revision ID: 7a8b9c0d1e2f
Revises: 3f5a2c8d9e01
Create Date: 2026-11-16 10:20:00.000000

内容（依赖 2A 迁移 3f5a2c8d9e01）：
1. B2-4：memory_entries 加可空 deleted_at / deleted_by（墓碑列；删除时
   content 置空、行与 superseded_by 链保留，可审计）；
2. B2-7：users 加可空 deleted_at（账号软删标记；软删 → 30 天后硬删，
   期间可撤销；硬删走 FK CASCADE）；
3. B2-3：新增 safety_assessments 表（id / user_id / assessed_at /
   blocked / reasons_json / profile_version / source）——红线评估落库，
   生成计划前硬查询；索引 (user_id, assessed_at)；
4. B2-7：新增 refresh_tokens 表（token_hash 唯一；轮换滑动续期、重用检测、
   吊销均依赖服务端状态）；新增 revoked_tokens 表（access jti 吊销表，
   按 expires_at 清理）；新增 password_resets 表（找回密码一次性令牌，
   使用后作废）；
5. B2-9 item 4：枚举白名单落库约束——messages.role / memory_entries.kind /
   memory_entries.source / workout_plans.status 加 CHECK
   （存量数据已核对全部符合；Python 侧 repository 同步白名单校验，
   双引擎行为一致）；
6. R-2A-08 收口（仅 PostgreSQL）：重建 messages_isolation 策略——
   NULLIF(current_setting(...), '') 容忍连接池占位空串。背景：自定义
   GUC 一旦被事务内 set_config 触碰，事务结束回退的是会话级占位值 ''
   而非 NULL（RESET 同样）；连接池复用下策略表达式 ::integer 遇 ''
   抛错变 500。'' 视为未注入 → fail-closed 保持零可见，不引入噪声 500。
   2A 策略原文在已提交迁移 3f5a2c8d9e01 中不改，此处替换为修正版；
7. downgrade 成对（删表 / 删列走 batch_alter_table，SQLite 兼容；
   第 6 项 downgrade 恢复 2A 原版策略）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '7a8b9c0d1e2f'
down_revision: Union[str, Sequence[str], None] = '3f5a2c8d9e01'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. B2-4：memory_entries 墓碑列
    with op.batch_alter_table("memory_entries") as b:
        b.add_column(sa.Column("deleted_at", sa.DateTime(), nullable=True))
        b.add_column(sa.Column("deleted_by", sa.String(16), nullable=True))

    # 2. B2-7：users 软删列
    with op.batch_alter_table("users") as b:
        b.add_column(sa.Column("deleted_at", sa.DateTime(), nullable=True))

    # 3. B2-3：红线评估表
    op.create_table(
        "safety_assessments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("assessed_at", sa.DateTime(), nullable=False),
        sa.Column("blocked", sa.Boolean(), nullable=False),
        sa.Column("reasons_json", sa.JSON(), nullable=False),
        sa.Column("profile_version", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(32), nullable=False, server_default="agent"),
        sa.Index("ix_safety_user_assessed", "user_id", "assessed_at"),
    )

    # 4. B2-7：refresh 轮换 / access 吊销 / 密码重置令牌
    op.create_table(
        "refresh_tokens",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("issued_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("replaced_by", sa.Integer(),
                  sa.ForeignKey("refresh_tokens.id"), nullable=True),
        sa.Column("user_agent", sa.String(128), nullable=True),
        sa.Index("ix_refresh_user", "user_id"),
    )
    op.create_table(
        "revoked_tokens",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("jti", sa.String(64), nullable=False, unique=True),
        sa.Column("token_type", sa.String(16), nullable=False,
                  server_default="access"),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "password_resets",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Index("ix_pwd_reset_user", "user_id"),
    )

    # 5. B2-9 item 4：枚举白名单 CHECK（存量数据已核对符合）。
    # 双引擎分路：PostgreSQL 原生 ALTER（batch recreate 会 DROP pkey，
    # 而 memory_entries 自引用 FK 依赖 pkey，PG 拒绝）；SQLite 不支持
    # 原生加约束，batch recreate 重建表实现。
    if op.get_bind().dialect.name == "postgresql":
        op.create_check_constraint(
            "ck_messages_role", "messages",
            "role IN ('user', 'assistant')")
        op.create_check_constraint(
            "ck_memory_kind", "memory_entries",
            "kind IN ('profile', 'fact', 'preference')")
        op.create_check_constraint(
            "ck_memory_source", "memory_entries",
            "source IN ('tools', 'agent', 'user')")
        op.create_check_constraint(
            "ck_plans_status", "workout_plans",
            "status IN ('active', 'completed', 'archived')")
    else:
        with op.batch_alter_table("messages", recreate="always") as b:
            b.create_check_constraint(
                "ck_messages_role", "role IN ('user', 'assistant')")
        with op.batch_alter_table("memory_entries",
                                 recreate="always") as b:
            b.create_check_constraint(
                "ck_memory_kind", "kind IN ('profile', 'fact', 'preference')")
            b.create_check_constraint(
                "ck_memory_source", "source IN ('tools', 'agent', 'user')")
        with op.batch_alter_table("workout_plans",
                                  recreate="always") as b:
            b.create_check_constraint(
                "ck_plans_status",
                "status IN ('active', 'completed', 'archived')")

    # 6. R-2A-08 收口（仅 PostgreSQL；SQLite 无 RLS，空分路）
    if op.get_bind().dialect.name == "postgresql":
        _expr = ("user_id = NULLIF(current_setting('app.user_id', true),"
                 " '')::integer")
        op.execute("DROP POLICY IF EXISTS messages_isolation ON messages")
        op.execute(
            "CREATE POLICY messages_isolation ON messages AS PERMISSIVE"
            " FOR ALL TO PUBLIC USING (" + _expr + ")"
            " WITH CHECK (" + _expr + ")")


def downgrade() -> None:
    # 6. downgrade 成对（与 upgrade 逆序、同分路）；
    # 第 6 项策略替换的逆操作：恢复 2A 原版（NULLIF 版随 drop 移除）
    if op.get_bind().dialect.name == "postgresql":
        _expr2 = ("user_id = current_setting('app.user_id', true)::integer")
        op.execute("DROP POLICY IF EXISTS messages_isolation ON messages")
        op.execute(
            "CREATE POLICY messages_isolation ON messages AS PERMISSIVE"
            " FOR ALL TO PUBLIC USING (" + _expr2 + ")"
            " WITH CHECK (" + _expr2 + ")")
    if op.get_bind().dialect.name == "postgresql":
        op.drop_constraint("ck_plans_status", "workout_plans",
                           type_="check")
        op.drop_constraint("ck_memory_source", "memory_entries",
                           type_="check")
        op.drop_constraint("ck_memory_kind", "memory_entries",
                           type_="check")
        op.drop_constraint("ck_messages_role", "messages", type_="check")
    else:
        with op.batch_alter_table("workout_plans", recreate="always") as b:
            b.drop_constraint("ck_plans_status", type_="check")
        with op.batch_alter_table("memory_entries", recreate="always") as b:
            b.drop_constraint("ck_memory_source", type_="check")
            b.drop_constraint("ck_memory_kind", type_="check")
        with op.batch_alter_table("messages", recreate="always") as b:
            b.drop_constraint("ck_messages_role", type_="check")

    op.drop_table("password_resets")
    op.drop_table("revoked_tokens")
    op.drop_table("refresh_tokens")
    op.drop_table("safety_assessments")

    with op.batch_alter_table("users") as b:
        b.drop_column("deleted_at")
    with op.batch_alter_table("memory_entries") as b:
        b.drop_column("deleted_by")
        b.drop_column("deleted_at")
