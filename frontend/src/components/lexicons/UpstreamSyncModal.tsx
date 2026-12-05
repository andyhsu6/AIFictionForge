import { useCallback, useEffect, useState } from 'react';
import { App, Button, Descriptions, Modal, Space, Table, Tag, Tooltip, Typography } from 'antd';
import type { TableColumnsType, TableProps } from 'antd';
import { useTranslation } from 'react-i18next';
import { lexiconApi } from '../../services/lexiconApi';
import type { UpstreamAssetDiffItem, UpstreamCheckResponse, UpstreamSyncResponse } from '../../types/lexicon';

export interface UpstreamSyncModalProps {
  open: boolean;
  onClose: () => void;
  onSynced: () => void;
}

export function UpstreamSyncModal({ open, onClose, onSynced }: UpstreamSyncModalProps) {
  const { t } = useTranslation('lexicons');
  const { message } = App.useApp();
  const [check, setCheck] = useState<UpstreamCheckResponse>();
  const [result, setResult] = useState<UpstreamSyncResponse>();
  const [selectedKeys, setSelectedKeys] = useState<React.Key[]>([]);
  const [loading, setLoading] = useState(false);
  const [syncing, setSyncing] = useState(false);

  const refresh = useCallback(async () => {
    setLoading(true); setResult(undefined); setSelectedKeys([]);
    try { setCheck(await lexiconApi.checkUpstream()); }
    catch { message.error(t('toast.loadFailed')); }
    finally { setLoading(false); }
  }, [message, t]);
  useEffect(() => { if (open) void refresh(); else { setCheck(undefined); setResult(undefined); setSelectedKeys([]); } }, [open, refresh]);

  const sync = async (targets: 'all' | string[]) => {
    setSyncing(true);
    try {
      const response = await lexiconApi.syncUpstream(targets);
      setResult(response); setSelectedKeys([]); message.success(t('upstreamModal.syncDone', { updated: response.updated.length, skipped: response.skipped.length, failed: response.failed.length })); onSynced();
    } catch { message.error(t('upstreamModal.syncFailed')); }
    finally { setSyncing(false); }
  };
  const columns: TableColumnsType<UpstreamAssetDiffItem> = [
    { title: t('upstreamModal.columns.assetType'), dataIndex: 'asset_type', key: 'asset_type', width: 130 },
    { title: t('upstreamModal.columns.key'), dataIndex: 'key', key: 'key', ellipsis: true },
    { title: t('upstreamModal.columns.localVersion'), dataIndex: 'local_version', key: 'local_version', width: 120, render: (value: string | null) => value || t('common.none') },
    { title: t('upstreamModal.columns.remoteVersion'), dataIndex: 'remote_version', key: 'remote_version', width: 130 },
    { title: t('upstreamModal.columns.status'), dataIndex: 'status', key: 'status', width: 140, render: (value: UpstreamAssetDiffItem['status']) => <Tag color={value === 'up_to_date' ? 'default' : value === 'new' ? 'blue' : 'gold'}>{t(`upstreamModal.statuses.${value}`)}</Tag> },
    { title: t('upstreamModal.columns.userCustomized'), dataIndex: 'user_customized', key: 'user_customized', width: 150, render: (value: boolean) => value ? <Tooltip title={t('upstreamModal.userCustomizedHint')}><Tag color="purple">{t('upstreamModal.columns.userCustomized')}</Tag></Tooltip> : t('common.no') },
  ];
  const rowSelection: TableProps<UpstreamAssetDiffItem>['rowSelection'] = {
    selectedRowKeys: selectedKeys,
    onChange: setSelectedKeys,
    getCheckboxProps: (record) => ({ disabled: record.status === 'up_to_date' }),
  };

  return <Modal open={open} title={t('upstreamModal.title')} width={1000} onCancel={onClose} footer={null} destroyOnClose>
    <Typography.Paragraph type="secondary">{t('upstreamModal.description')}</Typography.Paragraph>
    {loading && <Typography.Paragraph>{t('upstreamModal.checking')}</Typography.Paragraph>}
    {check && <>
      <Typography.Title level={5}>{t('upstreamModal.checkResult')}</Typography.Title>
      <Descriptions size="small" column={{ xs: 1, sm: 2, md: 2 }} style={{ marginBottom: 16 }} items={[
        { key: 'source', label: t('upstreamModal.sourceUrl'), children: <Typography.Link href={check.source_url} target="_blank" rel="noreferrer">{check.source_url}</Typography.Link> },
        { key: 'schema', label: t('upstreamModal.schemaVersion'), children: check.schema_version },
        { key: 'package', label: t('upstreamModal.packageVersion'), children: check.package_version },
        { key: 'generated', label: t('upstreamModal.generatedAt'), children: check.generated_at },
      ]} />
      {!check.items.some((item) => item.status !== 'up_to_date') && <Typography.Paragraph type="secondary">{t('upstreamModal.noUpdates')}</Typography.Paragraph>}
      <Table rowKey="key" size="small" columns={columns} dataSource={check.items} rowSelection={rowSelection} loading={loading} pagination={{ pageSize: 10, showSizeChanger: false }} />
    </>}
    {result && <Descriptions title={t('upstreamModal.checkResult')} size="small" column={3} items={[
      { key: 'updated', label: t('upstreamModal.columns.status'), children: result.updated.length },
      { key: 'skipped', label: t('upstreamModal.userCustomizedHint'), children: result.skipped.length },
      { key: 'failed', label: t('upstreamModal.syncFailed'), children: result.failed.length },
    ]} />}
    <Space style={{ display: 'flex', justifyContent: 'flex-end', marginTop: 16 }} wrap>
      <Button onClick={() => void refresh()} loading={loading}>{t('actions.refresh')}</Button>
      <Button disabled={!selectedKeys.length} loading={syncing} onClick={() => void sync(selectedKeys.map(String))}>{t('actions.syncSelected')}</Button>
      <Button type="primary" loading={syncing} disabled={!check?.items.some((item) => item.status !== 'up_to_date')} onClick={() => void sync('all')}>{t('actions.syncAll')}</Button>
    </Space>
  </Modal>;
}

export default UpstreamSyncModal;
