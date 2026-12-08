import api from './api';

export type RefreshMode = 'incremental' | 'full';
export type RefreshAction = 'add' | 'change' | 'preserved' | 'rejected' | 'same';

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
}

export interface RefreshTaskResponse {
  id?: string;
  task_id?: string;
  task_type: string;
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
};
