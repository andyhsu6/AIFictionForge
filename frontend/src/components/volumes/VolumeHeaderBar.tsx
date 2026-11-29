import { Button, Space, Tag, Tooltip, Typography } from 'antd';
import {
  ArrowDownOutlined,
  ArrowUpOutlined,
  DeleteOutlined,
  EditOutlined,
  PlusOutlined,
} from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import type { Volume } from '../../types';
import { volumeStatusLabel } from './utils';

interface VolumeHeaderBarProps {
  /** null 表示「未分卷」分组 */
  volume: Volume | null;
  /** 在分卷列表中的位置（0-based，仅真实分卷有意义） */
  index: number;
  /** 真实分卷总数 */
  total: number;
  /** 未分卷组的统计 */
  unassigned?: { outlines: number; chapters: number; words: number };
  onEdit: () => void;
  onMoveUp: () => void;
  onMoveDown: () => void;
  onDelete: () => void;
  onCreate: () => void;
}

const STATUS_COLORS: Record<string, string> = {
  planning: 'default',
  writing: 'processing',
  completed: 'success',
};

/**
 * 折叠面板标题栏：卷号/卷名/状态/时间跨度/统计 + 编辑/排序/删除/本卷新建。
 */
export function VolumeHeaderBar({
  volume,
  index,
  total,
  unassigned,
  onEdit,
  onMoveUp,
  onMoveDown,
  onDelete,
  onCreate,
}: VolumeHeaderBarProps) {
  const { t } = useTranslation('volumes');

  if (!volume) {
    return (
      <Space wrap>
        <Typography.Text strong>{t('unassigned')}</Typography.Text>
        <Typography.Text type="secondary">
          {t('stats.outlines', { count: unassigned?.outlines ?? 0 })} ·{' '}
          {t('stats.chapters', { count: unassigned?.chapters ?? 0 })} ·{' '}
          {t('stats.words', { count: unassigned?.words ?? 0 })}
        </Typography.Text>
        <Button size="small" icon={<PlusOutlined />} onClick={onCreate} data-testid="volume-header-create">
          {t('create')}
        </Button>
      </Space>
    );
  }

  return (
    <Space wrap size="middle">
      <Typography.Text strong>
        {t('group.volume', { number: volume.volume_number, title: volume.title })}
      </Typography.Text>
      <Tag color={STATUS_COLORS[volume.status] || 'default'}>
        {volumeStatusLabel(t, volume.status)}
      </Tag>
      {volume.time_span ? <Typography.Text type="secondary">{volume.time_span}</Typography.Text> : null}
      <Typography.Text type="secondary">
        {t('stats.outlines', { count: volume.outline_count })} ·{' '}
        {t('stats.chapters', { count: volume.chapter_count })} ·{' '}
        {t('stats.words', { count: volume.word_count })}
        {typeof volume.start_chapter_number === 'number' &&
        typeof volume.end_chapter_number === 'number'
          ? ` · ${t('stats.chapterRange', {
              start: volume.start_chapter_number,
              end: volume.end_chapter_number,
            })}`
          : ''}
      </Typography.Text>
      <Space size={4}>
        <Tooltip title={t('edit')}>
          <Button size="small" icon={<EditOutlined />} onClick={onEdit} data-testid="volume-header-edit" />
        </Tooltip>
        <Tooltip title={t('action.up')}>
          <Button
            size="small"
            icon={<ArrowUpOutlined />}
            disabled={index <= 0}
            onClick={onMoveUp}
            data-testid="volume-header-up"
          />
        </Tooltip>
        <Tooltip title={t('action.down')}>
          <Button
            size="small"
            icon={<ArrowDownOutlined />}
            disabled={index >= total - 1}
            onClick={onMoveDown}
            data-testid="volume-header-down"
          />
        </Tooltip>
        <Tooltip title={t('createInVolume')}>
          <Button size="small" icon={<PlusOutlined />} onClick={onCreate} data-testid="volume-header-create" />
        </Tooltip>
        <Tooltip title={t('delete')}>
          <Button
            size="small"
            danger
            icon={<DeleteOutlined />}
            onClick={onDelete}
            data-testid="volume-header-delete"
          />
        </Tooltip>
      </Space>
    </Space>
  );
}

export default VolumeHeaderBar;
