"""add prompt_templates.base_content_hash and project_prompt_overlays

Revision ID: mu_phase3_prompt_overlays_and_hash
Revises: mu_batch_analysis_pending
Create Date: 2026-12-11 23:00:00.000000

Phase 3 提示词管理重构：
- `prompt_templates.base_content_hash`：记录用户覆写时所基于的系统默认内容哈希，
  用于基座漂移检测；
- `project_prompt_overlays`：项目级增量规则块（4 个作用域，支持启停与排序）。

SQLite 未启用 `PRAGMA foreign_keys=ON`，项目删除与覆盖导入的清理由
`app/services/cascade_cleanup.py` 显式执行。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "mu_phase3_prompt_overlays_and_hash"
down_revision: Union[str, None] = "mu_batch_analysis_pending"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing_columns = {
        column["name"] for column in inspector.get_columns("prompt_templates")
    }
    if "base_content_hash" not in existing_columns:
        with op.batch_alter_table("prompt_templates", schema=None) as batch_op:
            batch_op.add_column(
                sa.Column(
                    "base_content_hash",
                    sa.String(length=32),
                    nullable=True,
                    comment="用户覆写时所基于的系统默认内容哈希",
                )
            )

    op.create_table(
        "project_prompt_overlays",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("project_id", sa.String(length=36), nullable=False, comment="所属项目ID"),
        sa.Column("user_id", sa.String(length=50), nullable=False, comment="所属用户ID（项目所有者）"),
        sa.Column(
            "scope",
            sa.String(length=32),
            nullable=False,
            comment="chapter_generation | chapter_rewrite | plot_analysis | outline",
        ),
        sa.Column("title", sa.String(length=200), nullable=False, comment="规则标题"),
        sa.Column("content", sa.Text(), nullable=False, comment="规则正文（1..800 字）"),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=True,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=True,
        ),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_overlay_project_scope",
        "project_prompt_overlays",
        ["project_id", "scope", "sort_order"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("idx_overlay_project_scope", table_name="project_prompt_overlays")
    op.drop_table("project_prompt_overlays")

    inspector = sa.inspect(op.get_bind())
    existing_columns = {
        column["name"] for column in inspector.get_columns("prompt_templates")
    }
    if "base_content_hash" in existing_columns:
        with op.batch_alter_table("prompt_templates", schema=None) as batch_op:
            batch_op.drop_column("base_content_hash")
