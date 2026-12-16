"""「写作体检 + 白话调教」请求 / 响应模型。

契约（设计稿 v7）：
- 零 LLM 端点只返回结构化 ``code`` + ``params``，绝不返回硬编码中文句子，
  由前端按当前界面语言渲染（英文界面零 CJK 门禁）。
- ``code`` 采用 ``<area>.<slug>`` 形式，前端命名空间为 ``healthCheck``，
  查表键为 ``items.<area>.<slug>``；新增 code 必须同步 ``zh``/``en`` 两份文案。
- 灯色只由严重度决定：任意 ``red`` → 总览红；否则任意 ``yellow`` → 总览黄；
  否则总览绿。``info`` 不参与总览：``prompt.*`` 的 ``info`` 条目前端折叠进「技术详情」区，
  非 ``prompt.*`` 的 ``info`` 条目（如 ``setup.style_is_preset``）在主列表展示但不影响总览。
  前端不参与判定。
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

HealthSeverity = Literal["green", "yellow", "red", "info"]
OverallHealthStatus = Literal["green", "yellow", "red"]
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
EvidenceMissingTarget = Literal[
    "lexicon_rules",
    "world_setting",
    "ban_zone",
    "writing_style",
    "characters",
    "outline",
    "custom_writing_style",
    "stale_style_profile",
]
EvidenceReason = Literal["inspector_error"]
WorldFieldKey = Literal[
    "world_time_period", "world_location", "world_atmosphere", "world_rules"
]
HealthCleanupAction = Literal["dedup_symmetric_relationships", "compact_world_facts"]


class EvidenceChapterRef(BaseModel):
    """单章证据：章 id、章号、标题与命中数（≤3 条样例）或实时字数。

    章节既可因词条命中而进证据（``hit_count``），也可因篇幅异常过长而进证据
    （``char_count`` 为实时正文字数）；两者至少提供其一。
    """

    chapter_id: str
    chapter_number: int
    title: str = ""
    hit_count: int = Field(default=0, ge=0)
    char_count: Optional[int] = Field(default=None, ge=1)
    samples: list[str] = Field(default_factory=list, max_length=3)

    @model_validator(mode="after")
    def _require_hit_or_chars(self) -> "EvidenceChapterRef":
        if self.hit_count < 1 and self.char_count is None:
            raise ValueError("EvidenceChapterRef 至少需要 hit_count >= 1 或 char_count >= 1")
        return self


class EvidenceTermChapterRef(BaseModel):
    """词条命中章引用：同时带 id 与章号，避免只凭章号定位（无唯一约束）。"""

    chapter_id: str
    chapter_number: int


class EvidenceTermRef(BaseModel):
    term: str
    count: int = Field(ge=1)
    chapters: list[EvidenceTermChapterRef] = Field(default_factory=list, max_length=5)
    more_chapters: int = Field(default=0, ge=0)


class EvidenceInspectorLink(BaseModel):
    project_id: str
    chapter_id: str
    scene: Literal[
        "chapter_generation",
        "chapter_rewrite",
        "partial_continue",
        "plot_analysis",
        "outline_continue",
    ] = "chapter_generation"


class HealthCheckEvidence(BaseModel):
    """结构化可核对证据（与 i18n 插值用的 params 解耦；枚举字段强制 ASCII 以保冷启动零 CJK 门禁）。

    ``missing_target`` 是**定位符**（告诉作者缺的是哪一块设定），不是可核对的实体证据；
    设定类条目的可核对性来自 ``action_path``，前端必须把它渲染成可读标签，禁止只塞不显示。
    """

    model_config = ConfigDict(extra="forbid")

    chapters: list[EvidenceChapterRef] = Field(default_factory=list, max_length=5)
    more_chapters: int = Field(default=0, ge=0)
    terms: list[EvidenceTermRef] = Field(default_factory=list, max_length=5)
    more_terms: int = Field(default=0, ge=0)
    chapter_id: Optional[str] = None
    chapter_number: Optional[int] = None
    names: list[str] = Field(default_factory=list, max_length=5)
    more_names: int = Field(default=0, ge=0)
    block_keys: list[str] = Field(default_factory=list, max_length=6)
    pairs: list[tuple[str, str]] = Field(default_factory=list, max_length=5)
    inspector: Optional[EvidenceInspectorLink] = None
    ban_zone_lines: list[str] = Field(default_factory=list, max_length=5)
    excess_chars: Optional[int] = Field(default=None, ge=0)
    world_fields: list[WorldFieldKey] = Field(default_factory=list, max_length=4)
    genre: Optional[str] = None
    missing_target: Optional[EvidenceMissingTarget] = None
    reason: Optional[EvidenceReason] = None

    def is_non_empty(self) -> bool:
        return any(
            (
                bool(self.chapters),
                bool(self.terms),
                bool(self.chapter_id),
                bool(self.names),
                bool(self.block_keys),
                bool(self.pairs),
                self.inspector is not None,
                bool(self.ban_zone_lines),
                self.excess_chars is not None,
                bool(self.world_fields),
                bool(self.genre),
                bool(self.missing_target),
                bool(self.reason),
            )
        )


#: 逐 code 的**必填证据字段**：非空只是第一道门，必须点名“要能核对的那几个字段”。
#: 设定类（setup.* / lexicon.rules_not_enabled）只要求定位符 missing_target。
REQUIRED_EVIDENCE_FIELDS: dict[str, tuple[str, ...]] = {
    "chapters.oversized": ("chapters",),
    "chapters.embedded_heading": ("chapters",),
    "chapters.import_noise": ("chapters",),
    "analysis.coverage_lagging": ("chapters",),
    "style.profile_stale": ("missing_target",),
    "lexicon.genre_hits": ("chapters", "terms"),
    "lexicon.style_warnings": ("chapters",),
    "lexicon.script_mixed": ("chapters",),
    "lexicon.rules_not_enabled": ("missing_target",),
    "characters.focus_missing": ("chapter_id", "chapter_number"),
    "characters.not_in_library": ("chapter_id", "names"),
    "characters.missing_traits": ("names",),
    "characters.ok": (),
    "prompt.duplicate_content": ("pairs", "block_keys", "inspector"),
    "prompt.source_not_injected": ("block_keys", "inspector"),
    "prompt.inspect_unavailable": ("reason", "chapter_id"),
    "ban_zone.over_limit": ("ban_zone_lines", "excess_chars"),
    "ban_zone.near_limit": ("ban_zone_lines",),
    "world_fields.truncated": ("world_fields", "excess_chars"),
    "world_rules.too_long": ("excess_chars",),
    "world.plot_log_detected": ("world_fields",),
    "relationships.symmetric_duplicates": ("names",),
    "world_facts.bloated": ("world_fields",),
    "setup.world_missing": ("missing_target",),
    "setup.ban_zone_missing": ("missing_target",),
    "setup.style_missing": ("missing_target",),
    "setup.style_is_preset": ("missing_target",),
    "setup.characters_missing": ("missing_target",),
    "setup.outline_missing": ("missing_target",),
}

QUICK_ITEM_CODES: frozenset[str] = frozenset(REQUIRED_EVIDENCE_FIELDS.keys())


def _missing_evidence_fields(item: "HealthCheckItem") -> list[str]:
    """返回该 code 缺失的必填证据字段（仅用于非 green 的 quick 条目）。"""
    evidence = item.evidence
    if evidence is None:
        return list(REQUIRED_EVIDENCE_FIELDS[item.code])
    return [
        field
        for field in REQUIRED_EVIDENCE_FIELDS[item.code]
        if getattr(evidence, field) in (None, "", [], 0)
    ]


class HealthCheckItem(BaseModel):
    """单条体检结论（灯色 + 结构化 code + 参数 + 可核对证据）。

    ``title`` / ``detail`` 仅允许 ``source == "deep_ai"`` 携带：那是模型按当前界面
    语言生成的文案，不是后端硬编码中文。``quick`` 来源必须留空，前端一律走
    ``healthCheck.items.<code>`` 的 i18n 查表（英文界面零 CJK 门禁）。

    可行动契约（issue #404 / #407）：``quick`` 的 red/yellow 必须携带逐 code 必填的
    非空 ``evidence`` 与 ``action_code`` + ``action_path``；``info`` 必须有证据（动作可选）。
    """

    code: str = Field(..., description="结构化结论码，前端据此查 healthCheck.items.*")
    severity: HealthSeverity
    params: dict[str, Any] = Field(default_factory=dict)
    evidence: Optional[HealthCheckEvidence] = None
    source: HealthSource = "quick"
    title: Optional[str] = Field(None, max_length=200)
    detail: Optional[str] = Field(None, max_length=500)
    action_code: Optional[str] = Field(
        None, description="可选动作码（healthCheck.actions.* 文案 + 跳转）"
    )
    action_path: Optional[str] = Field(
        None, description="可选跳转路径（路由，不是文案）"
    )
    cleanup_action: Optional[HealthCleanupAction] = Field(
        None, description="可选零 LLM 自愈动作码"
    )

    @model_validator(mode="after")
    def _enforce_actionability_contract(self) -> "HealthCheckItem":
        if self.source != "quick":
            if self.severity not in ("yellow", "red"):
                raise ValueError(
                    f"deep_ai 体检项仅允许 yellow/red，收到: {self.severity}"
                )
            return self
        if self.code not in QUICK_ITEM_CODES:
            raise ValueError(f"未注册的 quick 体检项 code: {self.code}")
        if self.title is not None or self.detail is not None:
            raise ValueError("quick 体检项禁止携带 title/detail 后端文案")
        if self.severity == "green":
            return self
        if self.evidence is None or not self.evidence.is_non_empty():
            raise ValueError(f"{self.code} ({self.severity}) 必须携带非空 evidence")
        missing = _missing_evidence_fields(self)
        if missing:
            raise ValueError(
                f"{self.code} ({self.severity}) 缺少必填证据字段: {', '.join(missing)}"
            )
        if self.severity in ("red", "yellow") and not (
            self.action_path and self.action_code
        ):
            raise ValueError(
                f"{self.code} ({self.severity}) 必须携带 action_code 与 action_path"
            )
        return self


class HealthCheckStats(BaseModel):
    """体检页顶部统计（全部为数字/布尔，不含文案）。"""

    written_chapters: int = 0
    total_chapters: int = 0
    analyzed_chapters: int = 0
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
    overall_status: OverallHealthStatus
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


class HealthCleanupRequest(BaseModel):
    action: HealthCleanupAction
    dry_run: bool = True


class HealthCleanupResponse(BaseModel):
    action: HealthCleanupAction
    dry_run: bool
    changed: bool
    before_count: int = Field(ge=0)
    after_count: int = Field(ge=0)
    removed_count: int = Field(ge=0)
    affected_resources: list[str] = Field(default_factory=list)
