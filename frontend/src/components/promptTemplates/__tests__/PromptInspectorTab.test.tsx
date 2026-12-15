import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ThemeProvider } from '../../../theme/ThemeProvider';
import i18n from '../../../i18n';

const axiosMock = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
}));

vi.mock('axios', () => ({ default: axiosMock }));

import PromptInspectorTab from '../PromptInspectorTab';

const inspectResponse = {
  scene: 'chapter_generation',
  resolved_template_key: 'CHAPTER_GENERATION',
  system_prompt: 'system-占位',
  user_prompt: 'user-占位',
  blocks: [
    {
      key: 'base_template',
      target: 'user',
      char_count: 120,
      estimated_tokens: 120,
      ratio: 0.4,
      is_empty: false,
      is_reserved: false,
    },
    {
      key: 'reference_knowledge',
      target: 'user',
      char_count: 0,
      estimated_tokens: 0,
      ratio: 0,
      is_empty: true,
      is_reserved: true,
    },
    {
      key: 'memories',
      target: 'user',
      char_count: 6,
      estimated_tokens: 6,
      ratio: 0.01,
      is_empty: true,
      is_reserved: false,
      skipped_in_dry_run: true,
    },
  ],
  anomalies: [
    { code: 'empty_block', severity: 'info', block_keys: ['characters'], detail: '0' },
    { code: 'over_budget_block', severity: 'warning', block_keys: ['outline'], detail: '60000/100000' },
    { code: 'duplicate_content', severity: 'warning', block_keys: ['characters', 'outline'], detail: '1' },
    { code: 'source_not_injected', severity: 'info', block_keys: ['memories'], detail: '0' },
    { code: 'full_book_budget_usage', severity: 'info', block_keys: ['full_book_context'], detail: '95000/100000' },
  ],
  system_chars: 300,
  user_chars: 3200,
  total_chars: 3500,
  total_estimated_tokens: 3500,
  full_book_budget_chars: 540000,
  budget_source: 'assumed_min_window',
  window_tokens: null,
  notes: ['memory_service_disabled'],
};

function mockBaseRequests() {
  axiosMock.get.mockImplementation((url: string) => {
    if (url === '/api/projects') {
      return Promise.resolve({ data: [{ id: 'p1', title: '项目甲' }] });
    }
    if (url === '/api/chapters/project/p1') {
      return Promise.resolve({
        data: { items: [{ id: 'c1', chapter_number: 1, title: '第1章' }] },
      });
    }
    if (url === '/api/writing-styles/project/p1') {
      return Promise.resolve({
        data: { styles: [{ id: 1, name: '风格甲', is_default: true }] },
      });
    }
    return Promise.resolve({ data: {} });
  });
}

describe('PromptInspectorTab', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    axiosMock.get.mockReset();
    axiosMock.post.mockReset();
    axiosMock.put.mockReset();
    axiosMock.delete.mockReset();
    mockBaseRequests();
    axiosMock.post.mockResolvedValue({ data: inspectResponse });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('loads projects lazily and renders block stats with reserved slot', async () => {
    render(
      <ThemeProvider>
        <PromptInspectorTab />
      </ThemeProvider>,
    );

    expect(await screen.findByText('项目甲')).toBeInTheDocument();
    expect(await screen.findByText('1. 第1章')).toBeInTheDocument();
    expect(axiosMock.get).toHaveBeenCalledWith('/api/projects');

    fireEvent.click(screen.getByRole('button', { name: /开始透视/ }));

    expect(await screen.findByText('模板骨架 / 固定指令')).toBeInTheDocument();
    expect(screen.getByText('预留槽位')).toBeInTheDocument();
    expect(screen.getByText(/按 900k 窗口下限估算/)).toBeInTheDocument();
    expect(axiosMock.post).toHaveBeenCalledWith(
      '/api/prompt-inspector/inspect',
      expect.objectContaining({
        scene: 'chapter_generation',
        project_id: 'p1',
        chapter_id: 'c1',
        style_id: 1,
      }),
    );
  }, 20000);

  it('renders all anomaly codes and switches to outline scene without chapter', async () => {
    render(
      <ThemeProvider>
        <PromptInspectorTab initialScene="outline_continue" />
      </ThemeProvider>,
    );

    expect(await screen.findByText('项目甲')).toBeInTheDocument();
    expect(await screen.findByText('风格甲 (项目默认)')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /开始透视/ }));

    expect(await screen.findByText('告警（5）')).toBeInTheDocument();
    fireEvent.click(screen.getByText('告警（5）'));

    expect(await screen.findByText('关键块为空')).toBeInTheDocument();
    expect(screen.getByText('单块占比过高')).toBeInTheDocument();
    expect(screen.getByText('跨块内容重复')).toBeInTheDocument();
    expect(screen.getByText('来源未注入')).toBeInTheDocument();
    expect(screen.getByText('全书块已顶到预算')).toBeInTheDocument();

    await waitFor(() => {
      const payload = axiosMock.post.mock.calls[0][1] as Record<string, unknown>;
      expect(payload.scene).toBe('outline_continue');
      expect(payload).not.toHaveProperty('chapter_id');
    });
  }, 20000);

  it('copies the full prompt text', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });

    render(
      <ThemeProvider>
        <PromptInspectorTab />
      </ThemeProvider>,
    );

    expect(await screen.findByText('项目甲')).toBeInTheDocument();
    expect(await screen.findByText('1. 第1章')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /开始透视/ }));
    expect(await screen.findByText('User 全文')).toBeInTheDocument();
    fireEvent.click(screen.getByText('User 全文'));
    fireEvent.click(screen.getByRole('button', { name: '复制全文' }));

    await waitFor(() => {
      expect(writeText).toHaveBeenCalledWith('user-占位');
    });
  }, 20000);

  it('renders content_truncated anomaly label in zh and en without raw code', async () => {
    const truncatedResponse = {
      ...inspectResponse,
      anomalies: [
        ...inspectResponse.anomalies,
        {
          code: 'content_truncated',
          severity: 'warning',
          block_keys: ['analysis_body'],
          detail: '60000/75000',
        },
      ],
    };
    axiosMock.post.mockResolvedValueOnce({ data: truncatedResponse });

    render(
      <ThemeProvider>
        <PromptInspectorTab />
      </ThemeProvider>,
    );

    expect(await screen.findByText('项目甲')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /开始透视/ }));
    expect(await screen.findByText('告警（6）')).toBeInTheDocument();
    fireEvent.click(screen.getByText('告警（6）'));
    expect(await screen.findByText('正文超长已切片/截断')).toBeInTheDocument();
    expect(screen.queryByText('content_truncated')).not.toBeInTheDocument();

    cleanup();
    await i18n.changeLanguage('en');
    axiosMock.post.mockResolvedValueOnce({ data: truncatedResponse });

    render(
      <ThemeProvider>
        <PromptInspectorTab />
      </ThemeProvider>,
    );

    expect(await screen.findByText('项目甲')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /开始透视|Inspect/ }));
    expect(await screen.findByText('Anomalies (6)')).toBeInTheDocument();
    fireEvent.click(screen.getByText('Anomalies (6)'));
    expect(await screen.findByText('Content truncated or chunked')).toBeInTheDocument();
    expect(screen.queryByText('content_truncated')).not.toBeInTheDocument();
  }, 20000);

  it('auto-runs exactly once when the deep link is ready', async () => {
    render(
      <ThemeProvider>
        <PromptInspectorTab
          initialProjectId="p1"
          initialChapterId="c1"
          initialScene="chapter_generation"
          autoRun
        />
      </ThemeProvider>,
    );

    await waitFor(() => {
      expect(axiosMock.post).toHaveBeenCalledTimes(1);
    });
    const payload = axiosMock.post.mock.calls[0][1] as Record<string, unknown>;
    expect(payload).toMatchObject({
      scene: 'chapter_generation',
      project_id: 'p1',
      chapter_id: 'c1',
    });

    // 再等一轮事件循环，确认 useEffect 没有重复触发。
    await waitFor(() => {
      expect(axiosMock.post).toHaveBeenCalledTimes(1);
    });
  }, 20000);

  it('dedupes backend notes and renders readable labels without raw codes', async () => {
    axiosMock.post.mockResolvedValueOnce({
      data: {
        ...inspectResponse,
        notes: [
          'memory_service_disabled',
          'estimated_tokens_approximate',
          'memory_service_disabled',
        ],
      },
    });

    render(
      <ThemeProvider>
        <PromptInspectorTab />
      </ThemeProvider>,
    );

    expect(await screen.findByText('项目甲')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /开始透视/ }));

    expect(await screen.findByText('本次预览的说明（降级与近似口径）')).toBeInTheDocument();
    expect(screen.getByText(/透视预览跳过向量检索/)).toBeInTheDocument();
    expect(screen.getByText(/Token 数为本地估算值/)).toBeInTheDocument();
    expect(screen.queryByText('memory_service_disabled')).not.toBeInTheDocument();
    expect(screen.queryByText('estimated_tokens_approximate')).not.toBeInTheDocument();
    expect(screen.getAllByText(/透视预览跳过向量检索/)).toHaveLength(1);

    cleanup();
    await i18n.changeLanguage('en');
    axiosMock.post.mockResolvedValueOnce({
      data: {
        ...inspectResponse,
        notes: [
          'memory_service_disabled',
          'estimated_tokens_approximate',
          'memory_service_disabled',
        ],
      },
    });

    render(
      <ThemeProvider>
        <PromptInspectorTab />
      </ThemeProvider>,
    );

    expect(await screen.findByText('项目甲')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /开始透视|Inspect/ }));

    expect(await screen.findByText('Notes on this preview')).toBeInTheDocument();
    expect(screen.getByText(/skips vector retrieval/)).toBeInTheDocument();
    expect(screen.getByText(/local estimates/)).toBeInTheDocument();
    const notesAlert = screen.getByText('Notes on this preview').closest('.ant-alert');
    expect(notesAlert).not.toBeNull();
    expect(/[\u4e00-\u9fff]/.test(notesAlert?.textContent ?? '')).toBe(false);
  }, 20000);

  it('renders style_fallback_to_project_default note in zh without raw code', async () => {
    axiosMock.post.mockResolvedValueOnce({
      data: {
        ...inspectResponse,
        notes: ['style_fallback_to_project_default'],
      },
    });

    render(
      <ThemeProvider>
        <PromptInspectorTab />
      </ThemeProvider>,
    );

    expect(await screen.findByText('项目甲')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /开始透视/ }));

    expect(await screen.findByText('未指定临时风格，已按项目默认文风预览')).toBeInTheDocument();
    expect(screen.queryByText('style_fallback_to_project_default')).not.toBeInTheDocument();
  }, 20000);

  it('hides the notes area when the backend returns no notes', async () => {
    axiosMock.post.mockResolvedValueOnce({ data: { ...inspectResponse, notes: [] } });

    render(
      <ThemeProvider>
        <PromptInspectorTab />
      </ThemeProvider>,
    );

    expect(await screen.findByText('项目甲')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /开始透视/ }));

    expect(await screen.findByText('透视概览')).toBeInTheDocument();
    expect(screen.queryByText('本次预览的说明（降级与近似口径）')).not.toBeInTheDocument();
  }, 20000);

  it('falls back to the raw text for unknown backend note codes', async () => {
    axiosMock.post.mockResolvedValueOnce({
      data: { ...inspectResponse, notes: ['custom_backend_note'] },
    });

    render(
      <ThemeProvider>
        <PromptInspectorTab />
      </ThemeProvider>,
    );

    expect(await screen.findByText('项目甲')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /开始透视/ }));

    expect(await screen.findByText('custom_backend_note')).toBeInTheDocument();
  }, 20000);

  it('marks the memories block as skipped in dry-run with a blue tag in zh and en', async () => {
    render(
      <ThemeProvider>
        <PromptInspectorTab />
      </ThemeProvider>,
    );

    expect(await screen.findByText('项目甲')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /开始透视/ }));

    const zhTag = await screen.findByText('预览跳过向量检索（实发时启用）');
    expect(zhTag).toBeInTheDocument();
    expect(zhTag.closest('.ant-tag')).toHaveClass('ant-tag-blue');
    const zhRow = screen.getByText('相关记忆').closest('tr') as HTMLElement;
    expect(zhRow).not.toBeNull();
    expect(zhRow.textContent ?? '').toContain('预览跳过向量检索（实发时启用）');
    expect(zhRow.textContent ?? '').not.toContain('空');

    cleanup();
    await i18n.changeLanguage('en');
    axiosMock.post.mockResolvedValueOnce({ data: inspectResponse });

    render(
      <ThemeProvider>
        <PromptInspectorTab />
      </ThemeProvider>,
    );

    expect(await screen.findByText('项目甲')).toBeInTheDocument();
    fireEvent.click(await screen.findByRole('button', { name: /开始透视|Inspect/ }));

    const enTag = await screen.findByText('Vector recall skipped in dry-run (enabled at runtime)');
    expect(enTag).toBeInTheDocument();
    const enRow = screen.getByText('Relevant memories').closest('tr') as HTMLElement;
    expect(enRow).not.toBeNull();
    expect(enRow.textContent ?? '').toContain(
      'Vector recall skipped in dry-run (enabled at runtime)',
    );
    expect(enRow.textContent ?? '').not.toContain('Empty');
    expect(/[\u4e00-\u9fff]/.test(enRow.textContent ?? '')).toBe(false);
  }, 20000);
});
