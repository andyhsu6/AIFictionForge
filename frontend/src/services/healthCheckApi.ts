/**
 * 写作体检 / 白话调教 API 客户端。
 *
 * 契约（后端 `app/schemas/health_check.py`）：
 * - `quick` / `tuneApply` / `triggers` 零 LLM；
 * - `deep` / `tunePlan` 各 1 次 AI，失败返回 `ai.health_check_parse_failed`（502）。
 * - 所有条目只携带结构化 `code` + `params`；只有 `source === 'deep_ai'` 的条目
 *   才带模型生成的本地化 `title` / `detail`。
 */
import api from './api';

export type HealthSeverity = 'green' | 'yellow' | 'red' | 'info';
export type OverallHealthStatus = 'green' | 'yellow' | 'red';
export type HealthSource = 'quick' | 'deep_ai';
export type TuneTargetBucket =
  | 'lexicon_forbidden'
  | 'lexicon_exempt'
  | 'writing_ban_zone'
  | 'writing_rule'
  | 'writing_style';
export type OverlayScope = 'chapter_generation' | 'chapter_rewrite' | 'plot_analysis' | 'outline';

export interface EvidenceChapterRef {
  chapter_id: string;
  chapter_number: number;
  title: string;
  hit_count: number;
  char_count?: number | null;
  samples: string[];
}

export interface EvidenceTermChapterRef {
  chapter_id: string;
  chapter_number: number;
}

export interface EvidenceTermRef {
  term: string;
  count: number;
  chapters: EvidenceTermChapterRef[];
  more_chapters: number;
}

export type EvidenceMissingTarget =
  | 'lexicon_rules'
  | 'world_setting'
  | 'ban_zone'
  | 'writing_style'
  | 'characters'
  | 'outline'
  | 'custom_writing_style'
  | 'stale_style_profile';

export type WorldFieldKey =
  | 'world_time_period'
  | 'world_location'
  | 'world_atmosphere'
  | 'world_rules';

export type HealthCleanupAction = 'dedup_symmetric_relationships' | 'compact_world_facts';

export interface EvidenceInspectorLink {
  project_id: string;
  chapter_id: string;
  scene:
    | 'chapter_generation'
    | 'chapter_rewrite'
    | 'partial_continue'
    | 'plot_analysis'
    | 'outline_continue';
}

export interface HealthCheckEvidence {
  chapters: EvidenceChapterRef[];
  more_chapters: number;
  terms: EvidenceTermRef[];
  more_terms: number;
  chapter_id: string | null;
  chapter_number: number | null;
  names: string[];
  more_names: number;
  block_keys: string[];
  pairs: [string, string][];
  inspector: EvidenceInspectorLink | null;
  ban_zone_lines: string[];
  excess_chars: number | null;
  world_fields?: WorldFieldKey[];
  genre: string | null;
  missing_target: EvidenceMissingTarget | null;
  reason: 'inspector_error' | null;
}

export interface HealthCheckItem {
  code: string;
  severity: HealthSeverity;
  params: Record<string, unknown>;
  evidence?: HealthCheckEvidence | null;
  source: HealthSource;
  title?: string | null;
  detail?: string | null;
  action_code?: string | null;
  action_path?: string | null;
  cleanup_action?: HealthCleanupAction | null;
}

export interface HealthCheckStats {
  written_chapters: number;
  total_chapters: number;
  analyzed_chapters: number;
  ban_zone_used: number;
  ban_zone_limit: number;
  world_rules_chars: number;
  world_rules_limit: number;
  active_overlays: number;
  characters: number;
  has_outline: boolean;
  has_default_style: boolean;
  genre: string;
}

export interface QuickHealthCheckResponse {
  overall_status: OverallHealthStatus;
  mode: 'normal' | 'cold_start';
  items: HealthCheckItem[];
  stats: HealthCheckStats;
  notes: string[];
}

export interface DeepHealthCheckResponse {
  items: HealthCheckItem[];
  checked_scopes: string[];
  notes: string[];
}

export interface ExtraTermEntry {
  term: string;
  match_mode: 'literal' | 'regex';
  category: string;
  min_occurrences: number;
  note: string;
  exemptions: string[];
  enabled: boolean;
}

export interface TuningProposal {
  proposal_id: string;
  target_bucket: TuneTargetBucket;
  title: string;
  summary: string;
  payload: {
    entries?: ExtraTermEntry[] | string[];
    terms?: string[];
    scope?: OverlayScope;
    title?: string;
    content?: string;
    append_text?: string;
  };
  before_preview: string;
  after_preview: string;
  safety_note_code?: string | null;
  safety_note_params: Record<string, unknown>;
  downgraded_from?: TuneTargetBucket | null;
}

export interface TunePlanResponse {
  proposals: TuningProposal[];
  unmapped_note?: string | null;
}

export interface TuningApplyItem {
  target_bucket: TuneTargetBucket;
  payload: TuningProposal['payload'];
}

export interface TuningApplyResult {
  target_bucket: TuneTargetBucket;
  status: 'applied' | 'rejected' | 'skipped';
  code?: string | null;
  params: Record<string, unknown>;
}

export interface TuneApplyResponse {
  applied_count: number;
  results: TuningApplyResult[];
  affected_resources: string[];
}

export type HealthTriggerKey =
  | 'consecutive_rewrites'
  | 'post_import'
  | 'post_setup'
  | 'milestone_chapters';

export interface HealthTriggerItem {
  key: HealthTriggerKey;
  priority: number;
  fingerprint: string;
  params: Record<string, unknown>;
}

export interface HealthTriggersResponse {
  triggers: HealthTriggerItem[];
  written_chapters: number;
}

export interface HealthCleanupResponse {
  action: HealthCleanupAction;
  dry_run: boolean;
  changed: boolean;
  before_count: number;
  after_count: number;
  removed_count: number;
  affected_resources: string[];
}

const base = (projectId: string) => `/projects/${projectId}/health-check`;

export const HEALTH_CHECK_AI_TIMEOUT_MS = 300_000;

export function isRequestTimeoutError(error: unknown): boolean {
  const candidate = error as { code?: string; message?: unknown } | null | undefined;
  if (candidate?.code === 'ECONNABORTED') return true;
  return typeof candidate?.message === 'string' && /timeout/i.test(candidate.message);
}

// 注意：`services/api.ts` 的响应拦截器已经把 AxiosResponse 拆成 `response.data`，
// 因此这里**不能**再取一层 `.data`（否则拿到 undefined）。
export const healthCheckApi = {
  async quick(projectId: string): Promise<QuickHealthCheckResponse> {
    return api.post<QuickHealthCheckResponse>(`${base(projectId)}/quick`) as unknown as QuickHealthCheckResponse;
  },
  async deep(projectId: string, uiLanguage: 'zh' | 'en'): Promise<DeepHealthCheckResponse> {
    return api.post<DeepHealthCheckResponse>(
      `${base(projectId)}/deep`,
      { ui_language: uiLanguage },
      { timeout: HEALTH_CHECK_AI_TIMEOUT_MS },
    ) as unknown as DeepHealthCheckResponse;
  },
  async tunePlan(
    projectId: string,
    feedback: string,
    options?: { contextHint?: string; uiLanguage?: 'zh' | 'en' },
  ): Promise<TunePlanResponse> {
    return api.post<TunePlanResponse>(
      `${base(projectId)}/tune/plan`,
      {
        feedback,
        context_hint: options?.contextHint ?? null,
        ui_language: options?.uiLanguage ?? 'zh',
      },
      { timeout: HEALTH_CHECK_AI_TIMEOUT_MS },
    ) as unknown as TunePlanResponse;
  },
  async tuneApply(projectId: string, proposals: TuningApplyItem[]): Promise<TuneApplyResponse> {
    return api.post<TuneApplyResponse>(`${base(projectId)}/tune/apply`, {
      proposals,
    }) as unknown as TuneApplyResponse;
  },
  async triggers(projectId: string): Promise<HealthTriggersResponse> {
    return api.get<HealthTriggersResponse>(
      `${base(projectId)}/triggers`,
    ) as unknown as HealthTriggersResponse;
  },
  async cleanup(
    projectId: string,
    action: HealthCleanupAction,
    dryRun = true,
  ): Promise<HealthCleanupResponse> {
    return api.post<HealthCleanupResponse>(`${base(projectId)}/cleanup`, {
      action,
      dry_run: dryRun,
    }) as unknown as HealthCleanupResponse;
  },
};
