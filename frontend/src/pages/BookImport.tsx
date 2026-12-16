import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  Alert,
  Button,
  Card,
  Col,
  Collapse,
  Empty,
  Input,
  InputNumber,
  List,
  App,
  Popconfirm,
  Progress,
  Row,
  Select,
  Space,
  Spin,
  Steps,
  Tag,
  Typography,
  Upload,
  theme,
} from 'antd';
import type { UploadFile } from 'antd/es/upload/interface';
import { InboxOutlined, PlayCircleOutlined, ReloadOutlined, StopOutlined, WarningOutlined, RedoOutlined } from '@ant-design/icons';
import { bookImportApi } from '../services/api';
import { mapErrorPayload, mapTaskStatusMessage } from '../services/errorMapper';
import { resolveImportWarningText } from '../utils/importWarnings';
import { resolveStepLabel } from '../utils/importStepLabels';
import {
  SHORT_CHAPTER_THRESHOLD,
  deletePreviewChapter,
  mergePreviewChapter,
} from '../utils/bookImportPreviewOps';
import type {
  BookImportApplyPayload,
  BookImportExtractMode,
  BookImportPreview,
  BookImportResult,
  BookImportSkippedChapter,
  BookImportSkippedScope,
  BookImportStepFailure,
  BookImportTask,
} from '../types';
import { Trans, useTranslation } from 'react-i18next';
import { markImportedProject } from '../components/healthCheck/useHealthTriggers';

const { Text, Title } = Typography;
const { Dragger } = Upload;
const { TextArea } = Input;

const BOOK_IMPORT_CACHE_KEY = 'book_import_page_cache_v1';

type BookImportPageCache = {
  taskId: string | null;
  taskStatus: BookImportTask | null;
  preview: BookImportPreview | null;
  applyProgress: number;
  applyMessage: string;
  applyError: string | null;
  isApplyComplete: boolean;
  /** 上游审核跳过章节（issue #168）：刷新后仍要能明示跳过范围 */
  skippedChapters?: BookImportSkippedChapter[];
  extractMode: BookImportExtractMode;
  tailChapterCount: number;
  cachedAt: number;
};

function loadBookImportCache(): BookImportPageCache | null {
  try {
    const raw = localStorage.getItem(BOOK_IMPORT_CACHE_KEY);
    if (!raw) return null;
    return JSON.parse(raw) as BookImportPageCache;
  } catch (error) {
    console.warn('读取拆书页面缓存失败:', error);
    return null;
  }
}

function saveBookImportCache(cache: BookImportPageCache) {
  try {
    localStorage.setItem(BOOK_IMPORT_CACHE_KEY, JSON.stringify(cache));
  } catch (error) {
    const isQuotaExceeded =
      error instanceof DOMException &&
      (error.name === 'QuotaExceededError' || error.name === 'NS_ERROR_DOM_QUOTA_REACHED');

    if (isQuotaExceeded) {
      // 发生容量溢出时降级为轻量缓存（不保存预览正文），避免持续报错
      try {
        const lightweightCache: BookImportPageCache = {
          ...cache,
          preview: null,
        };
        localStorage.setItem(BOOK_IMPORT_CACHE_KEY, JSON.stringify(lightweightCache));
        return;
      } catch (fallbackError) {
        console.warn('写入轻量拆书页面缓存失败:', fallbackError);
        try {
          localStorage.removeItem(BOOK_IMPORT_CACHE_KEY);
        } catch {
          // ignore
        }
      }
    }

    console.warn('写入拆书页面缓存失败:', error);
  }
}

function clearBookImportCache() {
  try {
    localStorage.removeItem(BOOK_IMPORT_CACHE_KEY);
  } catch (error) {
    console.warn('清理拆书页面缓存失败:', error);
  }
}

function isNotFoundError(error: unknown): boolean {
  if (!error || typeof error !== 'object') return false;
  const maybeError = error as { response?: { status?: number } };
  return maybeError.response?.status === 404;
}

/** 上游审核跳过的章节（issue #168）：只带章节号与 scope，缺失/异常时按空列表处理。 */
function readSkippedChapters(raw: unknown): BookImportSkippedChapter[] {
  return Array.isArray(raw) ? (raw as BookImportSkippedChapter[]) : [];
}

export default function BookImport() {
  const { message } = App.useApp();
  const navigate = useNavigate();
  const { t } = useTranslation('bookImport');
  const { token } = theme.useToken();
  const isMobile = window.innerWidth <= 768;
  const [file, setFile] = useState<File | null>(null);
  const [extractMode, setExtractMode] = useState<BookImportExtractMode>('tail');
  const [tailChapterCount, setTailChapterCount] = useState(10);

  const [taskId, setTaskId] = useState<string | null>(null);
  const [taskStatus, setTaskStatus] = useState<BookImportTask | null>(null);
  const [preview, setPreview] = useState<BookImportPreview | null>(null);

  const [creatingTask, setCreatingTask] = useState(false);
  const [loadingPreview, setLoadingPreview] = useState(false);
  const [applying, setApplying] = useState(false);
  const [applyProgress, setApplyProgress] = useState(0);
  const [applyMessage, setApplyMessage] = useState('');
  const [applyError, setApplyError] = useState<string | null>(null);
  const [isApplyComplete, setIsApplyComplete] = useState(false);
  const [cacheReady, setCacheReady] = useState(false);
  const [importResult, setImportResult] = useState<BookImportResult | null>(null);

  // 步骤级失败和重试相关状态
  const [failedSteps, setFailedSteps] = useState<BookImportStepFailure[]>([]);
  const [skippedChapters, setSkippedChapters] = useState<BookImportSkippedChapter[]>([]);
  const [retrying, setRetrying] = useState(false);
  const [retryProgress, setRetryProgress] = useState(0);
  const [retryMessage, setRetryMessage] = useState('');
  const importedProjectId = useRef<string | null>(null);

  const isTaskTerminal = useMemo(() => {
    return !!taskStatus && ['completed', 'failed', 'cancelled'].includes(taskStatus.status);
  }, [taskStatus]);

  const currentStep = useMemo(() => {
    if (!taskId) return 0;
    if (taskStatus && ['pending', 'running'].includes(taskStatus.status)) return 1;
    if (applying || isApplyComplete) return 3; // 新增生成导入步骤
    if (preview) return 2;
    return 1;
  }, [taskId, taskStatus, preview, applying, isApplyComplete]);

  const canRestart = useMemo(() => {
    return Boolean(
      file ||
      taskId ||
      taskStatus ||
      preview ||
      applyProgress > 0 ||
      applyMessage ||
      applyError ||
      isApplyComplete ||
      failedSteps.length > 0 ||
      retrying
    );
  }, [
    file,
    taskId,
    taskStatus,
    preview,
    applyProgress,
    applyMessage,
    applyError,
    isApplyComplete,
    failedSteps,
    retrying,
  ]);

  const normalizedTailChapterCount = useMemo(
    () => Math.max(5, Math.ceil(tailChapterCount / 5) * 5),
    [tailChapterCount]
  );
  const effectiveExtractMode = useMemo<BookImportExtractMode>(
    () => (normalizedTailChapterCount > 50 ? 'full' : extractMode),
    [extractMode, normalizedTailChapterCount]
  );
  const rangeLocked = Boolean(taskId || taskStatus || preview || creatingTask || applying || retrying);

  const stepItems = [
    { title: t('step.upload') },
    { title: t('step.parsing') },
    { title: t('step.preview') },
    { title: t('step.generate') },
  ];
  const currentStepText = stepItems[currentStep]?.title || t('step.upload');

  useEffect(() => {
    let cancelled = false;

    const restore = async () => {
      const cache = loadBookImportCache();
      if (cache) {
        // 不按时间硬过期：缓存是否仍有效由后端决定（轮询/取预览返回 404 时才清理）。
        // 以前的 6 小时 TTL 会在长空闲后提前丢掉唯一一份 taskId（issue #155）。
        setTaskId(cache.taskId);
        setTaskStatus(cache.taskStatus);
        setPreview(cache.preview);
        setApplyProgress(cache.applyProgress);
        setApplyError(cache.applyError);
        setIsApplyComplete(cache.isApplyComplete);
        setSkippedChapters(readSkippedChapters(cache.skippedChapters));
        setExtractMode(cache.extractMode ?? 'tail');
        setTailChapterCount(cache.tailChapterCount ?? 10);
        setApplyMessage(
          cache.applyMessage || (cache.applyProgress > 0 && !cache.isApplyComplete
            ? t('msg.restoreHint')
            : '')
        );
        message.info(t('toast.cacheRestored'));
      } else {
        // 本地没有缓存（浏览器重启/新标签页/重新登录）：向后端查询未完成的任务，
        // 避免已解析并生成好预览的导入被迫重做。
        try {
          const active = await bookImportApi.getActiveTask();
          if (active?.task_id && !cancelled) {
            setTaskId(active.task_id);
            if (active.applied) {
              // 已落库但还有失败步骤：直接进生成结果页，保留重试入口
              setIsApplyComplete(true);
              setApplyProgress(100);
              setApplyMessage(t('msg.importDone'));
            }
            message.info(t('toast.cacheRestored'));
          }
        } catch (error) {
          console.warn('查询未完成的拆书任务失败:', error);
        }
      }

      if (!cancelled) setCacheReady(true);
    };

    restore();
    return () => {
      cancelled = true;
    };
  }, [message, t]);

  useEffect(() => {
    if (!cacheReady) return;

    // 导入完成后必须清理缓存，避免后续回到页面时恢复到旧任务状态
    if (isApplyComplete) {
      clearBookImportCache();
      return;
    }

    const hasCacheData = Boolean(
      taskId ||
      taskStatus ||
      preview ||
      applyError ||
      applyProgress > 0 ||
      applyMessage
    );

    if (!hasCacheData) {
      clearBookImportCache();
      return;
    }

    saveBookImportCache({
      taskId,
      taskStatus,
      // preview 含完整章节正文，体积大，容易触发 sessionStorage 配额限制
      // 页面恢复时可根据 taskId + taskStatus 重新拉取 preview
      preview: null,
      applyProgress,
      applyMessage,
      applyError,
      isApplyComplete,
      skippedChapters,
      extractMode,
      tailChapterCount,
      cachedAt: Date.now(),
    });
  }, [
    cacheReady,
    taskId,
    taskStatus,
    preview,
    applyProgress,
    applyMessage,
    applyError,
    isApplyComplete,
    skippedChapters,
    extractMode,
    tailChapterCount,
  ]);

  useEffect(() => {
    if (!taskId) return;
    if (isTaskTerminal) return;

    const timer = setInterval(async () => {
      try {
        const status = await bookImportApi.getTaskStatus(taskId);
        setTaskStatus(status);
      } catch (error) {
        console.error('轮询任务状态失败:', error);
        if (isNotFoundError(error)) {
          clearBookImportCache();
          setTaskId(null);
          setTaskStatus(null);
          setPreview(null);
          setApplyProgress(0);
          setApplyMessage('');
          setApplyError(null);
          setIsApplyComplete(false);
          message.warning(t('toast.taskInvalid'));
        }
      }
    }, 1500);

    return () => clearInterval(timer);
  }, [taskId, isTaskTerminal, message, t]);

  useEffect(() => {
    const fetchPreview = async () => {
      if (!taskId || !taskStatus) return;
      if (taskStatus.status !== 'completed' || preview || isApplyComplete || applying) return;

      const isPreviewMissingError = (err: unknown): boolean => {
        if (!err || typeof err !== 'object') return false;
        const response = (err as {
          response?: { status?: number; data?: { code?: string } };
        }).response;
        return response?.status === 500 && response?.data?.code === 'internal.import_preview_missing';
      };

      if (applyProgress > 0) {
        // 刷新恢复到应用中途：先与后端对账，避免任务已应用并清空 preview 后回源 500
        try {
          const active = await bookImportApi.getActiveTask();
          if (active?.task_id === taskId && active.applied) {
            try {
              const status = await bookImportApi.getTaskStatus(taskId);
              setTaskStatus(status);
            } catch (statusError) {
              console.warn('恢复任务状态失败:', statusError);
            }
            setIsApplyComplete(true);
            setApplyProgress(100);
            setApplyMessage(t('msg.importDone'));
            return;
          }
          if (!active) {
            // 已应用成功且无失败步骤时后端不再返回 active 任务；以任务态确认后收口
            try {
              const status = await bookImportApi.getTaskStatus(taskId);
              if (status.status === 'completed') {
                setTaskStatus(status);
                setIsApplyComplete(true);
                setApplyProgress(100);
                setApplyMessage(t('msg.importDone'));
                return;
              }
            } catch (statusError) {
              if (isNotFoundError(statusError)) {
                clearBookImportCache();
                setTaskId(null);
                setTaskStatus(null);
                setPreview(null);
                setApplyProgress(0);
                setApplyMessage('');
                setApplyError(null);
                setIsApplyComplete(false);
                message.warning(t('toast.taskInvalid'));
                return;
              }
            }
          }
        } catch (reconcileError) {
          console.warn('对账拆书应用状态失败:', reconcileError);
        }
      }

      try {
        setLoadingPreview(true);
        const data = await bookImportApi.getPreview(taskId);
        setPreview(data);
      } catch (error) {
        console.error('获取预览失败:', error);
        if (isNotFoundError(error)) {
          clearBookImportCache();
          setTaskId(null);
          setTaskStatus(null);
          setPreview(null);
          setApplyProgress(0);
          setApplyMessage('');
          setApplyError(null);
          setIsApplyComplete(false);
          message.warning(t('toast.previewMissing'));
        } else if (isPreviewMissingError(error)) {
          // 阶段 A 已落库后的刷新竞态：按已完成态收口，避免卡死在无预览状态
          try {
            const status = await bookImportApi.getTaskStatus(taskId);
            setTaskStatus(status);
          } catch (statusError) {
            console.warn('恢复任务状态失败:', statusError);
          }
          clearBookImportCache();
          setIsApplyComplete(true);
          setApplyProgress(100);
          setApplyMessage(t('msg.importDone'));
        } else {
          message.error(t('toast.previewFailed'));
        }
      } finally {
        setLoadingPreview(false);
      }
    };

    fetchPreview();
  }, [taskId, taskStatus, preview, message, t, isApplyComplete, applying, applyProgress]);

  useEffect(() => {
    // 页面恢复（刷新/重新登录/换标签）后，失败步骤只存在于后端任务里；
    // 轮询拿到 status 后补回，用户才能看到重试入口（issue #155）。
    const restored = taskStatus?.failed_steps;
    if (restored?.length && failedSteps.length === 0) {
      setFailedSteps(restored);
    }
  }, [taskStatus, failedSteps.length]);

  useEffect(() => {
    // 同上：被上游审核跳过的章节也随任务状态返回（issue #168），恢复后继续明示跳过范围。
    const restored = taskStatus?.skipped_chapters;
    if (restored?.length && skippedChapters.length === 0) {
      setSkippedChapters(restored);
    }
  }, [taskStatus, skippedChapters.length]);

  const skippedByScope = useMemo(() => {
    const grouped: Record<BookImportSkippedScope, number[]> = { characters: [], relationships: [] };
    skippedChapters.forEach(({ scope, chapter_number }) => {
      if (grouped[scope]) grouped[scope].push(chapter_number);
    });
    return (['characters', 'relationships'] as BookImportSkippedScope[])
      .map((scope) => ({ scope, chapters: [...new Set(grouped[scope])].sort((a, b) => a - b) }))
      .filter((group) => group.chapters.length > 0);
  }, [skippedChapters]);

  const hasImportAlerts = useMemo(() => {
    if (!isApplyComplete) return false;
    const degradedBatches = importResult?.statistics?.degraded_outline_batches ?? 0;
    return skippedChapters.length > 0 || degradedBatches > 0;
  }, [isApplyComplete, importResult, skippedChapters]);

  const goToImportedProject = useCallback(() => {
    const projectId = importedProjectId.current ?? importResult?.project_id;
    if (!projectId) return;
    markImportedProject(projectId);
    navigate(`/project/${projectId}/chapters`);
  }, [importResult, navigate]);

  const startTask = async () => {
    if (!file) {
      message.warning(t('toast.selectFile'));
      return;
    }

    try {
      setCreatingTask(true);
      setPreview(null);
      setTaskStatus(null);

      setExtractMode(effectiveExtractMode);
      setTailChapterCount(normalizedTailChapterCount);

      const response = await bookImportApi.createTask({
        file,
        extract_mode: effectiveExtractMode,
        tail_chapter_count: normalizedTailChapterCount,
      });

      setTaskId(response.task_id);
      message.success(t('toast.taskCreated'));
    } catch (error) {
      console.error('创建任务失败:', error);
      message.error(t('toast.createTaskFailed'));
    } finally {
      setCreatingTask(false);
    }
  };

  const refreshStatus = async () => {
    if (!taskId) return;
    try {
      const status = await bookImportApi.getTaskStatus(taskId);
      setTaskStatus(status);
    } catch (error) {
      console.error('刷新状态失败:', error);
      if (isNotFoundError(error)) {
        clearBookImportCache();
        setTaskId(null);
        setTaskStatus(null);
        setPreview(null);
        setApplyProgress(0);
        setApplyMessage('');
        setApplyError(null);
        setIsApplyComplete(false);
        message.warning(t('toast.taskNotFound'));
      }
    }
  };

  const cancelTask = async () => {
    if (!taskId) return;
    try {
      await bookImportApi.cancelTask(taskId);
      message.success(t('toast.taskCancelled'));
      await refreshStatus();
    } catch (error) {
      console.error('取消任务失败:', error);
      message.error(t('toast.cancelTaskFailed'));
    }
  };

  const applyImport = async () => {
    if (!taskId || !preview) return;

    const payload: BookImportApplyPayload = {
      project_suggestion: preview.project_suggestion,
      chapters: preview.chapters,
      outlines: preview.outlines,
      import_mode: 'append',
    };

    try {
      setApplying(true);
      setApplyProgress(0);
      setApplyMessage(t('msg.preparing'));
      setApplyError(null);
      setIsApplyComplete(false);
      setImportResult(null);
      setFailedSteps([]);
      setSkippedChapters([]);

      await bookImportApi.applyImportStream(
        taskId,
        payload,
        {
          onProgress: (msg, prog, status) => {
            // 检查是否是步骤失败的特殊消息
            if (status === 'step_failures') {
              try {
                const parsed = JSON.parse(msg);
                if (parsed.failed_steps && Array.isArray(parsed.failed_steps)) {
                  setFailedSteps(parsed.failed_steps as BookImportStepFailure[]);
                }
                if (parsed.skipped_chapters) {
                  setSkippedChapters(readSkippedChapters(parsed.skipped_chapters));
                }
              } catch {
                // 不是JSON，忽略
              }
              return;
            }
            setApplyProgress(prog);
            setApplyMessage(msg);
          },
          onResult: (result) => {
            importedProjectId.current = result.project_id;
            const generatedEntities = result.statistics?.generated_entities ?? 0;
            const nextSkipped = readSkippedChapters(
              result.skipped_chapters ?? result.statistics?.skipped_chapters,
            );
            const degradedBatches = result.statistics?.degraded_outline_batches ?? 0;
            const hasAlerts = nextSkipped.length > 0 || degradedBatches > 0;

            setImportResult(result);
            // 被上游内容审核拦下的章节（issue #168）：仅在 apply 结果里带一次
            setSkippedChapters(nextSkipped);

            // 检查最终是否有失败步骤
            setIsApplyComplete(true);

            // 如果没有失败步骤才自动跳转；存在质量告警时取消自动跳转，改由用户手动前往项目
            // 注意：这里需要延迟一帧来等待 failedSteps 的更新
            setTimeout(() => {
              setFailedSteps(prev => {
                if (prev.length === 0) {
                  message.success(t('toast.importSuccess', { entities: generatedEntities }));
                  clearBookImportCache();
                  if (!hasAlerts) {
                    setTimeout(() => {
                      markImportedProject(result.project_id);
                      navigate(`/project/${result.project_id}/chapters`);
                    }, 1000);
                  }
                } else {
                  message.warning(t('toast.importPartial', { count: prev.length }));
                }
                return prev;
              });
            }, 100);
          },
          onError: (error) => {
            console.error('导入过程发生错误:', error);
            setApplyError(t('toast.importError', { error }));
            message.error(t('toast.importError', { error }));
            setApplying(false);
          },
          onComplete: () => {
            setApplyProgress(100);
            setApplyMessage(t('msg.importDone'));
          }
        }
      );
    } catch (error) {
      console.error('确认导入失败:', error);
      setApplyError(t('msg.importFailedServer'));
      message.error(t('toast.confirmImportFailed'));
      setApplying(false);
    }
  };

  const retryFailedSteps = useCallback(async () => {
    if (!taskId || failedSteps.length === 0) return;

    const stepsToRetry = failedSteps.map(f => f.step_name);

    try {
      setRetrying(true);
      setRetryProgress(0);
      setRetryMessage(t('msg.retrying'));

      await bookImportApi.retryFailedStepsStream(
        taskId,
        stepsToRetry,
        {
          onProgress: (msg, prog, status) => {
            if (status === 'step_failures') {
              try {
                const parsed = JSON.parse(msg);
                if (parsed.failed_steps && Array.isArray(parsed.failed_steps)) {
                  setFailedSteps(parsed.failed_steps as BookImportStepFailure[]);
                }
                if (parsed.skipped_chapters) {
                  setSkippedChapters(readSkippedChapters(parsed.skipped_chapters));
                }
              } catch {
                // 不是JSON，忽略
              }
              return;
            }
            setRetryProgress(prog);
            setRetryMessage(msg);
          },
          onResult: (result) => {
            if (result.still_failed && result.still_failed.length > 0) {
              setFailedSteps(result.still_failed);
              message.warning(t('toast.retryStillFailed', { count: result.still_failed.length }));
            } else {
              setFailedSteps([]);
              message.success(t('toast.retryAllSuccess'));
              clearBookImportCache();
              const projectId = result.project_id || importedProjectId.current;
              if (projectId) {
                setTimeout(() => {
                  markImportedProject(projectId);
                  navigate(`/project/${projectId}/chapters`);
                }, 1000);
              }
            }
          },
          onError: (error) => {
            console.error('重试失败:', error);
            message.error(t('toast.retryFailed', { error }));
          },
          onComplete: () => {
            setRetrying(false);
            setRetryProgress(100);
            setRetryMessage(t('msg.retryDone'));
          }
        }
      );
    } catch (error) {
      console.error('重试请求失败:', error);
      message.error(t('toast.retryRequestFailed'));
      setRetrying(false);
    }
  }, [taskId, failedSteps, navigate, message, t]);

  const skipFailedSteps = useCallback(() => {
    setFailedSteps([]);
    clearBookImportCache();
    const projectId = importedProjectId.current;
    if (projectId) {
      message.info(t('toast.skippedSteps'));
      markImportedProject(projectId);
      navigate(`/project/${projectId}/chapters`);
    }
  }, [navigate, message, t]);

  const restartImport = useCallback(() => {
    clearBookImportCache();
    importedProjectId.current = null;

    setFile(null);
    setTaskId(null);
    setTaskStatus(null);
    setPreview(null);

    setCreatingTask(false);
    setLoadingPreview(false);
    setApplying(false);
    setApplyProgress(0);
    setApplyMessage('');
    setApplyError(null);
    setIsApplyComplete(false);
    setImportResult(null);

    setFailedSteps([]);
    setSkippedChapters([]);
    setRetrying(false);
    setRetryProgress(0);
    setRetryMessage('');
    setExtractMode('tail');
    setTailChapterCount(10);

    message.success(t('toast.restarted'));
  }, [message, t]);

  const updateChapter = (index: number, patch: Partial<BookImportPreview['chapters'][number]>) => {
    setPreview(prev => {
      if (!prev) return prev;
      const next = [...prev.chapters];
      next[index] = { ...next[index], ...patch };
      return { ...prev, chapters: next };
    });
  };

  return (
    <div
      style={{
        minHeight: '90vh',
        overflow: 'auto',
        background: `linear-gradient(180deg, ${token.colorBgLayout} 0%, ${token.colorFillSecondary} 100%)`,
        padding: isMobile ? '20px 16px 70px' : '24px 24px 70px',
      }}
    >
      <div style={{ maxWidth: 1400, margin: '0 auto', width: '100%' }}>
        <Card
          variant="borderless"
          style={{
            background: `linear-gradient(135deg, ${token.colorPrimary} 0%, ${token.colorPrimaryHover} 100%)`,
            borderRadius: isMobile ? 16 : 20,
            boxShadow: token.boxShadowSecondary,
            marginBottom: isMobile ? 14 : 16,
            border: 'none',
            position: 'relative',
            overflow: 'hidden',
          }}
        >
          <div style={{ position: 'absolute', top: -48, right: -48, width: 160, height: 160, borderRadius: '50%', background: token.colorWhite, opacity: 0.08, pointerEvents: 'none' }} />
          <div style={{ position: 'absolute', bottom: -40, left: '26%', width: 110, height: 110, borderRadius: '50%', background: token.colorWhite, opacity: 0.05, pointerEvents: 'none' }} />

          <Row align="middle" justify="space-between" gutter={[16, 16]} style={{ position: 'relative', zIndex: 1 }}>
            <Col xs={24} sm={12}>
              <Space direction="vertical" size={4}>
                <Title level={isMobile ? 3 : 2} style={{ margin: 0, color: token.colorWhite, textShadow: `0 2px 4px ${token.colorBgMask}` }}>
                  <InboxOutlined style={{ color: token.colorWhite, opacity: 0.9, marginRight: 8 }} />
                  {t('header.title')}
                </Title>
                <Text style={{ fontSize: isMobile ? 12 : 14, color: token.colorTextLightSolid, opacity: 0.85, marginLeft: isMobile ? 40 : 48 }}>
                  {t('header.subtitle')}
                </Text>
              </Space>
            </Col>
            <Col xs={24} sm={12}>
              <Space
                size={12}
                style={{
                  width: '100%',
                  display: 'flex',
                  justifyContent: isMobile ? 'flex-start' : 'flex-end',
                }}
              >
                <Tag
                  style={{
                    marginInlineEnd: 0,
                    background: token.colorWhite,
                    border: `1px solid ${token.colorWhite}`,
                    color: token.colorPrimary,
                    fontWeight: 600,
                    borderRadius: 8,
                    paddingInline: 10,
                  }}
                >
                  {t('header.currentProgress', { step: currentStepText })}
                </Tag>
                <Popconfirm
                  title={t('restart.confirmTitle')}
                  description={t('restart.confirmDesc')}
                  onConfirm={restartImport}
                  okText={t('restart.ok')}
                  cancelText={t('modal.cancel')}
                  disabled={!canRestart}
                >
                  <Button
                    danger
                    type="primary"
                    icon={<ReloadOutlined />}
                    disabled={!canRestart}
                    style={{ boxShadow: '0 6px 16px rgba(0, 0, 0, 0.2)', borderRadius: 10 }}
                  >
                    {t('restart.button')}
                  </Button>
                </Popconfirm>
              </Space>
            </Col>
          </Row>

          <Card
            variant="borderless"
            style={{
              marginTop: isMobile ? 14 : 18,
              borderRadius: 12,
              background: token.colorBgContainer,
              border: `1px solid ${token.colorBorderSecondary}`,
              boxShadow: token.boxShadow,
            }}
            styles={{ body: { padding: isMobile ? '10px 12px' : '12px 16px' } }}
          >
            <Steps current={currentStep} size={isMobile ? 'small' : 'default'} items={stepItems} />
          </Card>
        </Card>

      {currentStep === 0 && (
      <Card title={t('upload.cardTitle')} style={{ marginBottom: 16 }}>
        <Space direction="vertical" style={{ width: '100%' }} size={16}>
          <Dragger
            accept=".txt"
            multiple={false}
            beforeUpload={(f) => {
              setFile(f);
              return false;
            }}
            onRemove={() => {
              setFile(null);
            }}
            fileList={
              file
                ? [
                    {
                      uid: 'selected-txt',
                      name: file.name,
                      status: 'done',
                    } as UploadFile,
                  ]
                : []
            }
            style={{ padding: '8px 0' }}
          >
            <p className="ant-upload-drag-icon">
              <InboxOutlined />
            </p>
            <p className="ant-upload-text">{t('upload.dragText')}</p>
            <p className="ant-upload-hint">{t('upload.hint')}</p>
          </Dragger>

          <Card size="small" title={t('upload.rangeTitle')}>
            <Space direction="vertical" style={{ width: '100%' }} size={12}>
              {rangeLocked && (
                <Alert
                  type="warning"
                  showIcon
                  message={t('upload.rangeLockedMsg')}
                  description={t('upload.rangeLockedDesc')}
                />
              )}
              <Select
                value={extractMode}
                onChange={(value) => setExtractMode(value)}
                options={[
                  { label: t('upload.modeTail'), value: 'tail' },
                  { label: t('upload.modeFull'), value: 'full' },
                ]}
                style={{ width: '100%' }}
                disabled={rangeLocked}
              />
              <InputNumber
                min={5}
                max={55}
                step={5}
                precision={0}
                value={tailChapterCount}
                disabled={rangeLocked || extractMode !== 'tail'}
                onChange={(value) => setTailChapterCount(typeof value === 'number' ? value : 10)}
                addonBefore={t('upload.tailCountLabel')}
                style={{ width: '100%' }}
              />
              <Text type="secondary">
                {effectiveExtractMode === 'tail'
                  ? t('range.hintTail', { count: normalizedTailChapterCount })
                  : extractMode === 'tail' && tailChapterCount > 50
                    ? t('range.hintAutoFull')
                    : t('range.hintFull')}
              </Text>
            </Space>
          </Card>

          <Alert
            type="info"
            showIcon
            message={t('format.alertMsg')}
            description={
              <div style={{ lineHeight: 1.8 }}>
                <div><Trans ns="bookImport" i18nKey="format.line1" components={{ strong: <strong /> }} /></div>
                <div><Trans ns="bookImport" i18nKey="format.line2" components={{ strong: <strong /> }} /></div>
                <div>{t('format.line3')}</div>
                <div>{t('format.line4')}</div>
                <div style={{ marginTop: 8 }}>
                  {t('format.exampleLabel')}
                  <pre style={{ margin: '8px 0 0', padding: 12, borderRadius: 8, background: token.colorFillAlter, whiteSpace: 'pre-wrap' }}>
{t('format.example')}
                  </pre>
                </div>
              </div>
            }
          />
          
          <Space wrap>
            <Button
              type="primary"
              icon={<PlayCircleOutlined />}
              loading={creatingTask}
              onClick={startTask}
            >
              {t('upload.startParse')}
            </Button>
            {taskId && (
              <Tag color="blue">{t('upload.taskIdLabel', { id: taskId })}</Tag>
            )}
          </Space>
        </Space>
      </Card>
      )}

      {currentStep === 1 && (
      <Card title={t('parse.cardTitle')} style={{ marginBottom: 16 }}>
        {!taskId ? (
          <Empty description={t('parse.empty')} />
        ) : (
          <div style={{ textAlign: 'center', padding: '24px 0' }}>
            <Progress
              type="circle"
              percent={taskStatus?.progress || 0}
              status={
                taskStatus?.status === 'failed' ? 'exception' :
                taskStatus?.status === 'completed' ? 'success' :
                'active'
              }
            />
            <div style={{ marginTop: 24 }}>
              <Text strong style={{ fontSize: 16 }}>
                {taskStatus?.status === 'pending' && t('parse.statusPending')}
                {taskStatus?.status === 'running' && t('parse.statusRunning')}
                {taskStatus?.status === 'completed' && t('parse.statusCompleted')}
                {taskStatus?.status === 'failed' && t('parse.statusFailed')}
                {taskStatus?.status === 'cancelled' && t('parse.statusCancelled')}
              </Text>
              {taskStatus?.message && (
                <div style={{ marginTop: 8 }}>
                  <Text type="secondary">
                    {mapTaskStatusMessage({
                      status_message: taskStatus.message,
                      status_code: taskStatus.status_code,
                      status_params: taskStatus.status_params,
                    })}
                  </Text>
                </div>
              )}
            </div>

            {taskStatus?.error && (
              <Alert
                type="error"
                message={mapErrorPayload({
                  code: taskStatus.error_code,
                  params: taskStatus.error_params,
                  detail: taskStatus.error,
                })}
                showIcon
                style={{ marginTop: 16, textAlign: 'left' }}
              />
            )}

            <Space style={{ marginTop: 24 }}>
              <Button icon={<ReloadOutlined />} onClick={refreshStatus}>{t('parse.refresh')}</Button>
              {taskStatus && ['pending', 'running'].includes(taskStatus.status) && (
                <Button danger icon={<StopOutlined />} onClick={cancelTask}>{t('parse.cancel')}</Button>
              )}
            </Space>
          </div>
        )}
      </Card>
      )}

      {currentStep === 2 && (
      <>
      <Card
        title={t('preview.cardTitle')}
        extra={
          <Button
            type="primary"
            loading={applying}
            disabled={!preview}
            onClick={applyImport}
          >
            {t('preview.confirmImport')}
          </Button>
        }
        style={{ marginBottom: 16 }}
      >
        <Spin spinning={loadingPreview}>
          {!preview ? (
            <Empty description={t('preview.empty')} />
          ) : (
            <div style={{ maxHeight: '60vh', overflowY: 'auto', paddingRight: 8 }}>
              <Space direction="vertical" style={{ width: '100%' }} size={16}>
              {preview.warnings.length > 0 && (
                <Alert
                  type="warning"
                  showIcon
                  message={t('preview.warnings')}
                  description={
                    <ul style={{ margin: 0, paddingLeft: 20 }}>
                      {preview.warnings.map((w, idx) => (
                        <li key={`${w.code}-${idx}`}>[{w.level}] {resolveImportWarningText(t, w)}</li>
                      ))}
                    </ul>
                  }
                />
              )}

              <Card
                size="small"
                title={t('preview.projectInfo')}
              >
                <Row gutter={12}>
                  <Col xs={24} md={12}>
                    <Text>{t('preview.labelTitle')}</Text>
                    <Input
                      value={preview.project_suggestion.title}
                      onChange={(e) =>
                        setPreview(prev => prev ? ({
                          ...prev,
                          project_suggestion: { ...prev.project_suggestion, title: e.target.value },
                        }) : prev)
                      }
                    />
                  </Col>
                  <Col xs={24} md={12}>
                    <Text>{t('preview.labelGenre')}</Text>
                    <Input
                      value={preview.project_suggestion.genre}
                      onChange={(e) =>
                        setPreview(prev => prev ? ({
                          ...prev,
                          project_suggestion: { ...prev.project_suggestion, genre: e.target.value },
                        }) : prev)
                      }
                    />
                  </Col>
                  <Col xs={24}>
                    <Text>{t('preview.labelTheme')}</Text>
                    <TextArea
                      rows={3}
                      value={preview.project_suggestion.theme}
                      onChange={(e) =>
                        setPreview(prev => prev ? ({
                          ...prev,
                          project_suggestion: { ...prev.project_suggestion, theme: e.target.value },
                        }) : prev)
                      }
                    />
                  </Col>
                  <Col xs={24}>
                    <Text>{t('preview.labelDescription')}</Text>
                    <TextArea
                      rows={3}
                      value={preview.project_suggestion.description}
                      onChange={(e) =>
                        setPreview(prev => prev ? ({
                          ...prev,
                          project_suggestion: { ...prev.project_suggestion, description: e.target.value },
                        }) : prev)
                      }
                    />
                  </Col>
                  <Col xs={24} md={12}>
                    <Text>{t('preview.labelPerspective')}</Text>
                    <Select
                      style={{ width: '100%' }}
                      value={preview.project_suggestion.narrative_perspective}
                      onChange={(v) =>
                        setPreview(prev => prev ? ({
                          ...prev,
                          project_suggestion: { ...prev.project_suggestion, narrative_perspective: v },
                        }) : prev)
                      }
                      options={[
                        { value: '第一人称', label: t('preview.narrativeFirst') },
                        { value: '第三人称', label: t('preview.narrativeThird') },
                        { value: '全知视角', label: t('preview.narrativeOmniscient') },
                      ]}
                    />
                  </Col>
                  <Col xs={24} md={12}>
                    <Text>{t('preview.labelTargetWords')}</Text>
                    <InputNumber
                      style={{ width: '100%' }}
                      min={1000}
                      step={1000}
                      value={preview.project_suggestion.target_words}
                      onChange={(v) =>
                        setPreview(prev => prev ? ({
                          ...prev,
                          project_suggestion: {
                            ...prev.project_suggestion,
                            target_words: Number(v || 100000),
                          },
                        }) : prev)
                      }
                    />
                  </Col>
                </Row>
              </Card>

              <Card size="small" title={t('preview.chaptersTitle', { count: preview.chapters.length })}>
                <Collapse
                  items={preview.chapters.map((ch, idx) => {
                    const isShortChapter =
                      (ch.content || '').trim().length < SHORT_CHAPTER_THRESHOLD;
                    return {
                      key: String(idx),
                      label: (
                        <Space size={8} wrap>
                          <span>{t('preview.chapterLabel', { number: ch.chapter_number, title: ch.title })}</span>
                          {isShortChapter && (
                            <>
                              <Tag color="warning">
                                {t('preview.shortChapterWarning', { total: SHORT_CHAPTER_THRESHOLD })}
                              </Tag>
                              <Button
                                size="small"
                                danger
                                disabled={preview.chapters.length <= 1}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  setPreview(prev => (prev ? deletePreviewChapter(prev, idx) : prev));
                                }}
                              >
                                {t('preview.deleteChapter')}
                              </Button>
                              {idx > 0 && (
                                <Button
                                  size="small"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    setPreview(prev => (prev ? mergePreviewChapter(prev, idx, 'prev') : prev));
                                  }}
                                >
                                  {t('preview.mergeToPrev')}
                                </Button>
                              )}
                              {idx < preview.chapters.length - 1 && (
                                <Button
                                  size="small"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    setPreview(prev => (prev ? mergePreviewChapter(prev, idx, 'next') : prev));
                                  }}
                                >
                                  {t('preview.mergeToNext')}
                                </Button>
                              )}
                            </>
                          )}
                        </Space>
                      ),
                      children: (
                        <Space direction="vertical" style={{ width: '100%' }}>
                          <Input
                            value={ch.title}
                            addonBefore={t('preview.addonTitle')}
                            onChange={(e) => updateChapter(idx, { title: e.target.value })}
                          />
                          <TextArea
                            rows={2}
                            value={ch.summary}
                            placeholder={t('preview.phSummary')}
                            onChange={(e) => updateChapter(idx, { summary: e.target.value })}
                          />
                          <TextArea
                            rows={8}
                            value={ch.content}
                            placeholder={t('preview.phContent')}
                            onChange={(e) => updateChapter(idx, { content: e.target.value })}
                          />
                        </Space>
                      ),
                    };
                  })}
                />
              </Card>

              </Space>
            </div>
          )}
        </Spin>
      </Card>

      </>
      )}

      {currentStep === 3 && (
      <Card title={t('progress.cardTitle')} style={{ marginBottom: 16 }}>
        <div style={{ textAlign: 'center', padding: '40px 20px', maxWidth: 600, margin: '0 auto' }}>
          <Typography.Title level={4} style={{ marginBottom: 32 }}>
            {retrying ? t('progress.titleRetrying') : (failedSteps.length > 0 && isApplyComplete ? t('progress.titlePartialRetry') : t('progress.titleGenerating'))}
          </Typography.Title>
          
          <Progress
            percent={retrying ? retryProgress : applyProgress}
            status={
              applyError ? 'exception' :
              (failedSteps.length > 0 && isApplyComplete && !retrying) ? 'exception' :
              (isApplyComplete && failedSteps.length === 0) ? 'success' :
              'active'
            }
            strokeColor={{
              '0%': 'var(--color-primary)',
              '100%': failedSteps.length > 0 ? '#faad14' : 'var(--color-primary-active)',
            }}
            style={{ marginBottom: 24 }}
          />
          
          <Typography.Paragraph
            style={{
              fontSize: 16,
              marginBottom: 32,
              color: applyError ? 'var(--color-error)' :
                (failedSteps.length > 0 && isApplyComplete && !retrying) ? '#faad14' :
                'var(--color-text-secondary)'
            }}
          >
            {retrying ? retryMessage : (applyError || applyMessage)}
          </Typography.Paragraph>
          
          {applyError && (
            <Alert
              type="error"
              message={t('progress.error')}
              description={applyError}
              showIcon
              style={{ textAlign: 'left', marginBottom: 24 }}
            />
          )}

          {/* 拆书健康度摘要：导入完成后展示空章头折叠、大纲降级、审核跳过等质量指标 */}
          {isApplyComplete && importResult && (
            <div style={{ textAlign: 'left', marginBottom: 24 }}>
              <Card size="small" title={t('progress.health.title')}>
                <Space direction="vertical" size={4}>
                  <Typography.Text>
                    {t('progress.health.chapters', { total: importResult.statistics.chapters ?? 0 })}
                  </Typography.Text>
                  <Typography.Text>
                    {t('progress.health.skippedEmptyHeadings', {
                      skipped: importResult.statistics.skipped_empty_headings ?? 0,
                    })}
                  </Typography.Text>
                  <Typography.Text>
                    {t('progress.health.degradedOutlineBatches', {
                      degraded: importResult.statistics.degraded_outline_batches ?? 0,
                    })}
                  </Typography.Text>
                  <Typography.Text>
                    {t('progress.health.skippedChapters', { skipped: skippedChapters.length })}
                  </Typography.Text>
                  <Typography.Text>
                    {t('progress.health.thinProfiles', {
                      thin: importResult.statistics.profile_stats?.profiles_still_thin_count ?? 0,
                    })}
                  </Typography.Text>
                  <Typography.Text>
                    {t('progress.health.failedSteps', { failed: failedSteps.length })}
                  </Typography.Text>
                </Space>
                {hasImportAlerts && failedSteps.length === 0 && !retrying && (
                  <Space style={{ marginTop: 12 }}>
                    <Button type="primary" onClick={goToImportedProject}>
                      {t('progress.goToProject')}
                    </Button>
                  </Space>
                )}
              </Card>
            </div>
          )}

          {/* 上游内容审核跳过的章节（issue #168）：只报章节号，绝不展示原文 */}
          {skippedByScope.length > 0 && isApplyComplete && !retrying && (
            <div style={{ textAlign: 'left', marginBottom: 24 }}>
              {skippedByScope.map((group) => (
                <Alert
                  key={group.scope}
                  type="warning"
                  showIcon
                  style={{ marginBottom: 8 }}
                  message={t('progress.skippedChaptersTitle', {
                    count: group.chapters.length,
                    scope: t(`progress.skippedScope.${group.scope}`),
                  })}
                  description={t('progress.skippedChaptersList', { chapters: group.chapters.join(', ') })}
                />
              ))}
            </div>
          )}

          {/* 步骤失败提示与重试UI */}
          {failedSteps.length > 0 && isApplyComplete && !retrying && (
            <div style={{ textAlign: 'left', marginBottom: 24 }}>
              <Alert
                type="warning"
                icon={<WarningOutlined />}
                showIcon
                message={t('progress.failedStepsCount', { count: failedSteps.length })}
                description={
                  <div>
                    <Typography.Paragraph style={{ marginBottom: 12, color: 'rgba(0,0,0,0.65)' }}>
                      {t('progress.retryDesc')}
                    </Typography.Paragraph>
                    <List
                      size="small"
                      bordered
                      dataSource={failedSteps}
                      renderItem={(item) => {
                        const errorText = mapErrorPayload({
                          code: item.error_code,
                          params: item.error_params,
                          detail: item.error,
                        });
                        return (
                          <List.Item
                            style={{ padding: '8px 12px' }}
                          >
                            <List.Item.Meta
                              title={
                                <Space>
                                  <Tag color="error">{resolveStepLabel(t, item)}</Tag>
                                  {(item.retry_count ?? 0) > 0 && (
                                    <Tag color="orange">{t('progress.retriedCount', { count: item.retry_count ?? 0 })}</Tag>
                                  )}
                                </Space>
                              }
                              description={
                                item.error_code === 'ai.content_filtered' ? (
                                  <Typography.Text style={{ fontSize: 12 }}>
                                    {t('progress.contentFilteredHint')}
                                  </Typography.Text>
                                ) : (
                                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                                    {errorText.length > 120 ? errorText.slice(0, 120) + '...' : errorText}
                                  </Typography.Text>
                                )
                              }
                            />
                          </List.Item>
                        );
                      }}
                    />
                    <Space style={{ marginTop: 16, display: 'flex', justifyContent: 'center' }}>
                      <Button
                        type="primary"
                        icon={<RedoOutlined />}
                        onClick={retryFailedSteps}
                        loading={retrying}
                      >
                        {t('progress.retryAll')}
                      </Button>
                      <Button onClick={skipFailedSteps}>
                        {t('progress.skip')}
                      </Button>
                    </Space>
                  </div>
                }
                style={{ marginBottom: 16 }}
              />
            </div>
          )}

          {/* 重试进行中 */}
          {retrying && (
            <div style={{ marginBottom: 24 }}>
              <Spin spinning={retrying}>
                <Alert
                  type="info"
                  showIcon
                  message={t('progress.retrying')}
                  description={retryMessage}
                  style={{ textAlign: 'left' }}
                />
              </Spin>
            </div>
          )}
          
          {!failedSteps.length && !retrying && (
            <div style={{
              background: 'var(--color-bg-layout)',
              padding: 16,
              borderRadius: 8,
              textAlign: 'left',
              marginTop: 32
            }}>
              <Typography.Text type="secondary" style={{ fontSize: 13 }}>
                <><Trans ns="bookImport" i18nKey="progress.autoInfo" components={{ br: <br /> }} />{isApplyComplete ? (hasImportAlerts ? t('progress.doneWithAlertsHint') : t('progress.autoDone')) : t('progress.autoWait')}</>
              </Typography.Text>
            </div>
          )}
        </div>
      </Card>
      )}

      </div>
    </div>
  );
}