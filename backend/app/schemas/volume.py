"""分卷（Volume）Pydantic Schema"""
from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

VolumeStatus = Literal["planning", "writing", "completed"]


class VolumeBase(BaseModel):
    """分卷可编辑字段"""

    title: str = Field(..., min_length=1, max_length=200, description="卷名")
    summary: Optional[str] = Field(None, description="卷纲")
    time_span: Optional[str] = Field(None, max_length=200, description="时间跨度")
    theme_or_arc: Optional[str] = Field(None, description="主题/角色弧光")
    boundary_constraints: Optional[str] = Field(None, description="边界约束")
    target_chapters: Optional[int] = Field(None, ge=0, description="目标章节数")
    status: VolumeStatus = Field("planning", description="状态：planning/writing/completed")


class VolumeCreate(VolumeBase):
    """新建分卷

    `order_index` / `volume_number` 由服务端按当前最大值自动递增。
    """


class VolumeUpdate(BaseModel):
    """更新分卷（全部字段可选）"""

    title: Optional[str] = Field(None, min_length=1, max_length=200)
    summary: Optional[str] = None
    time_span: Optional[str] = Field(None, max_length=200)
    theme_or_arc: Optional[str] = None
    boundary_constraints: Optional[str] = None
    target_chapters: Optional[int] = Field(None, ge=0)
    status: Optional[VolumeStatus] = None


class VolumeResponse(VolumeBase):
    """分卷详情（含聚合统计）"""

    id: str
    project_id: str
    volume_number: int
    order_index: int
    outline_count: int = 0
    chapter_count: int = 0
    word_count: int = 0
    start_chapter_number: Optional[int] = None
    end_chapter_number: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class VolumeListResponse(BaseModel):
    """分卷列表 + 未分卷统计"""

    total: int
    items: List[VolumeResponse]
    unassigned_outline_count: int = 0
    unassigned_chapter_count: int = 0
    unassigned_word_count: int = 0


class VolumeReorderRequest(BaseModel):
    """全量排序：ordered_ids 必须与项目现有分卷集合一致"""

    ordered_ids: List[str] = Field(..., description="按新顺序排列的全部分卷ID")
    sync_volume_numbers: bool = Field(True, description="是否同步重排 volume_number")


class VolumeDeleteResponse(BaseModel):
    message: str
    unlinked_outlines: int = 0
    unlinked_chapters: int = 0


class VolumeAssignRequest(BaseModel):
    """批量/区间归卷

    `volume_id=None` 表示移入「未分卷」。至少需要一个选择器：
    `outline_ids` / `chapter_ids` / `outline_order_range` / `chapter_number_range`。
    """

    volume_id: Optional[str] = Field(None, description="目标分卷ID；None=未分卷")
    outline_ids: Optional[List[str]] = Field(None, description="按大纲ID归卷")
    chapter_ids: Optional[List[str]] = Field(None, description="按章节ID归卷")
    outline_order_range: Optional[List[int]] = Field(
        None, description="大纲序号闭区间 [start, end]"
    )
    chapter_number_range: Optional[List[int]] = Field(
        None, description="章节号闭区间 [start, end]"
    )
    cascade_chapters: bool = Field(
        True, description="one-to-many 下移动大纲时是否联动下属章节"
    )


class VolumeAssignResponse(BaseModel):
    volume_id: Optional[str] = None
    updated_outlines: int = 0
    updated_chapters: int = 0
