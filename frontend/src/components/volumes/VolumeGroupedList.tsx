import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { Collapse, Empty, List, Pagination } from 'antd';
import { useTranslation } from 'react-i18next';
import type { Volume } from '../../types';
import { VolumeHeaderBar } from './VolumeHeaderBar';
import { groupByVolume } from './utils';

export interface VolumeGroupedListProps<T extends { id: string; volume_id?: string | null }> {
  items: T[];
  volumes: Volume[];
  pageSize: number;
  unassigned?: { outlines: number; chapters: number; words: number };
  /** 渲染单条条目（沿用各页面既有卡片渲染） */
  renderItem: (item: T) => ReactNode;
  /** 可选：在卷内再分组渲染（如 one-to-many 章节页按大纲子分组） */
  renderGroup?: (items: T[]) => ReactNode;
  onEditVolume: (volume: Volume) => void;
  onDeleteVolume: (volume: Volume) => void;
  onMoveVolume: (volume: Volume, direction: 'up' | 'down') => void;
  onCreateInVolume: (volume: Volume | null) => void;
  emptyText?: string;
}

/**
 * 按卷折叠的分组列表：`Collapse(destroyInactivePanel)` + 卷内独立分页。
 *
 * 「未分卷」组固定排在最后；分组顺序按 `volume.order_index`。
 */
export function VolumeGroupedList<T extends { id: string; volume_id?: string | null }>({
  items,
  volumes,
  pageSize,
  unassigned,
  renderItem,
  renderGroup,
  onEditVolume,
  onDeleteVolume,
  onMoveVolume,
  onCreateInVolume,
  emptyText,
}: VolumeGroupedListProps<T>) {
  const { t } = useTranslation('volumes');
  const groups = useMemo(() => groupByVolume(items, volumes, pageSize), [items, volumes, pageSize]);
  const [pages, setPages] = useState<Record<string, number>>({});
  const [activeKeys, setActiveKeys] = useState<string[]>(() => groups.map((group) => group.key));

  // 新出现的分组默认展开（保持与「全部展开」一致的初始体验）
  useEffect(() => {
    setActiveKeys((keys) => {
      const known = new Set(keys);
      const missing = groups.map((group) => group.key).filter((key) => !known.has(key));
      return missing.length ? [...keys, ...missing] : keys;
    });
  }, [groups]);

  const sortedVolumes = useMemo(
    () => [...volumes].sort((a, b) => a.order_index - b.order_index),
    [volumes],
  );

  const collapseItems = groups.map((group) => {
    const page = pages[group.key] || 1;
    const pageItems = group.pages[page - 1] || [];
    const volumeIndex = group.volume
      ? sortedVolumes.findIndex((volume) => volume.id === group.volume?.id)
      : -1;

    return {
      key: group.key,
      label: (
        <VolumeHeaderBar
          volume={group.volume}
          index={volumeIndex}
          total={sortedVolumes.length}
          unassigned={unassigned}
          onEdit={() => group.volume && onEditVolume(group.volume)}
          onMoveUp={() => group.volume && onMoveVolume(group.volume, 'up')}
          onMoveDown={() => group.volume && onMoveVolume(group.volume, 'down')}
          onDelete={() => group.volume && onDeleteVolume(group.volume)}
          onCreate={() => onCreateInVolume(group.volume)}
        />
      ),
      children: (
        <div>
          {group.total === 0 ? (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={emptyText || t('empty')}
            />
          ) : (
            <>
              {renderGroup ? (
                renderGroup(pageItems)
              ) : (
                // 用 List 承载条目：antd 的 List.Item 样式（卡片布局、Meta 头像/标题/描述排版）靠 List 组件注入，
                // 直接 map 渲染会退化为浏览器默认的 <li> 样式（圆点、内容纵向堆叠）。
                <List dataSource={pageItems} renderItem={renderItem} rowKey="id" />
              )}
              {group.pages.length > 1 && (
                <Pagination
                  size="small"
                  style={{ textAlign: 'right', marginTop: 8 }}
                  current={page}
                  pageSize={pageSize}
                  total={group.total}
                  onChange={(nextPage) =>
                    setPages((previous) => ({ ...previous, [group.key]: nextPage }))
                  }
                />
              )}
            </>
          )}
        </div>
      ),
    };
  });

  return (
    <Collapse
      destroyInactivePanel
      activeKey={activeKeys}
      onChange={(keys) => setActiveKeys(Array.isArray(keys) ? keys : [keys])}
      items={collapseItems}
    />
  );
}

export default VolumeGroupedList;
