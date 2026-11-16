"""2A：契约、Schema、安全（B2-1/B2-2/B2-5/B2-8，D4/D7/D10/D11/D12/E1）

Revision ID: 3f5a2c8d9e01
Revises: 9e3f1b2a7c4d
Create Date: 2026-11-16 08:30:00.000000

内容（依赖 1B 迁移 9e3f1b2a7c4d）：
1. B2-5：users 加 timezone / consent_version / consent_at
   （timezone 先可空 → 回填 'Asia/Shanghai' → NOT NULL）；
2. B2-2：messages 加 user_id（先可空 → 从 conversation_sessions 回填
   → NOT NULL）+ 索引 (user_id, session_id, created_at)；
   PostgreSQL 分支另建 RLS 策略 + FORCE ROW LEVEL SECURITY
   （app.user_id 经 set_config 注入；未设置时 fail-closed）；
3. B2-1/D12/E1：exercises 全局只读目录表（无 user_id 维度）+ 迁移内 seed
   现有 9 个动作（运行期不提供公开写接口，seed 只走迁移）；
4. B2-1：workout_logs 加可空 exercise_id（FK → exercises.id），按
   exercise_name 对 name/aliases 回填；exercise_name 列保留作展示快照；
   另加可空 slot_id（B2-8/R-2A-02，日志定位计划槽位）与可空 updated_at
   （B2-8/R-2A-09，mutable 面审计字段）；
5. B2-1/B2-8：workout_plans 加 schema_version（先可空 → 回填 1 → NOT NULL）；
6. B2-8：checkins / body_records / workout_logs 加可空 updated_at
   （修正历史审计字段，ORM onupdate 维护）；
7. D4：checkins.weight_kg 移除——backfill 到 body_records
   （同日已有 body 记录则保留 body 值，不覆盖）；删列走 batch_alter_table；
8. downgrade 成对（RLS 策略先行删除；数据 backfill 不回滚，与 baseline
   runbook 约定一致）。
"""
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '3f5a2c8d9e01'
down_revision: Union[str, Sequence[str], None] = '9e3f1b2a7c4d'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEFAULT_TIMEZONE = "Asia/Shanghai"

# B2-1/D12：动作目录 seed（与 knowledge/exercises/*.md 的 frontmatter
# exercise_id 一一对应；全局只读，seed 只走本迁移，E1）
EXERCISES_SEED = [
    {"id": "barbell_squat", "name": "杠铃深蹲", "pattern": "squat",
     "primary_muscles": ["股四头肌", "臀大肌"], "equipment": "杠铃",
     "level": "初中级", "contraindications": ["膝", "腰"],
     "aliases": ["深蹲", "颈后深蹲"],
     "source_ref": "knowledge/exercises/杠铃深蹲.md"},
    {"id": "romanian_deadlift", "name": "罗马尼亚硬拉", "pattern": "hinge",
     "primary_muscles": ["腘绳肌", "臀大肌", "竖脊肌"], "equipment": "杠铃",
     "level": "中级", "contraindications": ["腰"], "aliases": ["RDL"],
     "source_ref": "knowledge/exercises/罗马尼亚硬拉.md"},
    {"id": "barbell_row", "name": "杠铃俯身划船", "pattern": "horizontal_pull",
     "primary_muscles": ["背阔肌", "斜方肌"], "equipment": "杠铃",
     "level": "初中级", "contraindications": ["腰"],
     "aliases": ["俯身划船", "杠铃划船"],
     "source_ref": "knowledge/exercises/杠铃俯身划船.md"},
    {"id": "barbell_bench_press", "name": "杠铃卧推", "pattern": "horizontal_push",
     "primary_muscles": ["胸大肌", "肱三头肌"], "equipment": "杠铃",
     "level": "初中级", "contraindications": ["肩"], "aliases": ["卧推"],
     "source_ref": "knowledge/exercises/杠铃卧推.md"},
    {"id": "overhead_press", "name": "过顶推举", "pattern": "vertical_push",
     "primary_muscles": ["三角肌", "肱三头肌"], "equipment": "杠铃",
     "level": "初中级", "contraindications": ["肩"],
     "aliases": ["站姿推举", "OHP"],
     "source_ref": "knowledge/exercises/过顶推举.md"},
    {"id": "pull_up", "name": "引体向上", "pattern": "vertical_pull",
     "primary_muscles": ["背阔肌", "肱二头肌"], "equipment": "自重",
     "level": "初中级", "contraindications": ["肩"], "aliases": ["引体"],
     "source_ref": "knowledge/exercises/引体向上.md"},
    {"id": "push_up", "name": "俯卧撑", "pattern": "horizontal_push",
     "primary_muscles": ["胸大肌", "肱三头肌", "核心"], "equipment": "自重",
     "level": "新手", "contraindications": [], "aliases": ["标准俯卧撑"],
     "source_ref": "knowledge/exercises/俯卧撑.md"},
    {"id": "lunge", "name": "箭步蹲", "pattern": "lunge",
     "primary_muscles": ["股四头肌", "臀大肌"], "equipment": "自重",
     "level": "新手", "contraindications": ["膝"], "aliases": ["弓步蹲", "分腿蹲"],
     "source_ref": "knowledge/exercises/箭步蹲.md"},
    {"id": "plank", "name": "平板支撑", "pattern": "core",
     "primary_muscles": ["腹横肌", "腹直肌"], "equipment": "自重",
     "level": "新手", "contraindications": [], "aliases": ["平板", "Plank"],
     "source_ref": "knowledge/exercises/平板支撑.md"},
]


def upgrade() -> None:
    """Upgrade schema."""
    bind = op.get_bind()

    # --- 1. exercises 全局只读目录表 + seed（D12/E1）---
    op.create_table(
        "exercises",
        sa.Column("id", sa.String(length=32), primary_key=True),  # 稳定 slug
        sa.Column("name", sa.String(length=64), nullable=False, unique=True),
        sa.Column("pattern", sa.String(length=32), nullable=False),
        sa.Column("primary_muscles", sa.JSON(), nullable=False),
        sa.Column("equipment", sa.String(length=32), nullable=False),
        sa.Column("level", sa.String(length=16), nullable=False),
        sa.Column("contraindications", sa.JSON(), nullable=False),
        sa.Column("aliases", sa.JSON(), nullable=False),
        sa.Column("source_ref", sa.String(length=128), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    exercises_tbl = sa.table(
        "exercises",
        sa.column("id", sa.String), sa.column("name", sa.String),
        sa.column("pattern", sa.String),
        sa.column("primary_muscles", sa.JSON),
        sa.column("equipment", sa.String), sa.column("level", sa.String),
        sa.column("contraindications", sa.JSON), sa.column("aliases", sa.JSON),
        sa.column("source_ref", sa.String), sa.column("updated_at", sa.DateTime),
    )
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    op.bulk_insert(exercises_tbl, [{**row, "updated_at": now}
                                   for row in EXERCISES_SEED])

    # --- 2. users：timezone / consent_version / consent_at（B2-5）---
    op.add_column("users", sa.Column("timezone", sa.String(length=64),
                                     nullable=True))
    op.add_column("users", sa.Column("consent_version", sa.String(length=16),
                                     nullable=True))
    op.add_column("users", sa.Column("consent_at", sa.DateTime(),
                                     nullable=True))
    op.execute(f"UPDATE users SET timezone = '{DEFAULT_TIMEZONE}'"
               " WHERE timezone IS NULL")
    with op.batch_alter_table("users") as batch_op:
        batch_op.alter_column("timezone", existing_type=sa.String(length=64),
                              nullable=False)

    # --- 3. messages：user_id（B2-2；带外键，加列须走 batch 模式）---
    with op.batch_alter_table("messages") as batch_op:
        batch_op.add_column(sa.Column(
            "user_id", sa.Integer,
            sa.ForeignKey("users.id", ondelete="CASCADE",
                          name="fk_messages_user_id"), nullable=True))
    op.execute(
        "UPDATE messages SET user_id = ("
        "SELECT user_id FROM conversation_sessions"
        " WHERE conversation_sessions.id = messages.session_id)")
    with op.batch_alter_table("messages") as batch_op:
        batch_op.alter_column("user_id", existing_type=sa.Integer(),
                              nullable=False)
    op.create_index("ix_messages_user_session", "messages",
                    ["user_id", "session_id", "created_at"], unique=False)

    # --- 4. workout_logs：exercise_id + 按 name/aliases 回填（B2-1；带外键，batch）---
    with op.batch_alter_table("workout_logs") as batch_op:
        batch_op.add_column(sa.Column(
            "exercise_id", sa.String(length=32),
            sa.ForeignKey("exercises.id", name="fk_logs_exercise_id"),
            nullable=True))
    name_map: dict[str, str] = {}
    for row in EXERCISES_SEED:
        name_map[row["name"]] = row["id"]
        for alias in row["aliases"]:
            name_map[alias] = row["id"]
    logs = bind.execute(sa.text(
        "SELECT id, exercise_name FROM workout_logs")).fetchall()
    for log_id, ex_name in logs:
        mapped = name_map.get(ex_name)
        if mapped is not None:
            bind.execute(sa.text("UPDATE workout_logs SET exercise_id = :eid"
                                 " WHERE id = :lid"),
                         {"eid": mapped, "lid": log_id})

    # --- 4b. workout_logs：slot_id / updated_at（B2-8：R-2A-02 槽位定位 +
    # R-2A-09 审计字段；可空，历史行不回填）---
    op.add_column("workout_logs", sa.Column("slot_id", sa.String(length=32),
                                            nullable=True))
    op.add_column("workout_logs", sa.Column("updated_at", sa.DateTime(),
                                              nullable=True))

    # --- 5. workout_plans：schema_version（B2-1/B2-8）---
    op.add_column("workout_plans", sa.Column("schema_version", sa.Integer(),
                                             nullable=True))
    op.execute("UPDATE workout_plans SET schema_version = 1"
               " WHERE schema_version IS NULL")
    with op.batch_alter_table("workout_plans") as batch_op:
        batch_op.alter_column("schema_version", existing_type=sa.Integer(),
                              nullable=False)

    # --- 6. checkins / body_records：updated_at（B2-8 审计字段）---
    op.add_column("checkins", sa.Column("updated_at", sa.DateTime(),
                                        nullable=True))
    op.add_column("body_records", sa.Column("updated_at", sa.DateTime(),
                                          nullable=True))

    # --- 7. D4：checkins.weight_kg 移除（先 backfill 到 body_records）---
    # 同日已有 body 记录则保留 body 值（NOT EXISTS 不覆盖）；
    # body_records.weight_kg 非空，仅回填 checkins.weight_kg 非空的行。
    op.execute(
        "INSERT INTO body_records (user_id, record_date, weight_kg,"
        " created_at) SELECT c.user_id, c.checkin_date, c.weight_kg,"
        " c.created_at FROM checkins c WHERE c.weight_kg IS NOT NULL"
        " AND NOT EXISTS (SELECT 1 FROM body_records b"
        " WHERE b.user_id = c.user_id AND b.record_date = c.checkin_date)")
    with op.batch_alter_table("checkins") as batch_op:
        batch_op.drop_column("weight_kg")

    # --- 8. PostgreSQL RLS（B2-2：messages 表级隔离兜底）---
    # 应用角色须为非 owner、无 BYPASSRLS（部署约束，见整改方案 B2-2）；
    # 每事务由应用层 SELECT set_config('app.user_id', :uid, true) 注入；
    # current_setting(..., true) 未设置时返回 NULL → USING 不可见 /
    # WITH CHECK 拒绝（fail-closed）。superuser/BYPASSRLS 不受策略约束。
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TABLE messages ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE messages FORCE ROW LEVEL SECURITY")
        op.execute(
            "CREATE POLICY messages_isolation ON messages AS PERMISSIVE"
            " FOR ALL TO PUBLIC USING ("
            " user_id = current_setting('app.user_id', true)::integer)"
            " WITH CHECK ("
            " user_id = current_setting('app.user_id', true)::integer)")


def downgrade() -> None:
    """Downgrade schema.

    与 upgrade 成对：RLS 策略先行删除；删列走 batch_alter_table
    （SQLite 兼容）。数据 backfill（weight_kg → body_records）不回滚。
    """
    bind = op.get_bind()

    if bind.dialect.name == "postgresql":
        op.execute("DROP POLICY IF EXISTS messages_isolation ON messages")
        op.execute("ALTER TABLE messages DISABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE messages NO FORCE ROW LEVEL SECURITY")

    op.drop_index("ix_messages_user_session", table_name="messages")

    with op.batch_alter_table("checkins") as batch_op:
        batch_op.add_column(sa.Column("weight_kg", sa.Float(), nullable=True))
        batch_op.drop_column("updated_at")
    with op.batch_alter_table("body_records") as batch_op:
        batch_op.drop_column("updated_at")
    with op.batch_alter_table("workout_plans") as batch_op:
        batch_op.drop_column("schema_version")
    with op.batch_alter_table("workout_logs") as batch_op:
        batch_op.drop_column("updated_at")
        batch_op.drop_column("slot_id")
        batch_op.drop_column("exercise_id")
    with op.batch_alter_table("messages") as batch_op:
        batch_op.drop_column("user_id")
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("consent_at")
        batch_op.drop_column("consent_version")
        batch_op.drop_column("timezone")

    op.drop_table("exercises")
