"""实发 Prompt 透视台（Prompt Inspector）的请求 / 响应模型。

Phase 4：零模型调用的 dry-run 透视。响应会返回用户主动请求查看的完整
system/user prompt；`anomalies.detail` 只允许数字、块 key 与告警码，
禁止在其中回传 prompt 原文片段。
"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

InspectorScene = Literal[
    "chapter_generation",
    "chapter_rewrite",
    "partial_continue",
    "plot_analysis",
    "outline_continue",
]

InspectorBlockKey = Literal[
    "base_template",
    "style_content",
    "style_anchors",
    "style_tail",
    "project_overlays",
    "world_hard_limits",
    "world_context",
    "full_book_context",
    "volume_context",
    "continuity_anchor",
    "previous_context",
    "characters",
    "outline",
    "memories",
    "foreshadows",
    "established_names",
    "reference_knowledge",
    "original_content",
    "selected_text",
    "context_before",
    "context_after",
    "analysis_body",
    "recent_outlines",
]


class PromptInspectRequest(BaseModel):
    scene: InspectorScene
    project_id: str
    chapter_id: Optional[str] = None
    style_id: Optional[int] = None
    full_book_budget_chars: Optional[int] = Field(None, gt=0, le=2_000_000)
    target_word_count: Optional[int] = Field(None, ge=100, le=100_000)
    content_language: Optional[Literal["zh", "en"]] = None
    # chapter_rewrite
    modification_instructions: Optional[str] = None
    # partial_continue
    selected_text: Optional[str] = None
    start_position: Optional[int] = Field(None, ge=0)
    end_position: Optional[int] = Field(None, ge=0)
    user_instructions: Optional[str] = None
    target_chars: Optional[int] = Field(None, ge=100, le=50_000)
    # plot_analysis
    filter_character_names: Optional[list[str]] = None
    # outline_continue
    outline_chapter_count: int = Field(5, ge=1, le=20)
    plot_stage: Literal["development", "climax", "ending"] = "development"
    story_direction: str = "自然延续"
    requirements: str = ""


class PromptBlockStat(BaseModel):
    key: str
    target: Literal["system", "user"]
    char_count: int
    estimated_tokens: int
    ratio: float
    is_empty: bool = False
    is_reserved: bool = False
    skipped_in_dry_run: bool = False


class PromptAnomaly(BaseModel):
    code: Literal[
        "empty_block",
        "over_budget_block",
        "duplicate_content",
        "source_not_injected",
        "full_book_budget_usage",
        "content_truncated",
    ]
    severity: Literal["info", "warning"]
    block_keys: list[str]
    detail: str = ""


class PromptInspectResponse(BaseModel):
    scene: InspectorScene
    resolved_template_key: Optional[str] = None
    system_prompt: str
    user_prompt: str
    blocks: list[PromptBlockStat]
    anomalies: list[PromptAnomaly]
    system_chars: int
    user_chars: int
    total_chars: int
    total_estimated_tokens: int
    full_book_budget_chars: int
    budget_source: Literal["request", "cached_window", "assumed_min_window"]
    window_tokens: Optional[int] = None
    notes: list[str] = Field(default_factory=list)
