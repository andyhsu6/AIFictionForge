// 词库管理（Lexicon）前端类型定义。
// 严格对齐 backend/app/schemas/lexicon.py 与 /api/{lexicons,lexicon-rules,projects} 实际返回结构。

// ==================== 基础枚举 ====================

export type LexiconSource = 'system' | 'upstream' | 'customized' | 'custom';

export type LexiconType = 'domain' | 'warning';

export type MatchMode = 'literal' | 'regex';

export type BanMode = 'hard_ban' | 'warning_only';

export type ScriptMode = 'zh-Hans' | 'zh-Hant' | 'off';

// ==================== 词库 ====================

export interface LexiconSummary {
  lexicon_key: string;
  lexicon_type: LexiconType;
  name: string;
  description: string;
  exemptions: string[];
  term_count: number;
  is_active: boolean;
  is_builtin: boolean;
  source: LexiconSource;
  referenced_by: string[];
  /** 列表接口也会返回该字段；内置快照词库为空字符串。 */
  content_hash?: string | null;
}

export interface LexiconDetail extends LexiconSummary {
  content_hash?: string | null;
}

export interface LexiconListResponse {
  items: LexiconSummary[];
  total: number;
}

export interface LexiconCreatePayload {
  /** 必须以 `custom:` 开头。 */
  lexicon_key: string;
  name: string;
  lexicon_type?: LexiconType;
  description?: string;
  exemptions?: string[];
}

export interface LexiconUpdatePayload {
  name?: string;
  description?: string;
  exemptions?: string[];
  is_active?: boolean;
}

// ==================== 词条 ====================

export interface LexiconTermItem {
  id: string;
  term: string;
  term_norm: string;
  match_mode: MatchMode;
  category: string;
  min_occurrences: number;
  note: string;
  exemptions: string[];
  enabled: boolean;
}

export interface LexiconTermCreatePayload {
  term: string;
  match_mode?: MatchMode;
  category?: string;
  min_occurrences?: number;
  note?: string;
  exemptions?: string[];
  enabled?: boolean;
}

export interface LexiconTermUpdatePayload {
  term?: string;
  match_mode?: MatchMode;
  category?: string;
  min_occurrences?: number;
  note?: string;
  exemptions?: string[];
  enabled?: boolean;
}

export interface LexiconTermsPageResponse {
  items: LexiconTermItem[];
  total: number;
  page: number;
  page_size: number;
  categories: string[];
}

export interface LexiconTermsBatchAddResponse {
  added_count: number;
  skipped_count: number;
  term_count: number;
}

// ==================== 导入与 AI 补全 ====================

export type ImportBucket = 'kept' | 'common_flagged' | 'duplicates' | 'filtered';

export interface ImportPreviewItem {
  term: string;
  category: string;
  status: string;
  reason: string;
}

export interface ImportPreviewResponse {
  import_token: string;
  source_name: string;
  target_lexicon_key: string | null;
  total_raw: number;
  counts: Record<string, number>;
  kept_preview: ImportPreviewItem[];
  common_flagged_preview: ImportPreviewItem[];
  expires_in_seconds: number;
}

export interface ImportPreviewPageResponse {
  import_token: string;
  bucket: string;
  items: ImportPreviewItem[];
  total: number;
  page: number;
  page_size: number;
}

export interface ImportCommitPayload {
  import_token: string;
  include_terms?: string[];
  exclude_terms?: string[];
}

export interface ImportCommitResponse {
  lexicon_key: string;
  added_count: number;
  skipped_count: number;
  term_count: number;
}

export interface EnrichNotesPayload {
  batch_size?: number;
  max_terms?: number;
}

export interface EnrichNotesResponse {
  lexicon_key: string;
  processed_count: number;
  updated_count: number;
  skipped_count: number;
  failed_batches: number;
}

// ==================== 上游热更新 ====================

export type UpstreamAssetStatus = 'up_to_date' | 'update_available' | 'new';

export interface UpstreamAssetDiffItem {
  asset_type: string;
  key: string;
  path: string;
  local_version: string | null;
  remote_version: string;
  local_sha256: string | null;
  remote_sha256: string;
  status: UpstreamAssetStatus;
  user_customized: boolean;
}

export interface UpstreamCheckSummary {
  total: number;
  up_to_date: number;
  update_available: number;
  new: number;
}

export interface UpstreamCheckResponse {
  source_url: string;
  schema_version: string;
  package_version: string;
  generated_at: string;
  items: UpstreamAssetDiffItem[];
  summary: UpstreamCheckSummary;
}

export interface UpstreamSyncUpdatedItem {
  asset_type: string;
  key: string;
  path: string;
  version: string;
  sha256: string;
}

export interface UpstreamSyncSkippedItem {
  asset_type: string;
  key: string;
  reason: string;
}

export interface UpstreamSyncFailedItem {
  asset_type: string;
  key: string;
  path: string;
  errors: string[];
}

export interface UpstreamSyncResponse {
  source_url: string;
  updated: UpstreamSyncUpdatedItem[];
  skipped: UpstreamSyncSkippedItem[];
  failed: UpstreamSyncFailedItem[];
  cache_invalidated: boolean;
}

// ==================== 禁词规则 ====================

export interface BanRefItem {
  lexicon_key: string;
  mode: BanMode;
}

export interface ScalePatternItem {
  term: string;
  category: string;
  note: string;
}

export interface ExtraTermItem {
  term: string;
  match_mode: MatchMode;
  category: string;
  min_occurrences: number;
  note: string;
  exemptions: string[];
  enabled: boolean;
}

export interface BanRuleSummary {
  rule_key: string;
  name: string;
  description: string;
  match_genres: string[];
  ban_refs: BanRefItem[];
  allow_refs: string[];
  is_active: boolean;
  is_builtin: boolean;
  source: LexiconSource;
  resolved_term_count: number;
}

export interface BanRuleDetail extends BanRuleSummary {
  extra_terms: ExtraTermItem[];
  scale_patterns: ScalePatternItem[];
  exemptions: string[];
  effective_ban_refs?: Record<string, BanMode>;
}

export interface BanRuleListResponse {
  items: BanRuleSummary[];
  total: number;
}

export interface BanRuleCreatePayload {
  /** 必须以 `custom:` 开头。 */
  rule_key: string;
  name: string;
  description?: string;
  match_genres?: string[];
  ban_refs?: BanRefItem[];
  allow_refs?: string[];
  extra_terms?: ExtraTermItem[];
  scale_patterns?: ScalePatternItem[];
  exemptions?: string[];
  is_active?: boolean;
}

export interface BanRuleUpdatePayload {
  name?: string;
  description?: string;
  match_genres?: string[];
  ban_refs?: BanRefItem[];
  allow_refs?: string[];
  extra_terms?: ExtraTermItem[];
  scale_patterns?: ScalePatternItem[];
  exemptions?: string[];
  is_active?: boolean;
}

export interface BanRuleTestPayload {
  text: string;
  rule_key?: string;
  genre?: string;
  script_mode?: ScriptMode;
  enable_style_warnings?: boolean;
  extra_terms?: ExtraTermItem[];
  scale_patterns?: ScalePatternItem[];
  exemptions?: string[];
  ban_refs?: BanRefItem[];
  allow_refs?: string[];
}

// ==================== 扫描 / 体检 ====================

export interface ScanMatchHit {
  term: string;
  matched_text: string;
  start: number;
  end: number;
  channel: string;
  category: string;
  note: string;
  sources: string[];
  match_mode: MatchMode;
  occurrences: number;
  snippet: string;
}

export interface ScanScriptHit {
  char: string;
  suggested: string;
  index: number;
  mode: string;
  context: string;
}

export interface ScanSummary {
  hard_hit_count: number;
  script_hit_count: number;
  warning_count: number;
  has_hard_issues: boolean;
}

export interface ChapterLexiconScanResponse {
  genre: string;
  script_mode: ScriptMode;
  applied_rules: string[];
  hard_hits: ScanMatchHit[];
  script_hits: ScanScriptHit[];
  warnings: ScanMatchHit[];
  summary: ScanSummary;
  chapter_id: string | null;
  chapter_number: number;
  title: string;
  word_count: number;
  effective_ban_refs: Record<string, BanMode>;
  allowed_lexicon_keys: string[];
  elapsed_ms: number;
}

export interface ProjectLexiconScanTopTerm {
  term: string;
  count: number;
  category: string;
  note: string;
  sources: string[];
  chapters: number[];
  chapter_count?: number;
}

export interface ProjectLexiconScanChapterItem {
  chapter_id: string | null;
  chapter_number: number;
  title: string;
  hard_hit_count: number;
  script_hit_count: number;
  warning_count: number;
  has_hard_issues: boolean;
  sample_hits: ScanMatchHit[];
}

export interface ProjectLexiconScanResponse {
  project_id: string;
  genre: string;
  script_mode: ScriptMode;
  applied_rules: string[];
  effective_ban_refs: Record<string, BanMode>;
  total_chapters: number;
  flagged_chapters: number;
  warning_chapters: number;
  total_hard_hits: number;
  total_script_hits: number;
  total_warnings: number;
  top_terms: ProjectLexiconScanTopTerm[];
  total_warning_terms?: number;
  warning_terms?: ProjectLexiconScanTopTerm[];
  chapters: ProjectLexiconScanChapterItem[];
  elapsed_ms: number;
}

// ==================== 项目级配置 ====================

export interface ProjectLexiconResolvedMeta {
  applied_rules: string[];
  effective_ban_refs: Record<string, BanMode>;
  allowed_lexicon_keys: string[];
  script_mode: ScriptMode;
  enable_style_warnings: boolean;
  hard_ban_term_count: number;
  warning_only_term_count: number;
}

export interface ProjectLexiconConfigResponse {
  project_id: string;
  genre: string;
  enabled_rule_keys: string[] | null;
  disabled_ban_refs: string[];
  extra_ban_refs: BanRefItem[];
  extra_forbidden_terms: ExtraTermItem[];
  exempt_terms: string[];
  script_mode: ScriptMode;
  enable_style_warnings: boolean;
  resolved: ProjectLexiconResolvedMeta;
}

export interface ProjectLexiconConfigUpdatePayload {
  enabled_rule_keys?: string[] | null;
  disabled_ban_refs?: string[];
  extra_ban_refs?: BanRefItem[];
  extra_forbidden_terms?: ExtraTermItem[];
  exempt_terms?: string[];
  script_mode?: ScriptMode;
  enable_style_warnings?: boolean;
}

export interface ProjectLexiconExemptResponse {
  project_id: string;
  term: string;
  added: boolean;
  exempt_terms: string[];
}

export interface ProjectLexiconBatchExemptResponse {
  project_id: string;
  added_count: number;
  skipped_count: number;
  exempt_terms: string[];
}
