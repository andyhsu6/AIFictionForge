// 词库管理 API 客户端。
// 复用已解包 response.data 的 axios 实例（baseURL: '/api'，withCredentials: true）。
import api from './api';
import type {
  BanRuleCreatePayload,
  BanRuleDetail,
  BanRuleListResponse,
  BanRuleTestPayload,
  BanRuleUpdatePayload,
  ChapterLexiconScanResponse,
  EnrichNotesPayload,
  EnrichNotesResponse,
  ImportBucket,
  ImportCommitPayload,
  ImportCommitResponse,
  ImportPreviewPageResponse,
  ImportPreviewResponse,
  LexiconCreatePayload,
  LexiconDetail,
  LexiconListResponse,
  LexiconTermCreatePayload,
  LexiconTermItem,
  LexiconTermsBatchAddResponse,
  LexiconTermsPageResponse,
  LexiconTermUpdatePayload,
  LexiconUpdatePayload,
  ProjectLexiconConfigResponse,
  ProjectLexiconConfigUpdatePayload,
  ProjectLexiconExemptResponse,
  ProjectLexiconBatchExemptResponse,
  ProjectLexiconScanResponse,
  UpstreamCheckResponse,
  UpstreamSyncResponse,
} from '../types/lexicon';

const enc = encodeURIComponent;

export interface LexiconTermsQuery {
  q?: string;
  category?: string;
  enabled?: boolean;
  page?: number;
  page_size?: number;
}

export interface ImportPreviewQuery {
  bucket?: ImportBucket;
  q?: string;
  page?: number;
  page_size?: number;
}

export const lexiconApi = {
  // ==================== 词库 ====================

  listLexicons: () =>
    api.get<unknown, LexiconListResponse>('/lexicons'),

  getLexicon: (lexiconKey: string) =>
    api.get<unknown, LexiconDetail>(`/lexicons/${enc(lexiconKey)}`),

  createLexicon: (payload: LexiconCreatePayload) =>
    api.post<unknown, LexiconDetail>('/lexicons', payload),

  updateLexicon: (lexiconKey: string, payload: LexiconUpdatePayload) =>
    api.put<unknown, LexiconDetail>(`/lexicons/${enc(lexiconKey)}`, payload),

  deleteLexicon: (lexiconKey: string, force?: boolean) =>
    api.delete<unknown, { deleted: boolean; lexicon_key: string; stripped_rules: string[] }>(
      `/lexicons/${enc(lexiconKey)}?force=${Boolean(force)}`,
    ),

  resetLexicon: (lexiconKey: string) =>
    api.post<unknown, { reset: boolean; lexicon_key: string }>(
      `/lexicons/${enc(lexiconKey)}/reset`,
    ),

  listTerms: (lexiconKey: string, params?: LexiconTermsQuery) =>
    api.get<unknown, LexiconTermsPageResponse>(
      `/lexicons/${enc(lexiconKey)}/terms`,
      { params },
    ),

  addTerms: (lexiconKey: string, terms: LexiconTermCreatePayload[]) =>
    api.post<unknown, LexiconTermsBatchAddResponse>(
      `/lexicons/${enc(lexiconKey)}/terms`,
      { terms },
    ),

  updateTerm: (lexiconKey: string, termId: string, payload: LexiconTermUpdatePayload) =>
    api.put<unknown, LexiconTermItem>(
      `/lexicons/${enc(lexiconKey)}/terms/${enc(termId)}`,
      payload,
    ),

  deleteTerm: (lexiconKey: string, termId: string) =>
    api.delete<unknown, { deleted: boolean; term_count: number }>(
      `/lexicons/${enc(lexiconKey)}/terms/${enc(termId)}`,
    ),

  previewImport: (file: File, targetLexiconKey?: string, maxLen?: number) => {
    const formData = new FormData();
    formData.append('file', file);
    if (targetLexiconKey) {
      formData.append('target_lexicon_key', targetLexiconKey);
    }
    if (typeof maxLen === 'number') {
      formData.append('max_len', String(maxLen));
    }
    return api.post<unknown, ImportPreviewResponse>('/lexicons/import/preview', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
  },

  queryImportPreview: (importToken: string, params?: ImportPreviewQuery) =>
    api.get<unknown, ImportPreviewPageResponse>(
      `/lexicons/import/preview/${enc(importToken)}`,
      { params },
    ),

  commitImport: (lexiconKey: string, payload: ImportCommitPayload) =>
    api.post<unknown, ImportCommitResponse>(
      `/lexicons/${enc(lexiconKey)}/import/commit`,
      payload,
    ),

  enrichNotes: (lexiconKey: string, payload?: EnrichNotesPayload) =>
    api.post<unknown, EnrichNotesResponse>(
      `/lexicons/${enc(lexiconKey)}/enrich-notes`,
      payload ?? {},
    ),

  exportLexicon: (lexiconKey: string, format: 'json' | 'txt' | 'rime') =>
    api.get<unknown, string>(
      `/lexicons/${enc(lexiconKey)}/export?format=${format}`,
      { responseType: 'text' },
    ),

  checkUpstream: () =>
    api.get<unknown, UpstreamCheckResponse>('/lexicons/upstream/check'),

  syncUpstream: (targets: 'all' | string[]) =>
    api.post<unknown, UpstreamSyncResponse>('/lexicons/upstream/sync', { targets }),

  // ==================== 禁词规则 ====================

  listRules: () =>
    api.get<unknown, BanRuleListResponse>('/lexicon-rules'),

  getRule: (ruleKey: string) =>
    api.get<unknown, BanRuleDetail>(`/lexicon-rules/${enc(ruleKey)}`),

  createRule: (payload: BanRuleCreatePayload) =>
    api.post<unknown, BanRuleDetail>('/lexicon-rules', payload),

  updateRule: (ruleKey: string, payload: BanRuleUpdatePayload) =>
    api.put<unknown, BanRuleDetail>(`/lexicon-rules/${enc(ruleKey)}`, payload),

  deleteRule: (ruleKey: string) =>
    api.delete<unknown, { deleted: boolean; rule_key: string }>(
      `/lexicon-rules/${enc(ruleKey)}`,
    ),

  resetRule: (ruleKey: string) =>
    api.post<unknown, { reset: boolean; rule_key: string }>(
      `/lexicon-rules/${enc(ruleKey)}/reset`,
    ),

  testRule: (payload: BanRuleTestPayload) =>
    api.post<unknown, ChapterLexiconScanResponse>('/lexicon-rules/test', payload),

  // ==================== 项目级配置与体检 ====================

  getProjectConfig: (projectId: string) =>
    api.get<unknown, ProjectLexiconConfigResponse>(
      `/projects/${enc(projectId)}/lexicon-config`,
    ),

  updateProjectConfig: (projectId: string, payload: ProjectLexiconConfigUpdatePayload) =>
    api.put<unknown, ProjectLexiconConfigResponse>(
      `/projects/${enc(projectId)}/lexicon-config`,
      payload,
    ),

  exemptProjectTerm: (projectId: string, term: string) =>
    api.post<unknown, ProjectLexiconExemptResponse>(
      `/projects/${enc(projectId)}/lexicon-exempt`,
      { term },
    ),

  exemptProjectTermsBatch: (projectId: string, terms: string[]) =>
    api.post<unknown, ProjectLexiconBatchExemptResponse>(
      `/projects/${enc(projectId)}/lexicon-exempt-batch`,
      { terms },
    ),

  scanChapter: (projectId: string, chapterId: string) =>
    api.post<unknown, ChapterLexiconScanResponse>(
      `/projects/${enc(projectId)}/chapters/${enc(chapterId)}/lexicon-scan`,
    ),

  scanProject: (projectId: string) =>
    api.post<unknown, ProjectLexiconScanResponse>(
      `/projects/${enc(projectId)}/lexicon-scan`,
    ),
};

export default lexiconApi;
