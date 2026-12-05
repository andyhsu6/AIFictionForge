import { useCallback, useEffect, useRef, useState } from 'react';
import { App, Button, Card, Divider, Space, Tag, Typography, theme } from 'antd';
import { ReloadOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { lexiconApi } from '../../services/lexiconApi';
import type { ChapterLexiconScanResponse, ScanMatchHit } from '../../types/lexicon';

export interface ChapterLexiconAuditCardProps {
  projectId: string;
  chapterId: string;
}

/**
 * 章节分析页实时零 token 词库体检卡片。
 * 挂载或 chapterId 变化时自动扫描本章，支持一键「本书豁免」后立即复扫。
 */
export function ChapterLexiconAuditCard({ projectId, chapterId }: ChapterLexiconAuditCardProps) {
  const { t } = useTranslation('lexicons');
  const { message } = App.useApp();
  const { token } = theme.useToken();
  const [scan, setScan] = useState<ChapterLexiconScanResponse>();
  const [loading, setLoading] = useState(false);
  const requestId = useRef(0);

  const load = useCallback(async () => {
    if (!projectId || !chapterId) return;
    const current = ++requestId.current;
    setLoading(true);
    try {
      const result = await lexiconApi.scanChapter(projectId, chapterId);
      if (current === requestId.current) setScan(result);
    } catch {
      if (current === requestId.current) message.error(t('chapterAudit.scanFailed'));
    } finally {
      if (current === requestId.current) setLoading(false);
    }
  }, [projectId, chapterId, message, t]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleExempt = async (term: string) => {
    try {
      await lexiconApi.exemptProjectTerm(projectId, term);
      message.success(t('chapterAudit.exemptSuccess', { term }));
      await load();
    } catch {
      message.error(t('toast.operationFailed'));
    }
  };

  const renderMatchHits = (hits: ScanMatchHit[], color: string) => (
    <div style={{ maxHeight: 180, overflowY: 'auto' }}>
      {hits.map((hit, index) => (
        <div
          key={`${hit.term}-${hit.start}-${index}`}
          style={{
            display: 'flex',
            alignItems: 'flex-start',
            gap: 8,
            padding: '4px 0',
            borderBottom: `1px solid ${token.colorBorderSecondary}`,
          }}
        >
          <Space size={4} wrap style={{ flex: 1, minWidth: 0 }}>
            <Tag color={color}>{hit.term}</Tag>
            {hit.category ? <Tag>{hit.category}</Tag> : null}
            {hit.note ? <Typography.Text type="secondary">{hit.note}</Typography.Text> : null}
            {hit.snippet ? (
              <Typography.Text type="secondary" ellipsis style={{ maxWidth: 320 }}>
                {hit.snippet}
              </Typography.Text>
            ) : null}
          </Space>
          <Button type="link" size="small" onClick={() => void handleExempt(hit.term)}>
            {t('chapterAudit.exempt')}
          </Button>
        </div>
      ))}
    </div>
  );

  const hasHits = !!scan && (scan.hard_hits.length > 0 || scan.script_hits.length > 0 || scan.warnings.length > 0);

  return (
    <Card
      size="small"
      loading={loading && !scan}
      title={t('chapterAudit.scanResult')}
      extra={
        <Button size="small" icon={<ReloadOutlined />} loading={loading} onClick={() => void load()}>
          {t('actions.refresh')}
        </Button>
      }
    >
      {scan && (
        <>
          <Space size={[8, 8]} wrap style={{ marginBottom: 8 }}>
            <Tag color={scan.summary.hard_hit_count > 0 ? 'red' : 'default'}>
              {t('chapterAudit.hardHitCount', { count: scan.summary.hard_hit_count })}
            </Tag>
            <Tag color={scan.summary.script_hit_count > 0 ? 'orange' : 'default'}>
              {t('chapterAudit.scriptHitCount', { count: scan.summary.script_hit_count })}
            </Tag>
            <Tag color={scan.summary.warning_count > 0 ? 'gold' : 'default'}>
              {t('chapterAudit.warningCount', { count: scan.summary.warning_count })}
            </Tag>
            <Typography.Text type="secondary">{t('chapterAudit.elapsed', { ms: scan.elapsed_ms })}</Typography.Text>
          </Space>

          {!hasHits ? (
            <Typography.Text type="secondary">{t('chapterAudit.noHits')}</Typography.Text>
          ) : (
            <>
              {scan.hard_hits.length > 0 && (
                <>
                  <Divider orientation="left" orientationMargin={0} style={{ margin: '8px 0' }}>
                    {t('chapterAudit.totalHardHits')} ({scan.hard_hits.length})
                  </Divider>
                  {renderMatchHits(scan.hard_hits, 'red')}
                </>
              )}

              {scan.script_hits.length > 0 && (
                <>
                  <Divider orientation="left" orientationMargin={0} style={{ margin: '8px 0' }}>
                    {t('chapterAudit.totalScriptHits')} ({scan.script_hits.length})
                  </Divider>
                  <div style={{ maxHeight: 180, overflowY: 'auto' }}>
                    {scan.script_hits.map((hit, index) => (
                      <div
                        key={`${hit.char}-${hit.index}-${index}`}
                        style={{
                          padding: '4px 0',
                          borderBottom: `1px solid ${token.colorBorderSecondary}`,
                        }}
                      >
                        <Tag color="orange">
                          {hit.char} → {hit.suggested}
                        </Tag>
                        {hit.context ? <Typography.Text type="secondary">{hit.context}</Typography.Text> : null}
                      </div>
                    ))}
                  </div>
                </>
              )}

              {scan.warnings.length > 0 && (
                <>
                  <Divider orientation="left" orientationMargin={0} style={{ margin: '8px 0' }}>
                    {t('chapterAudit.totalWarnings')} ({scan.warnings.length})
                  </Divider>
                  {renderMatchHits(scan.warnings, 'gold')}
                </>
              )}
            </>
          )}
        </>
      )}
    </Card>
  );
}

export default ChapterLexiconAuditCard;
