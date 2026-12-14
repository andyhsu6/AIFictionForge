"""章节原子拆分请求/响应模型。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field, field_validator


class ChapterSplitPart(BaseModel):
    """拆分后的一份章节内容。"""

    title: str = Field(..., min_length=1, max_length=200)
    content: str = Field(..., min_length=1)

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("章节标题不能为空")
        return stripped

    @field_validator("content")
    @classmethod
    def _require_content(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("章节正文不能为空")
        return value


class ChapterSplitRequest(BaseModel):
    """单章拆分请求：至少 2 份、最多 20 份。"""

    parts: list[ChapterSplitPart] = Field(..., min_length=2, max_length=20)


class ChapterSplitCreatedItem(BaseModel):
    """拆分结果中的单个章节。"""

    chapter_id: str
    chapter_number: int
    title: str
    word_count: int
    outline_id: Optional[str] = None
    sub_index: int = 1


class ChapterSplitResult(BaseModel):
    """拆分结果汇总。"""

    source_chapter_id: str
    created_chapters: list[ChapterSplitCreatedItem]
    shifted_chapters_count: int
    shifted_outlines_count: int
    shifted_memories_count: int
    shifted_foreshadows_count: int
    invalidated_anchors_count: int
    source_had_plot_analysis: bool
    project_current_words: int
