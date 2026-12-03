"""add character preferences column

Revision ID: mu_add_character_preferences
Revises: mu_add_volumes
Create Date: 2026-12-02 12:00:00.000000

为 characters 表新增一等字段 preferences（习惯与偏好：香氛/饮食忌口/随身器物/固定习惯），
用于承载跨章节稳定复现的个人感官与行为特征；组织实体跳过该字段。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "mu_add_character_preferences"
down_revision: Union[str, None] = "mu_add_volumes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("characters", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "preferences",
                sa.Text(),
                nullable=True,
                comment="习惯与偏好（香氛/饮食忌口/随身器物/固定习惯）",
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("characters", schema=None) as batch_op:
        batch_op.drop_column("preferences")
