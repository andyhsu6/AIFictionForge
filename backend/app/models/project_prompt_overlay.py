"""项目级提示词增量规则块（Prompt Overlay）数据模型。"""
import uuid

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.sql import func

from app.database import Base


class ProjectPromptOverlay(Base):
    """项目级增量规则块：按 (project_id, scope) 挂载轻量创作/审校/大纲补充指令。"""

    __tablename__ = "project_prompt_overlays"
    __table_args__ = (
        Index("idx_overlay_project_scope", "project_id", "scope", "sort_order"),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    project_id = Column(
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属项目ID",
    )
    user_id = Column(String(50), nullable=False, comment="所属用户ID（项目所有者）")
    scope = Column(
        String(32),
        nullable=False,
        comment="chapter_generation | chapter_rewrite | plot_analysis | outline",
    )
    title = Column(String(200), nullable=False, comment="规则标题")
    content = Column(Text, nullable=False, comment="规则正文（1..800 字）")
    is_active = Column(Boolean, nullable=False, default=True)
    sort_order = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    def __repr__(self):
        return (
            f"<ProjectPromptOverlay(id={self.id}, project_id={self.project_id}, "
            f"scope={self.scope}, sort_order={self.sort_order})>"
        )
