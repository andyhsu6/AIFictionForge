import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from 'antd';
import i18n from '../../i18n';
import type { Volume } from '../../types';
import { VolumeModal } from './VolumeModal';
import { VolumeAssignModal } from './VolumeAssignModal';
import { VolumeHeaderBar } from './VolumeHeaderBar';
import { VolumeGroupedList } from './VolumeGroupedList';
import { groupByVolume } from './utils';

const baseVolume: Volume = {
  id: 'v1',
  project_id: 'p1',
  volume_number: 1,
  title: '卷一',
  status: 'writing',
  order_index: 1,
  outline_count: 1,
  chapter_count: 2,
  word_count: 100,
  start_chapter_number: 1,
  end_chapter_number: 2,
};

const secondVolume: Volume = {
  ...baseVolume,
  id: 'v2',
  volume_number: 2,
  title: '卷二',
  order_index: 2,
  start_chapter_number: 3,
  end_chapter_number: 4,
};

function renderWithApp(ui: React.ReactNode) {
  return render(<App>{ui}</App>);
}

describe('volume components', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('VolumeModal requires a title and submits the full volume payload', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined);

    renderWithApp(
      <VolumeModal open mode="create" onCancel={() => {}} onSubmit={onSubmit} />,
    );

    fireEvent.click(screen.getByRole('button', { name: '保 存' }));
    await waitFor(() => {
      expect(screen.getByText('请输入卷名')).toBeTruthy();
    });
    expect(onSubmit).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText('卷名'), { target: { value: '新卷' } });
    fireEvent.change(screen.getByLabelText('卷纲'), { target: { value: '卷纲内容' } });
    fireEvent.change(screen.getByLabelText('时间跨度'), { target: { value: '第一年' } });
    fireEvent.change(screen.getByLabelText('主题/角色弧光'), { target: { value: '成长' } });
    fireEvent.change(screen.getByLabelText('边界约束'), { target: { value: '不得越界' } });
    fireEvent.change(screen.getByLabelText('目标章节数'), { target: { value: '12' } });

    fireEvent.click(screen.getByRole('button', { name: '保 存' }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });
    const values = onSubmit.mock.calls[0][0] as Record<string, unknown>;
    expect(values).toMatchObject({
      title: '新卷',
      summary: '卷纲内容',
      time_span: '第一年',
      theme_or_arc: '成长',
      boundary_constraints: '不得越界',
      target_chapters: 12,
      status: 'planning',
    });
  });

  it('VolumeAssignModal switches between selected items and number ranges', async () => {
    renderWithApp(
      <VolumeAssignModal
        open
        projectId="p1"
        volumes={[baseVolume]}
        target="chapters"
        items={[{ id: 'c1', label: '第 1 章', order: 1 }]}
        onCancel={() => {}}
        onAssigned={() => {}}
      />,
    );

    expect(screen.getByText('第 1 章')).toBeTruthy();
    expect(screen.getByText('未分卷')).toBeTruthy();

    fireEvent.click(screen.getByRole('radio', { name: '按序号区间' }));
    await waitFor(() => {
      expect(screen.getByText('按序号闭区间归卷，区间内条目会全部移动。')).toBeTruthy();
    });
    expect(screen.queryByText('第 1 章')).toBeNull();
  });

  it('VolumeHeaderBar disables moving the first volume up and the last volume down', () => {
    const onEdit = vi.fn();
    const onCreate = vi.fn();
    const onDelete = vi.fn();

    const { rerender } = renderWithApp(
      <VolumeHeaderBar
        volume={baseVolume}
        index={0}
        total={2}
        onEdit={onEdit}
        onMoveUp={() => {}}
        onMoveDown={() => {}}
        onDelete={onDelete}
        onCreate={onCreate}
      />,
    );

    expect((screen.getByTestId('volume-header-up') as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId('volume-header-down') as HTMLButtonElement).disabled).toBe(false);

    fireEvent.click(screen.getByTestId('volume-header-edit'));
    fireEvent.click(screen.getByTestId('volume-header-create'));
    fireEvent.click(screen.getByTestId('volume-header-delete'));
    expect(onEdit).toHaveBeenCalledTimes(1);
    expect(onCreate).toHaveBeenCalledTimes(1);
    expect(onDelete).toHaveBeenCalledTimes(1);

    rerender(
      <App>
        <VolumeHeaderBar
          volume={secondVolume}
          index={1}
          total={2}
          onEdit={onEdit}
          onMoveUp={() => {}}
          onMoveDown={() => {}}
          onDelete={onDelete}
          onCreate={onCreate}
        />
      </App>,
    );
    expect((screen.getByTestId('volume-header-down') as HTMLButtonElement).disabled).toBe(true);
  });

  it('groupByVolume orders by order_index, keeps unassigned last and paginates per volume', () => {
    const items = Array.from({ length: 25 }, (_, index) => ({
      id: `o${index + 1}`,
      volume_id: index < 22 ? 'v1' : index === 22 ? null : 'v2',
    }));

    const groups = groupByVolume(items, [secondVolume, baseVolume], 20);
    expect(groups.map((group) => group.key)).toEqual(['v1', 'v2', '__unassigned__']);
    expect(groups[0].total).toBe(22);
    expect(groups[0].pages).toHaveLength(2);
    expect(groups[0].pages[1]).toHaveLength(2);
    expect(groups[1].total).toBe(2);
    expect(groups[1].pages).toHaveLength(1);
    expect(groups[2].total).toBe(1);
  });

  it('VolumeGroupedList keeps collapsed state across group recomputes and remounts', () => {
    window.sessionStorage.clear();
    const initialItems = [
      { id: 'c1', volume_id: 'v1' },
      { id: 'c2', volume_id: 'v2' },
    ];
    const renderProps = {
      volumes: [baseVolume, secondVolume],
      pageSize: 2,
      persistenceKey: 'p1:chapters',
      renderItem: (item: { id: string }) => <div>{`item-${item.id}`}</div>,
      onEditVolume: () => {},
      onDeleteVolume: () => {},
      onMoveVolume: () => {},
      onCreateInVolume: () => {},
    };

    const { rerender, unmount } = renderWithApp(
      <VolumeGroupedList items={initialItems} {...renderProps} />,
    );

    expect(screen.getByText('item-c1')).toBeTruthy();
    expect(screen.getByText('item-c2')).toBeTruthy();

    fireEvent.click(screen.getByText(/卷一/));
    expect(screen.queryByText('item-c1')).toBeNull();
    expect(screen.getByText('item-c2')).toBeTruthy();

    // groups 重新计算时不应反弹展开卷一
    rerender(
      <App>
        <VolumeGroupedList
          items={[...initialItems, { id: 'c3', volume_id: 'v2' }]}
          {...renderProps}
        />
      </App>,
    );
    expect(screen.queryByText('item-c1')).toBeNull();
    expect(screen.getByText('item-c3')).toBeTruthy();

    // 卸载后重新挂载仍保持折叠
    unmount();
    renderWithApp(<VolumeGroupedList items={initialItems} {...renderProps} />);
    expect(screen.queryByText('item-c1')).toBeNull();
    expect(screen.getByText('item-c2')).toBeTruthy();
  });

  it('VolumeGroupedList persists per-volume page and clamps page safely when filtered', () => {
    window.sessionStorage.clear();
    const fullItems = [
      { id: 'c1', volume_id: 'v1' },
      { id: 'c2', volume_id: 'v1' },
      { id: 'c3', volume_id: 'v1' },
    ];
    const renderProps = {
      volumes: [baseVolume],
      pageSize: 2,
      persistenceKey: 'p1:outlines',
      renderItem: (item: { id: string }) => <div>{`item-${item.id}`}</div>,
      onEditVolume: () => {},
      onDeleteVolume: () => {},
      onMoveVolume: () => {},
      onCreateInVolume: () => {},
    };

    const { rerender, unmount } = renderWithApp(
      <VolumeGroupedList items={fullItems} {...renderProps} />,
    );

    fireEvent.click(screen.getByTitle('2'));
    expect(screen.getByText('item-c3')).toBeTruthy();
    expect(screen.queryByText('item-c1')).toBeNull();

    // 筛选后只剩 1 页时应安全夹紧到第 1 页显示
    rerender(
      <App>
        <VolumeGroupedList items={[{ id: 'c1', volume_id: 'v1' }]} {...renderProps} />
      </App>,
    );
    expect(screen.getByText('item-c1')).toBeTruthy();

    // 恢复完整列表并重挂载，仍保留之前的第 2 页存档
    unmount();
    renderWithApp(<VolumeGroupedList items={fullItems} {...renderProps} />);
    expect(screen.getByText('item-c3')).toBeTruthy();
  });
});
