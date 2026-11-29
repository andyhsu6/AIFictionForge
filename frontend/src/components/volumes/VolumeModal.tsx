import { Form, Input, InputNumber, Modal, Select } from 'antd';
import { useTranslation } from 'react-i18next';
import type { Volume, VolumeCreate, VolumeStatus } from '../../types';
import { volumeStatusLabel } from './utils';

const STATUS_OPTIONS: VolumeStatus[] = ['planning', 'writing', 'completed'];

interface VolumeModalProps {
  open: boolean;
  mode: 'create' | 'edit';
  /** 已选分卷（编辑模式） */
  volume?: Volume | null;
  confirmLoading?: boolean;
  onCancel: () => void;
  onSubmit: (values: VolumeCreate) => void | Promise<void>;
}

/**
 * 分卷新建/编辑弹窗：卷名、卷纲、时间跨度、主题/弧光、边界约束、目标章数、状态。
 */
export function VolumeModal({
  open,
  mode,
  volume,
  confirmLoading,
  onCancel,
  onSubmit,
}: VolumeModalProps) {
  const { t } = useTranslation('volumes');
  const [form] = Form.useForm<VolumeCreate>();

  // 用 initialValues + key 保证 destroyOnClose 重新挂载时带入当前值
  const initialValues =
    mode === 'edit' && volume
      ? {
          title: volume.title,
          summary: volume.summary ?? undefined,
          time_span: volume.time_span ?? undefined,
          theme_or_arc: volume.theme_or_arc ?? undefined,
          boundary_constraints: volume.boundary_constraints ?? undefined,
          target_chapters: volume.target_chapters ?? undefined,
          status: volume.status,
        }
      : { status: 'planning' as VolumeStatus };

  const handleOk = async () => {
    try {
      const values = await form.validateFields();
      await onSubmit(values);
    } catch {
      // 校验失败由表单自身展示错误，无需额外处理
    }
  };

  return (
    <Modal
      open={open}
      title={mode === 'edit' ? t('edit') : t('create')}
      okText={t('action.save')}
      cancelText={t('action.cancel')}
      confirmLoading={confirmLoading}
      onOk={handleOk}
      onCancel={onCancel}
      destroyOnClose
      width={640}
    >
      <Form
        form={form}
        layout="vertical"
        preserve={false}
        key={mode === 'edit' ? volume?.id ?? 'edit' : 'create'}
        initialValues={initialValues}
      >
        <Form.Item
          name="title"
          label={t('form.title')}
          rules={[{ required: true, message: t('form.titleRequired') }]}
        >
          <Input maxLength={200} showCount />
        </Form.Item>
        <Form.Item name="summary" label={t('form.summary')}>
          <Input.TextArea rows={4} placeholder={t('form.summaryPlaceholder')} />
        </Form.Item>
        <Form.Item name="time_span" label={t('form.timeSpan')}>
          <Input maxLength={200} placeholder={t('form.timeSpanPlaceholder')} />
        </Form.Item>
        <Form.Item name="theme_or_arc" label={t('form.themeOrArc')}>
          <Input.TextArea rows={2} />
        </Form.Item>
        <Form.Item name="boundary_constraints" label={t('form.boundaryConstraints')}>
          <Input.TextArea rows={3} placeholder={t('form.boundaryConstraintsPlaceholder')} />
        </Form.Item>
        <Form.Item name="target_chapters" label={t('form.targetChapters')}>
          <InputNumber min={0} style={{ width: '100%' }} />
        </Form.Item>
        <Form.Item name="status" label={t('form.status')} initialValue="planning">
          <Select
            options={STATUS_OPTIONS.map((status) => ({
              value: status,
              label: volumeStatusLabel(t, status),
            }))}
          />
        </Form.Item>
      </Form>
    </Modal>
  );
}

export default VolumeModal;
