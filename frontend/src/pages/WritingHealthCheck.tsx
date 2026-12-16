/**
 * 写作体检页（`/project/:projectId/health-check`）。
 *
 * 双层体检：默认自动跑的零 Token 快速体检 + 按需手动触发的 1 次 AI 深度冲突体检。
 * 页面下方是「用大白话提意见」的调教面板，采纳后自动重跑快速体检。
 *
 * 术语纪律：界面上不出现 prompt / overlay / token / lexicon 等工程词，全部走
 * `healthCheck` 命名空间的白话文案。
 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import { Alert, App, Button, Card, Collapse, Space, Spin, Statistic, Typography } from 'antd';
import { ExperimentOutlined, ReloadOutlined, ThunderboltOutlined } from '@ant-design/icons';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import api from '../services/api';
import { healthCheckApi, isRequestTimeoutError } from '../services/healthCheckApi';
import type {
  DeepHealthCheckResponse,
  HealthCheckItem,
  HealthCheckStats,
  HealthCleanupAction,
  HealthCleanupResponse,
  QuickHealthCheckResponse,
  TuneApplyResponse,
} from '../services/healthCheckApi';
import HealthCheckItemCard from '../components/healthCheck/HealthCheckItemCard';
import PlainTuningPanel from '../components/healthCheck/PlainTuningPanel';
import { invalidateHealthTriggers, markHealthChecked } from '../components/healthCheck/useHealthTriggers';
import { eventBus, EventNames } from '../store/eventBus';

const { Title, Text } = Typography;

const OVERALL_COLOR: Record<
  QuickHealthCheckResponse['overall_status'],
  'success' | 'warning' | 'error'
> = {
  green: 'success',
  yellow: 'warning',
  red: 'error',
};

/**
 * 技术详情只收拢透视台类 ``info``；非 ``prompt.*`` 的 ``info``（如「仍在使用通用预设文风」）
 * 是给作者的可行动提示，必须留在主列表且不影响总览灯色。
 */
const isTechnicalInfo = (item: HealthCheckItem) =>
  item.severity === 'info' && item.code.startsWith('prompt.');

interface HealthCheckLocationState {
  prefillFeedback?: string;
  contextHint?: string;
}

export default function WritingHealthCheck() {
  const { projectId } = useParams<{ projectId: string }>();
  const { t, i18n } = useTranslation('healthCheck');
  const { message, modal } = App.useApp();
  const navigate = useNavigate();
  const location = useLocation();
  const locationState = (location.state ?? null) as HealthCheckLocationState | null;
  const contextHint = locationState?.contextHint;

  const [quick, setQuick] = useState<QuickHealthCheckResponse | null>(null);
  const [deepItems, setDeepItems] = useState<HealthCheckItem[]>([]);
  const [loadingQuick, setLoadingQuick] = useState(false);
  const [loadingDeep, setLoadingDeep] = useState(false);
  const [prefill, setPrefill] = useState<string | undefined>(locationState?.prefillFeedback);
  const [exempting, setExempting] = useState<string | null>(null);
  const [cleaningAction, setCleaningAction] = useState<HealthCleanupAction | null>(null);

  // 读到预填后立刻清空 history state，避免刷新重复填充
  useEffect(() => {
    if (locationState?.prefillFeedback || locationState?.contextHint) {
      navigate(location.pathname, { replace: true, state: null });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const language = i18n.language === 'en' ? 'en' : 'zh';

  const runQuick = useCallback(async () => {
    if (!projectId) return;
    setLoadingQuick(true);
    try {
      const data = await healthCheckApi.quick(projectId);
      setQuick(data);
      markHealthChecked(projectId, data.stats.written_chapters);
      invalidateHealthTriggers(projectId);
    } catch {
      message.error(t('error.requestFailed'));
    } finally {
      setLoadingQuick(false);
    }
  }, [message, projectId, t]);

  useEffect(() => {
    void runQuick();
  }, [runQuick]);

  const handleDeep = async () => {
    if (!projectId) return;
    setLoadingDeep(true);
    try {
      const data: DeepHealthCheckResponse = await healthCheckApi.deep(projectId, language);
      setDeepItems(data.items);
      if (!data.items.length) message.info(t('page.deepEmpty'));
    } catch (err) {
      message.error(isRequestTimeoutError(err) ? t('error.deepTimeout') : t('error.requestFailed'));
    } finally {
      setLoadingDeep(false);
    }
  };

  const handleExempt = async (term: string) => {
    if (!projectId) return;
    setExempting(term);
    try {
      await api.post(`/projects/${projectId}/lexicon-exempt`, { term });
      message.success(t('actions.exempt_success', { term }));
      await runQuick();
    } catch {
      message.error(t('error.requestFailed'));
    } finally {
      setExempting(null);
    }
  };

  const handleApplied = (result: TuneApplyResponse) => {
    if (result.affected_resources.length) {
      eventBus.emit(EventNames.AGENT_DATA_CHANGED, {
        projectId,
        resources: result.affected_resources,
      });
    }
    void runQuick();
  };

  const cleanupActionLabel = (action: HealthCleanupAction) => {
    if (action === 'dedup_symmetric_relationships') {
      return t('cleanup.actions.dedup_symmetric_relationships');
    }
    return t('cleanup.actions.compact_world_facts');
  };

  const cleanupConfirmContent = (
    action: HealthCleanupAction,
    preview: HealthCleanupResponse,
  ) => {
    if (action === 'dedup_symmetric_relationships') {
      return t('cleanup.confirmContent.dedup_symmetric_relationships', {
        before: preview.before_count,
        after: preview.after_count,
        removed: preview.removed_count,
      });
    }
    return t('cleanup.confirmContent.compact_world_facts', {
      before: preview.before_count,
      after: preview.after_count,
      removed: preview.removed_count,
    });
  };

  const handleCleanup = async (action: HealthCleanupAction) => {
    if (!projectId || cleaningAction) return;
    setCleaningAction(action);
    let preview: HealthCleanupResponse;
    try {
      preview = await healthCheckApi.cleanup(projectId, action, true);
    } catch {
      message.error(t('error.requestFailed'));
      return;
    } finally {
      setCleaningAction(null);
    }
    if (!preview.changed || preview.removed_count === 0) {
      message.info(t('cleanup.nothingToClean'));
      return;
    }
    modal.confirm({
      title: t('cleanup.confirmTitle'),
      content: cleanupConfirmContent(action, preview),
      okText: t('cleanup.confirmOk'),
      cancelText: t('cleanup.confirmCancel'),
      onOk: async () => {
        try {
          const res = await healthCheckApi.cleanup(projectId, action, false);
          if (!res.changed || res.removed_count === 0) {
            message.info(t('cleanup.nothingToClean'));
            await runQuick();
            return;
          }
          message.success(
            t('cleanup.success', {
              before: res.before_count,
              after: res.after_count,
              removed: res.removed_count,
            }),
          );
          if (res.affected_resources.length) {
            eventBus.emit(EventNames.AGENT_DATA_CHANGED, {
              projectId,
              resources: res.affected_resources,
            });
          }
          await runQuick();
        } catch {
          message.error(t('error.requestFailed'));
        }
      },
    });
  };

  const navigateAction = (path?: string | null) => {
    if (!projectId || !path) return;
    if (path.startsWith('/')) {
      navigate(path);
      return;
    }
    navigate(`/project/${projectId}/${path}`);
  };

  const stats: HealthCheckStats | null = quick?.stats ?? null;
  const items = useMemo(() => {
    const rank: Record<HealthCheckItem['severity'], number> = {
      red: 0,
      yellow: 1,
      info: 2,
      green: 3,
    };
    return [...(quick?.items ?? [])].sort(
      (a, b) => (rank[a.severity] ?? 99) - (rank[b.severity] ?? 99),
    );
  }, [quick]);
  const mainItems = useMemo(
    () => items.filter((item) => !isTechnicalInfo(item)),
    [items],
  );
  const technicalItems = useMemo(
    () => items.filter(isTechnicalInfo),
    [items],
  );
  const redCount = items.filter((item) => item.severity === 'red').length;
  const yellowCount = items.filter((item) => item.severity === 'yellow').length;
  const overall = quick?.overall_status ?? 'green';

  return (
    // 外层布局（ProjectDetail）高度固定且 overflow hidden，本页必须自带滚动容器，
    // 否则条目增多后内容会被裁掉且无法滚动。
    <div data-testid="health-check-scroll" style={{ height: '100%', overflowY: 'auto', padding: 16 }}>
      <Space direction="vertical" size={12} style={{ width: '100%', maxWidth: 960, margin: '0 auto' }}>
        <Space direction="vertical" size={2}>
          <Title level={4} style={{ margin: 0 }}>
            {t('page.title')}
          </Title>
          <Text type="secondary" style={{ fontSize: 12 }}>
            {t('page.subtitle')}
          </Text>
        </Space>

        <Space size={12} wrap>
          <Button type="primary" icon={<ExperimentOutlined />} loading={loadingQuick} onClick={runQuick}>
            <Space direction="vertical" size={0} style={{ lineHeight: 1.15 }}>
              <span>{t('page.quick')}</span>
              <span style={{ fontSize: 11, opacity: 0.75 }}>{t('page.quickHint')}</span>
            </Space>
          </Button>
          <Button icon={<ThunderboltOutlined />} loading={loadingDeep} onClick={handleDeep}>
            <Space direction="vertical" size={0} style={{ lineHeight: 1.15 }}>
              <span>{t('page.deep')}</span>
              <span style={{ fontSize: 11, opacity: 0.75 }}>{t('page.deepHint')}</span>
            </Space>
          </Button>
          <Button icon={<ReloadOutlined />} type="text" onClick={runQuick} disabled={loadingQuick}>
            {t('page.rerun')}
          </Button>
        </Space>

        {quick?.mode === 'cold_start' ? (
          <Alert type="info" showIcon message={t('page.coldStart')} />
        ) : null}

        {loadingQuick && !quick ? (
          <Space size={8}>
            <Spin size="small" />
            <Text type="secondary">{t('page.running')}</Text>
          </Space>
        ) : null}

        {quick ? (
          <Alert
            type={OVERALL_COLOR[overall]}
            showIcon
            message={t(`page.overall.${overall}`)}
          />
        ) : null}

        {stats ? (
          <Card size="small">
            <Space size={32} wrap>
              <Statistic title={t('page.stats.written')} value={stats.written_chapters} />
              <Statistic
                title={t('page.stats.analyzed')}
                value={t('page.stats.analyzedValue', {
                  analyzed: stats.analyzed_chapters ?? 0,
                  written: stats.written_chapters,
                })}
              />
              <Statistic
                title={t('page.stats.banZone')}
                value={t('page.stats.banZoneValue', {
                  used: stats.ban_zone_used,
                  limit: stats.ban_zone_limit,
                })}
              />
              <Statistic title={t('page.stats.overlays')} value={stats.active_overlays} />
            </Space>
          </Card>
        ) : null}

        {quick ? (
          <Space direction="vertical" size={2}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {t('page.summary.actionable', { red: redCount, yellow: yellowCount })}
            </Text>
            {technicalItems.length ? (
              <Text type="secondary" style={{ fontSize: 12 }}>
                {t('page.summary.info', { total: technicalItems.length })}
              </Text>
            ) : null}
          </Space>
        ) : null}

        {mainItems.map((item, index) => (
          <HealthCheckItemCard
            key={`${item.code}-${index}`}
            item={item}
            projectId={projectId ?? ''}
            onClickAction={
              item.action_path ? () => navigateAction(item.action_path) : undefined
            }
            onExemptTerm={item.code === 'lexicon.genre_hits' ? handleExempt : undefined}
            exemptingTerm={exempting}
            extra={
              item.cleanup_action ? (
                <Button
                  size="small"
                  type="primary"
                  ghost
                  loading={cleaningAction === item.cleanup_action}
                  disabled={cleaningAction !== null && cleaningAction !== item.cleanup_action}
                  onClick={() => void handleCleanup(item.cleanup_action!)}
                >
                  {cleanupActionLabel(item.cleanup_action)}
                </Button>
              ) : undefined
            }
          />
        ))}

        {technicalItems.length ? (
          <Collapse
            size="small"
            items={[
              {
                key: 'technical-details',
                label: t('page.technicalDetails', { total: technicalItems.length }),
                children: technicalItems.map((item, index) => (
                  <HealthCheckItemCard
                    key={`info-${item.code}-${index}`}
                    item={item}
                    projectId={projectId ?? ''}
                    onClickAction={
                      item.action_path
                        ? () => navigateAction(item.action_path)
                        : undefined
                    }
                  />
                )),
              },
            ]}
          />
        ) : null}

        {deepItems.length ? (
          <Card size="small" title={t('page.deep')}>
            {deepItems.map((item, index) => (
              <HealthCheckItemCard
                key={`deep-${item.code}-${index}`}
                item={item}
                projectId={projectId ?? ''}
                onClickAction={
                  item.action_path ? () => navigateAction(item.action_path) : undefined
                }
                extra={
                  <Button
                    size="small"
                    type="link"
                    onClick={() =>
                      setPrefill(`${item.title ?? ''}${item.detail ? `：${item.detail}` : ''}`)
                    }
                  >
                    {t('actions.help_me_fix')}
                  </Button>
                }
              />
            ))}
          </Card>
        ) : null}

        {loadingDeep ? (
          <Space size={8}>
            <Spin size="small" />
            <Text type="secondary">{t('page.deepRunning')}</Text>
          </Space>
        ) : null}

        {projectId ? (
          <PlainTuningPanel
            projectId={projectId}
            prefillFeedback={prefill}
            onApplied={handleApplied}
          />
        ) : null}

        {contextHint ? (
          <Text type="secondary" style={{ fontSize: 12 }}>
            {contextHint}
          </Text>
        ) : null}
      </Space>
    </div>
  );
}
