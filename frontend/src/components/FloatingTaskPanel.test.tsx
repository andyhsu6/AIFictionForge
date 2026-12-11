import { App as AntdApp } from 'antd';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import FloatingTaskPanel from './FloatingTaskPanel';
import { getProjectTasks } from '../services/backgroundTaskService';
import i18n from '../i18n';

vi.mock('../services/backgroundTaskService', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../services/backgroundTaskService')>();
  return {
    ...actual,
    getProjectTasks: vi.fn(),
    getTaskStatus: vi.fn(),
    cancelTask: vi.fn(),
    cancelBatchTask: vi.fn(),
    deleteTask: vi.fn(),
    clearProjectTasks: vi.fn(),
  };
});

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location">{`${location.pathname}${location.search}`}</div>;
}

const baseTask = {
  id: 'task-9',
  task_type: 'profile_preview',
  project_id: 'p1',
  conversation_id: null,
  status: 'completed' as const,
  progress: 100,
  status_message: '差异预览已生成，请确认后应用',
  status_code: 'progress.profile_preview_ready',
  status_params: null,
  progress_details: null,
  error_message: null,
  task_result: { summary: { add: 1 } },
  retry_count: 0,
  cancel_requested: false,
  affected_resources: ['characters'],
  can_cancel: false,
  can_delete: true,
  created_at: null,
  started_at: null,
  completed_at: null,
  updated_at: null,
};

function renderPanel() {
  return render(
    <MemoryRouter initialEntries={['/project/p1/characters']}>
      <AntdApp>
        <FloatingTaskPanel projectId="p1" />
        <LocationProbe />
      </AntdApp>
    </MemoryRouter>,
  );
}

/** 展开浮窗：折叠按钮是 extra 区最后一个 icon-only 按钮。 */
function expandPanel() {
  const buttons = screen.getAllByRole('button');
  fireEvent.click(buttons[buttons.length - 1]);
}

beforeEach(async () => {
  vi.clearAllMocks();
  await i18n.changeLanguage('zh');
});

afterEach(cleanup);

describe('FloatingTaskPanel profile preview recovery', () => {
  it('routes to the characters page for an unapplied diff preview', async () => {
    vi.mocked(getProjectTasks).mockResolvedValue({ items: [baseTask] });

    renderPanel();
    await screen.findByText('后台任务');
    expandPanel();
    await screen.findByText('档案预览');

    fireEvent.click(screen.getByRole('button', { name: '查看差异' }));

    expect(screen.getByTestId('location').textContent).toBe(
      '/project/p1/characters?resumePreview=task-9',
    );
  });

  it('hides the entry once the preview has been applied', async () => {
    vi.mocked(getProjectTasks).mockResolvedValue({
      items: [{ ...baseTask, task_result: { summary: { add: 1 }, applied_at: '2026-12-11T01:00:00' } }],
    });

    renderPanel();
    await screen.findByText('后台任务');
    expandPanel();
    await screen.findByText('档案预览');

    expect(screen.queryByRole('button', { name: '查看差异' })).toBeNull();
  });
});
