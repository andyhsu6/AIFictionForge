import type { TFunction } from 'i18next';
import type { Volume, VolumeStatus } from '../../types';

/** 单卷内默认分页大小（百万字长篇按卷折叠后，卷内独立分页） */
export const VOLUME_PAGE_SIZE = 20;

export interface VolumeGroup<T> {
  /** 稳定的分组 key：分卷 id，或未分卷组的固定 key */
  key: string;
  /** null 表示「未分卷」组 */
  volume: Volume | null;
  items: T[];
  total: number;
  /** 按 pageSize 切好的页（卷内独立分页，互不干扰） */
  pages: T[][];
}

export const UNASSIGNED_VOLUME_KEY = '__unassigned__';

/**
 * 按分卷分组：分卷按 `order_index` 升序，「未分卷」组固定排在最后。
 */
export function groupByVolume<T extends { volume_id?: string | null }>(
  items: T[],
  volumes: Volume[],
  pageSize: number = VOLUME_PAGE_SIZE,
): VolumeGroup<T>[] {
  const ordered = [...volumes].sort(
    (a, b) => a.order_index - b.order_index || a.volume_number - b.volume_number,
  );
  const byVolume = new Map<string, T[]>();
  for (const volume of ordered) byVolume.set(volume.id, []);
  const unassigned: T[] = [];

  for (const item of items) {
    if (item.volume_id && byVolume.has(item.volume_id)) {
      byVolume.get(item.volume_id)!.push(item);
    } else {
      unassigned.push(item);
    }
  }

  const build = (key: string, volume: Volume | null, groupItems: T[]): VolumeGroup<T> => {
    const size = Math.max(1, pageSize);
    const pages: T[][] = [];
    for (let index = 0; index < groupItems.length; index += size) {
      pages.push(groupItems.slice(index, index + size));
    }
    return { key, volume, items: groupItems, total: groupItems.length, pages };
  };

  const groups = ordered.map((volume) =>
    build(volume.id, volume, byVolume.get(volume.id) || []),
  );
  groups.push(build(UNASSIGNED_VOLUME_KEY, null, unassigned));
  return groups;
}

export interface StyleVolumeRange {
  start_chapter: number;
  end_chapter: number;
}

/**
 * 把项目分卷的章节区间映射为文笔画像「分卷区间」。
 * 无章节的空卷被过滤；按 `order_index` 排序后逐卷取 `start..end`。
 */
export function buildStyleVolumeRangesFromVolumes(volumes: Volume[]): StyleVolumeRange[] {
  return [...volumes]
    .sort((a, b) => a.order_index - b.order_index || a.volume_number - b.volume_number)
    .filter(
      (volume) =>
        typeof volume.start_chapter_number === 'number' &&
        typeof volume.end_chapter_number === 'number' &&
        volume.end_chapter_number >= volume.start_chapter_number,
    )
    .map((volume) => ({
      start_chapter: volume.start_chapter_number as number,
      end_chapter: volume.end_chapter_number as number,
    }));
}

/** 折叠分组标题：第 N 卷《卷名》 */
export function volumeGroupLabel(
  translate: (key: string, options?: Record<string, unknown>) => string,
  volume: Volume,
): string {
  return translate('group.volume', { number: volume.volume_number, title: volume.title });
}

/** 分卷状态本地化文案（避免动态拼接 i18n key 破坏类型检查） */
export function volumeStatusLabel(
  translate: TFunction<'volumes'>,
  status: VolumeStatus,
): string {
  if (status === 'writing') return translate('form.statusWriting');
  if (status === 'completed') return translate('form.statusCompleted');
  return translate('form.statusPlanning');
}
