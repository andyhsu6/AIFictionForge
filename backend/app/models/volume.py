"""分卷（Volume）数据模型"""
from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.sql import func
from app.database import Base
import uuid


class Volume(Base):
    """分卷表：长篇项目的卷级组织单元

    `outlines.volume_id` / `chapters.volume_id` 为可空外键，`NULL` 表示「未分卷」，
    因此存量项目无需迁移数据即可继续使用。
    """

    __tablename__ = "volumes"
    __table_args__ = (
        CheckConstraint(
            "status IN ('planning', 'writing', 'completed')",
            name="check_volume_status",
        ),
        Index("ix_volumes_project_order", "project_id", "order_index"),
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    project_id = Column(
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    volume_number = Column(Integer, nullable=False, comment="卷号（排序后重排为 1..N）")
    title = Column(String(200), nullable=False, comment="卷名")
    summary = Column(Text, comment="卷纲")
    time_span = Column(String(200), comment="时间跨度")
    theme_or_arc = Column(Text, comment="主题/角色弧光")
    boundary_constraints = Column(Text, comment="边界约束（本卷必须避免/必须完成的事项）")
    target_chapters = Column(Integer, comment="目标章节数")
    status = Column(
        String(20), nullable=False, default="planning", comment="状态：planning/writing/completed"
    )
    order_index = Column(Integer, nullable=False, default=0, comment="排序序号")
    created_at = Column(DateTime, server_default=func.now(), comment="创建时间")
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), comment="更新时间")

    def __repr__(self):
        return (
            f"<Volume(id={self.id}, volume_number={self.volume_number}, "
            f"title={self.title}, status={self.status})>"
        )
