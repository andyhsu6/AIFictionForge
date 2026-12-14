import { useCallback, useEffect, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import {
  App,
  Button,
  Card,
  Descriptions,
  Divider,
  Empty,
  Input,
  Modal,
  Radio,
  Select,
  Space,
  Spin,
  Switch,
  Table,
  Tag,
  Typography,
  theme,
} from 'antd';
import type { TableColumnsType } from 'antd';
import { DeleteOutlined, PlusOutlined, SafetyCertificateOutlined, SaveOutlined, SettingOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { lexiconApi } from '../../services/lexiconApi';
import type {
  BanMode,
  BanRefItem,
  BanRuleSummary,
  ExtraTermItem,
  LexiconSummary,
  ProjectLexiconConfigResponse,
  ProjectLexiconScanChapterItem,
  ProjectLexiconScanResponse,
  ProjectLexiconScanTopTerm,
  ScriptMode,
} from '../../types/lexicon';

export interface ProjectLexiconPanelProps {
  /** 可选：不传则从路由读取 /project/:projectId。 */
  projectId?: string;
}

function buildExtraTerms(text: string, existing: ExtraTermItem[]): ExtraTermItem[] {
  const byTerm = new Map(existing.map((item) => [item.term, item] as const));
  const seen = new Set<string>();
  const result: ExtraTermItem[] = [];
  for (const raw of text.split('\n')) {
    const term = raw.trim();
    if (!term || seen.has(term)) continue;
    seen.add(term);
    result.push(
      byTerm.get(term) ?? {
        term,
        match_mode: 'literal',
        category: '',
        min_occurrences: 1,
        note: '',
        exemptions: [],
        enabled: true,
      },
    );
  }
  return result;
}

/**
 * 项目级词库与禁词配置面板（/project/:projectId/lexicon-config）。
 * 含生效预览、规则/简繁/风格微调，以及零 token 全书词库体检弹窗。
 */
export default function ProjectLexiconPanel({ projectId: projectIdProp }: ProjectLexiconPanelProps) {
  const { t } = useTranslation('lexicons');
  const { message } = App.useApp();
  const { token } = theme.useToken();
  const navigate = useNavigate();
  const params = useParams<{ projectId: string }>();
  const projectId = projectIdProp ?? params.projectId;

  const [config, setConfig] = useState<ProjectLexiconConfigResponse>();
  const [lexicons, setLexicons] = useState<LexiconSummary[]>([]);
  const [rules, setRules] = useState<BanRuleSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  const [autoMatch, setAutoMatch] = useState(true);
  const [selectedRuleKeys, setSelectedRuleKeys] = useState<string[]>([]);
  const [scriptMode, setScriptMode] = useState<ScriptMode>('zh-Hans');
  const [styleWarnings, setStyleWarnings] = useState(true);
  const [disabledBanRefs, setDisabledBanRefs] = useState<string[]>([]);
  const [extraBanRefs, setExtraBanRefs] = useState<BanRefItem[]>([]);
  const [extraTermsText, setExtraTermsText] = useState('');
  const [exemptTerms, setExemptTerms] = useState<string[]>([]);
  const [exemptInput, setExemptInput] = useState('');

  const [auditOpen, setAuditOpen] = useState(false);
  const [auditLoading, setAuditLoading] = useState(false);
  const [auditResult, setAuditResult] = useState<ProjectLexiconScanResponse>();
  const [exemptingTerm, setExemptingTerm] = useState<string>();
  const [selectedWarningTerms, setSelectedWarningTerms] = useState<string[]>([]);
  const [batchExempting, setBatchExempting] = useState(false);

  const hydrate = useCallback((next: ProjectLexiconConfigResponse) => {
    setAutoMatch(next.enabled_rule_keys === null);
    setSelectedRuleKeys(next.enabled_rule_keys ?? []);
    setScriptMode(next.script_mode);
    setStyleWarnings(next.enable_style_warnings);
    setDisabledBanRefs(next.disabled_ban_refs);
    setExtraBanRefs(next.extra_ban_refs);
    setExtraTermsText(next.extra_forbidden_terms.map((item) => item.term).join('\n'));
    setExemptTerms(next.exempt_terms);
  }, []);

  const load = useCallback(
    async (silent = false) => {
      if (!projectId) return;
      if (!silent) setLoading(true);
      try {
        const [nextConfig, lexiconList, ruleList] = await Promise.all([
          lexiconApi.getProjectConfig(projectId),
          lexiconApi.listLexicons(),
          lexiconApi.listRules(),
        ]);
        setConfig(nextConfig);
        setLexicons(lexiconList.items);
        setRules(ruleList.items);
        hydrate(nextConfig);
      } catch {
        message.error(t('projectPanel.loadFailed'));
      } finally {
        if (!silent) setLoading(false);
      }
    },
    [projectId, hydrate, message, t],
  );

  useEffect(() => {
    void load();
  }, [load]);

  const runAudit = useCallback(async () => {
    if (!projectId) return;
    setAuditLoading(true);
    try {
      setAuditResult(await lexiconApi.scanProject(projectId));
      setSelectedWarningTerms([]);
    } catch {
      message.error(t('chapterAudit.scanFailed'));
    } finally {
      setAuditLoading(false);
    }
  }, [projectId, message, t]);

  const openAudit = () => {
    setAuditOpen(true);
    void runAudit();
  };

  const handleExempt = async (term: string) => {
    if (!projectId) return;
    setExemptingTerm(term);
    try {
      await lexiconApi.exemptProjectTerm(projectId, term);
      message.success(t('chapterAudit.exemptSuccess', { term }));
      await load(true);
      await runAudit();
    } catch {
      message.error(t('toast.operationFailed'));
    } finally {
      setExemptingTerm(undefined);
    }
  };

  const handleBatchExempt = async () => {
    if (!projectId || selectedWarningTerms.length === 0) return;
    setBatchExempting(true);
    try {
      const result = await lexiconApi.exemptProjectTermsBatch(projectId, selectedWarningTerms);
      message.success(t('chapterAudit.batchExemptSuccess', { total: result.added_count }));
      setSelectedWarningTerms([]);
      await load(true);
      await runAudit();
    } catch {
      message.error(t('toast.operationFailed'));
    } finally {
      setBatchExempting(false);
    }
  };

  const save = async () => {
    if (!projectId) return;
    setSaving(true);
    try {
      const updated = await lexiconApi.updateProjectConfig(projectId, {
        enabled_rule_keys: autoMatch ? null : selectedRuleKeys,
        disabled_ban_refs: disabledBanRefs,
        extra_ban_refs: extraBanRefs,
        extra_forbidden_terms: buildExtraTerms(extraTermsText, config?.extra_forbidden_terms ?? []),
        exempt_terms: exemptTerms,
        script_mode: scriptMode,
        enable_style_warnings: styleWarnings,
      });
      setConfig(updated);
      hydrate(updated);
      message.success(t('projectPanel.saved'));
    } catch {
      message.error(t('toast.operationFailed'));
    } finally {
      setSaving(false);
    }
  };

  const addExtraBanRef = () => {
    const available = domainLexicons.find((item) => !extraBanRefs.some((ref) => ref.lexicon_key === item.lexicon_key));
    if (!available) {
      message.warning(t('page.empty'));
      return;
    }
    setExtraBanRefs((prev) => [...prev, { lexicon_key: available.lexicon_key, mode: 'hard_ban' }]);
  };

  const addExempt = () => {
    const term = exemptInput.trim();
    if (!term) return;
    setExemptTerms((prev) => (prev.includes(term) ? prev : [...prev, term]));
    setExemptInput('');
  };

  const scriptModeLabel = (mode: ScriptMode) =>
    mode === 'zh-Hans' ? t('scriptModes.zhHans') : mode === 'zh-Hant' ? t('scriptModes.zhHant') : t('scriptModes.off');
  const banModeLabel = (mode: BanMode) => (mode === 'hard_ban' ? t('modes.hardBan') : t('modes.warningOnly'));

  const domainLexicons = lexicons.filter((item) => item.lexicon_type === 'domain');
  const domainLexiconOptions = domainLexicons.map((item) => ({
    value: item.lexicon_key,
    label: item.name ? `${item.name} (${item.lexicon_key})` : item.lexicon_key,
  }));
  const ruleOptions = rules.map((rule) => ({
    value: rule.rule_key,
    label: rule.name ? `${rule.name} (${rule.rule_key})` : rule.rule_key,
  }));

  const buildTermColumns = (countColor: string): TableColumnsType<ProjectLexiconScanTopTerm> => [
    {
      title: t('common.term'),
      dataIndex: 'term',
      key: 'term',
      render: (term: string, row) => (
        <Space size={4}>
          <span>{term}</span>
          <Tag color={countColor}>{row.count}</Tag>
        </Space>
      ),
    },
    { title: t('common.category'), dataIndex: 'category', key: 'category', width: 120 },
    { title: t('common.note'), dataIndex: 'note', key: 'note', ellipsis: true },
    {
      title: t('common.chapters'),
      dataIndex: 'chapters',
      key: 'chapters',
      render: (chapters: number[]) =>
        chapters.length
          ? chapters.map((n) => <Tag key={n}>{t('chapterAudit.chapter', { number: n })}</Tag>)
          : t('common.none'),
    },
    {
      title: t('common.actions'),
      key: 'actions',
      width: 110,
      render: (_value: unknown, row) => (
        <Button
          type="link"
          size="small"
          loading={exemptingTerm === row.term}
          onClick={() => void handleExempt(row.term)}
        >
          {t('chapterAudit.exempt')}
        </Button>
      ),
    },
  ];

  const topTermColumns = buildTermColumns('blue');
  const warningTermColumns = buildTermColumns('gold');

  const chapterColumns: TableColumnsType<ProjectLexiconScanChapterItem> = [
    {
      title: t('common.chapters'),
      key: 'chapter',
      render: (_value: unknown, row) => (
        <Space size={4}>
          <Tag>{t('chapterAudit.chapter', { number: row.chapter_number })}</Tag>
          <span>{row.title}</span>
        </Space>
      ),
    },
    { title: t('chapterAudit.totalHardHits'), dataIndex: 'hard_hit_count', key: 'hard', width: 110 },
    { title: t('chapterAudit.totalScriptHits'), dataIndex: 'script_hit_count', key: 'script', width: 110 },
    { title: t('chapterAudit.totalWarnings'), dataIndex: 'warning_count', key: 'warning', width: 110 },
    {
      title: t('chapterAudit.sampleHits'),
      key: 'samples',
      render: (_value: unknown, row) =>
        row.sample_hits.length
          ? row.sample_hits.slice(0, 4).map((hit, index) => (
              <Tag key={`${hit.term}-${index}`} color="red">
                {hit.term}
              </Tag>
            ))
          : t('common.none'),
    },
  ];

  if (!projectId) return null;

  if (!config) {
    return loading ? (
      <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', height: '100%' }}>
        <Spin size="large" />
      </div>
    ) : (
      <Empty description={t('projectPanel.loadFailed')} style={{ marginTop: 80 }} />
    );
  }

  const resolved = config.resolved;
  const banRefEntries = Object.entries(resolved.effective_ban_refs);

  return (
    <div style={{ height: '100%', overflowY: 'auto', paddingRight: 4 }}>
      <Card size="small" style={{ marginBottom: 16 }}>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 12, justifyContent: 'space-between', alignItems: 'flex-start' }}>
          <div>
            <Typography.Title level={4} style={{ margin: 0 }}>
              {t('projectPanel.title')}
            </Typography.Title>
            <Typography.Text type="secondary">{t('projectPanel.subtitle')}</Typography.Text>
            <div style={{ marginTop: 8 }}>
              <Tag color="purple">{t('projectPanel.currentGenre', { genre: config.genre })}</Tag>
            </div>
          </div>
          <Space wrap>
            <Button icon={<SettingOutlined />} onClick={() => navigate('/lexicons')}>
              {t('projectPanel.goGlobal')}
            </Button>
            <Button icon={<SafetyCertificateOutlined />} onClick={openAudit}>
              {t('chapterAudit.scanProject')}
            </Button>
            <Button type="primary" icon={<SaveOutlined />} loading={saving} onClick={() => void save()}>
              {t('projectPanel.save')}
            </Button>
          </Space>
        </div>
      </Card>

      <Card size="small" title={t('projectPanel.previewSection')} style={{ marginBottom: 16 }}>
        <Space direction="vertical" size={8} style={{ width: '100%' }}>
          <div>
            <Typography.Text strong>{t('projectPanel.appliedRules')}</Typography.Text>
            <div style={{ marginTop: 4 }}>
              {resolved.applied_rules.length ? (
                resolved.applied_rules.map((key) => (
                  <Tag key={key} color="blue">
                    {key}
                  </Tag>
                ))
              ) : (
                <Typography.Text type="secondary">{t('projectPanel.noRules')}</Typography.Text>
              )}
            </div>
          </div>
          <div>
            <Typography.Text strong>{t('projectPanel.effectiveBanRefs')}</Typography.Text>
            <div style={{ marginTop: 4 }}>
              {banRefEntries.length ? (
                banRefEntries.map(([key, mode]) => (
                  <Tag key={key} color={mode === 'hard_ban' ? 'red' : 'gold'}>
                    {key} · {banModeLabel(mode)}
                  </Tag>
                ))
              ) : (
                <Typography.Text type="secondary">{t('common.none')}</Typography.Text>
              )}
            </div>
          </div>
          <div>
            <Typography.Text strong>{t('projectPanel.allowedLexicons')}</Typography.Text>
            <div style={{ marginTop: 4 }}>
              {resolved.allowed_lexicon_keys.length ? (
                resolved.allowed_lexicon_keys.map((key) => (
                  <Tag key={key} color="green">
                    {key}
                  </Tag>
                ))
              ) : (
                <Typography.Text type="secondary">{t('common.none')}</Typography.Text>
              )}
            </div>
          </div>
          <Space size={8} wrap>
            <Tag color="red">{t('projectPanel.hardBanCount', { count: resolved.hard_ban_term_count })}</Tag>
            <Tag color="gold">{t('projectPanel.warningOnlyCount', { count: resolved.warning_only_term_count })}</Tag>
            <Tag>{scriptModeLabel(resolved.script_mode)}</Tag>
          </Space>
        </Space>
      </Card>

      <Card size="small" title={t('projectPanel.rulesSection')}>
        <Space direction="vertical" size={12} style={{ width: '100%' }}>
          <Radio.Group
            value={autoMatch ? 'auto' : 'manual'}
            onChange={(event) => setAutoMatch(event.target.value === 'auto')}
            options={[
              { label: t('projectPanel.autoMatch'), value: 'auto' },
              { label: t('projectPanel.manualRules'), value: 'manual' },
            ]}
          />

          {!autoMatch && (
            <div>
              <Typography.Text strong>{t('projectPanel.manualRules')}</Typography.Text>
              <Select
                mode="multiple"
                allowClear
                style={{ width: '100%', marginTop: 4 }}
                placeholder={t('projectPanel.manualRules')}
                value={selectedRuleKeys}
                onChange={setSelectedRuleKeys}
                options={ruleOptions}
              />
            </div>
          )}

          <div style={{ display: 'flex', gap: 24, flexWrap: 'wrap' }}>
            <div>
              <Typography.Text strong>{t('projectPanel.scriptMode')}</Typography.Text>
              <div style={{ marginTop: 4 }}>
                <Select<ScriptMode>
                  value={scriptMode}
                  onChange={setScriptMode}
                  style={{ width: 180 }}
                  options={[
                    { value: 'zh-Hans', label: t('scriptModes.zhHans') },
                    { value: 'zh-Hant', label: t('scriptModes.zhHant') },
                    { value: 'off', label: t('scriptModes.off') },
                  ]}
                />
              </div>
            </div>
            <div>
              <Typography.Text strong>{t('projectPanel.styleWarnings')}</Typography.Text>
              <div style={{ marginTop: 4, display: 'flex', alignItems: 'center', gap: 8 }}>
                <Switch checked={styleWarnings} onChange={setStyleWarnings} />
                <Typography.Text type="secondary">{t('projectPanel.styleWarningsHint')}</Typography.Text>
              </div>
            </div>
          </div>

          <Divider style={{ margin: '4px 0' }} />
          <Typography.Text strong>{t('projectPanel.fineTune')}</Typography.Text>

          <div>
            <Typography.Text>{t('projectPanel.disabledBanRefs')}</Typography.Text>
            <Select
              mode="multiple"
              allowClear
              style={{ width: '100%', marginTop: 4 }}
              placeholder={t('projectPanel.disabledBanRefs')}
              value={disabledBanRefs}
              onChange={setDisabledBanRefs}
              options={domainLexiconOptions}
            />
          </div>

          <div>
            <Typography.Text>{t('projectPanel.extraBanRefs')}</Typography.Text>
            <Space direction="vertical" size={8} style={{ width: '100%', marginTop: 4 }}>
              {extraBanRefs.map((ref, index) => (
                <Space key={`${ref.lexicon_key}-${index}`} wrap>
                  <Select
                    style={{ width: 240 }}
                    placeholder={t('projectPanel.extraBanRefs')}
                    value={ref.lexicon_key || undefined}
                    options={domainLexiconOptions}
                    onChange={(value: string) =>
                      setExtraBanRefs((prev) =>
                        prev.map((item, i) => (i === index ? { ...item, lexicon_key: value } : item)),
                      )
                    }
                  />
                  <Radio.Group
                    size="small"
                    value={ref.mode}
                    onChange={(event) =>
                      setExtraBanRefs((prev) =>
                        prev.map((item, i) => (i === index ? { ...item, mode: event.target.value as BanMode } : item)),
                      )
                    }
                    options={[
                      { label: t('modes.hardBan'), value: 'hard_ban' },
                      { label: t('modes.warningOnly'), value: 'warning_only' },
                    ]}
                  />
                  <Button
                    danger
                    type="text"
                    icon={<DeleteOutlined />}
                    onClick={() => setExtraBanRefs((prev) => prev.filter((_item, i) => i !== index))}
                  />
                </Space>
              ))}
              <Button size="small" icon={<PlusOutlined />} onClick={addExtraBanRef}>
                {t('projectPanel.extraBanRefs')}
              </Button>
            </Space>
          </div>

          <div>
            <Typography.Text>{t('projectPanel.extraForbiddenTerms')}</Typography.Text>
            <div>
              <Typography.Text type="secondary">{t('projectPanel.extraForbiddenTermsHint')}</Typography.Text>
            </div>
            <Input.TextArea
              rows={4}
              style={{ marginTop: 4 }}
              value={extraTermsText}
              onChange={(event) => setExtraTermsText(event.target.value)}
            />
          </div>

          <div>
            <Typography.Text>{t('projectPanel.exemptTerms')}</Typography.Text>
            <div style={{ marginTop: 4 }}>
              {exemptTerms.map((term) => (
                <Tag
                  key={term}
                  closable
                  onClose={(event) => {
                    event.preventDefault();
                    setExemptTerms((prev) => prev.filter((item) => item !== term));
                  }}
                >
                  {term}
                </Tag>
              ))}
            </div>
            <Space.Compact style={{ width: 360, marginTop: 8 }}>
              <Input
                value={exemptInput}
                placeholder={t('projectPanel.exemptPlaceholder')}
                onChange={(event) => setExemptInput(event.target.value)}
                onPressEnter={addExempt}
              />
              <Button onClick={addExempt}>{t('projectPanel.addExempt')}</Button>
            </Space.Compact>
          </div>
        </Space>
      </Card>

      <Modal
        open={auditOpen}
        title={t('chapterAudit.title')}
        width={1000}
        footer={null}
        onCancel={() => {
          setAuditOpen(false);
          setSelectedWarningTerms([]);
        }}
        destroyOnHidden
      >
        <Typography.Paragraph type="secondary">{t('chapterAudit.description')}</Typography.Paragraph>
        {auditLoading ? (
          <div style={{ textAlign: 'center', padding: 24 }}>
            <Spin />
          </div>
        ) : auditResult ? (
          <>
            <Descriptions
              size="small"
              column={{ xs: 1, sm: 2, md: 3 }}
              style={{ marginBottom: 8 }}
              items={[
                { key: 'totalChapters', label: t('chapterAudit.totalChapters'), children: auditResult.total_chapters },
                { key: 'flaggedChapters', label: t('chapterAudit.flaggedChapters'), children: auditResult.flagged_chapters },
                { key: 'warningChapters', label: t('chapterAudit.warningChapters'), children: auditResult.warning_chapters },
                { key: 'totalHardHits', label: t('chapterAudit.totalHardHits'), children: auditResult.total_hard_hits },
                { key: 'totalScriptHits', label: t('chapterAudit.totalScriptHits'), children: auditResult.total_script_hits },
                { key: 'totalWarnings', label: t('chapterAudit.totalWarnings'), children: auditResult.total_warnings },
              ]}
            />
            <Typography.Text type="secondary">{t('chapterAudit.elapsed', { ms: auditResult.elapsed_ms })}</Typography.Text>

            <Divider orientation="left" orientationMargin={0}>
              {t('chapterAudit.topTerms')}
            </Divider>
            <Table<ProjectLexiconScanTopTerm>
              rowKey="term"
              size="small"
              columns={topTermColumns}
              dataSource={auditResult.top_terms}
              pagination={false}
              scroll={{ x: 720 }}
            />

            <Divider orientation="left" orientationMargin={0}>
              {t('chapterAudit.warningTerms')}
            </Divider>
            <Space style={{ marginBottom: 8 }}>
              <Button
                type="primary"
                size="small"
                icon={<SafetyCertificateOutlined />}
                loading={batchExempting}
                disabled={selectedWarningTerms.length === 0}
                onClick={() => void handleBatchExempt()}
              >
                {t('chapterAudit.batchExempt', { total: selectedWarningTerms.length })}
              </Button>
            </Space>
            <Table<ProjectLexiconScanTopTerm>
              rowKey="term"
              size="small"
              columns={warningTermColumns}
              dataSource={auditResult.warning_terms ?? []}
              pagination={{ pageSize: 20, hideOnSinglePage: true }}
              rowSelection={{
                selectedRowKeys: selectedWarningTerms,
                onChange: (keys) => setSelectedWarningTerms(keys.map(String)),
              }}
              locale={{ emptyText: t('chapterAudit.noWarningTerms') }}
              scroll={{ x: 720 }}
            />

            <Divider orientation="left" orientationMargin={0}>
              {t('chapterAudit.chapters')}
            </Divider>
            <Table<ProjectLexiconScanChapterItem>
              rowKey={(row) => `${row.chapter_id ?? 'chapter'}-${row.chapter_number}`}
              size="small"
              columns={chapterColumns}
              dataSource={auditResult.chapters}
              pagination={false}
              scroll={{ x: 720 }}
            />
          </>
        ) : (
          <Empty
            description={t('chapterAudit.noHits')}
            style={{ marginTop: 8, borderTop: `1px solid ${token.colorBorderSecondary}` }}
          />
        )}
      </Modal>
    </div>
  );
}
