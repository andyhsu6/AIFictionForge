// 用户类型定义
import type { CachedGateState } from '../utils/contextWindowGate';

export interface User {
  user_id: string;
  username: string;
  display_name: string;
  avatar_url?: string;
  trust_level: number;
  is_admin: boolean;
  linuxdo_id: string;
  created_at: string;
  last_login: string;
}

export interface EmailLoginPayload {
  email: string;
  code: string;
}

export interface EmailRegisterPayload {
  email: string;
  code: string;
  password: string;
  display_name?: string;
}

export interface EmailSendCodePayload {
  email: string;
  scene: 'register' | 'login' | 'reset_password';
}

export interface EmailResetPasswordPayload {
  email: string;
  code: string;
  new_password: string;
}

export interface SystemSMTPSettings {
  id: string;
  user_id: string;
  smtp_provider: string;
  smtp_host?: string;
  smtp_port: number;
  smtp_username?: string;
  smtp_password?: string;
  smtp_use_tls: boolean;
  smtp_use_ssl: boolean;
  smtp_from_email?: string;
  smtp_from_name: string;
  email_auth_enabled: boolean;
  email_register_enabled: boolean;
  verification_code_ttl_minutes: number;
  verification_resend_interval_seconds: number;
  created_at: string;
  updated_at: string;
}

export interface SystemSMTPSettingsUpdate {
  smtp_provider?: string;
  smtp_host?: string;
  smtp_port?: number;
  smtp_username?: string;
  smtp_password?: string;
  smtp_use_tls?: boolean;
  smtp_use_ssl?: boolean;
  smtp_from_email?: string;
  smtp_from_name?: string;
  email_auth_enabled?: boolean;
  email_register_enabled?: boolean;
  verification_code_ttl_minutes?: number;
  verification_resend_interval_seconds?: number;
}

// 设置类型定义
export interface Settings {
  id: string;
  user_id: string;
  api_provider: string;
  api_key: string;
  api_base_url: string;
  llm_model: string;
  temperature: number;
  max_tokens: number;
  system_prompt?: string;
  disable_thinking?: boolean;
  cover_api_provider?: string;
  cover_api_key?: string;
  cover_api_base_url?: string;
  cover_image_model?: string;
  cover_enabled?: boolean;
  preferences?: string;
  /**
   * Issue #55 step 5: the context-window verdict already cached for this user's
   * configured (provider, base_url, model) triple. Read-only, computed by the server
   * from the preferences cache, `null` when that triple was never concluded.
   * Not a database column, so it must never be posted back.
   */
  context_window_gate?: CachedGateState | null;
  created_at: string;
  updated_at: string;
}

export interface SettingsUpdate {
  api_provider?: string;
  api_key?: string;
  api_base_url?: string;
  llm_model?: string;
  temperature?: number;
  max_tokens?: number;
  system_prompt?: string;
  disable_thinking?: boolean;
  cover_api_provider?: string;
  cover_api_key?: string;
  cover_api_base_url?: string;
  cover_image_model?: string;
  cover_enabled?: boolean;
  preferences?: string;
  /**
   * Issue #55 step 3: explicit window declaration (tokens) for models the probe
   * cannot decide. Only values at or above the floor are accepted, and a declaration
   * never overrides a measured below-floor model. Not a DB column — it lands in the
   * verdict cache.
   */
  context_window_tokens?: number;
}

// API预设相关类型定义
export interface APIKeyPresetConfig {
  api_provider: string;
  api_key: string;
  api_base_url?: string;
  llm_model: string;
  temperature: number;
  max_tokens: number;
  system_prompt?: string;
}

export interface APIKeyPreset {
  id: string;
  name: string;
  description?: string;
  is_active: boolean;
  created_at: string;
  config: APIKeyPresetConfig;
}

export interface PresetCreateRequest {
  name: string;
  description?: string;
  config: APIKeyPresetConfig;
}

export interface PresetUpdateRequest {
  name?: string;
  description?: string;
  config?: APIKeyPresetConfig;
}

export interface PresetListResponse {
  presets: APIKeyPreset[];
  total: number;
  active_preset_id?: string;
  chapter_analysis_preset_id?: string;
}

// 模型可用性探测（POST /settings/models/probe）
export interface ModelsProbeRequest {
  model: string;
  provider?: string;
  enable_mcp?: boolean;
}

export interface ModelsProbeResponse {
  ok: boolean;
  model: string;
  detail?: string | null;
  error_class?: 'http' | 'network' | 'other' | null;
}

// LinuxDO 授权 URL 响应
export interface AuthUrlResponse {
  auth_url: string;
  state: string;
}

// 项目类型定义
export interface Project {
  id: string;  // UUID字符串
  title: string;
  description?: string;
  theme?: string;
  genre?: string;
  target_words?: number;
  current_words: number;
  status: 'planning' | 'writing' | 'revising' | 'completed';
  wizard_status?: 'incomplete' | 'completed';
  wizard_step?: number;
  outline_mode: 'one-to-one' | 'one-to-many';  // 大纲章节模式
  world_time_period?: string;
  world_location?: string;
  world_atmosphere?: string;
  world_rules?: string;
  chapter_count?: number;
  narrative_perspective?: string;
  character_count?: number;
  cover_image_url?: string;
  cover_prompt?: string;
  cover_status?: 'none' | 'generating' | 'ready' | 'failed';
  cover_error?: string;
  cover_updated_at?: string;
  // issue #254 P1：本书原文语感锚点（项目级默认）
  style_anchor_enabled?: boolean;
  style_anchor_chars?: number;
  style_anchor_count?: number;
  created_at: string;
  updated_at: string;
}

export interface ProjectCreate {
  title: string;
  description?: string;
  theme?: string;
  genre?: string;
  target_words?: number;
  outline_mode?: 'one-to-one' | 'one-to-many';  // 大纲章节模式,默认one-to-many
  wizard_status?: 'incomplete' | 'completed';
  wizard_step?: number;
  world_time_period?: string;
  world_location?: string;
  world_atmosphere?: string;
  world_rules?: string;
}

export interface ProjectUpdate {
  title?: string;
  description?: string;
  theme?: string;
  genre?: string;
  target_words?: number;
  status?: 'planning' | 'writing' | 'revising' | 'completed';
  world_time_period?: string;
  world_location?: string;
  world_atmosphere?: string;
  world_rules?: string;
  chapter_count?: number;
  narrative_perspective?: string;
  character_count?: number;
  // issue #254 P1：本书原文语感锚点
  style_anchor_enabled?: boolean;
  style_anchor_chars?: number;
  style_anchor_count?: number;
  // current_words 由章节内容自动计算，不在此接口中
}

// 向导专用的项目更新接口，包含向导流程控制字段
export interface ProjectWizardUpdate extends ProjectUpdate {
  wizard_status?: 'incomplete' | 'completed';
  wizard_step?: number;
}

// 项目创建向导
export interface ProjectWizardRequest {
  title: string;
  theme: string;
  genre?: string;
  chapter_count: number;
  narrative_perspective: string;
  character_count?: number;
  target_words?: number;
  outline_mode?: 'one-to-one' | 'one-to-many';  // 大纲章节模式
  world_building?: {
    time_period: string;
    location: string;
    atmosphere: string;
    rules: string;
  };
}

export interface WorldBuildingResponse {
  project_id: string;
  time_period: string;
  location: string;
  atmosphere: string;
  rules: string;
}

// 大纲类型定义
export interface Outline {
  id: string;
  project_id: string;
  title: string;
  content: string;
  structure?: string;
  order_index: number;
  has_chapters?: boolean;
  // 分卷归属（NULL/未提供 = 未分卷）
  volume_id?: string | null;
  volume_title?: string | null;
  volume_number?: number | null;
  volume_order?: number | null;
  created_at: string;
  updated_at: string;
}

export interface OutlineCreate {
  project_id: string;
  title: string;
  content: string;
  structure?: string;
  order_index: number;
  volume_id?: string | null;
}

export interface OutlineUpdate {
  title?: string;
  content?: string;
  structure?: string;  // 支持修改structure字段
  volume_id?: string | null;  // 变更分卷归属（按项目 outline_mode 联动章节）
  // order_index 只能通过 reorder 接口批量调整
}

export interface AgentConversation {
  id: string;
  user_id: string;
  project_id: string;
  title: string;
  summary?: string;
  status: string;
  last_message_at: string;
  created_at: string;
  updated_at: string;
}

export interface AgentMessage {
  id: string;
  conversation_id: string;
  role: 'user' | 'assistant' | 'tool' | 'system';
  content: string;
  model?: string;
  prompt_tokens?: number;
  completion_tokens?: number;
  tool_calls?: string;
  tool_call_id?: string;
  created_at: string;
}

export interface AgentToolCall {
  id: string;
  conversation_id: string;
  message_id?: string;
  tool_name: string;
  arguments: Record<string, unknown>;
  risk_level: number;
  requires_confirmation: boolean;
  status: string;
  preview?: {
    entity_type: string;
    entity_id: string;
    label: string;
    changes: Record<string, { before: unknown; after: unknown }>;
    resources: string[];
  };
  result?: Record<string, unknown>;
  error_message?: string;
  created_at: string;
}

/**
 * PR-1：`start_project_task` 启动的后台任务类型。
 *
 * BackgroundTask / BatchGenerationTask / AnalysisTask 的主键无跨表唯一性，
 * `entity_id` 必须配 `task_type` 才能反查到表（消费点在 PR-3 与 PR-2b 轮询）。
 * 值域 = 后端 `app/services/task_resources.py` 的 `AGENT_TASK_ACTION_TYPES` 的 value 集合。
 * 两侧契约：前端 `src/types/agent-task-type.test.ts` 钉"联合类型存在且无重复"，
 * 后端 `test_agent_task_types_all_resolve_to_a_known_resource_mapping` 钉"值域自洽"；
 * 后端 pytest 不读前端文件（纯后端环境只装 backend/）⇒ 改后端映射时人工同步这里。
 */
export type AgentTaskType =
  | 'outline_new'
  | 'outline_expand'
  | 'outline_batch_expand'
  | 'chapter_generate'
  | 'chapter_batch'
  | 'chapter_analysis'
  | 'chapter_regenerate'
  | 'chapter_partial_regenerate'
  | 'character_generate'
  | 'organization_generate'
  | 'career_generate';

export interface AgentExecutionStep {
  id: string;
  conversation_id: string;
  user_message_id?: string;
  assistant_message_id?: string;
  tool_call_id?: string;
  sequence: number;
  step_type: 'thought' | 'tool' | 'skill' | string;
  category: 'analysis' | 'project' | 'mcp' | 'skill' | string;
  title: string;
  content?: string;
  status: 'running' | 'completed' | 'failed' | 'cancelled' | 'rejected' | 'waiting_confirmation' | string;
  detail?: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface AgentPlanStep {
  id: string;
  tool: string;
  action: string | null;
  arguments: Record<string, unknown>;
  note?: string;
}

export interface AgentPlanPayload {
  objective: string;
  steps: AgentPlanStep[];
}

export interface AgentPlanApproveResult {
  tool_call_id: string;
  plan_task_id: string;
  status: string;
  steps_total: number;
}

export interface AgentConversationDetail extends AgentConversation {
  messages: AgentMessage[];
  tool_calls: AgentToolCall[];
  execution_steps: AgentExecutionStep[];
}

export interface AgentToolDecision {
  success: boolean;
  message: string;
  tool_call: AgentToolCall;
  resources: string[];
}

export type OutlineImportMode = 'append' | 'merge';

export interface OutlineImportPreview {
  valid: boolean;
  version: string;
  source_type: 'outlines' | 'project' | 'unknown';
  source_project?: {
    title: string;
    outline_mode: 'one-to-one' | 'one-to-many';
  } | null;
  target_outline_mode?: 'one-to-one' | 'one-to-many' | null;
  mode: OutlineImportMode;
  statistics: {
    total: number;
    will_create: number;
    will_update: number;
    will_create_chapters: number;
  };
  errors: string[];
  warnings: string[];
}

export interface OutlineImportResult {
  success: boolean;
  message: string;
  mode: OutlineImportMode;
  imported: number;
  updated: number;
  created_chapters: number;
  details: Array<{
    source_order_index: number;
    target_order_index: number;
    title: string;
    action: 'created' | 'updated';
  }>;
  warnings: string[];
}

// 角色类型定义
export interface CharacterProfileFact {
  field: 'personality' | 'background' | 'appearance' | 'preferences';
  claim: string;
  quote: string | null;
  chapter_number: number | null;
  inferred: boolean;
}

export interface Character {
  id: string;
  project_id: string;
  name: string;
  age?: string;
  gender?: string;
  is_organization: boolean;
  role_type?: string;
  personality?: string;
  background?: string;
  appearance?: string;
  preferences?: string;
  profile_facts?: CharacterProfileFact[];
  profile_facts_updated_at?: string | null;
  relationships?: string;
  organization_type?: string;
  organization_purpose?: string;
  organization_members?: string;
  traits?: string;
  avatar_url?: string;
  // 组织扩展字段（从Organization表关联）
  power_level?: number;
  location?: string;
  motto?: string;
  color?: string;
  // 角色/组织状态
  status?: string;
  status_changed_chapter?: number | null;
  status_override_through_chapter?: number | null;
  current_state?: string;
  state_updated_chapter?: number | null;
  // 职业相关字段
  main_career_id?: string;
  main_career_stage?: number;
  sub_careers?: Array<{
    career_id: string;
    stage: number;
  }>;
  created_at: string;
  updated_at: string;
}

export interface CharacterUpdate {
  name?: string;
  age?: string;
  gender?: string;
  is_organization?: boolean;
  role_type?: string;
  personality?: string;
  background?: string;
  appearance?: string;
  preferences?: string;
  organization_type?: string;
  organization_purpose?: string;
  organization_members?: string;
  traits?: string;
  // 组织扩展字段
  power_level?: number;
  location?: string;
  motto?: string;
  color?: string;
}

export interface CharacterStatusOverrideRequest {
  status: string;
  reason: string;
  through_chapter?: number;
}

export interface CharacterStatusCalibrationResponse {
  character: Character;
  previous_status: string;
  previous_changed_chapter?: number | null;
  status: string;
  status_changed_chapter?: number | null;
  status_override_through_chapter?: number | null;
  restored_relationships: number;
  restored_members: number;
  changed: boolean;
}

// 展开规划数据结构
export interface ExpansionPlanData {
  key_events: string[];
  character_focus: string[];
  emotional_tone: string;
  narrative_goal: string;
  conflict_type: string;
  estimated_words: number;
  scenes?: Array<{
    location: string;
    characters: string[];
    purpose: string;
  }> | null;
}

// 章节类型定义
export interface Chapter {
  id: string;
  project_id: string;
  title: string;
  content?: string;
  summary?: string;
  chapter_number: number;
  word_count: number;
  status: 'draft' | 'writing' | 'completed';
  expansion_plan?: string; // JSON字符串，解析后为ExpansionPlanData
  outline_id?: string; // 关联的大纲ID
  sub_index?: number; // 大纲下的子章节序号
  outline_title?: string; // 大纲标题（从后端联表查询获得）
  outline_order?: number; // 大纲排序序号（从后端联表查询获得）
  // 分卷归属（NULL/未提供 = 未分卷）
  volume_id?: string | null;
  volume_title?: string | null;
  volume_number?: number | null;
  volume_order?: number | null;
  created_at: string;
  updated_at: string;
}

export interface ChapterCreate {
  project_id: string;
  title: string;
  chapter_number: number;
  content?: string;
  summary?: string;
  status?: 'draft' | 'writing' | 'completed';
}

export interface ChapterUpdate {
  title?: string;
  content?: string;
  // chapter_number 不允许修改，由大纲顺序决定
  summary?: string;
  // word_count 自动计算，不允许手动修改
  status?: 'draft' | 'writing' | 'completed';
}

// 章节生成请求类型
export interface ChapterGenerateRequest {
  style_id?: number;
  target_word_count?: number;
  enable_contract_l2?: boolean;
}

// 门禁（Gate）补丁目标：后端 GateReport.patch_targets 的单项结构
export interface GatePatchTarget {
  paragraph_index: number;
  source: 'lexicon' | 'script' | 'repetition' | 'cliche_quota' | 'contract_l2' | string;
  severity: 'high' | 'medium' | string;
  reason: string;
  fix_hint: string;
  matched_text?: string;
  source_chapters?: number[];
}

// 门禁自愈摘要：后端 GateReport.self_heal 结构
export interface GateSelfHealSummary {
  attempted: boolean;
  patched_blocks: number;
  patched_paragraphs: number[];
  rolled_back: boolean;
  rollback_reason?: string | null;
  before_high_hits: number;
  after_high_hits: number;
  l2_reverified?: boolean | null;
}

// 门禁报告：SSE `gate_result` 事件顶层结构
export interface GateReport {
  available: boolean;
  passed: boolean;
  level: string;
  hard_hit_count: number;
  script_hit_count: number;
  cliche_alert_count: number;
  repetition_hit_count: number;
  contract_l2_hit_count?: number;
  patch_targets: GatePatchTarget[];
  elapsed_ms: number;
  error?: string | null;
  self_heal?: GateSelfHealSummary;
}

// 章节生成检查响应
export interface ChapterCanGenerateResponse {
  can_generate: boolean;
  reason: string;
  previous_chapters: {
    id: string;
    chapter_number: number;
    title: string;
    has_content: boolean;
    word_count: number;
  }[];
  chapter_number: number;
}

// AI生成请求类型
export interface GenerateOutlineRequest {
  project_id: string;
  genre?: string;
  theme: string;
  chapter_count: number;
  narrative_perspective: string;
  world_context?: Record<string, unknown>;
  characters_context?: Character[];
  target_words?: number;
  requirements?: string;
  provider?: string;
  model?: string;
  // 续写功能新增字段
  mode?: 'auto' | 'new' | 'continue';
  story_direction?: string;
  plot_stage?: 'development' | 'climax' | 'ending';
  keep_existing?: boolean;
}

// 大纲重排序请求类型
export interface OutlineReorderItem {
  id: string;
  order_index: number;
}

export interface OutlineReorderRequest {
  orders: OutlineReorderItem[];
}

// 大纲展开相关类型定义
export interface ChapterPlanItem {
  sub_index: number;
  title: string;
  plot_summary: string;
  key_events: string[];
  character_focus: string[];
  emotional_tone: string;
  narrative_goal: string;
  conflict_type: string;
  estimated_words: number;
  scenes?: Array<{
    location: string;
    characters: string[];
    purpose: string;
  }>;
}

export interface OutlineExpansionRequest {
  target_chapter_count: number;
  expansion_strategy?: 'balanced' | 'climax' | 'detail';
  auto_create_chapters?: boolean;
  provider?: string;
  model?: string;
}

export interface OutlineExpansionResponse {
  outline_id: string;
  outline_title: string;
  target_chapter_count: number;
  actual_chapter_count: number;
  expansion_strategy: string;
  chapter_plans: ChapterPlanItem[];
  created_chapters?: Array<{
    id: string;
    chapter_number: number;
    title: string;
    summary: string;
    outline_id: string;
    sub_index: number;
    status: string;
  }> | null;
}

export interface BatchOutlineExpansionRequest {
  project_id: string;
  outline_ids?: string[];
  chapters_per_outline: number;
  expansion_strategy?: 'balanced' | 'climax' | 'detail';
  auto_create_chapters?: boolean;
  provider?: string;
  model?: string;
}

export interface BatchOutlineExpansionResponse {
  project_id: string;
  total_outlines_expanded: number;
  total_chapters_created: number;
  expansion_results: OutlineExpansionResponse[];
  skipped_outlines?: Array<{
    outline_id: string;
    outline_title: string;
    reason: string;
  }>;
}

export interface GenerateCharacterRequest {
  project_id: string;
  name?: string;
  role_type?: string;
  background?: string;
  requirements?: string;
  provider?: string;
  model?: string;
}

export interface PolishTextRequest {
  text: string;
  style?: string;
}

// 向导API响应类型
export interface GenerateCharactersResponse {
  characters: Character[];
}

export interface GenerateOutlineResponse {
  outlines: Outline[];
}

// API响应类型
export interface ApiResponse<T> {
  data: T;
  message?: string;
}

// 写作风格类型定义
export interface WritingStyle {
  id: number;
  user_id: string | null;  // NULL 表示全局预设风格
  name: string;
  style_type: 'preset' | 'custom' | 'profile' | 'profile_edited';
  preset_id?: string;
  description?: string;
  prompt_content: string;
  is_default: boolean;
  order_index: number;
  // issue #254 P1：结构化文笔画像（JSON 字符串，仅 profile / profile_edited 有值）
  profile_json?: string | null;
  profile_version?: number | null;
  created_at: string;
  updated_at: string;
}

export interface WritingStyleCreate {
  name: string;
  style_type?: 'preset' | 'custom' | 'profile' | 'profile_edited';
  preset_id?: string;
  description?: string;
  prompt_content: string;
}

export interface WritingStyleUpdate {
  name?: string;
  description?: string;
  prompt_content?: string;
  order_index?: number;
}

// issue #254 P1：重新抽取本书文笔画像（dry_run 预览 diff / 正式应用）
export interface StyleProfileRange {
  chapter: number;
  start: number;
  end: number;
}

export interface StyleProfileApplyPayload {
  new_prompt_content: string;
  new_profile: Record<string, unknown>;
  description?: string;
  confidence?: number | null;
  degraded?: boolean;
  profile_version?: number | null;
  ranges?: StyleProfileRange[] | null;
}

export interface StyleProfileReextractRequest {
  dry_run?: boolean;
  overwrite_edited?: boolean;
  set_default?: boolean;
  apply_profile?: StyleProfileApplyPayload;
}

export interface StyleProfileReextractResult {
  skipped?: boolean;
  changed?: boolean;
  updated?: boolean;
  style_id?: number | null;
  kept_reason?: 'user_edited' | 'degraded_fallback' | null;
  old_prompt_content?: string | null;
  new_prompt_content?: string;
  old_profile?: Record<string, unknown> | null;
  new_profile?: Record<string, unknown>;
  description?: string;
  confidence?: number | null;
  degraded?: boolean;
  profile_version?: number | null;
  ranges?: StyleProfileRange[] | null;
}

// 分卷画像（计划 §13-3）：每卷一幅画像，卷序号从 1 开始按提交顺序排列
export interface VolumeRange {
  start_chapter: number;
  end_chapter: number;
}

export interface VolumeProfileInfo {
  index: number;
  start_chapter: number;
  end_chapter: number;
  style_id: number;
  confidence?: number | null;
  updated_at?: string | null;
}

export interface VolumeProfileListResponse {
  volumes: VolumeProfileInfo[];
  total: number;
}

export interface VolumeProfileGenerateRequest {
  volumes: VolumeRange[];
  overwrite_edited?: boolean;
  dry_run?: boolean;
}

export interface VolumeProfileGenerateItem {
  index: number;
  start_chapter: number;
  end_chapter: number;
  confidence?: number | null;
  degraded?: boolean;
  skipped?: boolean;
  skip_reason?: 'insufficient_sample' | 'user_edited' | null;
  style_id?: number | null;
}

export interface VolumeProfileGenerateResult {
  volumes: VolumeProfileGenerateItem[];
  total: number;
  dry_run: boolean;
  anchors_reused: boolean;
  /** 本次是否补生成了全书画像 */
  full_profile_created?: boolean;
  /** 全书画像补生成失败（分卷画像仍照常生成） */
  full_profile_error?: boolean;
  /** 全书样本不足，未补生成全书画像 */
  full_profile_skipped?: boolean;
  /** 全书画像使用本地统计降级结果（未设为默认） */
  full_profile_degraded?: boolean;
  /** 全书画像已生成，但保留用户手动选择的默认风格 */
  full_profile_default_kept?: boolean;
  /** dry_run 预览：项目当前还没有全书画像 */
  needs_full_profile?: boolean;
}

// issue #254 P2：生成后文笔画像一致性自检（后端可选返回，缺省不影响生成流程）
export interface StyleCheckAlert {
  metric: string;
  expected: number;
  actual: number;
  deviation: number;
  level: 'warning';
}

export interface StyleCheckResult {
  available: boolean;
  metrics?: Record<string, number | Record<string, number>>;
  alerts?: StyleCheckAlert[];
  score?: number;
  ok?: boolean;
  compared_metrics?: number;
}

export interface PresetStyle {
  id: string;
  name: string;
  description: string;
  prompt_content: string;
}

export interface WritingStyleListResponse {
  styles: WritingStyle[];
  total: number;
}

export interface PaginationResponse<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

// 向导表单数据类型
export interface WizardBasicInfo {
  title: string;
  description: string;
  theme: string;
  genre: string | string[];
  chapter_count: number;
  narrative_perspective: string;
  character_count?: number;
  target_words?: number;
  outline_mode?: 'one-to-one' | 'one-to-many';  // 大纲章节模式
}

// API 错误响应类型
export interface ApiError {
  response?: {
    data?: {
      detail?: string;
    };
  };
  message?: string;
}

// 章节分析任务相关类型
export interface AnalysisTask {
  has_task: boolean;
  task_id: string | null;
  chapter_id: string;
  status: 'pending' | 'running' | 'completed' | 'failed' | 'none';
  progress: number;
  error_message?: string | null;
  auto_recovered?: boolean;
  created_at?: string | null;
  started_at?: string | null;
  completed_at?: string | null;
}

export interface BatchAnalysisStatusResponse {
  project_id: string;
  total: number;
  items: Record<string, AnalysisTask>;
}

export interface BatchAnalyzeUnanalyzedRequest {
  chapter_ids?: string[];
}

export interface BatchAnalyzeUnanalyzedResponse {
  project_id: string;
  total_candidates: number;
  total_started: number;
  total_skipped_no_content: number;
  total_skipped_running: number;
  total_already_completed: number;
  started_tasks: Record<string, AnalysisTask>;
}

// 分析结果 - 钩子
export interface AnalysisHook {
  type: string;
  content: string;
  strength: number;
  position: string;
}

// 分析结果 - 伏笔
export interface AnalysisForeshadow {
  content: string;
  type: 'planted' | 'resolved';
  strength: number;
  subtlety: number;
  reference_chapter?: number;
}

// 分析结果 - 冲突
export interface AnalysisConflict {
  types: string[];
  parties: string[];
  level: number;
  description: string;
  resolution_progress: number;
}

// 分析结果 - 情感曲线
export interface AnalysisEmotionalArc {
  primary_emotion: string;
  intensity: number;
  curve: string;
  secondary_emotions: string[];
}

// 分析结果 - 角色状态
export interface AnalysisCharacterState {
  character_name: string;
  state_before: string;
  state_after: string;
  psychological_change: string;
  key_event: string;
  relationship_changes: Record<string, string>;
}

// 分析结果 - 情节点
export interface AnalysisPlotPoint {
  content: string;
  type: 'revelation' | 'conflict' | 'resolution' | 'transition';
  importance: number;
  impact: string;
}

// 分析结果 - 场景
export interface AnalysisScene {
  location: string;
  atmosphere: string;
  duration: string;
}

// 分析结果 - 评分
export interface AnalysisScores {
  pacing: number;
  engagement: number;
  coherence: number;
  overall: number;
}

// 完整分析数据 - 匹配后端PlotAnalysis模型
export interface AnalysisData {
  id: string;
  chapter_id: string;
  plot_stage: string;
  conflict_level: number;
  conflict_types: string[];
  emotional_tone: string;
  emotional_intensity: number;
  hooks: AnalysisHook[];
  hooks_count: number;
  foreshadows: AnalysisForeshadow[];
  foreshadows_planted: number;
  foreshadows_resolved: number;
  plot_points: AnalysisPlotPoint[];
  plot_points_count: number;
  character_states: AnalysisCharacterState[];
  scenes?: AnalysisScene[];
  pacing: string;
  overall_quality_score: number;
  pacing_score: number;
  engagement_score: number;
  coherence_score: number;
  analysis_report: string;
  suggestions: string[];
  dialogue_ratio: number;
  description_ratio: number;
  created_at: string;
}

// 记忆片段
export interface StoryMemory {
  id: string;
  type: 'hook' | 'foreshadow' | 'plot_point' | 'character_event';
  title: string;
  content: string;
  importance: number;
  tags: string[];
  is_foreshadow: 0 | 1 | 2; // 0=普通, 1=已埋下, 2=已回收
}

export interface EntityChangesSummaryItem {
  updated_count?: number;
  state_updated_count?: number;
  relationship_created_count?: number;
  relationship_updated_count?: number;
  org_updated_count?: number;
  changes: string[];
}

// 章节分析结果响应 - 匹配后端API返回
export interface ChapterAnalysisResponse {
  chapter_id: string;
  analysis: AnalysisData;  // 注意：后端返回的是analysis而不是analysis_data
  memories: StoryMemory[];
  created_at: string;
  entity_changes?: {
    careers: EntityChangesSummaryItem;
    character_states: EntityChangesSummaryItem;
    organization_states: EntityChangesSummaryItem;
  };
}

// 手动触发分析响应
export interface TriggerAnalysisResponse {
  task_id: string;
  chapter_id: string;
  status: string;
  message: string;
}

// MCP 插件类型定义 - 优化后只包含必要字段
export interface MCPPlugin {
  id: string;
  plugin_name: string;
  display_name: string;
  description?: string;
  plugin_type: 'http' | 'stdio' | 'streamable_http' | 'sse';
  category: string;

  // HTTP类型字段
  server_url?: string;
  headers?: Record<string, string>;

  // Stdio类型字段
  command?: string;
  args?: string[];
  env?: Record<string, string>;

  // 状态字段
  enabled: boolean;
  status: 'active' | 'inactive' | 'error';
  last_error?: string;
  last_test_at?: string;

  // 时间戳
  created_at: string;
}

export interface MCPPluginCreate {
  plugin_name: string;
  display_name?: string;
  description?: string;
  server_type: 'http' | 'stdio' | 'streamable_http' | 'sse';
  server_url?: string;
  command?: string;
  args?: string[];
  env?: Record<string, string>;
  headers?: Record<string, string>;
  enabled?: boolean;
}

export interface MCPPluginUpdate {
  display_name?: string;
  description?: string;
  server_url?: string;
  command?: string;
  args?: string[];
  env?: Record<string, string>;
  headers?: Record<string, string>;
  enabled?: boolean;
}

export interface MCPTool {
  name: string;
  description?: string;
  inputSchema?: Record<string, unknown>;
}

export interface MCPTestResult {
  success: boolean;
  message: string;
  tools?: MCPTool[];
  tools_count?: number;
  response_time_ms?: number;
  error?: string;
  error_type?: string;
  suggestions?: string[];
}

export interface MCPToolCallRequest {
  plugin_id: string;
  tool_name: string;
  arguments: Record<string, unknown>;
}

export interface MCPToolCallResponse {
  success: boolean;
  result?: unknown;
  error?: string;
}

// 伏笔管理类型定义
export type ForeshadowStatus = 'pending' | 'planted' | 'resolved' | 'partially_resolved' | 'abandoned';
export type ForeshadowSourceType = 'analysis' | 'manual';
export type ForeshadowCategory = 'identity' | 'mystery' | 'item' | 'relationship' | 'event' | 'ability' | 'prophecy';

export interface Foreshadow {
  id: string;
  project_id: string;
  title: string;
  content: string;
  hint_text?: string;
  resolution_text?: string;
  source_type?: ForeshadowSourceType;
  source_memory_id?: string;
  source_analysis_id?: string;
  plant_chapter_id?: string;
  plant_chapter_number?: number;
  target_resolve_chapter_id?: string;
  target_resolve_chapter_number?: number;
  actual_resolve_chapter_id?: string;
  actual_resolve_chapter_number?: number;
  status: ForeshadowStatus;
  is_long_term: boolean;
  importance: number;
  strength: number;
  subtlety: number;
  urgency: number;
  related_characters?: string[];
  related_foreshadow_ids?: string[];
  tags?: string[];
  category?: ForeshadowCategory;
  notes?: string;
  resolution_notes?: string;
  auto_remind: boolean;
  remind_before_chapters: number;
  include_in_context: boolean;
  created_at?: string;
  updated_at?: string;
  planted_at?: string;
  resolved_at?: string;
}

export interface ForeshadowCreate {
  project_id: string;
  title: string;
  content: string;
  hint_text?: string;
  resolution_text?: string;
  plant_chapter_number?: number;
  target_resolve_chapter_number?: number;
  is_long_term?: boolean;
  importance?: number;
  strength?: number;
  subtlety?: number;
  related_characters?: string[];
  tags?: string[];
  category?: ForeshadowCategory;
  notes?: string;
  resolution_notes?: string;
  auto_remind?: boolean;
  remind_before_chapters?: number;
  include_in_context?: boolean;
}

export interface ForeshadowUpdate {
  title?: string;
  content?: string;
  hint_text?: string;
  resolution_text?: string;
  plant_chapter_number?: number;
  target_resolve_chapter_number?: number;
  status?: ForeshadowStatus;
  is_long_term?: boolean;
  importance?: number;
  strength?: number;
  subtlety?: number;
  urgency?: number;
  related_characters?: string[];
  related_foreshadow_ids?: string[];
  tags?: string[];
  category?: ForeshadowCategory;
  notes?: string;
  resolution_notes?: string;
  auto_remind?: boolean;
  remind_before_chapters?: number;
  include_in_context?: boolean;
}

export interface ForeshadowStats {
  total: number;
  pending: number;
  planted: number;
  resolved: number;
  partially_resolved: number;
  abandoned: number;
  long_term_count: number;
  overdue_count: number;
}

export interface ForeshadowListResponse {
  total: number;
  items: Foreshadow[];
  stats?: ForeshadowStats;
}

export interface PlantForeshadowRequest {
  chapter_id: string;
  chapter_number: number;
  hint_text?: string;
}

export interface ResolveForeshadowRequest {
  chapter_id: string;
  chapter_number: number;
  resolution_text?: string;
  is_partial?: boolean;
}

export interface SyncFromAnalysisRequest {
  chapter_ids?: string[];
  overwrite_existing?: boolean;
  auto_set_planted?: boolean;
}

export interface SyncFromAnalysisResponse {
  synced_count: number;
  skipped_count: number;
  new_foreshadows: Foreshadow[];
  skipped_reasons: Array<{ source_memory_id: string; reason: string }>;
}

export interface ForeshadowContextResponse {
  chapter_number: number;
  context_text: string;
  pending_plant: Foreshadow[];
  pending_resolve: Foreshadow[];
  overdue: Foreshadow[];
  recently_planted: Foreshadow[];
}

// ==================== 拆书导入类型定义 ====================

export type BookImportTaskStatus = 'pending' | 'running' | 'completed' | 'failed' | 'cancelled';
export type BookImportWarningLevel = 'info' | 'warning' | 'error';
export type BookImportExtractMode = 'tail' | 'full';

export interface BookImportWarning {
  code: string;
  message: string;
  level: BookImportWarningLevel;
  /** 告警结构化参数（配合 code 供前端按 errors ns 模板化翻译）；缺省 = 无参旧告警 */
  params?: Record<string, unknown> | null;
}

export interface BookImportProjectSuggestion {
  title: string;
  description?: string;
  theme?: string;
  genre?: string;
  narrative_perspective: string;
  target_words: number;
}

export interface BookImportChapter {
  title: string;
  content: string;
  summary?: string;
  chapter_number: number;
  outline_title?: string;
}

export interface BookImportOutline {
  title: string;
  content?: string;
  order_index: number;
  structure?: Record<string, unknown>;
}

export interface BookImportTask {
  task_id: string;
  status: BookImportTaskStatus;
  progress: number;
  message?: string;
  error?: string;
  /** i18n 结构化状态码（issue #27）：null/缺省 = 旧行，message 原样展示（last-state 语义） */
  status_code?: string | null;
  status_params?: Record<string, unknown> | null;
  /** 任务错误结构化码/参数（issue #33）：有码时前端本地化，无码回退原始诊断 */
  error_code?: string | null;
  error_params?: Record<string, unknown> | null;
  /** 已落库但失败的生成步骤（issue #155）：页面恢复后据此继续展示重试入口 */
  failed_steps?: BookImportStepFailure[];
  /** 被上游内容审核拦截的章节（issue #168）：页面恢复后继续明示跳过范围 */
  skipped_chapters?: BookImportSkippedChapter[];
  created_at: string;
  updated_at: string;
}

export interface BookImportPreview {
  task_id: string;
  project_suggestion: BookImportProjectSuggestion;
  chapters: BookImportChapter[];
  outlines: BookImportOutline[];
  warnings: BookImportWarning[];
}

export type BookImportCareerSystemMode = 'auto' | 'skip' | 'force';

export interface BookImportApplyPayload {
  project_suggestion: BookImportProjectSuggestion;
  chapters: BookImportChapter[];
  outlines: BookImportOutline[];
  import_mode?: 'append' | 'overwrite';
  /** 仅覆盖模式下生效：显式覆盖用户已编辑的文笔画像（默认保护） */
  overwrite_style_profile?: boolean;
  /** 职业体系生成模式：auto（按题材/原文自动判断）| skip（跳过）| force（强制生成） */
  career_system_mode?: BookImportCareerSystemMode;
}

export interface BookImportCreateTaskPayload {
  file: File;
  extract_mode?: BookImportExtractMode;
  tail_chapter_count?: number;
}

export interface BookImportResult {
  success: boolean;
  project_id: string;
  statistics: {
    chapters: number;
    outlines: number;
    generated_careers?: number;
    generated_entities?: number;
    generated_world_building?: number;
  };
  warnings: BookImportWarning[];
  /** 被上游内容审核拦截、未参与生成的章节（issue #168） */
  skipped_chapters?: BookImportSkippedChapter[];
}

/** 导入时被上游内容审核拦截、未参与生成的章节（issue #168）。仅带章节号，不含原文。 */
export type BookImportSkippedScope = 'characters' | 'relationships';

export interface BookImportSkippedChapter {
  chapter_number: number;
  reason: 'content_filter';
  scope: BookImportSkippedScope;
}

export interface BookImportStepFailure {
  step_name: string;       // world_building / career_system / characters / relationship_extraction
  step_label: string;      // 后端中文名（未知 step_name 的兜底）
  error: string;           // 错误详情
  retry_count?: number;    // 已重试次数
  error_code?: string | null;                        // 自家错误的本地化码（issue #33）
  error_params?: Record<string, unknown> | null;
}

export interface BookImportRetryResult {
  success: boolean;
  project_id: string;
  retry_results: Record<string, number>;
  still_failed: BookImportStepFailure[];
}


// ==================== 分卷（Volume） ====================
export type VolumeStatus = 'planning' | 'writing' | 'completed';

export interface Volume {
  id: string;
  project_id: string;
  volume_number: number;
  title: string;
  summary?: string | null;
  time_span?: string | null;
  theme_or_arc?: string | null;
  boundary_constraints?: string | null;
  target_chapters?: number | null;
  status: VolumeStatus;
  order_index: number;
  outline_count: number;
  chapter_count: number;
  word_count: number;
  start_chapter_number?: number | null;
  end_chapter_number?: number | null;
  created_at?: string;
  updated_at?: string;
}

export interface VolumeCreate {
  title: string;
  summary?: string | null;
  time_span?: string | null;
  theme_or_arc?: string | null;
  boundary_constraints?: string | null;
  target_chapters?: number | null;
  status?: VolumeStatus;
}

export type VolumeUpdate = Partial<VolumeCreate>;

export interface VolumeListResponse {
  total: number;
  items: Volume[];
  unassigned_outline_count: number;
  unassigned_chapter_count: number;
  unassigned_word_count: number;
}

export interface VolumeAssignRequest {
  volume_id?: string | null;
  outline_ids?: string[];
  chapter_ids?: string[];
  outline_order_range?: [number, number];
  chapter_number_range?: [number, number];
  cascade_chapters?: boolean;
}

export interface VolumeAssignResponse {
  volume_id?: string | null;
  updated_outlines: number;
  updated_chapters: number;
}
