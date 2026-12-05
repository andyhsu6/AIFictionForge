"""add lexicon management tables

Revision ID: mu_add_lexicon_management_tables
Revises: mu_add_status_override_chapter
Create Date: 2026-12-05 12:00:00.000000

词库管理（issue 对应 Task 2）：
- 新建 `lexicons` 词库元数据表；
- 新建 `lexicon_terms` 词库条目表（与 `cfl.models.LexiconEntry` 1:1 对齐，
  **无 `level` 列**）；
- 新建 `lexicon_ban_rules` 禁用/警示规则表；
- 新建 `project_lexicon_configs` 项目级词库配置表。

SQLite 未启用 `PRAGMA foreign_keys=ON`，项目删除与覆盖导入的清理由
`app/services/cascade_cleanup.py` 显式执行。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "mu_add_lexicon_management_tables"
down_revision: Union[str, None] = "mu_add_status_override_chapter"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "lexicons",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=50), nullable=False),
        sa.Column("lexicon_key", sa.String(length=100), nullable=False, comment="词库键，如 lexicon:xianxia"),
        sa.Column("lexicon_type", sa.String(length=20), nullable=False, comment="domain | warning"),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("exemptions", sa.JSON(), nullable=False),
        sa.Column("term_count", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=True),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_lexicons_user_id", "lexicons", ["user_id"], unique=False)
    op.create_index("idx_user_lexicon_key", "lexicons", ["user_id", "lexicon_key"], unique=True)

    op.create_table(
        "lexicon_terms",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("lexicon_id", sa.String(length=36), nullable=False),
        sa.Column("term", sa.String(length=64), nullable=False),
        sa.Column("term_norm", sa.String(length=64), nullable=False),
        sa.Column("match_mode", sa.String(length=16), nullable=False),
        sa.Column("category", sa.String(length=64), nullable=False),
        sa.Column("min_occurrences", sa.Integer(), nullable=False),
        sa.Column("note", sa.String(length=255), nullable=False),
        sa.Column("exemptions", sa.JSON(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(["lexicon_id"], ["lexicons.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("uq_lexicon_term_norm", "lexicon_terms", ["lexicon_id", "term_norm"], unique=True)
    op.create_index("idx_lexicon_enabled_cat", "lexicon_terms", ["lexicon_id", "enabled", "category"], unique=False)

    op.create_table(
        "lexicon_ban_rules",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=50), nullable=False),
        sa.Column("rule_key", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("match_genres", sa.JSON(), nullable=False),
        sa.Column("ban_refs", sa.JSON(), nullable=False),
        sa.Column("allow_refs", sa.JSON(), nullable=False),
        sa.Column("extra_terms", sa.JSON(), nullable=False),
        sa.Column("scale_patterns", sa.JSON(), nullable=False),
        sa.Column("exemptions", sa.JSON(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=True),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_lexicon_ban_rules_user_id", "lexicon_ban_rules", ["user_id"], unique=False)
    op.create_index("idx_user_rule_key", "lexicon_ban_rules", ["user_id", "rule_key"], unique=True)

    op.create_table(
        "project_lexicon_configs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("project_id", sa.String(length=36), nullable=False),
        sa.Column("enabled_rule_keys", sa.JSON(), nullable=True, comment="启用规则键列表；None 表示按 project.genre 自动匹配"),
        sa.Column("disabled_ban_refs", sa.JSON(), nullable=False),
        sa.Column("extra_ban_refs", sa.JSON(), nullable=False),
        sa.Column("extra_forbidden_terms", sa.JSON(), nullable=False),
        sa.Column("exempt_terms", sa.JSON(), nullable=False),
        sa.Column("script_mode", sa.String(length=16), nullable=False),
        sa.Column("enable_style_warnings", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=True),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=True),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("project_id"),
    )


def downgrade() -> None:
    op.drop_table("project_lexicon_configs")

    op.drop_index("idx_user_rule_key", table_name="lexicon_ban_rules")
    op.drop_index("ix_lexicon_ban_rules_user_id", table_name="lexicon_ban_rules")
    op.drop_table("lexicon_ban_rules")

    op.drop_index("idx_lexicon_enabled_cat", table_name="lexicon_terms")
    op.drop_index("uq_lexicon_term_norm", table_name="lexicon_terms")
    op.drop_table("lexicon_terms")

    op.drop_index("idx_user_lexicon_key", table_name="lexicons")
    op.drop_index("ix_lexicons_user_id", table_name="lexicons")
    op.drop_table("lexicons")
