import { useCallback, useEffect, useMemo, useState } from 'react';
import { App, Button, Collapse, Drawer, Dropdown, Form, Input, InputNumber, Modal, Popconfirm, Select, Space, Switch, Table, Tag, Typography, theme } from 'antd';
import type { MenuProps, TableColumnsType } from 'antd';
import { useTranslation } from 'react-i18next';
import { lexiconApi } from '../../services/lexiconApi';
import type { LexiconDetail, LexiconTermCreatePayload, LexiconTermItem, LexiconType, MatchMode } from '../../types/lexicon';

export interface LexiconDetailDrawerProps {
  open: boolean;
  lexiconKey: string | null;
  onClose: () => void;
  onChanged: () => void;
  onOpenImport: (lexiconKey: string) => void;
}

const PAGE_SIZE = 50;
const lines = (value?: string) => (value ?? '').split(/\r?\n/).map((item) => item.trim()).filter(Boolean);

export function LexiconDetailDrawer({ open, lexiconKey, onClose, onChanged, onOpenImport }: LexiconDetailDrawerProps) {
  const { t } = useTranslation('lexicons');
  const { message, modal } = App.useApp();
  const { token } = theme.useToken();
  const [form] = Form.useForm();
  const [termForm] = Form.useForm();
  const [batchForm] = Form.useForm();
  const [detail, setDetail] = useState<LexiconDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [terms, setTerms] = useState<LexiconTermItem[]>([]);
  const [total, setTotal] = useState(0);
  const [categories, setCategories] = useState<string[]>([]);
  const [page, setPage] = useState(1);
  const [query, setQuery] = useState('');
  const [debouncedQuery, setDebouncedQuery] = useState('');
  const [category, setCategory] = useState<string>();
  const [enabled, setEnabled] = useState<boolean>();
  const [listRevision, setListRevision] = useState(0);
  const [basicOpen, setBasicOpen] = useState(false);
  const [termOpen, setTermOpen] = useState(false);
  const [batchOpen, setBatchOpen] = useState(false);
  const [editingTerm, setEditingTerm] = useState<LexiconTermItem | null>(null);

  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedQuery(query.trim()), 150);
    return () => window.clearTimeout(timer);
  }, [query]);

  const loadDetail = useCallback(async () => {
    if (!lexiconKey) return;
    setLoading(true);
    try {
      const value = await lexiconApi.getLexicon(lexiconKey);
      setDetail(value);
      form.setFieldsValue({ ...value, exemptionsText: (value.exemptions ?? []).join('\n') });
    } catch {
      message.error(t('toast.loadFailed'));
    } finally { setLoading(false); }
  }, [form, lexiconKey, message, t]);

  useEffect(() => {
    if (!open) return;
    setDetail(null);
    setTerms([]);
    setPage(1);
    setBasicOpen(!lexiconKey);
    if (lexiconKey) void loadDetail();
    else form.resetFields();
  }, [form, lexiconKey, loadDetail, open]);

  useEffect(() => {
    if (!open || !lexiconKey) return;
    let alive = true;
    setLoading(true);
    lexiconApi.listTerms(lexiconKey, { q: debouncedQuery || undefined, category, enabled, page, page_size: PAGE_SIZE })
      .then((response) => { if (alive) { setTerms(response.items); setTotal(response.total); setCategories(response.categories); } })
      .catch(() => { if (alive) message.error(t('toast.loadFailed')); })
      .finally(() => { if (alive) setLoading(false); });
    return () => { alive = false; };
  }, [open, lexiconKey, debouncedQuery, category, enabled, page, listRevision, message, t]);

  const refresh = useCallback(() => { onChanged(); setListRevision((value) => value + 1); void loadDetail(); }, [loadDetail, onChanged]);

  const submitLexicon = async () => {
    const values = await form.validateFields();
    const cleanKey = String(values.lexicon_key ?? '').trim();
    setSaving(true);
    try {
      if (!lexiconKey) {
        await lexiconApi.createLexicon({ lexicon_key: cleanKey.startsWith('custom:') ? cleanKey : `custom:${cleanKey}`, name: values.name, lexicon_type: values.lexicon_type as LexiconType, description: values.description ?? '', exemptions: lines(values.exemptionsText) });
        message.success(t('lexiconDrawer.created'));
        onChanged();
        onClose();
      } else {
        await lexiconApi.updateLexicon(lexiconKey, { name: values.name, description: values.description ?? '', exemptions: lines(values.exemptionsText), is_active: values.is_active });
        message.success(t('lexiconDrawer.saved'));
        refresh();
      }
    } catch { message.error(t('toast.operationFailed')); }
    finally { setSaving(false); }
  };

  const switchActive = async (checked: boolean) => {
    if (!lexiconKey) return;
    if (!checked) {
      modal.confirm({ title: t('confirm.title'), content: t('confirm.disableLexicon'), okText: t('confirm.ok'), cancelText: t('confirm.cancel'), onOk: () => lexiconApi.updateLexicon(lexiconKey, { is_active: false }).then(() => { message.success(t('lexiconDrawer.disableSuccess')); refresh(); }).catch(() => message.error(t('toast.operationFailed'))) });
    } else {
      try { await lexiconApi.updateLexicon(lexiconKey, { is_active: true }); message.success(t('lexiconDrawer.enableSuccess')); refresh(); }
      catch { message.error(t('toast.operationFailed')); }
    }
  };

  const editTerm = useCallback((term?: LexiconTermItem) => {
    setEditingTerm(term ?? null);
    termForm.setFieldsValue(term ? { ...term, exemptionsText: term.exemptions.join('\n') } : { match_mode: 'literal', min_occurrences: 1, enabled: true });
    setTermOpen(true);
  }, [termForm]);
  const saveTerm = async () => {
    if (!lexiconKey) return;
    const values = await termForm.validateFields();
    const payload = { ...values, exemptions: lines(values.exemptionsText) };
    delete (payload as Record<string, unknown>).exemptionsText;
    try {
      if (editingTerm) await lexiconApi.updateTerm(lexiconKey, editingTerm.id, payload);
      else await lexiconApi.addTerms(lexiconKey, [payload as LexiconTermCreatePayload]);
      message.success(t(editingTerm ? 'lexiconDrawer.termUpdated' : 'lexiconDrawer.termAdded'));
      setTermOpen(false); refresh();
    } catch { message.error(t('toast.operationFailed')); }
  };
  const addBatch = async () => {
    if (!lexiconKey) return;
    const values = await batchForm.validateFields();
    const payload = String(values.batch ?? '').split(/\r?\n/).map((row) => row.trim()).filter(Boolean).map((row) => {
      const [term, categoryValue = ''] = row.split(/[\t,]/, 2).map((part) => part.trim());
      return { term, category: categoryValue };
    });
    if (!payload.length) return;
    try {
      const result = await lexiconApi.addTerms(lexiconKey, payload);
      message.success(t('lexiconDrawer.importSuccess', { added: result.added_count, skipped: result.skipped_count }));
      setBatchOpen(false); batchForm.resetFields(); refresh();
    } catch { message.error(t('toast.operationFailed')); }
  };
  const exportItems: MenuProps['items'] = ['json', 'txt', 'rime'].map((format) => ({ key: format, label: format.toUpperCase() }));
  const exportLexicon = async (format: string) => {
    if (!lexiconKey || !['json', 'txt', 'rime'].includes(format)) return;
    try {
      const content = await lexiconApi.exportLexicon(lexiconKey, format as 'json' | 'txt' | 'rime');
      const url = URL.createObjectURL(new Blob([content], { type: 'text/plain;charset=utf-8' }));
      const anchor = document.createElement('a'); anchor.href = url; anchor.download = `${lexiconKey}.${format}`; anchor.click(); URL.revokeObjectURL(url);
      message.success(t('lexiconDrawer.exportSuccess'));
    } catch { message.error(t('toast.operationFailed')); }
  };
  const reset = () => {
    if (!lexiconKey || !detail) return;
    modal.confirm({ title: t('confirm.title'), content: t('lexiconDrawer.resetConfirm', { name: detail.name }), okText: t('confirm.ok'), cancelText: t('confirm.cancel'), onOk: () => lexiconApi.resetLexicon(lexiconKey).then(() => { message.success(t('lexiconDrawer.resetDone')); refresh(); }).catch(() => message.error(t('toast.operationFailed'))) });
  };
  const columns: TableColumnsType<LexiconTermItem> = useMemo(() => [
    { title: t('common.term'), dataIndex: 'term', key: 'term', ellipsis: true },
    { title: t('common.category'), dataIndex: 'category', key: 'category', width: 110, render: (value: string) => value || t('common.none') },
    { title: t('common.enabled'), dataIndex: 'enabled', key: 'enabled', width: 86, render: (_: boolean, row) => <Switch size="small" checked={row.enabled} onChange={async (checked) => { try { await lexiconApi.updateTerm(lexiconKey!, row.id, { enabled: checked }); refresh(); } catch { message.error(t('toast.operationFailed')); } }} /> },
    { title: t('common.actions'), key: 'actions', width: 120, render: (_: unknown, row) => <Space size="small"><Button type="link" size="small" onClick={() => editTerm(row)}>{t('actions.edit')}</Button><Popconfirm title={t('confirm.deleteTerm', { term: row.term })} onConfirm={async () => { try { await lexiconApi.deleteTerm(lexiconKey!, row.id); message.success(t('lexiconDrawer.termDeleted')); refresh(); } catch { message.error(t('toast.operationFailed')); } }}><Button type="link" danger size="small">{t('actions.delete')}</Button></Popconfirm></Space> },
  ], [editTerm, lexiconKey, message, refresh, t]);

  return <>
    <Drawer open={open} onClose={onClose} width={920} title={lexiconKey ? t('lexiconDrawer.title') : t('lexiconDrawer.createTitle')} destroyOnClose>
      {lexiconKey && detail && <div style={{ borderBottom: `1px solid ${token.colorBorderSecondary}`, paddingBottom: 16, marginBottom: 16 }}>
        <Space direction="vertical" size={10} style={{ width: '100%' }}>
          <Space wrap align="center"><Typography.Title level={4} style={{ margin: 0 }}>{detail.name}</Typography.Title><Tag color={detail.is_active ? 'success' : 'default'}>{t(detail.is_active ? 'status.enabled' : 'status.disabled')}</Tag><Tag>{t(`sources.${detail.source}`)}</Tag><Typography.Text type="secondary">{t('page.termCount', { count: detail.term_count })}</Typography.Text></Space>
          <Typography.Text code>{detail.lexicon_key}</Typography.Text>
          <Space wrap>
            <Button onClick={() => onOpenImport(lexiconKey)}>{t('actions.import')}</Button>
            <Button onClick={() => setBatchOpen(true)}>{t('actions.batchAdd')}</Button>
            <Button onClick={async () => { try { const result = await lexiconApi.enrichNotes(lexiconKey); message.success(t('lexiconDrawer.enrichNotesSuccess', { updated: result.updated_count })); refresh(); } catch { message.error(t('toast.operationFailed')); } }}>{t('lexiconDrawer.enrichNotes')}</Button>
            <Dropdown menu={{ items: exportItems, onClick: ({ key }) => void exportLexicon(key) }}><Button>{t('actions.export')}</Button></Dropdown>
            {detail.is_builtin && <Button danger onClick={reset}>{t('actions.reset')}</Button>}
            <Space><Typography.Text>{t('lexiconDrawer.isActive')}</Typography.Text><Switch checked={detail.is_active} onChange={switchActive} /></Space>
          </Space>
        </Space>
      </div>}

      <Collapse activeKey={basicOpen ? ['basic'] : []} onChange={(keys) => setBasicOpen(Array.isArray(keys) ? keys.includes('basic') : keys === 'basic')} items={[{ key: 'basic', label: lexiconKey ? t('lexiconDrawer.basicInfo') : t('lexiconDrawer.createTitle'), children: <Form form={form} layout="vertical" initialValues={{ lexicon_type: 'domain', is_active: true }}>
        {!lexiconKey && <Form.Item name="lexicon_key" label={t('lexiconDrawer.key')} extra={t('lexiconDrawer.keyHint')} rules={[{ required: true }]}><Input addonBefore="custom:" /></Form.Item>}
        <Form.Item name="name" label={t('lexiconDrawer.name')} rules={[{ required: true }]}><Input /></Form.Item>
        {!lexiconKey && <Form.Item name="lexicon_type" label={t('lexiconDrawer.type')}><Select options={(['domain', 'warning'] as LexiconType[]).map((value) => ({ value, label: t(`types.${value}`) }))} /></Form.Item>}
        <Form.Item name="description" label={t('lexiconDrawer.description')}><Input.TextArea rows={2} /></Form.Item>
        <Form.Item name="exemptionsText" label={t('lexiconDrawer.exemptions')} extra={t('lexiconDrawer.exemptionsHint')}><Input.TextArea rows={3} /></Form.Item>
        {!lexiconKey && <Form.Item name="is_active" label={t('lexiconDrawer.isActive')} valuePropName="checked"><Switch /></Form.Item>}
        <Button type="primary" loading={saving} onClick={() => void submitLexicon()}>{t('actions.save')}</Button>
      </Form> }]} />
      {lexiconKey && <>
        <Space wrap style={{ margin: '18px 0 12px' }}><Typography.Title level={5} style={{ margin: 0 }}>{t('lexiconDrawer.termsTitle')}</Typography.Title><Input.Search allowClear value={query} onChange={(event) => { setQuery(event.target.value); setPage(1); }} placeholder={t('lexiconDrawer.termsSearchPlaceholder')} style={{ width: 220 }} /><Select allowClear placeholder={t('common.category')} value={category} onChange={(value) => { setCategory(value); setPage(1); }} options={categories.map((value) => ({ value, label: value }))} style={{ width: 150 }} /><Select value={enabled} onChange={(value) => { setEnabled(value); setPage(1); }} options={[{ value: undefined, label: t('common.all') }, { value: true, label: t('status.enabled') }, { value: false, label: t('status.disabled') }]} style={{ width: 130 }} /><Button onClick={() => editTerm()}>{t('actions.addTerm')}</Button></Space>
        <Table rowKey="id" size="small" columns={columns} dataSource={terms} loading={loading} pagination={{ current: page, pageSize: PAGE_SIZE, total, showSizeChanger: false, onChange: setPage }} locale={{ emptyText: t('lexiconDrawer.termsEmpty') }} />
      </>}
    </Drawer>
    <Modal open={termOpen} title={t(editingTerm ? 'lexiconDrawer.editTermTitle' : 'lexiconDrawer.addTermTitle')} onCancel={() => setTermOpen(false)} onOk={() => void saveTerm()} destroyOnClose>
      <Form form={termForm} layout="vertical"><Form.Item name="term" label={t('common.term')} rules={[{ required: true }]}><Input disabled={Boolean(editingTerm)} /></Form.Item><Form.Item name="category" label={t('common.category')}><Input /></Form.Item><Form.Item name="note" label={t('common.note')}><Input /></Form.Item><Form.Item name="match_mode" label={t('common.matchMode')}><Select options={(['literal', 'regex'] as MatchMode[]).map((value) => ({ value, label: t(`modes.${value}`) }))} /></Form.Item><Form.Item name="min_occurrences" label={t('common.minOccurrences')}><InputNumber min={1} /></Form.Item><Form.Item name="exemptionsText" label={t('lexiconDrawer.exemptions')}><Input.TextArea rows={2} /></Form.Item></Form>
    </Modal>
    <Modal open={batchOpen} title={t('lexiconDrawer.batchAddTitle')} onCancel={() => setBatchOpen(false)} onOk={() => void addBatch()} destroyOnClose><Form form={batchForm} layout="vertical"><Form.Item name="batch" extra={t('lexiconDrawer.batchAddHint')}><Input.TextArea rows={9} placeholder={t('lexiconDrawer.batchAddPlaceholder')} /></Form.Item></Form></Modal>
  </>;
}

export default LexiconDetailDrawer;
