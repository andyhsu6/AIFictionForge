"""角色数据模型"""
from sqlalchemy import Column, String, Text, DateTime, ForeignKey, Boolean, Integer
from sqlalchemy.sql import func
from app.database import Base
import uuid


class Character(Base):
    """角色表（包括角色和组织）"""
    __tablename__ = "characters"
    
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    project_id = Column(String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    
    # 基本信息
    name = Column(String(100), nullable=False, comment="角色/组织名称")
    aliases = Column(String(500), comment="别名/昵称/亲属称谓(JSON数组)")
    age = Column(String(50), comment="年龄")
    gender = Column(String(50), comment="性别")
    is_organization = Column(Boolean, default=False, comment="是否为组织")
    
    # 角色类型：protagonist(主角)/supporting(配角)/antagonist(反派)
    role_type = Column(String(50), comment="角色类型")
    
    # 角色详细信息
    personality = Column(Text, comment="性格特点/组织特性")
    background = Column(Text, comment="背景故事")
    appearance = Column(Text, comment="外貌描述")
    preferences = Column(Text, nullable=True, comment="习惯与偏好（香氛/饮食忌口/随身器物/固定习惯）")
    relationships = Column(Text, comment="人物关系(JSON)")
    
    # 组织特有字段
    organization_type = Column(String(100), comment="组织类型")
    organization_purpose = Column(String(500), comment="组织目的")
    organization_members = Column(Text, comment="组织成员(JSON)")
    
    # 角色/组织存活状态
    status = Column(String(20), default="active", comment="状态：active/deceased/missing/retired/destroyed")
    status_changed_chapter = Column(Integer, comment="状态变更的章节号")
    status_override_through_chapter = Column(
        Integer,
        nullable=True,
        comment="人工纠偏状态锁定的截止章号；<=该章重分析不覆写status，>该章自动解锁",
    )
    
    # 心理状态追踪（由章节分析自动更新）
    current_state = Column(Text, comment="角色当前心理状态（由分析自动更新）")
    state_updated_chapter = Column(Integer, comment="心理状态最后更新的章节号")

    # issue #190：档案来源事实（JSON 数组，含 claim/quote/chapter_number/inferred）。
    # 三个档案文本列是这些事实的渲染产物，这里保留可追溯的原文依据。
    profile_facts = Column(Text, comment="最近一次通过校验的档案事实(JSON 数组)")
    profile_facts_updated_at = Column(DateTime, comment="档案事实最后写入时间")

    # 档案同步追踪（issue #174）：档案随新章节回流时记录同步水位与 AI 上次写入值
    profile_synced_through_chapter = Column(
        Integer, nullable=False, default=0, server_default="0",
        comment="档案已同步到的章节号"
    )
    ai_profile_snapshot = Column(Text, comment="上一次 AI 写入的档案字段快照(JSON)")
    
    # 职业相关字段（冗余字段，用于提升查询性能）
    main_career_id = Column(String(36), ForeignKey("careers.id", ondelete="SET NULL"), comment="主职业ID")
    main_career_stage = Column(Integer, comment="主职业当前阶段")
    sub_careers = Column(Text, comment="副职业列表(JSON): [{\"career_id\": \"xxx\", \"stage\": 3}, ...]")
    source = Column(String(20), default="manual", comment="来源：system/manual/ai/imported")
    
    # 其他
    avatar_url = Column(String(500), comment="头像URL")
    traits = Column(Text, comment="特征标签(JSON)")
    
    created_at = Column(DateTime, server_default=func.now(), comment="创建时间")
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), comment="更新时间")
    
    def __repr__(self):
        entity_type = "组织" if self.is_organization else "角色"
        return f"<Character(id={self.id}, name={self.name}, type={entity_type})>"
