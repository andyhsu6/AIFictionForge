import api from './api';

export type RefreshMode = 'incremental' | 'full';
export type RefreshAction = 'add' | 'change' | 'preserved' | 'rejected' | 'same';
export type RefreshPreservedReason = 'no_snapshot' | 'user_edited';

export interface RefreshEstimate {
  mode: RefreshMode;
  through_chapter: number;
  entities_total: number;
  candidates: number;
  no_mention: number;
  chunks: number;
  calls_min: number;
  calls_max: number;
}

export interface RefreshField {
  field: string;
  old: string | null;
  new: string | null;
  action: RefreshAction;
  quality_warnings?: string[];
  preserved_reason?: RefreshPreservedReason;
}

export interface RefreshEntity {
  id: string;
  name: string;
  kind: string;
  fingerprint: string;
  fields: RefreshField[];
  facts_delta: unknown;
  stats: Record<string, number>;
}

export interface RefreshSkippedBatch {
  chapter_numbers: number[];
  code: string;
  characters?: string[];
}

export interface RefreshPlan {
  plan_version: number;
  mode: RefreshMode;
  from_chapter: number;
  through_chapter: number;
  created_at: string;
  summary: {
    add: number;
    change: number;
    preserved: number;
    preserved_no_snapshot?: number;
    rejected: number;
    same: number;
    entities: number;
    no_mention: number;
    skipped_batches: number;
  };
  /** 未完成的批次；旧计划没有该字段（可选，读不到时按空数组处理）。 */
  skipped?: RefreshSkippedBatch[];
  entities: RefreshEntity[];
}

export interface RefreshApplyResult {
  applied: number;
  fields_written: number;
  stale: Array<{ id: string; name: string; fields?: string[] }>;
  facts_merged: number;
  busy?: boolean;
}

/**
 * 逐字段应用范围：只写入选中实体的选中字段。
 * 省略该参数时后端沿用旧行为（应用整份计划）。
 */
export interface RefreshApplySelection {
  entity_id: string;
  fields: string[];
  overrides?: Record<string, string>;
}

export interface RefreshMergeFieldRequest {
  entity_id: string;
  field: string;
  old_value: string;
  new_value: string;
}

export interface RefreshMergeFieldResponse {
  merged_text: string;
}

export interface RefreshTaskResponse {
  id?: string;
  task_id?: string;
  task_type: string;
}

/** 最近一次预览的可恢复状态（轻量端点，不含 plan 正文）。 */
export type RefreshPlanStaleReason = 'expired' | 'project_changed' | 'plan_missing' | 'stalled';

export interface RefreshPlanStatus {
  task_id: string;
  status: 'pending' | 'running' | 'completed' | 'failed' | 'cancelled';
  mode: RefreshMode;
  from_chapter: number;
  through_chapter: number | null;
  plan_created_at: string | null;
  expires_at: string | null;
  applied_at: string | null;
  stale_reason: RefreshPlanStaleReason | null;
  resumable: boolean;
  summary: RefreshPlan['summary'] | null;
}

export const profileRefreshApi = {
  estimate: (projectId: string, mode: RefreshMode, fromChapter: number) =>
    api.get<unknown, RefreshEstimate>(`/projects/${projectId}/characters/refresh-estimate`, {
      params: { mode, from_chapter: fromChapter },
    }),
  preview: (projectId: string, mode: RefreshMode, fromChapter: number) =>
    api.post<unknown, RefreshTaskResponse>(`/projects/${projectId}/characters/refresh-preview`, {
      mode,
      from_chapter: fromChapter,
    }),
  apply: (projectId: string, previewTaskId: string, selection?: RefreshApplySelection[]) =>
    api.post<unknown, RefreshApplyResult>(`/projects/${projectId}/characters/refresh-apply`, {
      preview_task_id: previewTaskId,
      // 无 selection 时保持旧请求体形状（后端按整份计划应用）。
      ...(selection ? { selection } : {}),
    }),
  mergeField: (projectId: string, payload: RefreshMergeFieldRequest) =>
    api.post<unknown, RefreshMergeFieldResponse>(
      `/projects/${projectId}/characters/refresh-merge-field`,
      payload,
    ),
  /** 最近一次预览能否恢复：只回元数据，plan 仍走 GET /tasks/{id}。 */
  latestPlan: (projectId: string) =>
    api.get<unknown, RefreshPlanStatus | null>(
      `/projects/${projectId}/characters/refresh-plan/latest`,
    ),
};
