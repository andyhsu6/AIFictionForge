/**
 * 后台任务服务 - 轮询任务进度，替代SSE
 */
import i18n from '../i18n';
import { mapErrorPayload, mapTaskStatusMessage, isUnauthenticatedError } from './errorMapper';

const API_BASE = '/api/tasks';

interface ApiErrorEnvelope {
  detail?: string | null;
  code?: string | null;
  params?: Record<string, unknown> | null;
  /**
   * Original diagnostic text (backend task 14a `raw` channel). Debug/detail
   * views only — it never wins display precedence: mapErrorPayload localizes
   * from `code` and only falls back to `detail` for code-less legacy payloads.
   */
  raw?: string | null;
}

async function envelopeFromFailedResponse(response: Response): Promise<ApiErrorEnvelope> {
  try {
    const body = await response.json();
    if (body && typeof body === 'object') {
      return {
        detail: typeof body.detail === 'string' ? body.detail : null,
        code: typeof body.code === 'string' ? body.code : null,
        params: body.params && typeof body.params === 'object' ? body.params : null,
        raw: typeof body.raw === 'string' ? body.raw : null,
      };
    }
  } catch {
    // Non-JSON body → envelope stays empty, status fallback applies.
  }
  return {};
}

type TaskErrorKey =
  | 'task.queryStatusFailed'
  | 'task.listFailed'
  | 'task.batchListFailed'
  | 'task.cancelBatchFailed'
  | 'task.cancelFailed'
  | 'task.clearFailed'
  | 'task.deleteFailed'
  | 'task.createFailed'
  | 'task.createChapterFailed'
  | 'task.failed'
  | 'task.cancelled';

export interface TaskRequestError extends Error {
  /** HTTP 状态码；调用方据此区分鉴权失效与普通失败 */
  status: number;
  code: string | null;
}

function taskRequestError(actionKey: TaskErrorKey, envelope: ApiErrorEnvelope, statusText: string, status: number): TaskRequestError {
  const action = i18n.t(actionKey, { ns: 'errors' });
  const message = envelope.code || envelope.detail
    ? `${action}: ${mapErrorPayload({ ...envelope, status })}`
    : `${action}: ${statusText}`;
  const error = new Error(message) as TaskRequestError;
  error.status = status;
  error.code = envelope.code ?? null;
  return error;
}

/**
 * 该失败是否等于「会话已失效」。
 *
 * 本模块走裸 fetch，不经过 `api.ts` 的 axios 响应拦截器，所以那里的
 * 「401 → 跳 /login」不会生效。轮询调用方必须自己判定并停止刷新，
 * 否则面板会一直拿 401、一直重试、永远显示旧状态。
 */
export function isTaskAuthError(error: unknown): boolean {
  const status = (error as { status?: number } | null)?.status;
  const code = (error as { code?: string | null } | null)?.code ?? null;
  return isUnauthenticatedError(code, status);
}

export interface TaskStatus {
  id: string;
  task_type: string;
  project_id: string;
  conversation_id?: string | null;
  status: 'pending' | 'running' | 'completed' | 'completed_with_analysis_pending' | 'failed' | 'cancelled';
  progress: number; // 0-100
  status_message: string | null;
  status_code?: string | null;
  status_params?: Record<string, unknown> | null;
  progress_details: {
    stage?: string;
    message?: string;
    current_chars?: number;
    retry_count?: number;
    queue_size?: number;
    chapter_id?: string;
    chapter_number?: number | null;
    chapter_title?: string | null;
    completed?: number;
    total?: number;
    current_chapter_number?: number | null;
    // PR-2b agent_plan runner `_details()` 的计划键（顶层；取消信息嵌套在 cancel 下）。
    steps_total?: number;
    steps_done?: number;
    failed_at_step?: number | null;
    failed_chapters?: BatchChapterIssue[];
    analysis_failed_chapters?: BatchChapterIssue[];
    cancel?: {
      requested?: boolean;
      reason?: string | null;
      cancelled_sub_tasks?: string[];
      uncancellable_sub_tasks?: string[];
    } | null;
  } | null;
  error_message: string | null;
  task_result: Record<string, unknown> | null;
  retry_count: number;
  cancel_requested: boolean;
  created_at: string | null;
  started_at: string | null;
  completed_at: string | null;
  updated_at: string | null;
  archived_at?: string | null;
  /** 计划任务原始输入（objective / steps / tool_call_id）；其它任务为 null */
  task_input?: Record<string, unknown> | null;
  affected_resources: string[];
  can_cancel: boolean;
  can_delete: boolean;
}

export interface TaskListResponse {
  items: TaskStatus[];
}

/**
 * 批量生成任务状态
 */
export interface BatchTaskStatus {
  batch_id: string;
  status: 'pending' | 'running' | 'completed' | 'completed_with_analysis_pending' | 'failed' | 'cancelled';
  total: number;
  completed: number;
  current_chapter_id: string | null;
  current_chapter_number: number | null;
  failed_chapters?: BatchChapterIssue[];
  analysis_failed_chapters?: BatchChapterIssue[];
  error_message?: string | null;
  created_at: string | null;
  started_at: string | null;
}

export interface BatchChapterIssue {
  chapter_id?: string;
  chapter_number: number;
  title?: string;
  error: string;
  retry_count?: number;
  stage?: string;
}

interface ActiveBatchTaskResponse {
  has_active_task: boolean;
  task: BatchTaskStatus | null;
}

/**
 * 查询任务状态
 */
export async function getTaskStatus(taskId: string): Promise<TaskStatus> {
  const response = await fetch(`${API_BASE}/${taskId}`);
  if (!response.ok) {
    throw taskRequestError('task.queryStatusFailed', await envelopeFromFailedResponse(response), response.statusText, response.status);
  }
  return response.json();
}

/**
 * 获取项目的任务列表
 */
export async function getProjectTasks(
  projectId: string,
  taskType?: string,
  limit: number = 20
): Promise<TaskListResponse> {
  const params = new URLSearchParams({ project_id: projectId, limit: String(limit) });
  if (taskType) params.set('task_type', taskType);
  const response = await fetch(`${API_BASE}?${params}`);
  if (!response.ok) {
    throw taskRequestError('task.listFailed', await envelopeFromFailedResponse(response), response.statusText, response.status);
  }
  return response.json();
}

/**
 * 获取项目活跃的批量生成任务
 */
export async function getActiveBatchTasks(projectId: string): Promise<BatchTaskStatus[]> {
  const response = await fetch(`/api/chapters/project/${projectId}/batch-generate/active`);
  if (!response.ok) {
    throw taskRequestError('task.batchListFailed', await envelopeFromFailedResponse(response), response.statusText, response.status);
  }
  const data: ActiveBatchTaskResponse = await response.json();
  return data.has_active_task && data.task ? [data.task] : [];
}

/**
 * 取消批量生成任务
 */
export async function cancelBatchTask(batchId: string): Promise<void> {
  const response = await fetch(`/api/chapters/batch-generate/${batchId}/cancel`, { method: 'POST' });
  if (!response.ok) {
    throw taskRequestError('task.cancelBatchFailed', await envelopeFromFailedResponse(response), response.statusText, response.status);
  }
}

/**
 * 取消任务
 */
export async function cancelTask(taskId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/${taskId}/cancel`, { method: 'POST' });
  if (!response.ok) {
    throw taskRequestError('task.cancelFailed', await envelopeFromFailedResponse(response), response.statusText, response.status);
  }
}

/**
 * 清理项目已结束的任务记录
 */
export async function clearProjectTasks(projectId: string): Promise<{ deleted_count: number }> {
  const response = await fetch(`${API_BASE}/project/${projectId}/clear`, { method: 'DELETE' });
  if (!response.ok) {
    throw taskRequestError('task.clearFailed', await envelopeFromFailedResponse(response), response.statusText, response.status);
  }
  return response.json();
}

/**
 * 删除任务记录
 */
export async function deleteTask(taskId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/${taskId}`, { method: 'DELETE' });
  if (!response.ok) {
    throw taskRequestError('task.deleteFailed', await envelopeFromFailedResponse(response), response.statusText, response.status);
  }
}

export type TaskProgressCallback = (status: TaskStatus) => void;
export type TaskCompleteCallback = (result: TaskStatus) => void;
export type TaskErrorCallback = (error: string, status: TaskStatus) => void;

/**
 * 轮询任务直到完成
 * 
 * @param taskId 任务ID
 * @param onProgress 进度回调
 * @param onComplete 完成回调
 * @param onError 错误回调
 * @param intervalMs 轮询间隔（毫秒），默认2000
 * @returns 取消轮询的函数
 */
export function pollTaskUntilComplete(
  taskId: string,
  onProgress: TaskProgressCallback,
  onComplete: TaskCompleteCallback,
  onError: TaskErrorCallback,
  intervalMs: number = 2000
): () => void {
  let cancelled = false;
  let timerId: ReturnType<typeof setTimeout>;

  const poll = async () => {
    if (cancelled) return;

    try {
      const status = await getTaskStatus(taskId);

      if (cancelled) return;

      onProgress(status);

      if (status.status === 'completed') {
        onComplete(status);
        return;
      }

      if (status.status === 'failed') {
        // Task 14a: the mapped (localized) status wins; error_message is raw
        // backend text and no longer leaks to the default display. Legacy
        // NULL-code rows still pass status_message through verbatim.
        const detail = mapTaskStatusMessage(status) || i18n.t('task.failed', { ns: 'errors' });
        onError(detail, status);
        return;
      }

      if (status.status === 'cancelled') {
        onError(i18n.t('task.cancelled', { ns: 'errors' }), status);
        return;
      }

      // 继续轮询（运行中时加快轮询频率）
      const nextInterval = status.status === 'running' ? intervalMs : intervalMs * 2;
      timerId = setTimeout(poll, nextInterval);
    } catch (err) {
      if (!cancelled) {
        onError(err instanceof Error ? err.message : i18n.t('task.queryStatusFailed', { ns: 'errors' }), {} as TaskStatus);
      }
    }
  };

  // 立即开始第一次轮询
  timerId = setTimeout(poll, 0);

  // 返回取消函数
  return () => {
    cancelled = true;
    clearTimeout(timerId);
  };
}

/**
 * 请求后台生成大纲并轮询进度
 * 
 * @param data 请求参数（同原来的generate-stream）
 * @param onProgress 进度回调
 * @param onComplete 完成回调
 * @param onError 错误回调
 * @returns 取消函数（同时取消轮询和后台任务）
 */
export async function generateOutlineBackground(
  data: unknown,
  onProgress: TaskProgressCallback,
  onComplete: TaskCompleteCallback,
  onError: TaskErrorCallback
): Promise<() => void> {
  // 1. 创建后台任务
  const response = await fetch('/api/outlines/generate', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });

  if (!response.ok) {
    const envelope = await envelopeFromFailedResponse(response);
    onError(
      envelope.code || envelope.detail
        ? mapErrorPayload({ ...envelope, status: response.status })
        : i18n.t('task.createFailed', { ns: 'errors' }),
      {} as TaskStatus
    );
    return () => {};
  }

  const { task_id } = await response.json();

  // 2. 开始轮询
  const cancelPolling = pollTaskUntilComplete(task_id, onProgress, onComplete, onError);

  // 3. 返回统一的取消函数（取消轮询 + 取消后台任务）
  return () => {
    cancelPolling();
    cancelTask(task_id).catch(() => {});
  };
}

export async function generateOutlineMetadataBackground(
  data: unknown,
  onProgress?: TaskProgressCallback,
  onComplete?: TaskCompleteCallback,
  onError?: TaskErrorCallback
): Promise<() => void> {
  const progress = onProgress || (() => {});
  const complete = onComplete || (() => {});
  const error = onError || (() => {});
  const response = await fetch('/api/outlines/complete-metadata-background', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });

  if (!response.ok) {
    const envelope = await envelopeFromFailedResponse(response);
    error(
      envelope.code || envelope.detail
        ? mapErrorPayload({ ...envelope, status: response.status })
        : i18n.t('task.createFailed', { ns: 'errors' }),
      {} as TaskStatus
    );
    return () => {};
  }

  const { task_id } = await response.json();
  const cancelPolling = pollTaskUntilComplete(task_id, progress, complete, error);

  return () => {
    cancelPolling();
    cancelTask(task_id).catch(() => {});
  };
}

/**
 * 请求后台生成章节内容并轮询进度
 * 关闭浏览器不影响生成，生成完成后内容自动保存到数据库
 */
export async function generateChapterBackground(
  chapterId: string,
  options: {
    style_id?: number | null;
    target_word_count?: number;
    model?: string | null;
    narrative_perspective?: string | null;
    enable_mcp?: boolean;
    enable_contract_l2?: boolean;
  },
  onProgress: TaskProgressCallback,
  onComplete: TaskCompleteCallback,
  onError: TaskErrorCallback
): Promise<() => void> {
  const response = await fetch(`/api/chapters/${chapterId}/generate-background`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(options),
  });

  if (!response.ok) {
    const envelope = await envelopeFromFailedResponse(response);
    onError(
      envelope.code || envelope.detail
        ? mapErrorPayload({ ...envelope, status: response.status })
        : i18n.t('task.createChapterFailed', { ns: 'errors' }),
      {} as TaskStatus
    );
    return () => {};
  }

  const { task_id } = await response.json();
  const cancelPolling = pollTaskUntilComplete(task_id, onProgress, onComplete, onError);

  return () => {
    cancelPolling();
    cancelTask(task_id).catch(() => {});
  };
}
