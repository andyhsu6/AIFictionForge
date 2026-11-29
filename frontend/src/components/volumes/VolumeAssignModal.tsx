import { useEffect, useMemo, useState } from 'react';
import { App, Form, InputNumber, Modal, Radio, Select, Switch, Checkbox } from 'antd';
import { useTranslation } from 'react-i18next';
import { volumeApi } from '../../services/api';
import type { Volume, VolumeAssignResponse } from '../../types';

export interface VolumeAssignItem {
  id: string;
  label: string;
  /** 大纲 order_index 或章节 chapter_number */
  order: number;
}

interface VolumeAssignModalProps {
  open: boolean;
  projectId: string;
  volumes: Volume[];
  target: 'outlines' | 'chapters';
  items: VolumeAssignItem[];
  onCancel: () => void;
  onAssigned: (result: VolumeAssignResponse) => void;
}

type AssignMode = 'selected' | 'range';

const UNASSIGNED_VALUE = '__unassigned__';

/**
 * 批量归卷弹窗：按选中项或按序号区间把大纲/章节归入目标分卷（可选「未分卷」）。
 */
export function VolumeAssignModal({
  open,
  projectId,
  volumes,
  target,
  items,
  onCancel,
  onAssigned,
}: VolumeAssignModalProps) {
  const { t } = useTranslation('volumes');
  const { message } = App.useApp();
  const [form] = Form.useForm();
  const [mode, setMode] = useState<AssignMode>('selected');
  const [submitting, setSubmitting] = useState(false);

  const volumeOptions = useMemo(
    () => [
      { value: UNASSIGNED_VALUE, label: t('assignForm.targetUnassigned') },
      ...[...volumes]
        .sort((a, b) => a.order_index - b.order_index)
        .map((volume) => ({
          value: volume.id,
          label: t('group.volume', { number: volume.volume_number, title: volume.title }),
        })),
    ],
    [volumes, t],
  );

  useEffect(() => {
    if (!open) return;
    form.resetFields();
    form.setFieldsValue({
      volume_id: UNASSIGNED_VALUE,
      cascade_chapters: true,
      item_ids: [],
    });
    setMode('selected');
  }, [open, form]);

  const handleOk = async () => {
    let values;
    try {
      values = await form.validateFields();
    } catch {
      return; // 校验失败由表单自身展示错误
    }
    const targetVolume = values.volume_id === UNASSIGNED_VALUE ? null : values.volume_id;

    const payload = {
      volume_id: targetVolume,
      cascade_chapters: values.cascade_chapters ?? true,
      ...(mode === 'range'
        ? target === 'outlines'
          ? { outline_order_range: [values.start_order, values.end_order] as [number, number] }
          : { chapter_number_range: [values.start_order, values.end_order] as [number, number] }
        : target === 'outlines'
          ? { outline_ids: values.item_ids || [] }
          : { chapter_ids: values.item_ids || [] }),
    };

    try {
      setSubmitting(true);
      const result = await volumeApi.assignToVolume(projectId, payload);
      message.success(
        t('assignSuccess', {
          outlines: result.updated_outlines,
          chapters: result.updated_chapters,
        }),
      );
      onAssigned(result);
    } catch (error) {
      console.error('批量归卷失败:', error);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={open}
      title={t('assign')}
      okText={t('action.save')}
      cancelText={t('action.cancel')}
      confirmLoading={submitting}
      onOk={handleOk}
      onCancel={onCancel}
      destroyOnClose
      width={560}
    >
      <Form form={form} layout="vertical" preserve={false}>
        <Form.Item name="volume_id" label={t('assignForm.target')}>
          <Select options={volumeOptions} showSearch optionFilterProp="label" />
        </Form.Item>
        <Form.Item label={t('assignForm.modeSelected')}>
          <Radio.Group value={mode} onChange={(event) => setMode(event.target.value as AssignMode)}>
            <Radio.Button value="selected">{t('assignForm.modeSelected')}</Radio.Button>
            <Radio.Button value="range">{t('assignForm.modeRange')}</Radio.Button>
          </Radio.Group>
        </Form.Item>

        {mode === 'selected' ? (
          <Form.Item name="item_ids" label={target === 'outlines' ? t('assignForm.selectOutlines') : t('assignForm.selectChapters')}>
            <Checkbox.Group style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
              {items.map((item) => (
                <Checkbox key={item.id} value={item.id}>
                  {item.label}
                </Checkbox>
              ))}
            </Checkbox.Group>
          </Form.Item>
        ) : (
          <>
            <Form.Item label={t('assignForm.rangeHint')}>
              <div style={{ display: 'flex', gap: 12 }}>
                <Form.Item name="start_order" noStyle rules={[{ required: true }]}>
                  <InputNumber min={1} placeholder={t('assignForm.startOrder')} style={{ flex: 1 }} />
                </Form.Item>
                <Form.Item name="end_order" noStyle rules={[{ required: true }]}>
                  <InputNumber min={1} placeholder={t('assignForm.endOrder')} style={{ flex: 1 }} />
                </Form.Item>
              </div>
            </Form.Item>
            {target === 'outlines' ? (
              <Form.Item name="cascade_chapters" label={t('assignForm.cascadeChapters')} valuePropName="checked">
                <Switch />
              </Form.Item>
            ) : null}
          </>
        )}
      </Form>
    </Modal>
  );
}

export default VolumeAssignModal;
