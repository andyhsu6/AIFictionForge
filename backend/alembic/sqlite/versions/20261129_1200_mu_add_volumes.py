"""add volumes table and volume_id on outlines/chapters

Revision ID: mu_add_volumes
Revises: mu_batch_generation_heartbeat
Create Date: 2026-11-29 12:00:00.000000

长篇分卷（Volume）支持：
- 新建 `volumes` 表（卷号、卷名、卷纲、时间跨度、主题弧光、边界约束、目标章数、状态、排序）；
- `outlines` / `chapters` 增加可空外键 `volume_id`，`NULL` 归入「未分卷」，存量数据无需改写。

SQLite 未启用 `PRAGMA foreign_keys=ON`，删除分卷的解绑、删项目与覆盖导入的清理
由 `app/services/cascade_cleanup.py` 显式执行。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "mu_add_volumes"
down_revision: Union[str, None] = "mu_batch_generation_heartbeat"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "volumes",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("project_id", sa.String(length=36), nullable=False),
        sa.Column("volume_number", sa.Integer(), nullable=False, comment="卷号（排序后重排为 1..N）"),
        sa.Column("title", sa.String(length=200), nullable=False, comment="卷名"),
        sa.Column("summary", sa.Text(), nullable=True, comment="卷纲"),
        sa.Column("time_span", sa.String(length=200), nullable=True, comment="时间跨度"),
        sa.Column("theme_or_arc", sa.Text(), nullable=True, comment="主题/角色弧光"),
        sa.Column("boundary_constraints", sa.Text(), nullable=True, comment="边界约束（本卷必须避免/必须完成的事项）"),
        sa.Column("target_chapters", sa.Integer(), nullable=True, comment="目标章节数"),
        sa.Column("status", sa.String(length=20), nullable=False, comment="状态：planning/writing/completed"),
        sa.Column("order_index", sa.Integer(), nullable=False, comment="排序序号"),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=True, comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=True, comment="更新时间"),
        sa.CheckConstraint(
            "status IN ('planning', 'writing', 'completed')", name="check_volume_status"
        ),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_volumes_project_order", "volumes", ["project_id", "order_index"], unique=False)

    with op.batch_alter_table("outlines", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "volume_id",
                sa.String(length=36),
                nullable=True,
                comment="所属分卷ID（NULL=未分卷）",
            )
        )
        batch_op.create_index("ix_outlines_volume_id", ["volume_id"], unique=False)
        batch_op.create_foreign_key(
            "fk_outlines_volume_id", "volumes", ["volume_id"], ["id"], ondelete="SET NULL"
        )

    with op.batch_alter_table("chapters", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "volume_id",
                sa.String(length=36),
                nullable=True,
                comment="所属分卷ID（NULL=未分卷）",
            )
        )
        batch_op.create_index("ix_chapters_volume_id", ["volume_id"], unique=False)
        batch_op.create_foreign_key(
            "fk_chapters_volume_id", "volumes", ["volume_id"], ["id"], ondelete="SET NULL"
        )


def downgrade() -> None:
    with op.batch_alter_table("chapters", schema=None) as batch_op:
        batch_op.drop_constraint("fk_chapters_volume_id", type_="foreignkey")
        batch_op.drop_index("ix_chapters_volume_id")
        batch_op.drop_column("volume_id")

    with op.batch_alter_table("outlines", schema=None) as batch_op:
        batch_op.drop_constraint("fk_outlines_volume_id", type_="foreignkey")
        batch_op.drop_index("ix_outlines_volume_id")
        batch_op.drop_column("volume_id")

    op.drop_index("ix_volumes_project_order", table_name="volumes")
    op.drop_table("volumes")
