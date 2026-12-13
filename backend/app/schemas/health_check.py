"""「写作体检 + 白话调教」请求 / 响应模型。

契约（设计稿 v7）：
- 零 LLM 端点只返回结构化 ``code`` + ``params``，绝不返回硬编码中文句子，
  由前端按当前界面语言渲染（英文界面零 CJK 门禁）。
- ``code`` 采用 ``<area>.<slug>`` 形式，前端命名空间为 ``healthCheck``，
  查表键为 ``items.<area>.<slug>``；新增 code 必须同步 ``zh``/``en`` 两份文案。
- 灯色只由严重度决定：任意 ``red`` → 总览红；否则任意 ``yellow`` → 总览黄；
  否则总览绿。前端不参与判定。
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

HealthSeverity = Literal["green", "yellow", "red"]
HealthMode = Literal["normal", "cold_start"]
HealthSource = Literal["quick", "deep_ai"]
TuneTargetBucket = Literal[
    "lexicon_forbidden",
    "lexicon_exempt",
    "writing_ban_zone",
    "writing_rule",
    "writing_style",
]
OverlayScope = Literal[
    "chapter_generation",
    "chapter_rewrite",
    "plot_analysis",
    "outline",
]
UiLanguage = Literal["zh", "en"]


class HealthCheckItem(BaseModel):
    """单条体检结论（灯色 + 结构化 code + 参数）。

    ``title`` / ``detail`` 仅允许 ``source == "deep_ai"`` 携带：那是模型按当前界面
    语言生成的文案，不是后端硬编码中文。``quick`` 来源必须留空，前端一律走
    ``healthCheck.items.<code>`` 的 i18n 查表（英文界面零 CJK 门禁）。
    """

    code: str = Field(..., description="结构化结论码，前端据此查 healthCheck.items.*")
    severity: HealthSeverity
    params: dict[str, Any] = Field(default_factory=dict)
    source: HealthSource = "quick"
    title: Optional[str] = Field(None, max_length=200)
    detail: Optional[str] = Field(None, max_length=500)
    action_code: Optional[str] = Field(
        None, description="可选动作码（healthCheck.actions.* 文案 + 跳转）"
    )
    action_path: Optional[str] = Field(
        None, description="可选跳转路径（路由，不是文案）"
    )


class HealthCheckStats(BaseModel):
    """体检页顶部统计（全部为数字/布尔，不含文案）。"""

    written_chapters: int = 0
    total_chapters: int = 0
    ban_zone_used: int = 0
    ban_zone_limit: int = 100
    world_rules_chars: int = 0
    world_rules_limit: int = 1000
    active_overlays: int = 0
    characters: int = 0
    has_outline: bool = False
    has_default_style: bool = False
    genre: str = ""


class QuickHealthCheckResponse(BaseModel):
    overall_status: HealthSeverity
    mode: HealthMode
    items: list[HealthCheckItem] = Field(default_factory=list)
    stats: HealthCheckStats
    notes: list[str] = Field(default_factory=list)


class DeepHealthCheckRequest(BaseModel):
    ui_language: UiLanguage = "zh"


class DeepHealthCheckResponse(BaseModel):
    items: list[HealthCheckItem] = Field(default_factory=list)
    checked_scopes: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class TunePlanRequest(BaseModel):
    feedback: str = Field(..., min_length=1, max_length=1000)
    context_hint: Optional[str] = Field(None, max_length=2000)
    ui_language: UiLanguage = "zh"


class TuningProposal(BaseModel):
    """一条定向变更提案（已做安全降级与字符清洗，可直接展示）。"""

    proposal_id: str
    target_bucket: TuneTargetBucket
    title: str
    summary: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    before_preview: str = ""
    after_preview: str = ""
    safety_note_code: Optional[str] = None
    safety_note_params: dict[str, Any] = Field(default_factory=dict)
    downgraded_from: Optional[TuneTargetBucket] = Field(
        None, description="发生安全降级时的原始落点，供前端说明原因"
    )


class TunePlanResponse(BaseModel):
    proposals: list[TuningProposal] = Field(default_factory=list)
    unmapped_note: Optional[str] = None


class TuningApplyItem(BaseModel):
    """作者确认/编辑后的落库条目（payload 与提案同构，允许被前端改写）。"""

    target_bucket: TuneTargetBucket
    payload: dict[str, Any] = Field(default_factory=dict)


class TuneApplyRequest(BaseModel):
    proposals: list[TuningApplyItem] = Field(default_factory=list, max_length=4)


class TuningApplyResult(BaseModel):
    target_bucket: TuneTargetBucket
    status: Literal["applied", "rejected", "skipped"]
    code: Optional[str] = None
    params: dict[str, Any] = Field(default_factory=dict)


class TuneApplyResponse(BaseModel):
    applied_count: int = 0
    results: list[TuningApplyResult] = Field(default_factory=list)
    affected_resources: list[str] = Field(default_factory=list)


class HealthTriggerItem(BaseModel):
    key: Literal[
        "consecutive_rewrites",
        "post_import",
        "post_setup",
        "milestone_chapters",
    ]
    priority: int
    fingerprint: str
    params: dict[str, Any] = Field(default_factory=dict)


class HealthTriggersResponse(BaseModel):
    triggers: list[HealthTriggerItem] = Field(default_factory=list)
    written_chapters: int = 0
