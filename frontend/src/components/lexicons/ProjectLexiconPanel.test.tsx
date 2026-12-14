import { App as AntdApp } from 'antd';
import { MemoryRouter } from 'react-router-dom';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '../../i18n';
import type {
  ProjectLexiconConfigResponse,
  ProjectLexiconScanResponse,
  ProjectLexiconScanTopTerm,
} from '../../types/lexicon';

const lexiconApiMock = vi.hoisted(() => ({
  getProjectConfig: vi.fn(),
  updateProjectConfig: vi.fn(),
  listLexicons: vi.fn(),
  listRules: vi.fn(),
  scanProject: vi.fn(),
  exemptProjectTerm: vi.fn(),
  exemptProjectTermsBatch: vi.fn(),
}));

vi.mock('../../services/lexiconApi', () => ({
  lexiconApi: lexiconApiMock,
  default: lexiconApiMock,
}));

import ProjectLexiconPanel from './ProjectLexiconPanel';

const CONFIG: ProjectLexiconConfigResponse = {
  project_id: 'proj-1',
  genre: '都市',
  enabled_rule_keys: null,
  disabled_ban_refs: [],
  extra_ban_refs: [],
  extra_forbidden_terms: [],
  exempt_terms: [],
  script_mode: 'zh-Hans',
  enable_style_warnings: true,
  resolved: {
    applied_rules: [],
    effective_ban_refs: {},
    allowed_lexicon_keys: [],
    script_mode: 'zh-Hans',
    enable_style_warnings: true,
    hard_ban_term_count: 0,
    warning_only_term_count: 0,
  },
};

const warningTerm = (term: string): ProjectLexiconScanTopTerm => ({
  term,
  count: 1,
  category: '题材预警',
  note: '占位提示',
  sources: ['lexicon:demo'],
  chapters: [1],
  chapter_count: 1,
});

const SCAN: ProjectLexiconScanResponse = {
  project_id: 'proj-1',
  genre: '都市',
  script_mode: 'zh-Hans',
  applied_rules: [],
  effective_ban_refs: {},
  total_chapters: 1,
  flagged_chapters: 0,
  warning_chapters: 1,
  total_hard_hits: 0,
  total_script_hits: 0,
  total_warnings: 3,
  top_terms: [],
  total_warning_terms: 3,
  warning_terms: [warningTerm('预警词A'), warningTerm('预警词B'), warningTerm('预警词C')],
  chapters: [],
  elapsed_ms: 1,
};

function renderPanel() {
  return render(
    <MemoryRouter>
      <AntdApp>
        <ProjectLexiconPanel projectId="proj-1" />
      </AntdApp>
    </MemoryRouter>,
  );
}

describe('ProjectLexiconPanel warning-term batch exempt', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    lexiconApiMock.getProjectConfig.mockResolvedValue(CONFIG);
    lexiconApiMock.listLexicons.mockResolvedValue({ items: [], total: 0 });
    lexiconApiMock.listRules.mockResolvedValue({ items: [], total: 0 });
    lexiconApiMock.scanProject.mockResolvedValue(SCAN);
    lexiconApiMock.exemptProjectTermsBatch.mockResolvedValue({
      project_id: 'proj-1',
      added_count: 2,
      skipped_count: 0,
      exempt_terms: ['预警词A', '预警词B'],
    });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('renders warning_terms and batch-exempts the selected terms', async () => {
    renderPanel();

    const openButton = await screen.findByRole('button', { name: /扫描全书/ });
    fireEvent.click(openButton);

    await screen.findByText('预警词A');
    expect(screen.getByText('预警词B')).toBeInTheDocument();
    expect(screen.getByText('预警词C')).toBeInTheDocument();

    const rowA = screen.getByText('预警词A').closest('tr');
    const rowB = screen.getByText('预警词B').closest('tr');
    expect(rowA).not.toBeNull();
    expect(rowB).not.toBeNull();
    fireEvent.click(within(rowA as HTMLElement).getByRole('checkbox'));
    fireEvent.click(within(rowB as HTMLElement).getByRole('checkbox'));

    const batchButton = screen.getByRole('button', { name: /批量加入豁免/ });
    fireEvent.click(batchButton);

    await waitFor(() => {
      expect(lexiconApiMock.exemptProjectTermsBatch).toHaveBeenCalledWith('proj-1', [
        '预警词A',
        '预警词B',
      ]);
    });
    // 成功后清空选中并刷新配置与扫描结果。
    await waitFor(() => expect(lexiconApiMock.scanProject).toHaveBeenCalledTimes(2));
    expect(lexiconApiMock.getProjectConfig).toHaveBeenCalledTimes(2);

    const refreshedRowA = screen.getByText('预警词A').closest('tr');
    expect(within(refreshedRowA as HTMLElement).getByRole('checkbox')).not.toBeChecked();
  }, 15000);
});
