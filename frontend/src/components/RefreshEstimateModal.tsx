import { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, App, Button, Form, InputNumber, Modal, Radio, Space, Statistic, Typography } from 'antd';
import { useTranslation } from 'react-i18next';
import { getTaskStatus } from '../services/backgroundTaskService';
import type { TaskStatus } from '../services/backgroundTaskService';
import { mapTaskStatusMessage } from '../services/errorMapper';
import { profileRefreshApi } from '../services/profileRefreshService';
import type {
  RefreshApplyResult,
  RefreshApplySelection,
  RefreshEstimate,
  RefreshMode,
  RefreshPlan,
  RefreshPlanStatus,
} from '../services/profileRefreshService';
import { eventBus, EventNames } from '../store/eventBus';
import { useCharacterSync } from '../store/hooks';
import RefreshDiffModal from './RefreshDiffModal';

interface RefreshEstimateModalProps {
  open: boolean;
  projectId: string;
  onClose: () => void;
  /** 任务浮窗跳转过来时要直接恢复的预览任务 id。 */
  resumeTaskId?: string | null;
  /** 恢复动作已发起（父组件据此清掉路由参数，避免重复触发）。 */
  onResumeHandled?: () => void;
}

/**
 * 后端 plan.created_at / expires_at 是 naive UTC（无时区后缀）。
 * 直接 new Date() 会被当本地时间，剩余分钟数会整体偏一个时区，这里补齐 Z。
 */
function parseNaiveUtc(value: string | null | undefined): Date | null {
  if (!value) return null;
  const hasZone = /[zZ]|[+-]\d{2}:?\d{2}$/.test(value);
  const parsed = new Date(hasZone ? value : `${value}Z`);
  return Number.isNaN(parsed.getTime()) ? null : parsed;
}

function remainingMinutes(expiresAt: string | null | undefined): number | null {
  const expires = parseNaiveUtc(expiresAt);
  if (!expires) return null;
  return Math.max(0, Math.round((expires.getTime() - Date.now()) / 60000));
}

/** 与后端 `_PROFILE_PREVIEW_STALL_SECONDS` 对齐：接管中的任务多久没进度就认为已停摆。 */
const PREVIEW_STALL_MS = 15 * 60 * 1000;

export default function RefreshEstimateModal({
  open,
  projectId,
  onClose,
  resumeTaskId = null,
  onResumeHandled,
}: RefreshEstimateModalProps) {
  const { message } = App.useApp();
  const { t } = useTranslation('profileRefresh');
  const [mode, setMode] = useState<RefreshMode>('incremental');
  const [fromChapter, setFromChapter] = useState(1);
  const [estimate, setEstimate] = useState<RefreshEstimate | null>(null);
  const [loadingEstimate, setLoadingEstimate] = useState(false);
  const [previewTaskId, setPreviewTaskId] = useState<string | null>(null);
  const [previewStatus, setPreviewStatus] = useState<TaskStatus['status'] | null>(null);
  const [previewProgress, setPreviewProgress] = useState<{ batches_done?: number; batches_total?: number } | null>(null);
  const [plan, setPlan] = useState<RefreshPlan | null>(null);
  const [applyResult, setApplyResult] = useState<RefreshApplyResult | null>(null);
  const [applying, setApplying] = useState(false);
  const [previewing, setPreviewing] = useState(false);
  /** 最近一次预览的轻量状态：关闭页面后靠它给出「恢复 / 已应用 / 已过期」。 */
  const [resume, setResume] = useState<RefreshPlanStatus | null>(null);
  const [resuming, setResuming] = useState(false);
  const handledResumeRef = useRef<string | null>(null);
  const openRef = useRef(open);
  const lastProgressKeyRef = useRef('');
  const lastProgressAtRef = useRef(Date.now());
  const { refreshCharacters } = useCharacterSync();

  useEffect(() => {
    openRef.current = open;
  }, [open]);

  useEffect(() => {
    if (!open) {
      setEstimate(null);
      setLoadingEstimate(false);
      return;
    }
    let active = true;
    setEstimate(null);
    setLoadingEstimate(true);
    const timer = setTimeout(() => {
      profileRefreshApi.estimate(projectId, mode, mode === 'full' ? fromChapter : 1)
        .then(result => { if (active) setEstimate(result); })
        .catch(() => { if (active) setEstimate(null); })
        .finally(() => { if (active) setLoadingEstimate(false); });
    }, 350);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [open, projectId, mode, fromChapter]);

  /** 查询最近一次预览：进行中直接接管轮询，已完成则给出恢复/已应用/已过期提示。 */
  const loadLatestPlan = useCallback(async () => {
    try {
      const latest = await profileRefreshApi.latestPlan(projectId);
      if (!latest) {
        setResume(null);
        return;
      }
      if (latest.status === 'pending' || latest.status === 'running') {
        if (!latest.resumable) {
          // 长时间没有进度更新：按孤儿任务处理，只提示、不接管，保留「重新估算」出口
          setResume(latest);
          return;
        }
        // 后台任务还在跑：接管进度，避免用户重复发起（后端也会 409）。
        setResume(null);
        setPreviewTaskId(latest.task_id);
        setPreviewStatus(latest.status);
        setPreviewProgress(null);
        setPreviewing(true);
        return;
      }
      setResume(latest.status === 'completed' ? latest : null);
    } catch {
      setResume(null);
    }
  }, [projectId]);

  useEffect(() => {
    if (!previewTaskId) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    // 接管/新建时重置停摆基线：后续任何一次进度变化都会把它推后
    lastProgressKeyRef.current = '';
    lastProgressAtRef.current = Date.now();
    const poll = async () => {
      try {
        const task = await getTaskStatus(previewTaskId);
        if (!active) return;
        const progressKey = [
          task.status,
          task.progress,
          task.status_message ?? '',
          JSON.stringify(task.progress_details ?? null),
        ].join('|');
        if (progressKey !== lastProgressKeyRef.current) {
          lastProgressKeyRef.current = progressKey;
          lastProgressAtRef.current = Date.now();
        }
        setPreviewStatus(task.status);
        setPreviewProgress(task.progress_details as (NonNullable<TaskStatus['progress_details']> & {
          batches_done?: number;
          batches_total?: number;
        }) | null);
        if (task.status === 'completed') {
          const taskPlan = task.task_result?.plan as RefreshPlan | undefined;
          if (!taskPlan) {
            message.error(t('planMissing'));
            setPreviewTaskId(null);
            setPreviewing(false);
            return;
          }
          setPlan(taskPlan);
          setPreviewing(false);
        } else if (task.status === 'failed' || task.status === 'cancelled') {
          message.error(mapTaskStatusMessage(task));
          setPreviewTaskId(null);
          setPreviewing(false);
        } else if (Date.now() - lastProgressAtRef.current > PREVIEW_STALL_MS) {
          // 任务在用户眼皮底下停摆（运行期 worker 崩溃等）：停止无限轮询，
          // 回到轻量查询把「可能已中断」摆出来，用户才能重新发起。
          setPreviewTaskId(null);
          setPreviewing(false);
          setPreviewStatus(null);
          setPreviewProgress(null);
          void loadLatestPlan();
        } else {
          timer = setTimeout(poll, 1800);
        }
      } catch {
        if (active) timer = setTimeout(poll, 2500);
      }
    };
    void poll();
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [previewTaskId, message, t, loadLatestPlan]);

  useEffect(() => {
    if (!open) return;
    // 指定了要恢复的任务时不再查询最新态，避免恢复弹窗与提示条同时出现。
    if (resumeTaskId) return;
    void loadLatestPlan();
  }, [open, projectId, resumeTaskId, loadLatestPlan]);

  /** 取回全量 plan（详情接口才带 plan）并直接打开差异弹窗。 */
  const restorePlan = useCallback(async (taskId: string) => {
    setResuming(true);
    try {
      const task = await getTaskStatus(taskId);
      const taskPlan = task.task_result?.plan as RefreshPlan | undefined;
      if (!taskPlan) {
        message.error(t('planMissing'));
        return;
      }
      // 取详情期间用户可能已关掉弹窗：此时不要再把差异弹窗顶上来
      if (!openRef.current) return;
      setPreviewTaskId(taskId);
      setPreviewStatus(task.status);
      setResume(null);
      setPlan(taskPlan);
    } catch {
      // 拦截器已展示本地化错误
    } finally {
      setResuming(false);
    }
  }, [message, t]);

  useEffect(() => {
    if (!resumeTaskId) {
      handledResumeRef.current = null;
      return;
    }
    if (!open) return;
    if (handledResumeRef.current === resumeTaskId) return;
    handledResumeRef.current = resumeTaskId;
    void restorePlan(resumeTaskId);
    onResumeHandled?.();
  }, [open, resumeTaskId, restorePlan, onResumeHandled]);

  const handleClose = () => {
    setMode('incremental');
    setFromChapter(1);
    setPlan(null);
    setApplyResult(null);
    setEstimate(null);
    setPreviewTaskId(null);
    setPreviewStatus(null);
    setPreviewProgress(null);
    setPreviewing(false);
    setResume(null);
    setResuming(false);
    onClose();
  };

  const startPreview = async () => {
    setPreviewing(true);
    setResume(null);
    try {
      const task = await profileRefreshApi.preview(projectId, mode, mode === 'full' ? fromChapter : 1);
      const taskId = task.id || task.task_id;
      if (!taskId) throw new Error('Preview task response has no task identifier');
      setPreviewTaskId(taskId);
      setPreviewStatus('pending');
      setPreviewProgress(null);
      eventBus.emit(EventNames.BACKGROUND_TASK_CREATED, { projectId, taskId });
    } catch {
      setPreviewing(false);
    }
  };

  const applyPlan = async (selection: RefreshApplySelection[]) => {
    if (!plan || !previewTaskId) return;
    setApplying(true);
    try {
      const result = await profileRefreshApi.apply(projectId, previewTaskId, selection);
      setApplyResult(result);
      await refreshCharacters();
    } catch (error) {
      // 计划过期/章节已变：后端整单拒绝。关掉差异弹窗回到估算态并重新
      // 查询最新状态，把「过期原因 + 重新生成」摆到用户面前，避免反复点应用。
      const code = (error as { response?: { data?: { code?: string } } })?.response?.data?.code;
      if (code === 'conflict.profile_plan_stale') {
        setPlan(null);
        setApplyResult(null);
        setPreviewTaskId(null);
        setPreviewStatus(null);
        setPreviewing(false);
        void loadLatestPlan();
      }
      // 其它错误由 api 拦截器展示本地化提示。
    } finally {
      setApplying(false);
    }
  };

  const resumeNotice = (() => {
    if (!resume) return null;
    if (resume.status === 'pending' || resume.status === 'running') {
      return (
        <Alert
          type="warning"
          showIcon
          message={t('resume.stalled')}
          description={t('resume.staleReason.stalled')}
        />
      );
    }
    if (resume.resumable) {
      const minutes = remainingMinutes(resume.expires_at);
      return (
        <Alert
          type="info"
          showIcon
          message={minutes === null
            ? t('resume.availableUnknown')
            : t('resume.available', { minutes })}
          action={(
            <Button size="small" loading={resuming} onClick={() => void restorePlan(resume.task_id)}>
              {t('resume.view')}
            </Button>
          )}
        />
      );
    }
    if (resume.applied_at) {
      return <Alert type="success" showIcon message={t('resume.applied')} />;
    }
    return (
      <Alert
        type="warning"
        showIcon
        message={resume.stale_reason === 'plan_missing' ? t('resume.unavailable') : t('resume.expired')}
        description={t(`resume.staleReason.${resume.stale_reason ?? 'expired'}`)}
      />
    );
  })();

  const estimateContent = (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      {resumeNotice}
      <Radio.Group value={mode} onChange={event => setMode(event.target.value)}>
        <Space direction="vertical">
          <Radio value="incremental">{t('mode.incremental')}</Radio>
          <Radio value="full">{t('mode.full')}</Radio>
        </Space>
      </Radio.Group>
      {mode === 'full' && (
        <Form layout="inline">
          <Form.Item label={t('fromChapter', { chapter: fromChapter })} style={{ marginBottom: 0 }}>
            <InputNumber min={1} precision={0} value={fromChapter} onChange={value => setFromChapter(value || 1)} />
          </Form.Item>
        </Form>
      )}
      {loadingEstimate ? <Typography.Text type="secondary">{t('loadingEstimate')}</Typography.Text> : estimate ? (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(120px, 1fr))', gap: 12 }}>
          <Statistic title={t('metrics.candidates')} value={estimate.candidates} />
          <Statistic title={t('metrics.batches')} value={estimate.chunks} />
          <Statistic title={t('metrics.calls')} value={`${estimate.calls_min}–${estimate.calls_max}`} />
        </div>
      ) : <Alert type="error" showIcon message={t('estimateFailed')} />}
      {estimate?.candidates === 0 && (
        <Alert type="info" showIcon message={t('emptyCandidates')} description={t('incrementalEmptyHint')} />
      )}
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        <Alert type="info" showIcon message={t('notes.full')} />
        <Alert type="info" showIcon message={t('notes.scope')} />
        <Alert type="warning" showIcon message={t('notes.calls')} />
      </div>
    </div>
  );

  return (
    <>
      <Modal
        title={t('estimateTitle')}
        open={open && !plan}
        onCancel={handleClose}
        footer={(
          <Space>
            <Button onClick={handleClose}>{t('cancel')}</Button>
            <Button type="primary" loading={previewing} disabled={!estimate || estimate.candidates === 0 || loadingEstimate} onClick={startPreview}>
              {t('createPreview')}
            </Button>
          </Space>
        )}
        width={560}
      >
        {previewing ? (
          <Alert
            type="info"
            showIcon
            message={previewProgress?.batches_done !== undefined && previewProgress.batches_total !== undefined
              ? t('taskBatchProgress', { current: previewProgress.batches_done, total: previewProgress.batches_total })
              : t('previewProgress', {
                status: t(previewStatus === 'running' ? 'taskStatus.running' : 'taskStatus.pending'),
              })}
          />
        ) : estimateContent}
      </Modal>
      {plan && (
        <RefreshDiffModal
          open
          projectId={projectId}
          plan={plan}
          applying={applying}
          result={applyResult}
          onCancel={handleClose}
          onApply={applyPlan}
        />
      )}
    </>
  );
}
