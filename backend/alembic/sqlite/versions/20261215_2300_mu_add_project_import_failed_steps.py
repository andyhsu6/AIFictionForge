"""add projects.import_failed_steps_json

Revision ID: mu_add_project_import_failed_steps
Revises: mu_phase3_prompt_overlays_and_hash
Create Date: 2026-12-15 23:00:00.000000

拆书导入失败待重试步骤持久化：
- `projects.import_failed_steps_json`：保存导入/重试后仍未成功的步骤列表（JSON），
  以便服务重启或内存任务被清理后，项目级接口仍可恢复查看并重试。
  列可空，存量项目无需回填。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "mu_add_project_import_failed_steps"
down_revision: Union[str, None] = "mu_phase3_prompt_overlays_and_hash"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing_columns = {
        column["name"] for column in inspector.get_columns("projects")
    }
    if "import_failed_steps_json" not in existing_columns:
        with op.batch_alter_table("projects", schema=None) as batch_op:
            batch_op.add_column(
                sa.Column(
                    "import_failed_steps_json",
                    sa.Text(),
                    nullable=True,
                    comment="拆书导入失败待重试步骤(JSON)",
                )
            )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing_columns = {
        column["name"] for column in inspector.get_columns("projects")
    }
    if "import_failed_steps_json" in existing_columns:
        with op.batch_alter_table("projects", schema=None) as batch_op:
            batch_op.drop_column("import_failed_steps_json")
