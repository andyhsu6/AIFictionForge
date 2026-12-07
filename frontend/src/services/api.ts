import axios from 'axios';
import { antdMessage } from '../utils/antdApp';
import i18n from '../i18n';
import { ssePost } from '../utils/sseClient';
import { consumeSSEStream } from '../utils/sseParser';
import { mapErrorPayload, mapSSEError, getErrorDiagnostic, isUnauthenticatedError } from './errorMapper';
import { maybeShowModelGateGuidance } from './modelGateGuidance';
import type { SSEClientOptions } from '../utils/sseClient';
import type {
  User,
  AuthUrlResponse,
  Project,
  ProjectCreate,
  ProjectUpdate,
  WorldBuildingResponse,
  Outline,
  OutlineCreate,
  OutlineUpdate,
  Volume,
  VolumeCreate,
  VolumeUpdate,
  VolumeListResponse,
  VolumeAssignRequest,
  VolumeAssignResponse,
  OutlineImportMode,
  OutlineImportPreview,
  OutlineImportResult,
  OutlineReorderRequest,
  OutlineExpansionRequest,
  OutlineExpansionResponse,
  BatchOutlineExpansionRequest,
  BatchOutlineExpansionResponse,
  Character,
  CharacterUpdate,
  CharacterStatusOverrideRequest,
  CharacterStatusCalibrationResponse,
  Chapter,
  ChapterCreate,
  ChapterUpdate,
  GenerateOutlineRequest,
  GenerateCharacterRequest,
  PolishTextRequest,
  GenerateCharactersResponse,
  GenerateOutlineResponse,
  Settings,
  SettingsUpdate,
  WritingStyle,
  WritingStyleCreate,
  WritingStyleUpdate,
  StyleProfileReextractRequest,
  StyleProfileReextractResult,
  VolumeProfileGenerateRequest,
  VolumeProfileGenerateResult,
  VolumeProfileListResponse,
  PresetStyle,
  WritingStyleListResponse,
  MCPPlugin,
  MCPPluginCreate,
  MCPPluginUpdate,
  MCPTestResult,
  MCPTool,
  MCPToolCallRequest,
  MCPToolCallResponse,
  APIKeyPreset,
  PresetCreateRequest,
  PresetUpdateRequest,
  PresetListResponse,
  ModelsProbeRequest,
  ModelsProbeResponse,
  ChapterPlanItem,
  BookImportTask,
  BookImportPreview,
  BookImportApplyPayload,
  BookImportCreateTaskPayload,
  BookImportResult,
  BookImportRetryResult,
  BatchAnalysisStatusResponse,
  BatchAnalyzeUnanalyzedRequest,
  BatchAnalyzeUnanalyzedResponse,
  AgentConversation,
  AgentConversationDetail,
  AgentToolCall,
  AgentTaskType,
  AgentToolDecision,
  AgentExecutionStep,
} from '../types';

interface MCPPluginSimpleCreate {
  config_json: string;
  enabled: boolean;
}

const api = axios.create({
  baseURL: '/api',
  timeout: 120000,
  headers: {
    'Content-Type': 'application/json',
  },
  withCredentials: true,
});

api.interceptors.request.use(
  (config) => {
    return config;
  },
  (error) => {
    return Promise.reject(error);
  }
);

api.interceptors.response.use(
  (response) => {
    return response.data;
  },
  (error) => {
    let errorMessage: string;
    let diagnostic = '';

    if (error.response) {
      const status: number = error.response.status;
      const data = error.response.data;
      // Envelope {detail, code, params, raw?}; unregistered code → generic
      // localized text (task 14a). Backend text stays out of the UI and is
      // logged here via getErrorDiagnostic.
      const payload = {
        detail: typeof data?.detail === 'string' ? data.detail : (typeof data?.message === 'string' ? data.message : null),
        code: typeof data?.code === 'string' ? data.code : null,
        params: data?.params && typeof data.params === 'object' ? data.params : null,
        status,
        raw: typeof data?.raw === 'string' ? data.raw : null,
      };
      diagnostic = getErrorDiagnostic(payload);
      errorMessage = mapErrorPayload(payload);

      // 401 by code/status, not by matching raw Chinese text.
      if (isUnauthenticatedError(data?.code, status) && window.location.pathname !== '/login') {
        window.location.href = '/login';
      }

      // #55 3b: a model-config failure is fixable on the settings page; the toast
      // naming it expires, the link should not.
      maybeShowModelGateGuidance(data?.code);

      if (status === 422 && data?.errors) {
        console.error('validation error details:', data.errors);
      }
    } else if (error.request) {
      errorMessage = i18n.t('network.error', { ns: 'errors' });
    } else {
      errorMessage = error.message || i18n.t('requestFailed', { ns: 'errors' });
    }

    antdMessage.error(errorMessage);
    console.error('API Error:', errorMessage, diagnostic || '(no diagnostic)', error);

    return Promise.reject(error);
  }
);

export const authApi = {
  getAuthConfig: () => api.get<unknown, {
    local_auth_enabled: boolean;
    linuxdo_enabled: boolean;
    email_auth_enabled: boolean;
    email_register_enabled: boolean;
  }>('/auth/config'),

  localLogin: (username: string, password: string) =>
    api.post<unknown, { success: boolean; message: string; user: User }>('/auth/local/login', { username, password }),

  bindAccountLogin: (username: string, password: string) =>
    api.post<unknown, { success: boolean; message: string; user: User }>('/auth/bind/login', { username, password }),

  emailLogin: (payload: import('../types').EmailLoginPayload) =>
    api.post<unknown, { success: boolean; message: string; user: User }>('/auth/email/login', payload),

  sendEmailCode: (payload: import('../types').EmailSendCodePayload) =>
    api.post<unknown, { success: boolean; message: string; expire_in_seconds: number; resend_interval_seconds: number }>('/auth/email/send-code', payload),

  emailRegister: (payload: import('../types').EmailRegisterPayload) =>
    api.post<unknown, { success: boolean; message: string; user: User }>('/auth/email/register', payload),

  resetEmailPassword: (payload: import('../types').EmailResetPasswordPayload) =>
    api.post<unknown, { success: boolean; message: string }>('/auth/email/reset-password', payload),

  getLinuxDOAuthUrl: () => api.get<unknown, AuthUrlResponse>('/auth/linuxdo/url'),

  getCurrentUser: () => api.get<unknown, User>('/auth/user'),

  getPasswordStatus: () => api.get<unknown, {
    has_password: boolean;
    has_custom_password: boolean;
    username: string | null;
    default_password: string | null;
  }>('/auth/password/status'),

  setPassword: (password: string) =>
    api.post<unknown, { success: boolean; message: string }>('/auth/password/set', { password }),

  initializePassword: (password: string) =>
    api.post<unknown, { success: boolean; message: string }>('/auth/password/initialize', { password }),

  refreshSession: () => api.post<unknown, { message: string; expire_at: number; remaining_minutes: number }>('/auth/refresh'),

  logout: () => api.post('/auth/logout'),
};

export const userApi = {
  getCurrentUser: () => api.get<unknown, User>('/users/current'),

  listUsers: () => api.get<unknown, User[]>('/users'),

  setAdmin: (userId: string, isAdmin: boolean) =>
    api.post('/users/set-admin', { user_id: userId, is_admin: isAdmin }),

  deleteUser: (userId: string) => api.delete(`/users/${userId}`),

  getUser: (userId: string) => api.get<unknown, User>(`/users/${userId}`),

  resetPassword: (userId: string, newPassword?: string) =>
    api.post<unknown, {
      message: string;
      user_id: string;
      username: string;
      default_password?: string;
    }>('/users/reset-password', { user_id: userId, new_password: newPassword }),
};

export const settingsApi = {
  getSettings: () => api.get<unknown, Settings>('/settings'),

  saveSettings: (data: SettingsUpdate) =>
    api.post<unknown, Settings>('/settings', data),

  updateSettings: (data: SettingsUpdate) =>
    api.put<unknown, Settings>('/settings', data),

  updatePreferences: (data: { language?: 'zh' | 'en' | null; content_language?: 'auto' | 'zh' | 'en' | null }) =>
    api.put<unknown, { message: string; preferences: string }>('/settings/preferences', data),

  deleteSettings: () => api.delete<unknown, { message: string; user_id: string }>('/settings'),

  getAvailableModels: (params: { api_key?: string; api_base_url?: string; provider: string }) =>
    api.get<unknown, { provider: string; models: Array<{ value: string; label: string; description: string }>; count?: number }>('/settings/models', { params }),

  probeModel: (model: string, provider?: string) => {
    const payload: ModelsProbeRequest = { model, ...(provider ? { provider } : {}) };
    return api.post<unknown, ModelsProbeResponse>('/settings/models/probe', payload);
  },

  testApiConnection: (params: { api_key?: string; api_base_url?: string; provider: string; llm_model: string; temperature?: number; max_tokens?: number }) =>
    api.post<unknown, {
      success: boolean;
      message: string;
      response_time_ms?: number;
      provider?: string;
      model?: string;
      response_preview?: string;
      details?: Record<string, boolean | number>;
      error?: string;
      error_type?: string;
      suggestions?: string[];
    }>('/settings/test', params),

  testCoverConnection: (params: { cover_api_provider: string; cover_api_key: string; cover_api_base_url?: string; cover_image_model: string }) =>
    api.post<unknown, {
      success: boolean;
      message: string;
      provider?: string;
      model?: string;
    }>('/settings/cover/test', params),

  checkFunctionCalling: (params: { api_key?: string; api_base_url?: string; provider: string; llm_model: string }) =>
    api.post<unknown, {
      success: boolean;
      supported: boolean;
      message: string;
      response_time_ms?: number;
      provider?: string;
      model?: string;
      details?: {
        finish_reason?: string;
        has_tool_calls?: boolean;
        tool_call_count?: number;
        test_tool?: string;
        test_prompt?: string;
        response_type?: string;
      };
      tool_calls?: Array<{
        id?: string;
        type?: string;
        function?: {
          name: string;
          arguments: string;
        };
      }>;
      response_preview?: string;
      error?: string;
      error_type?: string;
      suggestions?: string[];
    }>('/settings/check-function-calling', params),

  /**
   * Issue #55 step 3b: probe whether a model's context window meets the floor.
   * Same result envelope as `checkFunctionCalling` (the backend deliberately mirrors
   * it), plus `details.window_display` — the three numbers the settings form shows
   * live. This endpoint only measures; rejecting the save is `save_settings`'s gate.
   */
  checkContextWindow: (params: {
    api_key?: string;
    api_base_url?: string;
    provider: string;
    llm_model: string;
    context_window_tokens?: number;
  }) =>
    api.post<unknown, {
      success: boolean;
      supported: boolean;
      message: string;
      response_time_ms?: number;
      provider?: string;
      model?: string;
      details?: {
        verdict?: string;
        source?: string;
        tier?: number | string | null;
        min_window?: number;
        context_window_tokens?: number | null;
        detail?: string;
        checked_at?: string;
        tiers_run?: Array<number | string>;
        needle_tier_wired?: boolean;
        blind_spot?: string;
        window_display?: {
          probed_context_window_tokens?: number | null;
          declared_context_window_tokens?: number | null;
          minimum_required_context_window_tokens?: number;
          adopted_context_window_tokens?: number | null;
        };
      };
      error?: string;
      error_type?: string;
      suggestions?: string[];
    }>('/settings/check-context-window', params),

  // API配置预设管理
  getPresets: () =>
    api.get<unknown, PresetListResponse>('/settings/presets'),

  createPreset: (data: PresetCreateRequest) =>
    api.post<unknown, APIKeyPreset>('/settings/presets', data),

  updatePreset: (presetId: string, data: PresetUpdateRequest) =>
    api.put<unknown, APIKeyPreset>(`/settings/presets/${presetId}`, data),

  deletePreset: (presetId: string) =>
    api.delete<unknown, { message: string; preset_id: string }>(`/settings/presets/${presetId}`),

  activatePreset: (presetId: string) =>
    api.post<unknown, { message: string; preset_id: string; preset_name: string }>(`/settings/presets/${presetId}/activate`),

  testPreset: (presetId: string) =>
    api.post<unknown, {
      success: boolean;
      message: string;
      response_time_ms?: number;
      provider?: string;
      model?: string;
      response_preview?: string;
      details?: Record<string, boolean>;
      error?: string;
      error_type?: string;
      suggestions?: string[];
    }>(`/settings/presets/${presetId}/test`),

  setChapterAnalysisPresetSelection: (presetId?: string) =>
    api.put<unknown, { message: string; chapter_analysis_preset_id?: string; preset_name?: string }>('/settings/presets/usage/chapter-analysis', {
      preset_id: presetId || null,
    }),

  createPresetFromCurrent: (name: string, description?: string) =>
    api.post<unknown, APIKeyPreset>('/settings/presets/from-current', null, {
      params: { name, description }
    }),

  getSystemSMTPSettings: () =>
    api.get<unknown, import('../types').SystemSMTPSettings>('/settings/system/smtp'),

  updateSystemSMTPSettings: (data: import('../types').SystemSMTPSettingsUpdate) =>
    api.put<unknown, import('../types').SystemSMTPSettings>('/settings/system/smtp', data),

  testSystemSMTPSettings: (data: { to_email: string }) =>
    api.post<unknown, { success: boolean; message: string }>('/settings/system/smtp/test', data),
};

export const projectApi = {
  getProjects: () => api.get<unknown, Project[]>('/projects'),

  getProject: (id: string) => api.get<unknown, Project>(`/projects/${id}`),

  createProject: (data: ProjectCreate) => api.post<unknown, Project>('/projects', data),

  updateProject: (id: string, data: ProjectUpdate) =>
    api.put<unknown, Project>(`/projects/${id}`, data),

  deleteProject: (id: string) => api.delete(`/projects/${id}`),

  generateCover: (id: string, overwrite: boolean = true) =>
    api.post<unknown, {
      project_id: string;
      cover_status: string;
      cover_image_url?: string;
      cover_prompt?: string;
      provider?: string;
      model?: string;
      message: string;
    }>(`/projects/${id}/cover/generate`, { overwrite }),

  uploadCover: (id: string, file: File) => {
    const formData = new FormData();
    formData.append('file', file);
    return api.post<unknown, {
      project_id: string;
      cover_status: string;
      cover_image_url?: string;
      cover_prompt?: string;
      provider?: string;
      model?: string;
      message: string;
    }>(`/projects/${id}/cover/upload`, formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
  },

  downloadCover: async (id: string, filename?: string) => {
    const response = await axios.get(`/api/projects/${id}/cover/download`, {
      responseType: 'blob',
      withCredentials: true,
    });
    const contentDisposition = response.headers['content-disposition'];
    let finalFilename = filename || 'novel-cover.png';
    if (contentDisposition) {
      const utf8Match = /filename\*=UTF-8''(.+)/.exec(contentDisposition);
      const basicMatch = /filename="?([^";]+)"?/.exec(contentDisposition);
      if (utf8Match?.[1]) {
        finalFilename = decodeURIComponent(utf8Match[1]);
      } else if (basicMatch?.[1]) {
        finalFilename = basicMatch[1];
      }
    }
    const url = window.URL.createObjectURL(new Blob([response.data]));
    const link = document.createElement('a');
    link.href = url;
    link.setAttribute('download', finalFilename);
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.URL.revokeObjectURL(url);
  },

  exportProject: (id: string) => {
    window.open(`/api/projects/${id}/export`, '_blank');
  },

  // 导出项目数据为JSON
  exportProjectData: async (id: string, options: {
    include_generation_history?: boolean;
    include_writing_styles?: boolean;
    include_careers?: boolean;
    include_memories?: boolean;
    include_plot_analysis?: boolean;
  }) => {
    const response = await axios.post(
      `/api/projects/${id}/export-data`,
      options,
      {
        responseType: 'blob',
        headers: {
          'Content-Type': 'application/json',
        },
      }
    );

    // 从响应头获取文件名
    const contentDisposition = response.headers['content-disposition'];
    let filename = 'project_export.json';
    if (contentDisposition) {
      const matches = /filename\*=UTF-8''(.+)/.exec(contentDisposition);
      if (matches && matches[1]) {
        filename = decodeURIComponent(matches[1]);
      }
    }

    // 创建下载链接
    const url = window.URL.createObjectURL(new Blob([response.data]));
    const link = document.createElement('a');
    link.href = url;
    link.setAttribute('download', filename);
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.URL.revokeObjectURL(url);
  },

  // 验证导入文件
  validateImportFile: (file: File) => {
    const formData = new FormData();
    formData.append('file', file);
    return api.post<unknown, {
      valid: boolean;
      version: string;
      project_name?: string;
      statistics: Record<string, number>;
      errors: string[];
      warnings: string[];
    }>('/projects/validate-import', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
  },

  // 导入项目
  importProject: (file: File) => {
    const formData = new FormData();
    formData.append('file', file);
    return api.post<unknown, {
      success: boolean;
      project_id?: string;
      message: string;
      statistics: Record<string, number>;
      warnings: string[];
    }>('/projects/import', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
  },
};

export type ActiveBookImportTask = {
  task_id: string;
  status: BookImportTask['status'];
  progress: number;
  filename: string;
  applied: boolean;
  has_failed_steps: boolean;
  created_at: string;
  updated_at: string;
};

export const bookImportApi = {
  createTask: (params: BookImportCreateTaskPayload) => {
    const formData = new FormData();
    formData.append('file', params.file);
    const tailChapterCount = params.tail_chapter_count ?? 10;
    formData.append('extract_mode', params.extract_mode ?? 'tail');
    formData.append('tail_chapter_count', String(tailChapterCount));

    return api.post<unknown, { task_id: string; status: BookImportTask['status'] }>(
      '/book-import/tasks',
      formData,
      { headers: { 'Content-Type': 'multipart/form-data' } }
    );
  },

  getTaskStatus: (taskId: string) =>
    api.get<unknown, BookImportTask>(`/book-import/tasks/${taskId}`),

  getActiveTask: () =>
    api.get<unknown, ActiveBookImportTask | null>('/book-import/tasks/active'),

  getPreview: (taskId: string) =>
    api.get<unknown, BookImportPreview>(`/book-import/tasks/${taskId}/preview`),

  applyImport: (taskId: string, payload: BookImportApplyPayload) =>
    api.post<unknown, BookImportResult>(`/book-import/tasks/${taskId}/apply`, payload),

  applyImportStream: (
    taskId: string,
    payload: BookImportApplyPayload,
    options?: SSEClientOptions,
  ) => ssePost<BookImportResult>(
    `/api/book-import/tasks/${taskId}/apply-stream`,
    payload,
    options,
  ),

  retryFailedStepsStream: (
    taskId: string,
    steps: string[],
    options?: SSEClientOptions,
  ) => ssePost<BookImportRetryResult>(
    `/api/book-import/tasks/${taskId}/retry-stream`,
    { steps },
    options,
  ),

  cancelTask: (taskId: string) =>
    api.delete<unknown, { success: boolean; message: string }>(`/book-import/tasks/${taskId}`),
};

export const volumeApi = {
  getVolumes: (projectId: string) =>
    api.get<unknown, VolumeListResponse>(`/projects/${projectId}/volumes`),

  createVolume: (projectId: string, data: VolumeCreate) =>
    api.post<unknown, Volume>(`/projects/${projectId}/volumes`, data),

  updateVolume: (projectId: string, volumeId: string, data: VolumeUpdate) =>
    api.put<unknown, Volume>(`/projects/${projectId}/volumes/${volumeId}`, data),

  deleteVolume: (projectId: string, volumeId: string) =>
    api.delete<unknown, { message: string; unlinked_outlines: number; unlinked_chapters: number }>(
      `/projects/${projectId}/volumes/${volumeId}`,
    ),

  reorderVolumes: (projectId: string, orderedIds: string[], syncVolumeNumbers = true) =>
    api.post<unknown, VolumeListResponse>(`/projects/${projectId}/volumes/reorder`, {
      ordered_ids: orderedIds,
      sync_volume_numbers: syncVolumeNumbers,
    }),

  assignToVolume: (projectId: string, payload: VolumeAssignRequest) =>
    api.post<unknown, VolumeAssignResponse>(`/projects/${projectId}/volumes/assign`, payload),
};

export const outlineApi = {
  getOutlines: (projectId: string) =>
    api.get<unknown, { total: number; items: Outline[] }>(`/outlines/project/${projectId}`).then(res => res.items),

  getOutline: (id: string) => api.get<unknown, Outline>(`/outlines/${id}`),

  createOutline: (data: OutlineCreate) => api.post<unknown, Outline>('/outlines', data),

  updateOutline: (id: string, data: OutlineUpdate) =>
    api.put<unknown, Outline>(`/outlines/${id}`, data),

  deleteOutline: (id: string) => api.delete(`/outlines/${id}`),

  exportOutlines: async (projectId: string, outlineIds?: string[]) => {
    const response = await axios.post(
      '/api/outlines/export',
      { project_id: projectId, outline_ids: outlineIds },
      { responseType: 'blob', withCredentials: true },
    );

    const contentDisposition = response.headers['content-disposition'] as string | undefined;
    let filename = 'outlines_export.json';
    if (contentDisposition) {
      const encodedMatch = /filename\*=UTF-8''([^;]+)/i.exec(contentDisposition);
      const plainMatch = /filename="?([^";]+)"?/i.exec(contentDisposition);
      if (encodedMatch?.[1]) {
        try {
          filename = decodeURIComponent(encodedMatch[1]);
        } catch {
          filename = encodedMatch[1];
        }
      } else if (plainMatch?.[1]) {
        filename = plainMatch[1].trim();
      }
    }

    const url = window.URL.createObjectURL(response.data as Blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.URL.revokeObjectURL(url);
  },

  previewImport: (projectId: string, mode: OutlineImportMode, file: File) => {
    const formData = new FormData();
    formData.append('project_id', projectId);
    formData.append('mode', mode);
    formData.append('file', file);
    return api.post<unknown, OutlineImportPreview>('/outlines/import/preview', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
  },

  importOutlines: (projectId: string, mode: OutlineImportMode, file: File) => {
    const formData = new FormData();
    formData.append('project_id', projectId);
    formData.append('mode', mode);
    formData.append('file', file);
    return api.post<unknown, OutlineImportResult>('/outlines/import', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
  },

  reorderOutlines: (data: OutlineReorderRequest) =>
    api.post<unknown, { message: string; updated_outlines: number; updated_chapters: number }>('/outlines/reorder', data),

  generateOutline: (data: GenerateOutlineRequest) =>
    api.post<unknown, { total: number; items: Outline[] }>('/outlines/generate', data).then(res => res.items),

  // 获取大纲关联的章节
  getOutlineChapters: (outlineId: string) =>
    api.get<unknown, {
      has_chapters: boolean;
      outline_id: string;
      outline_title: string;
      chapter_count: number;
      chapters: Array<{
        id: string;
        chapter_number: number;
        title: string;
        summary: string;
        sub_index: number;
        status: string;
        word_count: number;
      }>;
      expansion_plans: Array<{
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
        }> | null;
      }> | null;
    }>(`/outlines/${outlineId}/chapters`),

  // 单个大纲展开为多章
  expandOutline: (outlineId: string, data: OutlineExpansionRequest) =>
    api.post<unknown, OutlineExpansionResponse>(`/outlines/${outlineId}/expand`, data),

  // 根据已有规划创建章节（避免重复AI调用）
  createChaptersFromPlans: (outlineId: string, chapterPlans: ChapterPlanItem[]) =>
    api.post<unknown, {
      outline_id: string;
      outline_title: string;
      chapters_created: number;
      created_chapters: Array<{
        id: string;
        chapter_number: number;
        title: string;
        summary: string;
        outline_id: string;
        sub_index: number;
        status: string;
      }>;
    }>(`/outlines/${outlineId}/create-chapters-from-plans`, { chapter_plans: chapterPlans }),

  // 批量展开大纲
  batchExpandOutlines: (data: BatchOutlineExpansionRequest) =>
    api.post<unknown, BatchOutlineExpansionResponse>('/outlines/batch-expand', data),
};

export const characterApi = {
  getCharacters: (projectId: string) =>
    api.get<unknown, { total: number; items: Character[] }>(`/characters/project/${projectId}`).then(res => res.items),

  getCharacter: (id: string) => api.get<unknown, Character>(`/characters/${id}`),

  createCharacter: (data: {
    project_id: string;
    name: string;
    age?: string;
    gender?: string;
    is_organization?: boolean;
    role_type?: string;
    personality?: string;
    background?: string;
    appearance?: string;
    preferences?: string;
    relationships?: string;
    organization_type?: string;
    organization_purpose?: string;
    organization_members?: string;
    traits?: string;
    avatar_url?: string;
    power_level?: number;
    location?: string;
    motto?: string;
    color?: string;
  }) =>
    api.post<unknown, Character>('/characters', data),

  updateCharacter: (id: string, data: CharacterUpdate) =>
    api.put<unknown, Character>(`/characters/${id}`, data),

  deleteCharacter: (id: string) => api.delete(`/characters/${id}`),

  generateCharacter: (data: GenerateCharacterRequest) =>
    api.post<unknown, Character>('/characters/generate', data),

  recomputeCharacterStatus: (characterId: string) =>
    api.post<unknown, CharacterStatusCalibrationResponse>(`/characters/${characterId}/status/recompute`),

  overrideCharacterStatus: (characterId: string, data: CharacterStatusOverrideRequest) =>
    api.post<unknown, CharacterStatusCalibrationResponse>(`/characters/${characterId}/status/override`, data),

  // 导出角色/组织
  exportCharacters: async (characterIds: string[]) => {
    const response = await axios.post(
      '/api/characters/export',
      { character_ids: characterIds },
      {
        responseType: 'blob',
        headers: {
          'Content-Type': 'application/json',
        },
      }
    );

    // 从响应头获取文件名
    const contentDisposition = response.headers['content-disposition'];
    let filename = 'characters_export.json';
    if (contentDisposition) {
      const matches = /filename=(.+)/.exec(contentDisposition);
      if (matches && matches[1]) {
        filename = matches[1];
      }
    }

    // 创建下载链接
    const url = window.URL.createObjectURL(new Blob([response.data]));
    const link = document.createElement('a');
    link.href = url;
    link.setAttribute('download', filename);
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.URL.revokeObjectURL(url);
  },

  // 验证导入文件
  validateImportCharacters: (file: File) => {
    const formData = new FormData();
    formData.append('file', file);
    return api.post<unknown, {
      valid: boolean;
      version: string;
      statistics: { characters: number; organizations: number };
      errors: string[];
      warnings: string[];
    }>('/characters/validate-import', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
  },

  // 导入角色/组织
  importCharacters: (projectId: string, file: File) => {
    const formData = new FormData();
    formData.append('file', file);
    return api.post<unknown, {
      success: boolean;
      message: string;
      statistics: {
        total: number;
        imported: number;
        skipped: number;
        errors: number;
      };
      details: {
        imported_characters: string[];
        imported_organizations: string[];
        skipped: string[];
        errors: string[];
      };
      warnings: string[];
    }>(`/characters/import?project_id=${projectId}`, formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
  },
};

export const chapterApi = {
  getChapters: (projectId: string) =>
    api.get<unknown, { total: number; items: Chapter[] }>(`/chapters/project/${projectId}`).then(res => res.items),

  getChapterStats: (projectId: string) =>
    api.get<
      unknown,
      {
        total: number;
        max_chapter_number: number;
        outline_total?: number;
        max_outline_number?: number;
        missing_from_outlines?: number;
      }
    >(`/chapters/project/${projectId}/stats`),

  // 按大纲补齐缺失的章节行（幂等）：章节被删后大纲仍在，批量生成否则看不到它们
  materializeOutlines: (projectId: string) =>
    api.post<unknown, { created: number[]; count: number }>(
      `/chapters/project/${projectId}/materialize-outlines`,
    ),

  getChapter: (id: string) => api.get<unknown, Chapter>(`/chapters/${id}`),

  createChapter: (data: ChapterCreate) => api.post<unknown, Chapter>('/chapters', data),

  updateChapter: (id: string, data: ChapterUpdate) =>
    api.put<unknown, Chapter>(`/chapters/${id}`, data),

  deleteChapter: (id: string) => api.delete(`/chapters/${id}`),

  checkCanGenerate: (chapterId: string) =>
    api.get<unknown, import('../types').ChapterCanGenerateResponse>(`/chapters/${chapterId}/can-generate`),

  getBatchAnalysisStatuses: (projectId: string, chapterIds?: string[]) =>
    api.post<unknown, BatchAnalysisStatusResponse>(`/chapters/project/${projectId}/analysis/statuses`, {
      chapter_ids: chapterIds && chapterIds.length > 0 ? chapterIds : undefined,
    }),

  batchAnalyzeUnanalyzed: (projectId: string, data?: BatchAnalyzeUnanalyzedRequest) =>
    api.post<unknown, BatchAnalyzeUnanalyzedResponse>(`/chapters/project/${projectId}/analysis/analyze-unanalyzed`, {
      chapter_ids: data?.chapter_ids && data.chapter_ids.length > 0 ? data.chapter_ids : undefined,
    }),

  // 章节重新生成相关
  getRegenerationTasks: (chapterId: string, limit?: number) =>
    api.get<unknown, {
      chapter_id: string;
      total: number;
      tasks: Array<{
        task_id: string;
        status: string;
        version_number: number | null;
        version_note: string | null;
        original_word_count: number | null;
        regenerated_word_count: number | null;
        created_at: string | null;
        completed_at: string | null;
      }>;
    }>(`/chapters/${chapterId}/regeneration/tasks`, { params: { limit } }),

  // 局部重写相关
  partialRegenerateStream: (
    chapterId: string,
    data: {
      selected_text: string;
      start_position: number;
      end_position: number;
      user_instructions: string;
      context_chars?: number;
      style_id?: number;
      length_mode?: 'similar' | 'expand' | 'condense' | 'custom';
      target_word_count?: number;
      mode?: 'rewrite' | 'continue';
      segment_index?: number;
      already_generated_chars?: number;
      rolling_context?: string;
      content_hash?: string;
    },
    options?: SSEClientOptions
  ) => ssePost<{
    new_text: string;
    word_count: number;
    original_word_count: number;
    start_position: number;
    end_position: number;
    mode?: 'rewrite' | 'continue';
    content_hash?: string;
    segment_index?: number;
    segment_count?: number;
    requested_chars?: number;
    generated_chars?: number;
    complete?: boolean;
  }>(
    `/api/chapters/${chapterId}/partial-regenerate-stream`,
    data,
    options
  ),

  applyPartialRegenerate: (chapterId: string, data: {
    new_text: string;
    start_position: number;
    end_position: number;
    mode?: 'rewrite' | 'continue';
    content_hash?: string;
  }) =>
    api.post<unknown, {
      success: boolean;
      chapter_id: string;
      word_count: number;
      old_word_count: number;
      message: string;
    }>(`/chapters/${chapterId}/apply-partial-regenerate`, data),
};

export const writingStyleApi = {
  // 获取预设风格列表
  getPresetStyles: () =>
    api.get<unknown, PresetStyle[]>('/writing-styles/presets/list'),

  // 获取用户的所有风格（新接口）
  getUserStyles: () =>
    api.get<unknown, WritingStyleListResponse>('/writing-styles/user'),

  // 获取项目的所有风格（保留向后兼容）
  getProjectStyles: (projectId: string) =>
    api.get<unknown, WritingStyleListResponse>(`/writing-styles/project/${projectId}`),

  // 创建新风格（基于预设或自定义）
  createStyle: (data: WritingStyleCreate) =>
    api.post<unknown, WritingStyle>('/writing-styles', data),

  // 更新风格
  updateStyle: (styleId: number, data: WritingStyleUpdate) =>
    api.put<unknown, WritingStyle>(`/writing-styles/${styleId}`, data),

  // 删除风格
  deleteStyle: (styleId: number) =>
    api.delete<unknown, { message: string }>(`/writing-styles/${styleId}`),

  // 设置默认风格
  setDefaultStyle: (styleId: number, projectId: string) =>
    api.post<unknown, WritingStyle>(`/writing-styles/${styleId}/set-default`, { project_id: projectId }),

  // 为项目初始化默认风格（如果没有任何风格）
  initializeDefaultStyles: (projectId: string) =>
    api.post<unknown, WritingStyleListResponse>(`/writing-styles/project/${projectId}/initialize`, {}),

  // issue #254 P1：重新抽取本书文笔画像（dry_run=true 只返回 diff，不落库）
  reextractProfile: (projectId: string, payload: StyleProfileReextractRequest = {}) =>
    api.post<unknown, StyleProfileReextractResult>(
      `/writing-styles/project/${projectId}/profile/reextract`,
      payload,
    ),

  // 分卷画像（计划 §13-3）：列出 / 生成（dry_run=true 只预览）/ 删除
  getVolumes: (projectId: string) =>
    api.get<unknown, VolumeProfileListResponse>(
      `/writing-styles/project/${projectId}/profile/volumes`,
    ),

  createVolumes: (projectId: string, payload: VolumeProfileGenerateRequest) =>
    api.post<unknown, VolumeProfileGenerateResult>(
      `/writing-styles/project/${projectId}/profile/volumes`,
      payload,
    ),

  // force=true 才能删除已被手动编辑（profile_edited）的卷画像，否则后端返回 409
  deleteVolume: (projectId: string, index: number, force = false) =>
    api.delete<unknown, void>(
      `/writing-styles/project/${projectId}/profile/volumes/${index}`,
      force ? { params: { force: true } } : undefined,
    ),
};

export const polishApi = {
  polishText: (data: PolishTextRequest) =>
    api.post<unknown, { polished_text: string }>('/polish', data),

  polishBatch: (texts: string[]) =>
    api.post<unknown, { polished_texts: string[] }>('/polish/batch', { texts }),
};
export const inspirationApi = {
  // 生成选项建议
  generateOptions: (data: {
    step: 'title' | 'description' | 'theme' | 'genre';
    context: {
      title?: string;
      description?: string;
      theme?: string;
    };
  }) =>
    api.post<unknown, {
      prompt?: string;
      options: string[];
      error?: string;
    }>('/inspiration/generate-options', data),

  // 基于用户反馈重新生成选项（新增）
  refineOptions: (data: {
    step: 'title' | 'description' | 'theme' | 'genre';
    context: {
      initial_idea?: string;
      title?: string;
      description?: string;
      theme?: string;
    };
    feedback: string;
    previous_options?: string[];
  }) =>
    api.post<unknown, {
      prompt?: string;
      options: string[];
      error?: string;
    }>('/inspiration/refine-options', data),

  // 智能补全缺失信息
  quickGenerate: (data: {
    title?: string;
    description?: string;
    theme?: string;
    genre?: string | string[];
  }) =>
    api.post<unknown, {
      title: string;
      description: string;
      theme: string;
      genre: string[];
      narrative_perspective: string;
    }>('/inspiration/quick-generate', data),
};

export default api;


export const wizardStreamApi = {
  generateWorldBuildingStream: (
    data: {
      title: string;
      description: string;
      theme: string;
      genre: string | string[];
      narrative_perspective?: string;
      target_words?: number;
      chapter_count?: number;
      character_count?: number;
      outline_mode?: 'one-to-one' | 'one-to-many';  // 添加大纲模式参数
      provider?: string;
      model?: string;
    },
    options?: SSEClientOptions
  ) => ssePost<WorldBuildingResponse>(
    '/api/wizard-stream/world-building',
    data,
    options
  ),

  generateCharactersStream: (
    data: {
      project_id: string;
      count?: number;
      world_context?: Record<string, string>;
      theme?: string;
      genre?: string;
      requirements?: string;
      provider?: string;
      model?: string;
    },
    options?: SSEClientOptions
  ) => ssePost<GenerateCharactersResponse>(
    '/api/wizard-stream/characters',
    data,
    options
  ),

  generateCareerSystemStream: (
    data: {
      project_id: string;
      provider?: string;
      model?: string;
    },
    options?: SSEClientOptions
  ) => ssePost<{
    project_id: string;
    main_careers_count: number;
    sub_careers_count: number;
    main_careers: string[];
    sub_careers: string[];
  }>(
    '/api/wizard-stream/career-system',
    data,
    options
  ),

  generateCompleteOutlineStream: (
    data: {
      project_id: string;
      chapter_count: number;
      narrative_perspective: string;
      target_words?: number;
      requirements?: string;
      provider?: string;
      model?: string;
    },
    options?: SSEClientOptions
  ) => ssePost<GenerateOutlineResponse>(
    '/api/wizard-stream/outline',
    data,
    options
  ),

  updateWorldBuildingStream: (
    projectId: string,
    data: {
      time_period?: string;
      location?: string;
      atmosphere?: string;
      rules?: string;
    },
    options?: SSEClientOptions
  ) => ssePost<WorldBuildingResponse>(
    `/api/wizard-stream/world-building/${projectId}`,
    data,
    options
  ),

  regenerateWorldBuildingStream: (
    projectId: string,
    data?: {
      provider?: string;
      model?: string;
    },
    options?: SSEClientOptions
  ) => ssePost<WorldBuildingResponse>(
    `/api/wizard-stream/world-building/${projectId}/regenerate`,
    data || {},
    options
  ),

  cleanupWizardDataStream: (
    projectId: string,
    options?: SSEClientOptions
  ) => ssePost<{ message: string; deleted: { characters: number; outlines: number; chapters: number } }>(
    `/api/wizard-stream/cleanup/${projectId}`,
    {},
    options
  ),
};

export const mcpPluginApi = {
  // 获取所有插件
  getPlugins: () =>
    api.get<unknown, MCPPlugin[]>('/mcp/plugins'),

  // 获取单个插件
  getPlugin: (id: string) =>
    api.get<unknown, MCPPlugin>(`/mcp/plugins/${id}`),

  // 创建插件
  createPlugin: (data: MCPPluginCreate) =>
    api.post<unknown, MCPPlugin>('/mcp/plugins', data),

  // 简化创建插件（通过标准MCP配置JSON）
  createPluginSimple: (data: MCPPluginSimpleCreate) =>
    api.post<unknown, MCPPlugin>('/mcp/plugins/simple', data),

  // 更新插件
  updatePlugin: (id: string, data: MCPPluginUpdate) =>
    api.put<unknown, MCPPlugin>(`/mcp/plugins/${id}`, data),

  // 删除插件
  deletePlugin: (id: string) =>
    api.delete<unknown, { message: string }>(`/mcp/plugins/${id}`),

  // 启用/禁用插件
  togglePlugin: (id: string, enabled: boolean) =>
    api.post<unknown, MCPPlugin>(`/mcp/plugins/${id}/toggle`, null, { params: { enabled } }),

  // 测试插件连接
  testPlugin: (id: string) =>
    api.post<unknown, MCPTestResult>(`/mcp/plugins/${id}/test`),

  // 获取插件工具列表
  getPluginTools: (id: string) =>
    api.get<unknown, { tools: MCPTool[] }>(`/mcp/plugins/${id}/tools`),

  // 调用工具
  callTool: (data: MCPToolCallRequest) =>
    api.post<unknown, MCPToolCallResponse>('/mcp/call', data),
};

// 管理员API
export const adminApi = {
  // 获取用户列表
  getUsers: () =>
    api.get<unknown, { total: number; users: User[] }>('/admin/users'),

  // 添加用户
  createUser: (data: {
    username: string;
    display_name: string;
    password?: string;
    avatar_url?: string;
    trust_level?: number;
    is_admin?: boolean;
  }) =>
    api.post<unknown, {
      success: boolean;
      message: string;
      user: User;
      default_password?: string;
    }>('/admin/users', data),

  // 编辑用户
  updateUser: (userId: string, data: {
    display_name?: string;
    avatar_url?: string;
    trust_level?: number;
  }) =>
    api.put<unknown, {
      success: boolean;
      message: string;
      user: User;
    }>(`/admin/users/${userId}`, data),

  // 切换用户状态（启用/禁用）
  toggleUserStatus: (userId: string, isActive: boolean) =>
    api.post<unknown, {
      success: boolean;
      message: string;
      is_active: boolean;
    }>(`/admin/users/${userId}/toggle-status`, { is_active: isActive }),

  // 重置密码
  resetPassword: (userId: string, newPassword?: string) =>
    api.post<unknown, {
      success: boolean;
      message: string;
      new_password: string;
    }>(`/admin/users/${userId}/reset-password`, { new_password: newPassword }),

  // 删除用户
  deleteUser: (userId: string) =>
    api.delete<unknown, {
      success: boolean;
      message: string;
    }>(`/admin/users/${userId}`),
};

// 伏笔管理API
export const foreshadowApi = {
  // 获取项目伏笔列表
  getProjectForeshadows: (projectId: string, params?: {
    status?: string;
    category?: string;
    source_type?: string;
    is_long_term?: boolean;
    page?: number;
    limit?: number;
  }) =>
    api.get<unknown, import('../types').ForeshadowListResponse>(
      `/foreshadows/projects/${projectId}`,
      { params }
    ),

  // 获取伏笔统计
  getForeshadowStats: (projectId: string, currentChapter?: number) =>
    api.get<unknown, import('../types').ForeshadowStats>(
      `/foreshadows/projects/${projectId}/stats`,
      { params: { current_chapter: currentChapter } }
    ),

  // 获取章节伏笔上下文
  getChapterContext: (projectId: string, chapterNumber: number, params?: {
    include_pending?: boolean;
    include_overdue?: boolean;
    lookahead?: number;
  }) =>
    api.get<unknown, import('../types').ForeshadowContextResponse>(
      `/foreshadows/projects/${projectId}/context/${chapterNumber}`,
      { params }
    ),

  // 获取待回收伏笔
  getPendingResolveForeshadows: (projectId: string, currentChapter: number, lookahead?: number) =>
    api.get<unknown, { total: number; items: import('../types').Foreshadow[] }>(
      `/foreshadows/projects/${projectId}/pending-resolve`,
      { params: { current_chapter: currentChapter, lookahead } }
    ),

  // 获取单个伏笔
  getForeshadow: (foreshadowId: string) =>
    api.get<unknown, import('../types').Foreshadow>(`/foreshadows/${foreshadowId}`),

  // 创建伏笔
  createForeshadow: (data: import('../types').ForeshadowCreate) =>
    api.post<unknown, import('../types').Foreshadow>('/foreshadows', data),

  // 更新伏笔
  updateForeshadow: (foreshadowId: string, data: import('../types').ForeshadowUpdate) =>
    api.put<unknown, import('../types').Foreshadow>(`/foreshadows/${foreshadowId}`, data),

  // 删除伏笔
  deleteForeshadow: (foreshadowId: string) =>
    api.delete<unknown, { message: string; id: string }>(`/foreshadows/${foreshadowId}`),

  // 标记伏笔为已埋入
  plantForeshadow: (foreshadowId: string, data: import('../types').PlantForeshadowRequest) =>
    api.post<unknown, import('../types').Foreshadow>(`/foreshadows/${foreshadowId}/plant`, data),

  // 标记伏笔为已回收
  resolveForeshadow: (foreshadowId: string, data: import('../types').ResolveForeshadowRequest) =>
    api.post<unknown, import('../types').Foreshadow>(`/foreshadows/${foreshadowId}/resolve`, data),

  // 标记伏笔为已废弃
  abandonForeshadow: (foreshadowId: string, reason?: string) =>
    api.post<unknown, import('../types').Foreshadow>(
      `/foreshadows/${foreshadowId}/abandon`,
      null,
      { params: { reason } }
    ),

  // 从分析结果同步伏笔
  syncFromAnalysis: (projectId: string, data: import('../types').SyncFromAnalysisRequest) =>
    api.post<unknown, import('../types').SyncFromAnalysisResponse>(
      `/foreshadows/projects/${projectId}/sync-from-analysis`,
      data
    ),
};

export interface AgentTurnCancelResult {
  conversation_id: string;
  cancelled: boolean;
  settled: boolean;
  repaired_steps: number;
  message: string;
}

export interface ProjectAgentStreamCallbacks {
  onConversation?: (data: { conversation_id: string; title: string }) => void;
  onChunk?: (content: string) => void;
  onToolProposed?: (toolCall: AgentToolCall) => void;
  onToolExecuted?: (data: {
    tool_call: AgentToolCall;
    resources: string[];
    // PR-1：BackgroundTask / BatchGenerationTask / AnalysisTask 的 id 无跨表唯一性，
    // 必须同时带 task_type 才能反查表（消费点在 PR-3）。
    task_type?: AgentTaskType;
    // 值域 = 后端 project_agent_service.py 里 tool_executed 实际下发的字面量：
    // 'automatic'（auto_approve 或需确认工具被批准）与 'inline'（免确认工具在助手
    // 回合内直接执行）。曾经的第三值 'manual' 已删：后端从不发它（手动确认走 REST
    // /tool-calls/{id}/confirm，结果不经过本回调），留着只会让消费方写出一个永不可达、
    // 永不可测的 case 'manual'。新增取值请先改后端再改这里。
    approval_mode: 'automatic' | 'inline';
  }) => void;
  onStepStart?: (step: AgentExecutionStep) => void;
  onStepUpdate?: (step: AgentExecutionStep) => void;
  onFinalStart?: (data: { message_id: string }) => void;
  onFinalChunk?: (content: string) => void;
  onFinalDone?: (data: { message_id: string }) => void;
  onResult?: (data: { conversation_id: string; message_id: string; status: string }) => void;
  // 服务端把回合收口成「已停止」（取消接口/单回合超时）：content 是可直接展示的说明。
  onCancelled?: (content: string) => void;
  onError?: (error: string) => void;
}

/**
 * `/agent/chat-stream` 的原始帧负载：`type` 决定分支，`data` 是未经运行时校验的
 * 线上 JSON，由各回调自己的参数类型声明形状。
 */
interface ProjectAgentStreamEvent {
  type?: string;
  content?: string;
  error?: string;
  error_code?: string;
  error_params?: Record<string, unknown>;
  error_raw?: string | null;
  data?: unknown;
}

/** 帧内 `data` 未被校验，按回调声明的形状转交（等价于原先的 any 直传）。 */
function asStreamData<T>(value: unknown): T {
  return value as T;
}

export const projectAgentApi = {
  listConversations: (projectId: string) =>
    api.get<unknown, AgentConversation[]>(`/projects/${projectId}/agent/conversations`),

  createConversation: (projectId: string, title?: string) =>
    api.post<unknown, AgentConversation>(`/projects/${projectId}/agent/conversations`, { title }),

  getConversation: (projectId: string, conversationId: string) =>
    api.get<unknown, AgentConversationDetail>(
      `/projects/${projectId}/agent/conversations/${conversationId}`
    ),

  renameConversation: (projectId: string, conversationId: string, title: string) =>
    api.patch<unknown, AgentConversation>(
      `/projects/${projectId}/agent/conversations/${conversationId}`,
      { title },
    ),

  deleteConversation: (projectId: string, conversationId: string) =>
    api.delete(`/projects/${projectId}/agent/conversations/${conversationId}`),

  // 服务端取消出口（issue #257）：只靠 abort 本地流停不干净——浏览器断开的信号
  // 不一定传到后端，且回合崩在半路时连接早断了。停止按钮必须同时打这个接口。
  cancelTurn: (projectId: string, conversationId: string) =>
    api.post<unknown, AgentTurnCancelResult>(
      `/projects/${projectId}/agent/conversations/${conversationId}/cancel`
    ),

  confirmToolCall: (projectId: string, toolCallId: string) =>
    api.post<unknown, AgentToolDecision>(
      `/projects/${projectId}/agent/tool-calls/${toolCallId}/confirm`
    ),

  rejectToolCall: (projectId: string, toolCallId: string) =>
    api.post<unknown, AgentToolDecision>(
      `/projects/${projectId}/agent/tool-calls/${toolCallId}/reject`
    ),

  // PR-2a：一次性批准整份计划（selected_step_ids = 过滤后保留的步骤 id，字段名与后端 AgentPlanApprovalRequest 一致）
  approvePlan: (projectId: string, toolCallId: string, body: { selected_step_ids: string[] }) =>
    api.post<unknown, import('../types').AgentPlanApproveResult>(
      `/projects/${projectId}/agent/tool-calls/${toolCallId}/approve-plan`,
      body
    ),

  // PR-2b service 层 request_plan_cancellation 的 HTTP 出口（服务端级联取消，
  // 不得改用通用 cancelTask：那条路径会先把计划行置 cancelled，
  // 使 TaskProgressTracker 永久跳过写入、计划拿不到最终步数）
  cancelPlan: (projectId: string, planTaskId: string) =>
    api.post<unknown, { message: string; status: string; plan_task_id: string }>(
      `/projects/${projectId}/agent/plans/${planTaskId}/cancel`
    ),

  chatStream: async (
    projectId: string,
    payload: {
      conversation_id?: string;
      message: string;
      page_context?: Record<string, unknown>;
      auto_approve?: boolean;
      plan_mode?: boolean;
    },
    callbacks: ProjectAgentStreamCallbacks,
    signal?: AbortSignal,
  ) => {
    const response = await fetch(`/api/projects/${projectId}/agent/chat-stream`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'include',
      body: JSON.stringify(payload),
      signal,
    });
    if (!response.ok) {
      let detail: string | null = null;
      let code: string | null = null;
      let params: Record<string, unknown> | null = null;
      let raw: string | null = null;
      try {
        const body = await response.json();
        detail = typeof body?.detail === 'string' ? body.detail : null;
        code = typeof body?.code === 'string' ? body.code : null;
        params = body?.params && typeof body.params === 'object' ? body.params : null;
        raw = typeof body?.raw === 'string' ? body.raw : null;
      } catch {
        // 响应非 JSON 时按状态码兜底。
      }
      throw new Error(mapErrorPayload({ detail, code, params, status: response.status, raw }));
    }
    if (!response.body) throw new Error(i18n.t('stream.readFailed'));

    const reader = response.body.getReader();
    await consumeSSEStream<ProjectAgentStreamEvent>(reader, {
      onFrame: ({ data: event }) => {
        if (!event || typeof event !== 'object') return;
        if (event.type === 'conversation') callbacks.onConversation?.(asStreamData(event.data));
        else if (event.type === 'chunk') callbacks.onChunk?.(event.content || '');
        else if (event.type === 'tool_proposed') callbacks.onToolProposed?.(asStreamData(event.data));
        else if (event.type === 'tool_executed') callbacks.onToolExecuted?.(asStreamData(event.data));
        else if (event.type === 'step_start') callbacks.onStepStart?.(asStreamData(event.data));
        else if (event.type === 'step_update') callbacks.onStepUpdate?.(asStreamData(event.data));
        else if (event.type === 'final_start') callbacks.onFinalStart?.(asStreamData(event.data));
        else if (event.type === 'final_chunk') callbacks.onFinalChunk?.(event.content || '');
        else if (event.type === 'final_done') callbacks.onFinalDone?.(asStreamData(event.data));
        else if (event.type === 'cancelled') callbacks.onCancelled?.(event.content || '');
        else if (event.type === 'result') callbacks.onResult?.(asStreamData(event.data));
        else if (event.type === 'error') {
          const mapped = mapSSEError(event);
          callbacks.onError?.(mapped);
          throw new Error(mapped);
        }
      },
      onParseError: (parseError, rawBlock) => {
        console.error('解析SSE消息失败:', parseError, rawBlock);
      },
    });
  },
};

export const changelogApi = {
  getLocalChangelog: () =>
    api.get<unknown, { entries: Array<{ id: string; date: string; message: string }> }>('/changelog'),
};
