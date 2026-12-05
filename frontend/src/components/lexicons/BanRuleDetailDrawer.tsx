import { useCallback, useEffect, useMemo, useState } from 'react';
import { App, Button, Checkbox, Drawer, Form, Input, InputNumber, Select, Segmented, Space, Switch, Table, Tag, Typography } from 'antd';
import type { TableColumnsType } from 'antd';
import { MinusCircleOutlined, PlusOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { lexiconApi } from '../../services/lexiconApi';
import type { BanMode, BanRefItem, BanRuleDetail, ExtraTermItem, LexiconSummary, ScalePatternItem, ScriptMode } from '../../types/lexicon';

export interface BanRuleDetailDrawerProps {
  open: boolean;
  ruleKey: string | null;
  lexicons: LexiconSummary[];
  onClose: () => void;
  onChanged: () => void;
}

const splitLines = (value?: string) => (value ?? '').split(/\r?\n/).map((line) => line.trim()).filter(Boolean);

export function BanRuleDetailDrawer({ open, ruleKey, lexicons, onClose, onChanged }: BanRuleDetailDrawerProps) {
  const { t } = useTranslation('lexicons');
  const { message, modal } = App.useApp();
  const [form] = Form.useForm();
  const [detail, setDetail] = useState<BanRuleDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [banRefs, setBanRefs] = useState<BanRefItem[]>([]);
  const [testText, setTestText] = useState('');
  const [scriptMode, setScriptMode] = useState<ScriptMode>('zh-Hans');
  const [styleWarnings, setStyleWarnings] = useState(true);
  const [testResult, setTestResult] = useState<Awaited<ReturnType<typeof lexiconApi.testRule>>>();
  const domainLexicons = useMemo(() => lexicons.filter((item) => item.lexicon_type === 'domain'), [lexicons]);
  const lexiconByKey = useMemo(() => new Map(domainLexicons.map((item) => [item.lexicon_key, item])), [domainLexicons]);

  const loadRule = useCallback(async () => {
    if (!ruleKey) return;
    setLoading(true);
    try {
      const value = await lexiconApi.getRule(ruleKey);
      setDetail(value); setBanRefs(value.ban_refs ?? []);
      form.setFieldsValue({ ...value, exemptionsText: (value.exemptions ?? []).join('\n') });
    } catch { message.error(t('toast.loadFailed')); }
    finally { setLoading(false); }
  }, [form, message, ruleKey, t]);
  useEffect(() => {
    if (!open) return;
    setDetail(null); setBanRefs([]); setTestResult(undefined); setTestText(''); setScriptMode('zh-Hans'); setStyleWarnings(true);
    if (ruleKey) void loadRule(); else { form.resetFields(); form.setFieldsValue({ match_genres: [], extra_terms: [], scale_patterns: [], exemptionsText: '', is_active: true }); }
  }, [form, loadRule, open, ruleKey]);

  const save = async () => {
    const values = await form.validateFields();
    const payload = { name: values.name, description: values.description ?? '', match_genres: values.match_genres ?? [], ban_refs: banRefs, allow_refs: values.allow_refs ?? [], extra_terms: (values.extra_terms ?? []).filter((item: ExtraTermItem) => item?.term?.trim()), scale_patterns: (values.scale_patterns ?? []).filter((item: ScalePatternItem) => item?.term?.trim()), exemptions: splitLines(values.exemptionsText), is_active: values.is_active };
    setSaving(true);
    try {
      if (ruleKey) { await lexiconApi.updateRule(ruleKey, payload); message.success(t('ruleDrawer.saved')); }
      else {
        const rawKey = String(values.rule_key ?? '').trim();
        await lexiconApi.createRule({ ...payload, rule_key: rawKey.startsWith('custom:') ? rawKey : `custom:${rawKey}` });
        message.success(t('ruleDrawer.created'));
      }
      onChanged(); onClose();
    } catch { message.error(t('toast.operationFailed')); }
    finally { setSaving(false); }
  };
  const reset = () => {
    if (!ruleKey || !detail) return;
    modal.confirm({ title: t('confirm.title'), content: t('ruleDrawer.resetConfirm', { name: detail.name }), okText: t('confirm.ok'), cancelText: t('confirm.cancel'), onOk: () => lexiconApi.resetRule(ruleKey).then(() => { message.success(t('ruleDrawer.resetDone')); onChanged(); void loadRule(); }).catch(() => message.error(t('toast.operationFailed'))) });
  };
  const runTest = async () => {
    if (!testText.trim()) return;
    const values = form.getFieldsValue(true);
    try {
      const result = await lexiconApi.testRule({ text: testText, rule_key: ruleKey ?? undefined, script_mode: scriptMode, enable_style_warnings: styleWarnings, ban_refs: banRefs, allow_refs: values.allow_refs ?? [], extra_terms: (values.extra_terms ?? []).filter((item: ExtraTermItem) => item?.term?.trim()), scale_patterns: (values.scale_patterns ?? []).filter((item: ScalePatternItem) => item?.term?.trim()), exemptions: splitLines(values.exemptionsText) });
      setTestResult(result);
    } catch { message.error(t('toast.operationFailed')); }
  };

  const refColumns: TableColumnsType<BanRefItem> = [
    { title: t('lexiconDrawer.name'), key: 'name', render: (_: unknown, ref) => lexiconByKey.get(ref.lexicon_key)?.name ?? ref.lexicon_key },
    { title: t('lexiconDrawer.key'), dataIndex: 'lexicon_key', key: 'key' },
    { title: t('common.enabled'), key: 'mode', width: 190, render: (_: unknown, ref) => <Segmented value={ref.mode} onChange={(value) => setBanRefs((old) => old.map((item) => item.lexicon_key === ref.lexicon_key ? { ...item, mode: value as BanMode } : item))} options={[{ value: 'hard_ban', label: t('modes.hardBan') }, { value: 'warning_only', label: t('modes.warningOnly') }]} /> },
    { title: t('common.actions'), key: 'remove', width: 64, render: (_: unknown, ref) => <Button type="text" danger icon={<MinusCircleOutlined />} onClick={() => setBanRefs((old) => old.filter((item) => item.lexicon_key !== ref.lexicon_key))} /> },
  ];
  const hitRows = testResult ? [
    ...testResult.hard_hits.map((hit) => ({ key: `hard-${hit.start}-${hit.term}`, kind: 'hard', label: hit.term, snippet: hit.snippet })),
    ...testResult.script_hits.map((hit) => ({ key: `script-${hit.index}-${hit.char}`, kind: 'script', label: `${hit.char} → ${hit.suggested}`, snippet: hit.context })),
    ...testResult.warnings.map((hit) => ({ key: `warning-${hit.start}-${hit.term}`, kind: 'warning', label: hit.term, snippet: hit.snippet })),
  ] : [];

  return <Drawer open={open} onClose={onClose} width={900} loading={loading} title={t(ruleKey ? 'ruleDrawer.editTitle' : 'ruleDrawer.createTitle')} destroyOnClose>
    <Form form={form} layout="vertical" initialValues={{ is_active: true }}>
      <Typography.Title level={5}>{t('ruleDrawer.basicInfo')}</Typography.Title>
      {!ruleKey && <Form.Item name="rule_key" label={t('ruleDrawer.key')} extra={t('ruleDrawer.keyHint')} rules={[{ required: true }]}><Input addonBefore="custom:" /></Form.Item>}
      <Form.Item name="name" label={t('ruleDrawer.name')} rules={[{ required: true }]}><Input /></Form.Item>
      <Form.Item name="description" label={t('ruleDrawer.description')}><Input.TextArea rows={2} /></Form.Item>
      <Form.Item name="match_genres" label={t('ruleDrawer.matchGenres')} extra={t('ruleDrawer.matchGenresHint')}><Select mode="tags" /></Form.Item>
      <Form.Item name="is_active" label={t('ruleDrawer.isActive')} valuePropName="checked"><Switch /></Form.Item>

      <Typography.Title level={5}>{t('ruleDrawer.banRefs')}</Typography.Title><Typography.Paragraph type="secondary">{t('ruleDrawer.banRefsHint')}</Typography.Paragraph>
      <Select placeholder={t('ruleDrawer.addBanRef')} value={undefined} onChange={(key) => { if (key && !banRefs.some((item) => item.lexicon_key === key)) setBanRefs((old) => [...old, { lexicon_key: key, mode: 'hard_ban' }]); }} options={domainLexicons.filter((item) => !banRefs.some((ref) => ref.lexicon_key === item.lexicon_key)).map((item) => ({ value: item.lexicon_key, label: `${item.name} (${item.lexicon_key})` }))} style={{ width: '100%', marginBottom: 12 }} />
      {banRefs.length ? <Table rowKey="lexicon_key" size="small" pagination={false} columns={refColumns} dataSource={banRefs} /> : <Typography.Text type="secondary">{t('ruleDrawer.noBanRefs')}</Typography.Text>}

      <Typography.Title level={5} style={{ marginTop: 24 }}>{t('ruleDrawer.allowRefs')}</Typography.Title><Typography.Paragraph type="secondary">{t('ruleDrawer.allowRefsHint')}</Typography.Paragraph>
      <Form.Item name="allow_refs"><Select mode="multiple" placeholder={t('ruleDrawer.addAllowRef')} options={domainLexicons.map((item) => ({ value: item.lexicon_key, label: `${item.name} (${item.lexicon_key})` }))} /></Form.Item>

      <Typography.Title level={5}>{t('ruleDrawer.extraTerms')}</Typography.Title>
      <Form.List name="extra_terms">{(fields, { add, remove }) => <Space direction="vertical" style={{ width: '100%' }}>{fields.map(({ key, name, ...rest }) => <Space key={key} align="start" wrap style={{ width: '100%' }}><Form.Item {...rest} name={[name, 'term']} rules={[{ required: true }]}><Input placeholder={t('common.term')} /></Form.Item><Form.Item {...rest} name={[name, 'category']}><Input placeholder={t('common.category')} /></Form.Item><Form.Item {...rest} name={[name, 'note']}><Input placeholder={t('common.note')} /></Form.Item><Form.Item {...rest} name={[name, 'match_mode']} initialValue="literal" hidden><Input /></Form.Item><Form.Item {...rest} name={[name, 'min_occurrences']} initialValue={1} hidden><InputNumber /></Form.Item><Form.Item {...rest} name={[name, 'enabled']} valuePropName="checked" initialValue><Checkbox /></Form.Item><Button type="text" danger icon={<MinusCircleOutlined />} onClick={() => remove(name)} /></Space>)}<Button type="dashed" icon={<PlusOutlined />} onClick={() => add({ match_mode: 'literal', min_occurrences: 1, exemptions: [], enabled: true })}>{t('ruleDrawer.addExtraTerm')}</Button></Space>}</Form.List>

      <Typography.Title level={5} style={{ marginTop: 24 }}>{t('ruleDrawer.scalePatterns')}</Typography.Title>
      <Form.List name="scale_patterns">{(fields, { add, remove }) => <Space direction="vertical" style={{ width: '100%' }}>{fields.map(({ key, name, ...rest }) => <Space key={key} wrap style={{ width: '100%' }}><Form.Item {...rest} name={[name, 'term']} rules={[{ required: true }]}><Input placeholder={t('common.term')} /></Form.Item><Form.Item {...rest} name={[name, 'category']}><Input placeholder={t('common.category')} /></Form.Item><Form.Item {...rest} name={[name, 'note']}><Input placeholder={t('common.note')} /></Form.Item><Button type="text" danger icon={<MinusCircleOutlined />} onClick={() => remove(name)} /></Space>)}<Button type="dashed" icon={<PlusOutlined />} onClick={() => add({ term: '', category: '', note: '' })}>{t('ruleDrawer.addScalePattern')}</Button></Space>}</Form.List>
      <Form.Item name="exemptionsText" label={t('ruleDrawer.exemptions')} style={{ marginTop: 20 }}><Input.TextArea rows={3} /></Form.Item>
      <Space style={{ marginBottom: 24 }}><Button type="primary" loading={saving} onClick={() => void save()}>{t('actions.save')}</Button>{detail?.is_builtin && <Button danger onClick={reset}>{t('actions.reset')}</Button>}</Space>
    </Form>

    <section style={{ borderTop: '1px solid var(--ant-color-border-secondary)', paddingTop: 20 }}>
      <Typography.Title level={5}>{t('ruleDrawer.testTitle')}</Typography.Title><Typography.Paragraph type="secondary">{t('ruleDrawer.testDescription')}</Typography.Paragraph>
      <Input.TextArea rows={5} value={testText} onChange={(event) => setTestText(event.target.value)} placeholder={t('ruleDrawer.testPlaceholder')} />
      <Space wrap style={{ marginTop: 12 }}><Select value={scriptMode} onChange={setScriptMode} options={(['zh-Hans', 'zh-Hant', 'off'] as ScriptMode[]).map((value) => ({ value, label: t(`scriptModes.${value === 'zh-Hans' ? 'zhHans' : value === 'zh-Hant' ? 'zhHant' : 'off'}`) }))} /><Space><Typography.Text>{t('projectPanel.styleWarnings')}</Typography.Text><Switch checked={styleWarnings} onChange={setStyleWarnings} /></Space><Button type="primary" disabled={!testText.trim()} onClick={() => void runTest()}>{t('ruleDrawer.testButton')}</Button></Space>
      {testResult && <div style={{ marginTop: 18 }}><Typography.Title level={5}>{t('ruleDrawer.testResult')}</Typography.Title><Typography.Paragraph>{t('ruleDrawer.testSummary', { hard: testResult.hard_hits.length, script: testResult.script_hits.length, warnings: testResult.warnings.length })} · {t('ruleDrawer.elapsed', { ms: testResult.elapsed_ms })}</Typography.Paragraph>
        {hitRows.length ? <Space direction="vertical" style={{ width: '100%' }}>{hitRows.map((hit) => <div key={hit.key}><Tag color={hit.kind === 'hard' ? 'red' : hit.kind === 'script' ? 'orange' : 'gold'}>{hit.label}</Tag><Typography.Text type="secondary">{hit.snippet}</Typography.Text></div>)}</Space> : <Typography.Text type="secondary">{t('ruleDrawer.noHits')}</Typography.Text>}
      </div>}
    </section>
  </Drawer>;
}

export default BanRuleDetailDrawer;
