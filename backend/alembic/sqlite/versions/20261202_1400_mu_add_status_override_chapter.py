"""add status_override_through_chapter column on characters

Revision ID: mu_add_status_override_chapter
Revises: mu_add_character_preferences
Create Date: 2026-12-02 14:00:00.000000

角色/组织存活状态人工纠偏水位锁：
- <= status_override_through_chapter 的章节重分析跳过覆写 status，防 AI 顽固误判复发；
- > status_override_through_chapter 的后续新章节分析自动解锁并正常推进；
- 一级重算接口可清除该锁回归纯自动推导。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "mu_add_status_override_chapter"
down_revision: Union[str, None] = "mu_add_character_preferences"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("characters", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "status_override_through_chapter",
                sa.Integer(),
                nullable=True,
                comment="人工纠偏状态锁定的截止章号；<=该章重分析不覆写status，>该章自动解锁",
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("characters", schema=None) as batch_op:
        batch_op.drop_column("status_override_through_chapter")
