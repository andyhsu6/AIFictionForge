import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ThemeProvider } from '../../theme/ThemeProvider';
import i18n from '../../i18n';

const axiosMock = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
}));

vi.mock('axios', () => ({ default: axiosMock }));

import PromptTemplates from '../PromptTemplates';

const baseTemplate = {
  description: '占位描述',
  category: '章节创作',
  parameters: '[]',
  is_active: true,
  is_system_default: true,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
  base_content_hash: null,
  system_content_hash: 'hash',
  is_drifted: false,
  base_hash_missing: false,
  is_legacy: false,
  output_contract: null,
  required_placeholders: [] as string[],
};

const CORE = {
  ...baseTemplate,
  id: 'core-1',
  template_key: 'CHAPTER_GENERATION',
  template_name: '核心模板甲',
  template_content: '正文内容',
  tier: 'core' as const,
};

const CONTRACT = {
  ...baseTemplate,
  id: 'contract-1',
  template_key: 'WORLD_BUILDING',
  template_name: '契约模板乙',
  template_content: '契约正文',
  tier: 'contract' as const,
};

const JSON_CORE = {
  ...baseTemplate,
  id: 'json-core',
  template_key: 'PLOT_ANALYSIS',
  template_name: 'JSON 模板丙',
  template_content: '{"ok": true}',
  tier: 'core' as const,
  output_contract: 'json' as const,
  required_placeholders: ['chapter_number'],
};

function mockCategories(templates: unknown[]) {
  axiosMock.get.mockResolvedValue({
    data: [{ category: '章节创作', count: templates.length, templates }],
  });
}

const renderPage = () =>
  render(
    <ThemeProvider>
      <PromptTemplates />
    </ThemeProvider>,
  );

describe('PromptTemplates page', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    axiosMock.get.mockReset();
    axiosMock.post.mockReset();
    axiosMock.put.mockReset();
    axiosMock.delete.mockReset();
    axiosMock.post.mockResolvedValue({ data: { success: true } });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('shows core templates and keeps contract templates collapsed by default', async () => {
    mockCategories([CORE, CONTRACT]);
    renderPage();

    expect(await screen.findByText('核心模板甲')).toBeInTheDocument();
    expect(screen.queryByText('契约模板乙')).not.toBeInTheDocument();
    const contractToggle = screen.getByRole('button', { name: /系统契约模板/ });
    expect(contractToggle).toBeInTheDocument();

    fireEvent.click(contractToggle);
    expect(await screen.findByText('契约模板乙')).toBeInTheDocument();
  }, 15000);

  it('distinguishes the two drift badges', async () => {
    mockCategories([
      { ...CORE, is_drifted: true },
      { ...CORE, id: 'core-2', template_key: 'CHAPTER_GENERATION_2', template_name: '核心模板丁', is_drifted: true, base_hash_missing: true },
    ]);
    renderPage();

    expect(await screen.findByText('系统基座已更新')).toBeInTheDocument();
    expect(
      screen.getByText('系统基座可能已更新（无基座记录）')
    ).toBeInTheDocument();
  }, 15000);

  it('warns before editing a JSON core template', async () => {
    mockCategories([JSON_CORE]);
    renderPage();

    await screen.findByText('JSON 模板丙');
    fireEvent.click(screen.getByRole('button', { name: /编辑/ }));

    expect(
      await screen.findByText(/该模板要求严格 JSON 输出/)
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '继续编辑' }));
    expect(await screen.findByText('编辑模板: JSON 模板丙')).toBeInTheDocument();
  }, 15000);

  it('blocks saving when required placeholders are missing', async () => {
    mockCategories([
      {
        ...CORE,
        required_placeholders: ['chapter_outline'],
        template_content: '正文内容',
      },
    ]);
    renderPage();

    await screen.findByText('核心模板甲');
    fireEvent.click(screen.getByRole('button', { name: /编辑/ }));

    const contentBox = await screen.findByDisplayValue('正文内容');
    fireEvent.change(contentBox, { target: { value: '缺少占位符的正文' } });

    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));

    expect(
      await screen.findByText(/请先补齐缺失的必需变量/)
    ).toBeInTheDocument();
    expect(axiosMock.post).not.toHaveBeenCalled();
  }, 15000);
});
