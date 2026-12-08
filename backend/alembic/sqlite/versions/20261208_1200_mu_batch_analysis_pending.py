"""batch generation analysis pending

Revision ID: mu_batch_analysis_pending
Revises: mu_add_lexicon_management_tables
Create Date: 2026-12-08 12:00:00.000000

Issue #289 第 1 步：
- `batch_generation_tasks.status` 宽度 20 -> 40，容纳
  `completed_with_analysis_pending`（正文全部保存但后置分析有失败/超时）；
- 新增 `analysis_failed_chapters` 列，记录正文已保存但后置分析失败/超时的章节信息。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "mu_batch_analysis_pending"
down_revision: Union[str, None] = "mu_add_lexicon_management_tables"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("batch_generation_tasks", schema=None) as batch_op:
        batch_op.alter_column(
            "status",
            existing_type=sa.String(length=20),
            type_=sa.String(length=40),
            existing_nullable=True,
        )
        batch_op.add_column(
            sa.Column(
                "analysis_failed_chapters",
                sa.JSON(),
                nullable=True,
                comment="正文已保存但后置分析失败/超时的章节信息列表",
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("batch_generation_tasks", schema=None) as batch_op:
        batch_op.drop_column("analysis_failed_chapters")
        batch_op.alter_column(
            "status",
            existing_type=sa.String(length=40),
            type_=sa.String(length=20),
            existing_nullable=True,
        )
