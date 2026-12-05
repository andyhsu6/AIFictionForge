import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ThemeProvider } from '../../theme/ThemeProvider';
import i18n from '../../i18n';
import type { ChapterLexiconScanResponse, ScanMatchHit } from '../../types/lexicon';

const lexiconApiMock = vi.hoisted(() => ({
  scanChapter: vi.fn(),
  exemptProjectTerm: vi.fn(),
}));

vi.mock('../../services/lexiconApi', () => ({
  lexiconApi: lexiconApiMock,
  default: lexiconApiMock,
}));

import { ChapterLexiconAuditCard } from './ChapterLexiconAuditCard';

function hardHit(term: string): ScanMatchHit {
  return {
    term,
    matched_text: term,
    start: 0,
    end: term.length,
    channel: 'hard_ban',
    category: 'cultivation',
    note: 'cross-genre term',
    sources: ['custom:a'],
    match_mode: 'literal',
    occurrences: 1,
    snippet: `...${term}...`,
  };
}

const FIRST_SCAN: ChapterLexiconScanResponse = {
  chapter_id: 'c1',
  chapter_number: 1,
  title: 'Chapter One',
  word_count: 120,
  genre: 'fantasy',
  script_mode: 'zh-Hans',
  applied_rules: [],
  effective_ban_refs: {},
  allowed_lexicon_keys: [],
  hard_hits: [hardHit('神识')],
  script_hits: [{ char: '劍', suggested: '剑', index: 3, mode: 'zh-Hans', context: '...劍...' }],
  warnings: [hardHit('不禁')],
  summary: { hard_hit_count: 1, script_hit_count: 1, warning_count: 1, has_hard_issues: true },
  elapsed_ms: 1.2,
};

const SECOND_SCAN: ChapterLexiconScanResponse = {
  ...FIRST_SCAN,
  hard_hits: [],
  summary: { hard_hit_count: 0, script_hit_count: 1, warning_count: 1, has_hard_issues: false },
  elapsed_ms: 0.8,
};

const renderCard = () =>
  render(
    <ThemeProvider>
      <ChapterLexiconAuditCard projectId="p1" chapterId="c1" />
    </ThemeProvider>,
  );

describe('ChapterLexiconAuditCard', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    lexiconApiMock.scanChapter.mockReset();
    lexiconApiMock.exemptProjectTerm.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('scans the chapter on mount and renders hard, script, and warning groups', async () => {
    lexiconApiMock.scanChapter.mockResolvedValue(FIRST_SCAN);

    renderCard();

    await waitFor(() => expect(lexiconApiMock.scanChapter).toHaveBeenCalledWith('p1', 'c1'));
    expect(await screen.findByText('神识')).toBeInTheDocument();
    expect(screen.getByText('劍 → 剑')).toBeInTheDocument();
    expect(screen.getByText('不禁')).toBeInTheDocument();
    expect(screen.getByText(/硬禁词 1 处/)).toBeInTheDocument();
  });

  it('exempts a term and automatically rescans, removing the exempted hit', async () => {
    lexiconApiMock.scanChapter.mockResolvedValueOnce(FIRST_SCAN).mockResolvedValueOnce(SECOND_SCAN);
    lexiconApiMock.exemptProjectTerm.mockResolvedValue({
      project_id: 'p1',
      term: '神识',
      added: true,
      exempt_terms: ['神识'],
    });

    renderCard();

    expect(await screen.findByText('神识')).toBeInTheDocument();
    const exemptButtons = screen.getAllByRole('button', { name: '本书豁免' });
    fireEvent.click(exemptButtons[0]);

    await waitFor(() => expect(lexiconApiMock.exemptProjectTerm).toHaveBeenCalledWith('p1', '神识'));
    await waitFor(() => expect(lexiconApiMock.scanChapter).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByText('神识')).not.toBeInTheDocument());
    expect(screen.getByText('劍 → 剑')).toBeInTheDocument();
  });
});
