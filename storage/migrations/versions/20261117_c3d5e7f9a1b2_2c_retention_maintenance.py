"""上线门禁第 1 批：数据保留 + Z4 维护调度（G-02/G-05/G-11/G-19/G-28/G-31）

Revision ID: c3d5e7f9a1b2
Revises: 7a8b9c0d1e2f
Create Date: 2026-11-17 08:30:00.000000

内容（依赖 2B 迁移 7a8b9c0d1e2f，依据 docs/上线门禁方案设计.md §5）：
1. G-02/G-19/G-31：conversation_sessions 加可空 closed_at（会话真正关闭
   时间；ended_at 保持归档边界语义不改）与 archived_at（归档完成标记，
   幂等性关键——归档条件以 archived_at IS NULL 为前提，重复调度零追加
   零计数；append_message 新消息清零重新激活）；
2. G-11：refresh_tokens.replaced_by 自引用外键补 ON DELETE SET NULL——
   refresh 令牌链式物理删除不再因删除顺序敏感而 FK 冲突；留痕链在 7 天
   窗口内完整（重用检测依赖 revoked_at 非空，由保留窗口覆盖）；
   PostgreSQL 走原生 drop/create foreign key（先查 pg_constraint 取真实
   约束名，不猜命名）；SQLite 无 ALTER FK，batch recreate 重建表实现；
3. downgrade 成对（删列 / 恢复原 FK 无 ondelete 语义）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c3d5e7f9a1b2'
down_revision: Union[str, Sequence[str], None] = '7a8b9c0d1e2f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. G-02/G-19/G-31：会话关闭/归档标记列
    with op.batch_alter_table("conversation_sessions") as b:
        b.add_column(sa.Column("closed_at", sa.DateTime(), nullable=True))
        b.add_column(sa.Column("archived_at", sa.DateTime(), nullable=True))

    # 2. G-11：replaced_by 补 ON DELETE SET NULL
    if op.get_bind().dialect.name == "postgresql":
        # 取真实约束名（不猜命名惯例），保名重建以零漂移
        conname = op.get_bind().execute(sa.text(
            "SELECT conname FROM pg_constraint"
            " WHERE conrelid = 'refresh_tokens'::regclass"
            " AND contype = 'f'"
            " AND confrelid = 'refresh_tokens'::regclass")).scalar()
        op.drop_constraint(conname, "refresh_tokens", type_="foreignkey")
        op.create_foreign_key(conname, "refresh_tokens", "refresh_tokens",
                              ["replaced_by"], ["id"], ondelete="SET NULL")
    else:
        # SQLite 无法 ALTER 外键（batch drop_constraint 拒收无名约束），
        # 手工建新表→拷数据→换名重建；replaced_by 先置 NULL 再回填，
        # 规避"子行先于父行插入"的即时 FK 违约（id 原样保留，映射成立）。
        # SQLite DDL 非事务（R-2C-11）：中断恢复分两种残留——
        # (a) 建表/拷贝阶段中断：refresh_tokens_new 是半成品，可丢弃；
        # (b) "旧表已删、改名未完成"窗口中断：refresh_tokens_new 是唯一
        #     数据副本，必须先改名恢复再走正常流程，绝不可 DROP
        bind = op.get_bind()
        if bind.execute(sa.text(
                "SELECT 1 FROM sqlite_master WHERE type='table'"
                " AND name='refresh_tokens'")).first() is None:
            bind.execute(sa.text(
                "ALTER TABLE refresh_tokens_new RENAME TO refresh_tokens"))
        op.execute("DROP TABLE IF EXISTS refresh_tokens_new")
        op.execute(
            "CREATE TABLE refresh_tokens_new ("
            " id INTEGER NOT NULL,"
            " user_id INTEGER NOT NULL,"
            " token_hash VARCHAR(64) NOT NULL,"
            " issued_at DATETIME NOT NULL,"
            " expires_at DATETIME NOT NULL,"
            " revoked_at DATETIME,"
            " replaced_by INTEGER,"
            " user_agent VARCHAR(128),"
            " PRIMARY KEY (id),"
            " FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE,"
            " UNIQUE (token_hash),"
            " FOREIGN KEY(replaced_by) REFERENCES refresh_tokens_new (id)"
            " ON DELETE SET NULL)")
        op.execute(
            "INSERT INTO refresh_tokens_new (id, user_id, token_hash,"
            " issued_at, expires_at, revoked_at, user_agent)"
            " SELECT id, user_id, token_hash, issued_at, expires_at,"
            " revoked_at, user_agent FROM refresh_tokens")
        op.execute(
            "UPDATE refresh_tokens_new SET replaced_by ="
            " (SELECT r.replaced_by FROM refresh_tokens r"
            " WHERE r.id = refresh_tokens_new.id)")
        op.execute("DROP TABLE refresh_tokens")
        op.execute("ALTER TABLE refresh_tokens_new RENAME TO refresh_tokens")
        op.execute(
            "CREATE INDEX ix_refresh_user ON refresh_tokens (user_id)")


def downgrade() -> None:
    # 2. 恢复 replaced_by 原 FK（无 ondelete，即 NO ACTION）
    if op.get_bind().dialect.name == "postgresql":
        conname = op.get_bind().execute(sa.text(
            "SELECT conname FROM pg_constraint"
            " WHERE conrelid = 'refresh_tokens'::regclass"
            " AND contype = 'f'"
            " AND confrelid = 'refresh_tokens'::regclass")).scalar()
        op.drop_constraint(conname, "refresh_tokens", type_="foreignkey")
        op.create_foreign_key(conname, "refresh_tokens", "refresh_tokens",
                              ["replaced_by"], ["id"])
    else:
        # 同 upgrade 的 SQLite 分路理由与中断恢复口径（R-2C-11）：先判
        # refresh_tokens 是否缺失——缺失说明上次中断在"旧表已删、改名
        # 未完成"窗口，refresh_tokens_new 是唯一数据副本，先改名恢复；
        # 其余残留（建表/拷贝阶段中断）均为半成品，DROP 兜底丢弃
        bind = op.get_bind()
        if bind.execute(sa.text(
                "SELECT 1 FROM sqlite_master WHERE type='table'"
                " AND name='refresh_tokens'")).first() is None:
            bind.execute(sa.text(
                "ALTER TABLE refresh_tokens_new RENAME TO refresh_tokens"))
        op.execute("DROP TABLE IF EXISTS refresh_tokens_new")
        op.execute(
            "CREATE TABLE refresh_tokens_new ("
            " id INTEGER NOT NULL,"
            " user_id INTEGER NOT NULL,"
            " token_hash VARCHAR(64) NOT NULL,"
            " issued_at DATETIME NOT NULL,"
            " expires_at DATETIME NOT NULL,"
            " revoked_at DATETIME,"
            " replaced_by INTEGER,"
            " user_agent VARCHAR(128),"
            " PRIMARY KEY (id),"
            " FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE,"
            " UNIQUE (token_hash),"
            " FOREIGN KEY(replaced_by) REFERENCES refresh_tokens_new (id))")
        op.execute(
            "INSERT INTO refresh_tokens_new (id, user_id, token_hash,"
            " issued_at, expires_at, revoked_at, user_agent)"
            " SELECT id, user_id, token_hash, issued_at, expires_at,"
            " revoked_at, user_agent FROM refresh_tokens")
        op.execute(
            "UPDATE refresh_tokens_new SET replaced_by ="
            " (SELECT r.replaced_by FROM refresh_tokens r"
            " WHERE r.id = refresh_tokens_new.id)")
        op.execute("DROP TABLE refresh_tokens")
        op.execute("ALTER TABLE refresh_tokens_new RENAME TO refresh_tokens")
        op.execute(
            "CREATE INDEX ix_refresh_user ON refresh_tokens (user_id)")

    # 1. 删列（SQLite 兼容）
    with op.batch_alter_table("conversation_sessions") as b:
        b.drop_column("archived_at")
        b.drop_column("closed_at")
