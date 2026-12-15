"""项目数据模型"""
from sqlalchemy import Column, String, Text, DateTime, Integer, Boolean, CheckConstraint
from sqlalchemy.sql import func
from app.database import Base
import uuid


class Project(Base):
    """项目表"""
    __tablename__ = "projects"
    
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(String(100), nullable=False, index=True, comment="用户ID")
    title = Column(String(200), nullable=False, comment="项目标题")
    description = Column(Text, comment="项目简介")
    theme = Column(Text, comment="主题")
    genre = Column(String(50), comment="小说类型")
    target_words = Column(Integer, default=0, comment="目标字数")
    current_words = Column(Integer, default=0, comment="当前字数")
    status = Column(String(20), default="planning", comment="创作状态")
    wizard_status = Column(String(20), default="incomplete", comment="向导完成状态: incomplete/completed")
    wizard_step = Column(Integer, default=0, comment="向导当前步骤: 0-4")
    outline_mode = Column(String(20), nullable=False, default="one-to-many", comment="大纲章节模式: one-to-one(传统模式) 或 one-to-many(细化模式)")
    
    # 世界构建字段
    world_time_period = Column(Text, comment="时间背景")
    world_location = Column(Text, comment="地理位置")
    world_atmosphere = Column(Text, comment="氛围基调")
    world_rules = Column(Text, comment="世界规则")

    # 世界设定同步追踪（issue #175）：设定随新章节回流
    world_profile_synced_through_chapter = Column(
        Integer, nullable=False, default=0, server_default="0",
        comment="世界设定已同步到的章节号"
    )
    ai_world_profile_snapshot = Column(Text, comment="上一次 AI 写入的世界设定快照(JSON)")
    # issue #242：世界设定的可溯源事实（JSON claims：field/text/evidence/source）
    world_facts = Column(Text, comment="世界设定事实(JSON claims，含证据与来源)")

    # 拆书导入失败待重试步骤持久化（JSON 数组；重启后无内存任务也能恢复重试）
    import_failed_steps_json = Column(
        Text, nullable=True, comment="拆书导入失败待重试步骤(JSON)"
    )
    
    # 项目配置
    chapter_count = Column(Integer, comment="章节数量")
    narrative_perspective = Column(String(50), comment="叙事视角：first_person/third_person/omniscient")
    character_count = Column(Integer, default=5, comment="角色数量")

    # issue #254 P1：原文语感锚点注入选项（项目级默认，可关闭/调预算）
    style_anchor_enabled = Column(
        Boolean, nullable=False, default=True, server_default="1",
        comment="生成时是否注入本书原文语感锚点",
    )
    style_anchor_chars = Column(
        Integer, nullable=False, default=800, server_default="800",
        comment="锚点总字符预算（上限 2000）",
    )
    style_anchor_count = Column(
        Integer, nullable=False, default=3, server_default="3",
        comment="锚点条数（2-4）",
    )

    # 封面字段
    cover_image_url = Column(String(1000), comment="封面图片访问地址")
    cover_prompt = Column(Text, comment="最近一次生成封面使用的提示词")
    cover_status = Column(String(20), default="none", nullable=False, comment="封面状态: none/generating/ready/failed")
    cover_error = Column(Text, comment="最近一次封面生成失败原因")
    cover_updated_at = Column(DateTime, comment="最近一次封面生成成功时间")
    
    created_at = Column(DateTime, server_default=func.now(), comment="创建时间")
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), comment="更新时间")
    
    __table_args__ = (
        CheckConstraint(
            "outline_mode IN ('one-to-one', 'one-to-many')",
            name='check_outline_mode'
        ),
        CheckConstraint(
            "cover_status IN ('none', 'generating', 'ready', 'failed')",
            name='check_cover_status'
        ),
    )
    
    def __repr__(self):
        return f"<Project(id={self.id}, title={self.title})>"
