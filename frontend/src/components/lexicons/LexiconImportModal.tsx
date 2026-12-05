import { useEffect, useMemo, useState } from 'react';
import { App, Button, Card, Col, Input, Modal, Row, Select, Space, Spin, Statistic, Steps, Table, Tabs, Typography, Upload, InputNumber } from 'antd';
import type { TableColumnsType, UploadProps } from 'antd';
import { InboxOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { lexiconApi } from '../../services/lexiconApi';
import type { ImportBucket, ImportPreviewItem, ImportPreviewPageResponse, ImportPreviewResponse, LexiconSummary } from '../../types/lexicon';

export interface LexiconImportModalProps {
  open: boolean;
  lexicons: LexiconSummary[];
  defaultTargetKey?: string | null;
  onClose: () => void;
  onCommitted: (lexiconKey: string) => void;
}

const PAGE_SIZE = 50;
const buckets: ImportBucket[] = ['kept', 'common_flagged', 'duplicates', 'filtered'];

export function LexiconImportModal({ open, lexicons, defaultTargetKey, onClose, onCommitted }: LexiconImportModalProps) {
  const { t } = useTranslation('lexicons');
  const { message } = App.useApp();
  const [targetKey, setTargetKey] = useState<string>();
  const [maxLen, setMaxLen] = useState(12);
  const [file, setFile] = useState<File>();
  const [preview, setPreview] = useState<ImportPreviewResponse>();
  const [bucket, setBucket] = useState<ImportBucket>('kept');
  const [query, setQuery] = useState('');
  const [debouncedQuery, setDebouncedQuery] = useState('');
  const [page, setPage] = useState(1);
  const [pageData, setPageData] = useState<ImportPreviewPageResponse>();
  const [loading, setLoading] = useState(false);
  const [committing, setCommitting] = useState(false);
  const [excludedTerms, setExcludedTerms] = useState<Set<string>>(new Set());
  const [includedTerms, setIncludedTerms] = useState<Set<string>>(new Set());

  useEffect(() => {
    if (!open) return;
    setTargetKey(defaultTargetKey ?? undefined); setMaxLen(12); setFile(undefined); setPreview(undefined); setBucket('kept'); setPage(1); setQuery(''); setExcludedTerms(new Set()); setIncludedTerms(new Set());
  }, [open, defaultTargetKey]);
  useEffect(() => { const timer = window.setTimeout(() => setDebouncedQuery(query.trim()), 150); return () => window.clearTimeout(timer); }, [query]);
  const previewToken = preview?.import_token;
  useEffect(() => {
    if (!open || !previewToken) return;
    let alive = true;
    setLoading(true);
    lexiconApi.queryImportPreview(previewToken, { bucket, q: debouncedQuery || undefined, page, page_size: PAGE_SIZE })
      .then((response) => { if (alive) setPageData(response); })
      .catch(() => { if (alive) message.error(t('toast.loadFailed')); })
      .finally(() => { if (alive) setLoading(false); });
    return () => { alive = false; };
  }, [open, previewToken, bucket, debouncedQuery, page, message, t]);

  const uploadProps: UploadProps = {
    accept: '.scel,.yaml,.yml,.txt,.csv,.json', maxCount: 1, fileList: file ? [{ uid: file.name, name: file.name, status: 'done' }] : [],
    beforeUpload: (nextFile) => { setFile(nextFile); return false; }, onRemove: () => { setFile(undefined); return true; },
  };
  const beginPreview = async () => {
    if (!file) { message.warning(t('importModal.fileLabel')); return; }
    setLoading(true);
    try { const result = await lexiconApi.previewImport(file, targetKey, maxLen); setPreview(result); setTargetKey(result.target_lexicon_key ?? targetKey); setBucket('kept'); setPage(1); setPageData(undefined); }
    catch { message.error(t('importModal.uploadFailed')); }
    finally { setLoading(false); }
  };
  const commit = async () => {
    const resolvedTargetKey = targetKey ?? preview?.target_lexicon_key;
    if (!preview || !resolvedTargetKey) return;
    setCommitting(true);
    try {
      const result = await lexiconApi.commitImport(resolvedTargetKey, { import_token: preview.import_token, include_terms: [...includedTerms], exclude_terms: [...excludedTerms] });
      message.success(t('importModal.commitSuccess', { added: result.added_count, skipped: result.skipped_count }));
      onCommitted(resolvedTargetKey); onClose();
    } catch { message.error(t('toast.operationFailed')); }
    finally { setCommitting(false); }
  };
  const selection = useMemo(() => ({
    selectedRowKeys: (pageData?.items ?? []).filter((item) => bucket === 'kept' ? !excludedTerms.has(item.term) : bucket === 'common_flagged' && includedTerms.has(item.term)).map((item) => item.term),
    onSelect: (record: ImportPreviewItem, selected: boolean) => {
      if (bucket === 'kept') {
        setExcludedTerms((old) => {
          const next = new Set(old);
          if (selected) next.delete(record.term);
          else next.add(record.term);
          return next;
        });
      }
      if (bucket === 'common_flagged') {
        setIncludedTerms((old) => {
          const next = new Set(old);
          if (selected) next.add(record.term);
          else next.delete(record.term);
          return next;
        });
      }
    },
    onSelectAll: (selected: boolean, _selectedRows: ImportPreviewItem[], changedRows: ImportPreviewItem[]) => {
      if (bucket === 'kept') {
        setExcludedTerms((old) => {
          const next = new Set(old);
          changedRows.forEach((item) => {
            if (selected) next.delete(item.term);
            else next.add(item.term);
          });
          return next;
        });
      }
      if (bucket === 'common_flagged') {
        setIncludedTerms((old) => {
          const next = new Set(old);
          changedRows.forEach((item) => {
            if (selected) next.add(item.term);
            else next.delete(item.term);
          });
          return next;
        });
      }
    },
    getCheckboxProps: () => ({ disabled: bucket === 'duplicates' || bucket === 'filtered' }),
  }), [pageData, bucket, excludedTerms, includedTerms]);
  const columns: TableColumnsType<ImportPreviewItem> = [
    { title: t('common.term'), dataIndex: 'term', key: 'term', ellipsis: true },
    { title: t('common.category'), dataIndex: 'category', key: 'category', width: 150, render: (value: string) => value || t('common.none') },
    { title: t('common.note'), dataIndex: 'reason', key: 'reason', render: (value: string) => value ? <Typography.Text type="secondary">{value}</Typography.Text> : null },
  ];
  const stat = (key: 'totalRaw' | 'kept' | 'commonFlagged' | 'duplicates' | 'filtered', value: number) => <Col xs={12} md={4} key={key}><Card size="small"><Statistic title={t(`importModal.stats.${key}`)} value={value} /></Card></Col>;
  return <Modal open={open} title={t('importModal.title')} width={900} onCancel={onClose} footer={null} destroyOnClose>
    <Typography.Paragraph type="secondary">{t('importModal.description')}</Typography.Paragraph>
    {!preview ? <>
      <Steps current={0} size="small" items={[{ title: t('importModal.fileLabel') }, { title: t('importModal.previewTitle') }]} style={{ marginBottom: 20 }} />
      <Space direction="vertical" size="middle" style={{ width: '100%' }}>
        <label>{t('importModal.targetLabel')}</label>
        <Select allowClear value={targetKey} onChange={setTargetKey} placeholder={t('importModal.targetAuto')} options={lexicons.map((item) => ({ value: item.lexicon_key, label: `${item.name} (${item.lexicon_key})` }))} />
        <Space><Typography.Text>{t('importModal.maxLenLabel')}</Typography.Text><InputNumber min={1} max={128} value={maxLen} onChange={(value) => setMaxLen(value ?? 12)} /></Space>
        <Upload.Dragger {...uploadProps}><p className="ant-upload-drag-icon"><InboxOutlined /></p><p className="ant-upload-text">{t('importModal.fileHint')}</p><p className="ant-upload-hint">{t('importModal.fileLabel')}</p></Upload.Dragger>
        <Button type="primary" disabled={!file} loading={loading} onClick={() => void beginPreview()}>{t('importModal.preview')}</Button>
      </Space>
    </> : <Spin spinning={loading}>
      <Steps current={1} size="small" items={[{ title: t('importModal.fileLabel') }, { title: t('importModal.previewTitle') }]} style={{ marginBottom: 20 }} />
      <Typography.Paragraph type="secondary">{t('importModal.expiresIn', { seconds: preview.expires_in_seconds })}</Typography.Paragraph>
      <Row gutter={[8, 8]} style={{ marginBottom: 16 }}>{[
        stat('totalRaw', preview.total_raw), stat('kept', preview.counts.kept ?? 0), stat('commonFlagged', preview.counts.common_flagged ?? 0), stat('duplicates', preview.counts.duplicates ?? 0), stat('filtered', preview.counts.filtered ?? 0),
      ]}</Row>
      <Tabs activeKey={bucket} onChange={(value) => { setBucket(value as ImportBucket); setPage(1); }} items={buckets.map((value) => ({ key: value, label: `${t(`importModal.buckets.${value}`)} (${preview.counts[value] ?? 0})` }))} />
      <Typography.Paragraph type="secondary">{t(`importModal.bucketHints.${bucket}`)}</Typography.Paragraph>
      <Input.Search allowClear value={query} onChange={(event) => { setQuery(event.target.value); setPage(1); }} placeholder={t('importModal.searchPlaceholder')} style={{ marginBottom: 12, maxWidth: 360 }} />
      <Table rowKey="term" size="small" dataSource={pageData?.items ?? []} columns={columns} rowSelection={selection} loading={loading} pagination={{ current: page, pageSize: PAGE_SIZE, total: pageData?.total ?? 0, showSizeChanger: false, onChange: setPage }} locale={{ emptyText: t('importModal.noItems') }} />
      <Space style={{ width: '100%', justifyContent: 'space-between' }} wrap><Typography.Text type="secondary">{t('importModal.commitHint')}</Typography.Text><Space><Button onClick={() => { setPreview(undefined); setPageData(undefined); }}>{t('actions.cancel')}</Button><Button type="primary" disabled={!targetKey && !preview.target_lexicon_key} loading={committing} onClick={() => void commit()}>{t('actions.commit')}</Button></Space></Space>
    </Spin>}
  </Modal>;
}

export default LexiconImportModal;
