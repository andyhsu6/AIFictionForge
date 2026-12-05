import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ThemeProvider } from '../theme/ThemeProvider';
import i18n from '../i18n';
import type { BanRuleSummary, LexiconSummary } from '../types/lexicon';

const lexiconApiMock = vi.hoisted(() => ({
  listLexicons: vi.fn(),
  listRules: vi.fn(),
  getLexicon: vi.fn(),
  updateLexicon: vi.fn(),
  deleteLexicon: vi.fn(),
  listTerms: vi.fn(),
  updateRule: vi.fn(),
  deleteRule: vi.fn(),
  checkUpstream: vi.fn(),
  syncUpstream: vi.fn(),
}));

vi.mock('../services/lexiconApi', () => ({
  lexiconApi: lexiconApiMock,
  default: lexiconApiMock,
}));

import Lexicons from './Lexicons';

const LEXICON: LexiconSummary = {
  lexicon_key: 'custom:a',
  lexicon_type: 'domain',
  name: 'Lexicon A',
  description: 'A custom domain lexicon',
  exemptions: [],
  term_count: 12,
  is_active: true,
  is_builtin: false,
  source: 'custom',
  referenced_by: ['custom:rule-a'],
  content_hash: null,
};

const RULE: BanRuleSummary = {
  rule_key: 'custom:rule-a',
  name: 'Rule A',
  description: 'A custom ban rule',
  match_genres: ['fantasy'],
  ban_refs: [{ lexicon_key: 'custom:a', mode: 'hard_ban' }],
  allow_refs: [],
  is_active: true,
  is_builtin: false,
  source: 'custom',
  resolved_term_count: 7,
};

const UPSTREAM = {
  source_url: 'https://example.com/manifest.json',
  schema_version: '1.0',
  package_version: '1.0.0',
  generated_at: '2026-01-01T00:00:00Z',
  items: [
    {
      asset_type: 'lexicon',
      key: 'lexicon:demo',
      path: 'demo.json',
      local_version: '1.0',
      remote_version: '1.1',
      local_sha256: null,
      remote_sha256: 'remote-sha',
      status: 'update_available' as const,
      user_customized: false,
    },
  ],
  summary: { total: 1, up_to_date: 0, update_available: 1, new: 0 },
};

const renderPage = () =>
  render(
    <ThemeProvider>
      <Lexicons />
    </ThemeProvider>,
  );

describe('Lexicons page', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    lexiconApiMock.listLexicons.mockResolvedValue({ items: [LEXICON], total: 1 });
    lexiconApiMock.listRules.mockResolvedValue({ items: [RULE], total: 1 });
    lexiconApiMock.getLexicon.mockResolvedValue(LEXICON);
    lexiconApiMock.listTerms.mockResolvedValue({ items: [], total: 0, page: 1, page_size: 50, categories: [] });
    lexiconApiMock.updateLexicon.mockResolvedValue(LEXICON);
    lexiconApiMock.updateRule.mockResolvedValue(RULE);
    lexiconApiMock.deleteLexicon.mockResolvedValue({ deleted: true, lexicon_key: LEXICON.lexicon_key, stripped_rules: [] });
    lexiconApiMock.deleteRule.mockResolvedValue({ deleted: true, rule_key: RULE.rule_key });
    lexiconApiMock.checkUpstream.mockResolvedValue(UPSTREAM);
    lexiconApiMock.syncUpstream.mockResolvedValue({ source_url: UPSTREAM.source_url, updated: [], skipped: [], failed: [], cache_invalidated: false });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('loads lexicons and rules and renders both tabs with lexicon cards', async () => {
    renderPage();

    await waitFor(() => expect(lexiconApiMock.listLexicons).toHaveBeenCalledTimes(1));
    expect(lexiconApiMock.listRules).toHaveBeenCalledTimes(1);

    expect(await screen.findByText('Lexicon A')).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /题材词库/ })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /禁词规则/ })).toBeInTheDocument();
  });

  it('shows rule cards with resolved term count when switching to the rules tab', async () => {
    renderPage();
    await screen.findByText('Lexicon A');

    fireEvent.click(screen.getByRole('tab', { name: /禁词规则/ }));

    expect(await screen.findByText('Rule A')).toBeInTheDocument();
    expect(screen.getByText(/生效词条 7 条/)).toBeInTheDocument();
  });

  it('opens the lexicon detail drawer and debounces the term search', async () => {
    renderPage();
    await screen.findByText('Lexicon A');

    fireEvent.click(screen.getByRole('button', { name: /查看详情/ }));
    await waitFor(() => expect(lexiconApiMock.getLexicon).toHaveBeenCalledWith('custom:a'));

    const searchInput = await screen.findByPlaceholderText('搜索词条...');
    fireEvent.change(searchInput, { target: { value: 'hero' } });

    await waitFor(
      () => {
        expect(lexiconApiMock.listTerms).toHaveBeenCalledWith(
          'custom:a',
          expect.objectContaining({ q: 'hero', page_size: 50 }),
        );
      },
      { timeout: 3000 },
    );
  }, 15000);

  it('opens the upstream sync modal and renders diff asset rows', async () => {
    renderPage();
    await screen.findByText('Lexicon A');

    fireEvent.click(screen.getByRole('button', { name: /检查词库更新/ }));

    await waitFor(() => expect(lexiconApiMock.checkUpstream).toHaveBeenCalledTimes(1));
    expect(await screen.findByText('lexicon:demo')).toBeInTheDocument();
  }, 15000);
});
