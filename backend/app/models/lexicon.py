"""词库（Lexicon）管理数据模型"""
import uuid

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
)
from sqlalchemy.sql import func

from app.database import Base


class Lexicon(Base):
    """词库表：领域词库 / 提示词库的元数据。"""

    __tablename__ = "lexicons"
    __table_args__ = (
        Index("idx_user_lexicon_key", "user_id", "lexicon_key", unique=True),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(String(50), nullable=False, index=True)
    lexicon_key = Column(String(100), nullable=False, comment="词库键，如 lexicon:xianxia")
    lexicon_type = Column(String(20), nullable=False, default="domain", comment="domain | warning")
    name = Column(String(200), nullable=False)
    description = Column(Text, nullable=True, default="")
    exemptions = Column(JSON, nullable=False, default=list)
    term_count = Column(Integer, nullable=False, default=0)
    content_hash = Column(String(64), nullable=False, default="")
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    def __repr__(self):
        return (
            f"<Lexicon(id={self.id}, lexicon_key={self.lexicon_key}, "
            f"lexicon_type={self.lexicon_type})>"
        )


class LexiconTerm(Base):
    """词库条目表。

    与 `cfl.models.LexiconEntry` 1:1 对齐，刻意不包含 `level` 列。
    """

    __tablename__ = "lexicon_terms"
    __table_args__ = (
        Index("uq_lexicon_term_norm", "lexicon_id", "term_norm", unique=True),
        Index("idx_lexicon_enabled_cat", "lexicon_id", "enabled", "category"),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    lexicon_id = Column(
        String(36),
        ForeignKey("lexicons.id", ondelete="CASCADE"),
        nullable=False,
    )
    term = Column(String(64), nullable=False)
    term_norm = Column(String(64), nullable=False)
    match_mode = Column(String(16), nullable=False, default="literal")
    category = Column(String(64), nullable=False, default="")
    min_occurrences = Column(Integer, nullable=False, default=1)
    note = Column(String(255), nullable=False, default="")
    exemptions = Column(JSON, nullable=False, default=list)
    enabled = Column(Boolean, nullable=False, default=True)

    def __repr__(self):
        return (
            f"<LexiconTerm(id={self.id}, lexicon_id={self.lexicon_id}, "
            f"term={self.term})>"
        )


class LexiconBanRule(Base):
    """禁用/警示规则表（引用词库、尺度模式与豁免）。"""

    __tablename__ = "lexicon_ban_rules"
    __table_args__ = (
        Index("idx_user_rule_key", "user_id", "rule_key", unique=True),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(String(50), nullable=False, index=True)
    rule_key = Column(String(100), nullable=False)
    name = Column(String(200), nullable=False)
    description = Column(Text, nullable=True, default="")
    match_genres = Column(JSON, nullable=False, default=list)
    ban_refs = Column(JSON, nullable=False, default=list)
    allow_refs = Column(JSON, nullable=False, default=list)
    extra_terms = Column(JSON, nullable=False, default=list)
    scale_patterns = Column(JSON, nullable=False, default=list)
    exemptions = Column(JSON, nullable=False, default=list)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    def __repr__(self):
        return (
            f"<LexiconBanRule(id={self.id}, rule_key={self.rule_key}, "
            f"name={self.name})>"
        )


class ProjectLexiconConfig(Base):
    """项目级词库配置表（一个项目一行）。"""

    __tablename__ = "project_lexicon_configs"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    project_id = Column(
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    enabled_rule_keys = Column(
        JSON,
        nullable=True,
        default=None,
        comment="启用规则键列表；None 表示按 project.genre 自动匹配",
    )
    disabled_ban_refs = Column(JSON, nullable=False, default=list)
    extra_ban_refs = Column(JSON, nullable=False, default=list)
    extra_forbidden_terms = Column(JSON, nullable=False, default=list)
    exempt_terms = Column(JSON, nullable=False, default=list)
    script_mode = Column(String(16), nullable=False, default="zh-Hans")
    enable_style_warnings = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    def __repr__(self):
        return (
            f"<ProjectLexiconConfig(id={self.id}, project_id={self.project_id})>"
        )
