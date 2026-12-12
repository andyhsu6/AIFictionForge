import { useEffect, useState } from 'react';
import { Alert, Button, Modal, Space, Spin } from 'antd';
import ReactDiffViewer, { DiffMethod } from 'react-diff-viewer-continued';
import axios from 'axios';
import { useTranslation } from 'react-i18next';

interface TemplateDiff {
  template_key: string;
  template_name: string;
  user_content: string;
  system_content: string | null;
  base_content_hash: string | null;
  system_content_hash: string | null;
  is_drifted: boolean;
  base_hash_missing: boolean;
  output_contract: string | null;
}

interface TemplateDiffModalProps {
  open: boolean;
  templateKey: string | null;
  onClose: () => void;
  onReset: (templateKey: string) => void;
  onUseSystem: (templateKey: string, systemContent: string) => void;
}

export default function TemplateDiffModal({
  open,
  templateKey,
  onClose,
  onReset,
  onUseSystem,
}: TemplateDiffModalProps) {
  const { t } = useTranslation('promptTemplates');
  const [loading, setLoading] = useState(false);
  const [diff, setDiff] = useState<TemplateDiff | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open || !templateKey) {
      setDiff(null);
      setError(null);
      return;
    }
    let cancelled = false;
    (async () => {
      try {
        setLoading(true);
        setError(null);
        const response = await axios.get<TemplateDiff>(
          `/api/prompt-templates/${templateKey}/diff`
        );
        if (!cancelled) setDiff(response.data);
      } catch (err: unknown) {
        if (cancelled) return;
        const e = err as { response?: { data?: { detail?: string } } };
        setError(e.response?.data?.detail || t('diff.loadFailed'));
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [open, templateKey, t]);

  const systemContent = diff?.system_content ?? '';

  return (
    <Modal
      open={open}
      onCancel={onClose}
      title={t('diff.title', { name: diff?.template_name ?? templateKey ?? '' })}
      width={1000}
      centered
      footer={[
        <Button key="close" onClick={onClose}>
          {t('diff.close')}
        </Button>,
        <Button
          key="use-system"
          disabled={!systemContent}
          onClick={() => {
            if (templateKey && systemContent) onUseSystem(templateKey, systemContent);
          }}
        >
          {t('diff.useSystem')}
        </Button>,
        <Button
          key="reset"
          danger
          disabled={!diff || !diff.is_drifted}
          onClick={() => {
            if (templateKey) onReset(templateKey);
          }}
        >
          {t('diff.reset')}
        </Button>,
      ]}
    >
      <Spin spinning={loading}>
        {error ? (
          <Alert type="error" showIcon message={error} />
        ) : (
          <Space direction="vertical" size="middle" style={{ width: '100%' }}>
            {diff?.base_hash_missing && (
              <Alert type="warning" showIcon message={t('drift.missingBase')} />
            )}
            {diff?.is_drifted && !diff?.base_hash_missing && (
              <Alert type="warning" showIcon message={t('drift.systemUpdated')} />
            )}
            {!diff?.system_content && (
              <Alert type="info" showIcon message={t('diff.noSystem')} />
            )}
            <div style={{ maxHeight: '60vh', overflow: 'auto' }}>
              <ReactDiffViewer
                oldValue={systemContent}
                newValue={diff?.user_content ?? ''}
                splitView
                compareMethod={DiffMethod.WORDS}
                leftTitle={t('diff.left')}
                rightTitle={t('diff.right')}
              />
            </div>
          </Space>
        )}
      </Spin>
    </Modal>
  );
}
