import { useMemo, type ReactNode } from 'react';
import { Collapse, Empty, List, Pagination } from 'antd';
import { useTranslation } from 'react-i18next';
import type { Volume } from '../../types';
import { useSessionViewState } from '../../hooks/useSessionViewState';
import { buildViewStorageKey } from '../../utils/viewPositionStorage';
import { VolumeHeaderBar } from './VolumeHeaderBar';
import { groupByVolume } from './utils';

interface VolumeViewState {
  pages: Record<string, number>;
  collapsedKeys: string[];
}

const DEFAULT_VOLUME_VIEW_STATE: VolumeViewState = {
  pages: {},
  collapsedKeys: [],
};

function sanitizeVolumeViewState(raw: unknown): VolumeViewState {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return DEFAULT_VOLUME_VIEW_STATE;
  }
  const candidate = raw as { pages?: unknown; collapsedKeys?: unknown };
  const pages: Record<string, number> = {};
  if (candidate.pages && typeof candidate.pages === 'object' && !Array.isArray(candidate.pages)) {
    for (const [key, value] of Object.entries(candidate.pages as Record<string, unknown>)) {
      if (typeof value === 'number' && Number.isSafeInteger(value) && value >= 2) {
        pages[key] = value;
      }
    }
  }
  const collapsedSet = new Set<string>();
  if (Array.isArray(candidate.collapsedKeys)) {
    for (const item of candidate.collapsedKeys) {
      if (typeof item === 'string' && item.length > 0) {
        collapsedSet.add(item);
      }
    }
  }
  return { pages, collapsedKeys: Array.from(collapsedSet) };
}

function isVolumeViewStateEmpty(value: VolumeViewState): boolean {
  return Object.keys(value.pages).length === 0 && value.collapsedKeys.length === 0;
}

export interface VolumeGroupedListProps<T extends { id: string; volume_id?: string | null }> {
  items: T[];
  volumes: Volume[];
  pageSize: number;
  persistenceKey?: string;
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
  persistenceKey,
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
  const storageKey = persistenceKey ? buildViewStorageKey(persistenceKey, 'volumes') : null;
  const [viewState, setViewState] = useSessionViewState<VolumeViewState>(
    storageKey,
    DEFAULT_VOLUME_VIEW_STATE,
    {
      sanitize: sanitizeVolumeViewState,
      isEmpty: isVolumeViewStateEmpty,
    },
  );

  const collapsedSet = useMemo(
    () => new Set(viewState.collapsedKeys),
    [viewState.collapsedKeys],
  );
  const activeKeys = useMemo(
    () => groups.map((group) => group.key).filter((key) => !collapsedSet.has(key)),
    [groups, collapsedSet],
  );

  const sortedVolumes = useMemo(
    () => [...volumes].sort((a, b) => a.order_index - b.order_index),
    [volumes],
  );

  const collapseItems = groups.map((group) => {
    const maxPage = Math.max(1, group.pages.length);
    const page = Math.min(viewState.pages[group.key] || 1, maxPage);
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
                    setViewState((previous) => {
                      const nextPages = { ...previous.pages };
                      if (nextPage <= 1) {
                        delete nextPages[group.key];
                      } else {
                        nextPages[group.key] = nextPage;
                      }
                      return { ...previous, pages: nextPages };
                    })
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
      onChange={(keys) => {
        const nextActive = new Set(Array.isArray(keys) ? keys : [keys]);
        const visibleKeys = groups.map((group) => group.key);
        setViewState((previous) => {
          const nextCollapsed = new Set(previous.collapsedKeys);
          for (const key of visibleKeys) {
            if (nextActive.has(key)) {
              nextCollapsed.delete(key);
            } else {
              nextCollapsed.add(key);
            }
          }
          return { ...previous, collapsedKeys: Array.from(nextCollapsed) };
        });
      }}
      items={collapseItems}
    />
  );
}

export default VolumeGroupedList;
