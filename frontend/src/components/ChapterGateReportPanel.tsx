import React from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Card, Space, Tag, Typography, theme } from 'antd';
import { CheckCircleOutlined, CloseOutlined, ToolOutlined, WarningOutlined } from '@ant-design/icons';
import type { GatePatchTarget, GateReport } from '../types';
import { getGateTargetKey, locateParagraphForPatch } from '../utils/chapterParagraphs';
import type { ParagraphSpan } from '../utils/chapterParagraphs';

const { Text } = Typography;

export interface ChapterGateReportPanelProps {
  report: GateReport | null;
  content: string;
  baselineParagraphCount?: number | null;
  hasUnsavedChanges?: boolean;
  disabled?: boolean;
  appliedKeys?: ReadonlySet<string>;
  onQuickFix: (target: GatePatchTarget, span: ParagraphSpan) => void;
  onDismiss?: () => void;
}

/** 严重度 → Ant Design Tag 预设色（不引入硬编码色值，随主题切换）。 */
const severityTagColor = (severity: string): string => {
  if (severity === 'high') {
    return 'red';
  }
  if (severity === 'medium') {
    return 'orange';
  }
  return 'default';
};

/**
 * 门禁结果面板：展示等级、各维命中统计、自愈摘要与逐条一键局部修复入口。
 *
 * 补丁目标定位复用 `locateParagraphForPatch`，段号展示为 1-based；定位失败或
 * 正文有未保存修改时禁用修复入口，避免按旧段落号错位改写。
 */
export const ChapterGateReportPanel: React.FC<ChapterGateReportPanelProps> = ({
  report,
  content,
  baselineParagraphCount,
  hasUnsavedChanges = false,
  disabled = false,
  appliedKeys,
  onQuickFix,
  onDismiss,
}) => {
  const { t } = useTranslation('chapters');
  const { token } = theme.useToken();

  if (!report || !report.available) {
    return null;
  }

  const patchTargets = report.patch_targets ?? [];
  const hasTargets = patchTargets.length > 0;
  const issueCount = hasTargets
    ? patchTargets.length
    : report.hard_hit_count +
      report.script_hit_count +
      report.cliche_alert_count +
      report.repetition_hit_count +
      (report.contract_l2_hit_count ?? 0);
  const showL2 = report.contract_l2_hit_count != null || report.level.includes('L2');

  const sourceLabel = (source: string): string => {
    switch (source) {
      case 'lexicon':
        return t('verifyGate.source.lexicon');
      case 'script':
        return t('verifyGate.source.script');
      case 'repetition':
        return t('verifyGate.source.repetition');
      case 'cliche_quota':
        return t('verifyGate.source.cliche_quota');
      case 'contract_l2':
        return t('verifyGate.source.contract_l2');
      default:
        return source;
    }
  };

  const severityLabel = (severity: string): string => {
    switch (severity) {
      case 'high':
        return t('verifyGate.severity.high');
      case 'medium':
        return t('verifyGate.severity.medium');
      default:
        return severity;
    }
  };

  const countsVariables = {
    hard: report.hard_hit_count,
    script: report.script_hit_count,
    repetition: report.repetition_hit_count,
    cliche: report.cliche_alert_count,
  };

  return (
    <Card
      size="small"
      title={
        <Space size={8} wrap>
          <Text strong>{t('verifyGate.title')}</Text>
          <Tag>{t('verifyGate.levelTag', { level: report.level })}</Tag>
        </Space>
      }
      extra={
        onDismiss ? (
          <Button
            type="text"
            size="small"
            icon={<CloseOutlined />}
            onClick={onDismiss}
            aria-label={t('verifyGate.dismiss')}
          >
            {t('verifyGate.dismiss')}
          </Button>
        ) : undefined
      }
      style={{
        marginBottom: 12,
        borderColor: token.colorBorderSecondary,
        background: token.colorFillQuaternary,
      }}
      styles={{ body: { padding: 12 } }}
    >
      <Space direction="vertical" size={8} style={{ width: '100%' }}>
        <Space size={12} wrap>
          {report.passed && (
            <Text style={{ color: token.colorSuccess }}>
              <CheckCircleOutlined /> {t('verifyGate.passed')}
            </Text>
          )}
          {(!report.passed || hasTargets) && (
            <Text style={{ color: token.colorWarning }}>
              <WarningOutlined /> {t('verifyGate.warning', { n: issueCount })}
            </Text>
          )}
        </Space>

        <Text type="secondary" style={{ fontSize: 12 }}>
          {showL2
            ? t('verifyGate.countsWithL2', {
                ...countsVariables,
                l2: report.contract_l2_hit_count ?? 0,
              })
            : t('verifyGate.counts', countsVariables)}
        </Text>

        {report.self_heal?.attempted && (
          <Alert
            type={report.self_heal.rolled_back ? 'warning' : 'success'}
            showIcon
            message={
              report.self_heal.rolled_back
                ? t('verifyGate.selfHealRolledBack', {
                    reason: report.self_heal.rollback_reason || t('label.unknownError'),
                  })
                : t('verifyGate.selfHealPatched', {
                    blocks: report.self_heal.patched_blocks,
                    before: report.self_heal.before_high_hits,
                    after: report.self_heal.after_high_hits,
                  })
            }
            description={
              report.self_heal.l2_reverified === false
                ? t('verifyGate.l2NotReverified')
                : undefined
            }
          />
        )}

        {hasUnsavedChanges && <Alert type="warning" showIcon message={t('verifyGate.unsavedHint')} />}

        {patchTargets.map((target) => {
          const key = getGateTargetKey(target);
          const isApplied = appliedKeys?.has(key) ?? false;
          const span = locateParagraphForPatch(content, target.paragraph_index, {
            matchedText: target.matched_text,
            expectedParagraphCount: baselineParagraphCount,
          });
          const canFix = !disabled && !hasUnsavedChanges && !isApplied && span != null;

          return (
            <div
              key={key}
              style={{
                border: `1px solid ${token.colorBorderSecondary}`,
                borderRadius: token.borderRadius,
                padding: '8px 10px',
                background: token.colorBgContainer,
              }}
            >
              <Space size={6} wrap style={{ marginBottom: 4 }}>
                <Text strong>
                  {t('verifyGate.paragraphLabel', { index: target.paragraph_index + 1 })}
                </Text>
                <Tag color="blue">{sourceLabel(target.source)}</Tag>
                <Tag color={severityTagColor(target.severity)}>
                  {severityLabel(target.severity)}
                </Tag>
              </Space>
              <div style={{ fontSize: 12, lineHeight: 1.6 }}>
                <div style={{ color: token.colorText }}>{target.reason}</div>
                {target.fix_hint && (
                  <div style={{ color: token.colorTextSecondary }}>{target.fix_hint}</div>
                )}
                {!span && !isApplied && (
                  <div style={{ color: token.colorTextTertiary }}>{t('verifyGate.cannotLocate')}</div>
                )}
              </div>
              <div style={{ marginTop: 6 }}>
                <Button
                  size="small"
                  type="primary"
                  ghost
                  disabled={!canFix}
                  icon={isApplied ? <CheckCircleOutlined /> : <ToolOutlined />}
                  onClick={() => {
                    if (span) {
                      onQuickFix(target, span);
                    }
                  }}
                >
                  {isApplied ? t('verifyGate.applied') : t('verifyGate.quickFix')}
                </Button>
              </div>
            </div>
          );
        })}
      </Space>
    </Card>
  );
};

export default ChapterGateReportPanel;
