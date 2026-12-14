"""词库（Lexicon）管理 Pydantic v2 Schema。

覆盖词库、词条、导入预览与提交、AI 补全、上游热更新、禁词规则与试测、
项目级配置等请求/响应模型；Task 7A（``/api/lexicons``）与 Task 7B
（禁词规则/项目配置路由）共用。
"""
from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, Field


# ==================== 词库 ====================


class LexiconSummary(BaseModel):
    """词库元信息（列表项，不含全量词条）。"""

    lexicon_key: str
    lexicon_type: str = "domain"
    name: str
    description: Optional[str] = ""
    exemptions: List[str] = Field(default_factory=list)
    term_count: int = 0
    is_active: bool = True
    is_builtin: bool = False
    source: Literal["custom", "customized", "upstream", "system"] = "system"
    referenced_by: List[str] = Field(default_factory=list)

    class Config:
        from_attributes = True


class LexiconDetail(LexiconSummary):
    """单个词库详情。"""

    content_hash: Optional[str] = None


class LexiconCreateRequest(BaseModel):
    """新建自建词库请求。"""

    lexicon_key: str = Field(..., max_length=100, description="必须以 custom: 开头")
    name: str = Field(..., min_length=1, max_length=200)
    lexicon_type: Literal["domain", "warning"] = "domain"
    description: Optional[str] = ""
    exemptions: List[str] = Field(default_factory=list)


class LexiconUpdateRequest(BaseModel):
    """更新词库元信息请求（字段为 None 表示不修改）。"""

    name: Optional[str] = Field(None, min_length=1, max_length=200)
    description: Optional[str] = None
    exemptions: Optional[List[str]] = None
    is_active: Optional[bool] = None


# ==================== 词条 ====================


class LexiconTermItem(BaseModel):
    """词条响应项。"""

    id: str
    term: str
    term_norm: str = ""
    match_mode: Literal["literal", "regex"] = "literal"
    category: str = ""
    min_occurrences: int = 1
    note: str = ""
    exemptions: List[str] = Field(default_factory=list)
    enabled: bool = True

    class Config:
        from_attributes = True


class LexiconTermCreateItem(BaseModel):
    """单条待添加词条。"""

    term: str = Field(..., min_length=1, max_length=64)
    match_mode: Literal["literal", "regex"] = "literal"
    category: str = ""
    min_occurrences: int = Field(1, ge=1)
    note: str = ""
    exemptions: List[str] = Field(default_factory=list)
    enabled: bool = True


class LexiconTermsBatchAddRequest(BaseModel):
    """批量/单条添加词条请求。"""

    terms: List[LexiconTermCreateItem] = Field(..., min_length=1)


class LexiconTermsBatchAddResponse(BaseModel):
    """批量/单条添加词条响应。"""

    added_count: int
    skipped_count: int
    term_count: int


class LexiconTermUpdateRequest(BaseModel):
    """编辑单条词条请求（字段为 None 表示不修改）。"""

    term: Optional[str] = Field(None, min_length=1, max_length=64)
    match_mode: Optional[Literal["literal", "regex"]] = None
    category: Optional[str] = None
    min_occurrences: Optional[int] = Field(None, ge=1)
    note: Optional[str] = None
    exemptions: Optional[List[str]] = None
    enabled: Optional[bool] = None


class LexiconTermsPageResponse(BaseModel):
    """词条分页检索响应。"""

    items: List[LexiconTermItem] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 50
    categories: List[str] = Field(default_factory=list)


# ==================== 导入与补全 ====================


class ImportPreviewItem(BaseModel):
    """导入预览中的单条词条。"""

    term: str
    category: str = ""
    status: str = "keep"
    reason: str = ""


class ImportPreviewResponse(BaseModel):
    """创建导入预览响应。"""

    import_token: str
    source_name: str
    target_lexicon_key: Optional[str] = None
    total_raw: int = 0
    counts: Dict[str, int] = Field(default_factory=dict)
    kept_preview: List[ImportPreviewItem] = Field(default_factory=list)
    common_flagged_preview: List[ImportPreviewItem] = Field(default_factory=list)
    expires_in_seconds: int = 0


class ImportPreviewPageResponse(BaseModel):
    """分桶分页检索导入预览响应。"""

    import_token: str
    bucket: str = "kept"
    items: List[ImportPreviewItem] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 50


class ImportCommitRequest(BaseModel):
    """导入预览提交请求。"""

    import_token: str
    include_terms: List[str] = Field(default_factory=list)
    exclude_terms: List[str] = Field(default_factory=list)


class ImportCommitResponse(BaseModel):
    """导入预览提交响应。"""

    lexicon_key: str
    added_count: int = 0
    skipped_count: int = 0
    term_count: int = 0


class EnrichNotesRequest(BaseModel):
    """AI 补全缺失备注请求。"""

    batch_size: int = Field(40, ge=1)
    max_terms: int = Field(200, ge=1)


class EnrichNotesResponse(BaseModel):
    """AI 补全缺失备注响应。"""

    lexicon_key: str
    processed_count: int = 0
    updated_count: int = 0
    skipped_count: int = 0
    failed_batches: int = 0


# ==================== 上游热更新 ====================


class UpstreamSyncRequest(BaseModel):
    """上游热更新请求。"""

    targets: Union[Literal["all"], List[str]] = "all"


# ==================== 禁词规则与试测 ====================


class BanRefItem(BaseModel):
    """禁词规则对词库的引用。"""

    lexicon_key: str
    mode: Literal["hard_ban", "warning_only"] = "hard_ban"


class ScalePatternItem(BaseModel):
    """尺度/夸张措辞模式。"""

    term: str = Field(..., min_length=1)
    category: str = ""
    note: str = ""


class ExtraTermItem(BaseModel):
    """规则内联额外禁词。"""

    term: str = Field(..., min_length=1, max_length=64)
    match_mode: Literal["literal", "regex"] = "literal"
    category: str = ""
    min_occurrences: int = Field(1, ge=1)
    note: str = ""
    exemptions: List[str] = Field(default_factory=list)
    enabled: bool = True


class BanRuleSummary(BaseModel):
    """禁词规则元信息（列表项）。"""

    rule_key: str
    name: str
    description: Optional[str] = ""
    match_genres: List[str] = Field(default_factory=list)
    ban_refs: List[BanRefItem] = Field(default_factory=list)
    allow_refs: List[str] = Field(default_factory=list)
    is_active: bool = True

    class Config:
        from_attributes = True


class BanRuleDetail(BanRuleSummary):
    """禁词规则详情。"""

    extra_terms: List[ExtraTermItem] = Field(default_factory=list)
    scale_patterns: List[ScalePatternItem] = Field(default_factory=list)
    exemptions: List[str] = Field(default_factory=list)


class BanRuleCreateRequest(BaseModel):
    """新建禁词规则请求。"""

    rule_key: str = Field(..., max_length=100, description="必须以 custom: 开头")
    name: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = ""
    match_genres: List[str] = Field(default_factory=list)
    ban_refs: List[BanRefItem] = Field(default_factory=list)
    allow_refs: List[str] = Field(default_factory=list)
    extra_terms: List[ExtraTermItem] = Field(default_factory=list)
    scale_patterns: List[ScalePatternItem] = Field(default_factory=list)
    exemptions: List[str] = Field(default_factory=list)
    is_active: bool = True


class BanRuleUpdateRequest(BaseModel):
    """更新禁词规则请求（字段为 None 表示不修改）。"""

    name: Optional[str] = Field(None, min_length=1, max_length=200)
    description: Optional[str] = None
    match_genres: Optional[List[str]] = None
    ban_refs: Optional[List[BanRefItem]] = None
    allow_refs: Optional[List[str]] = None
    extra_terms: Optional[List[ExtraTermItem]] = None
    scale_patterns: Optional[List[ScalePatternItem]] = None
    exemptions: Optional[List[str]] = None
    is_active: Optional[bool] = None


class BanRuleTestRequest(BaseModel):
    """禁词规则试测请求。"""

    text: str = Field(..., min_length=1)
    rule_key: Optional[str] = None
    genre: Optional[str] = None
    script_mode: Literal["zh-Hans", "zh-Hant", "off"] = "zh-Hans"
    enable_style_warnings: bool = True
    extra_terms: Optional[List[Any]] = None
    scale_patterns: Optional[List[Any]] = None
    exemptions: Optional[List[str]] = None
    ban_refs: Optional[List[Any]] = None
    allow_refs: Optional[List[str]] = None


# ==================== 项目配置与体检 ====================


class ProjectLexiconConfigUpdateRequest(BaseModel):
    """项目级词库配置更新请求。"""

    enabled_rule_keys: Optional[List[str]] = None
    disabled_ban_refs: List[str] = Field(default_factory=list)
    extra_ban_refs: List[Any] = Field(default_factory=list)
    extra_forbidden_terms: List[Any] = Field(default_factory=list)
    exempt_terms: List[str] = Field(default_factory=list)
    script_mode: Literal["zh-Hans", "zh-Hant", "off"] = "zh-Hans"
    enable_style_warnings: bool = True


class ProjectLexiconExemptRequest(BaseModel):
    """项目级豁免词请求。"""

    term: str = Field(..., min_length=1)


class ProjectLexiconBatchExemptRequest(BaseModel):
    """项目级批量豁免词请求。"""

    terms: List[str] = Field(..., min_length=1, max_length=200)


class ProjectLexiconBatchExemptResponse(BaseModel):
    """项目级批量豁免词响应。"""

    project_id: str
    added_count: int
    skipped_count: int
    exempt_terms: List[str] = Field(default_factory=list)
