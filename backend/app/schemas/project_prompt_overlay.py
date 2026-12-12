"""项目级增量规则块（Prompt Overlay）请求/响应模型。"""
from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

OverlayScope = Literal[
    "chapter_generation", "chapter_rewrite", "plot_analysis", "outline"
]


class _ContentValidated(BaseModel):
    @field_validator("content", check_fields=False)
    @classmethod
    def _validate_content(cls, value: str) -> str:
        text = (value or "").strip()
        if not text:
            raise ValueError("content 不能为空")
        if len(text) > 800:
            raise ValueError("content 不能超过 800 字")
        return text

    @field_validator("title", check_fields=False)
    @classmethod
    def _validate_title(cls, value: str) -> str:
        text = (value or "").strip()
        if not text:
            raise ValueError("title 不能为空")
        if len(text) > 200:
            raise ValueError("title 不能超过 200 字")
        return text


class ProjectPromptOverlayCreate(_ContentValidated):
    """创建项目级增量规则块。"""

    scope: OverlayScope
    title: str = Field(..., min_length=1, max_length=200)
    content: str = Field(..., min_length=1)
    is_active: bool = True
    sort_order: Optional[int] = None


class ProjectPromptOverlayUpdate(_ContentValidated):
    """更新项目级增量规则块（部分字段）。

    `scope` 不在可变字段内：跨作用域迁移需要同时归一化排序，当前产品不提供。
    """

    title: Optional[str] = Field(None, min_length=1, max_length=200)
    content: Optional[str] = Field(None, min_length=1)
    is_active: Optional[bool] = None
    sort_order: Optional[int] = None


class ProjectPromptOverlayResponse(BaseModel):
    """项目级增量规则块响应。"""

    model_config = ConfigDict(from_attributes=True)

    id: str
    project_id: str
    user_id: str
    scope: str
    title: str
    content: str
    is_active: bool
    sort_order: int
    created_at: datetime
    updated_at: datetime


class OverlayReorderRequest(BaseModel):
    """同作用域内的批量排序请求。"""

    scope: OverlayScope
    overlay_ids: List[str] = Field(..., min_length=1)
