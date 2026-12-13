/**
 * 关键节点轻量提醒条（非阻塞，单页最多一条）。
 *
 * 数据来自 `useHealthTriggers`（后端零 LLM 接口 + 一次性 sessionStorage 导入标志）。
 * 作者点「暂不处理」后按指纹写入 localStorage，同指纹不再弹出。
 */
import { useCallback } from 'react';
import { Alert, Button, Space } from 'antd';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { useHealthTriggers } from './useHealthTriggers';

export interface HealthCheckTriggerBannerProps {
  projectId?: string;
  /** 自定义「去体检」行为（默认跳转 /project/:id/health-check 并带预填意见）。 */
  onOpenHealthCheck?: (prefill?: string) => void;
  style?: React.CSSProperties;
}

export default function HealthCheckTriggerBanner({
  projectId,
  onOpenHealthCheck,
  style,
}: HealthCheckTriggerBannerProps) {
  const { t } = useTranslation('healthCheck');
  const navigate = useNavigate();
  const { trigger, dismiss } = useHealthTriggers(projectId);

  const handleOpen = useCallback(() => {
    if (!trigger || !projectId) return;
    const instructions = Array.isArray(trigger.params.instructions)
      ? (trigger.params.instructions as unknown[]).map(String).filter(Boolean)
      : [];
    const prefill = trigger.key === 'consecutive_rewrites' ? instructions.join('；') : '';
    if (onOpenHealthCheck) {
      onOpenHealthCheck(prefill || undefined);
      return;
    }
    navigate(`/project/${projectId}/health-check`, {
      state: prefill ? { prefillFeedback: prefill } : undefined,
    });
  }, [navigate, onOpenHealthCheck, projectId, trigger]);

  if (!trigger) return null;

  const attempts = Number(trigger.params.attempts ?? 0);
  const total = Number(trigger.params.total ?? 0);
  const message =
    trigger.key === 'consecutive_rewrites'
      ? attempts >= 2
        ? t('trigger.consecutive_rewrites', { attempts })
        : t('trigger.consecutive_rewrites_total', { total: Math.max(total, attempts) })
      : trigger.key === 'milestone_chapters'
        ? t('trigger.milestone_chapters', { written: Number(trigger.params.written ?? 0) })
        : trigger.key === 'post_import'
          ? t('trigger.post_import')
          : t('trigger.post_setup');

  return (
    <Alert
      type="info"
      showIcon
      style={style}
      message={message}
      action={
        <Space size={4}>
          <Button size="small" type="link" onClick={handleOpen}>
            {t('trigger.open')}
          </Button>
          <Button size="small" type="text" onClick={() => dismiss(trigger)}>
            {t('trigger.dismiss')}
          </Button>
        </Space>
      }
    />
  );
}
