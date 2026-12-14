import { App } from 'antd';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ThemeProvider } from '../../../theme/ThemeProvider';
import i18n from '../../../i18n';
import type { HealthCheckItem } from '../../../services/healthCheckApi';
import HealthCheckItemCard from '../HealthCheckItemCard';

const CJK = /[\u4e00-\u9fff]/;

function renderCard(item: HealthCheckItem, onClickAction?: () => void) {
  return render(
    <MemoryRouter>
      <App>
        <ThemeProvider>
          <HealthCheckItemCard
            item={item}
            projectId="p1"
            onClickAction={onClickAction}
          />
        </ThemeProvider>
      </App>
    </MemoryRouter>,
  );
}

const baseEvidence: HealthCheckItem['evidence'] = {
  chapters: [
    {
      chapter_id: 'c1',
      chapter_number: 3,
      title: 'Placeholder chapter',
      hit_count: 2,
      samples: ['Placeholder term'],
    },
  ],
  more_chapters: 4,
  terms: [
    {
      term: 'Placeholder term',
      count: 2,
      chapters: [{ chapter_id: 'c1', chapter_number: 3 }],
      more_chapters: 2,
    },
  ],
  more_terms: 1,
  chapter_id: 'c1',
  chapter_number: 3,
  names: [],
  more_names: 0,
  block_keys: ['unknown_block'],
  pairs: [['characters', 'outline']],
  inspector: null,
  ban_zone_lines: [],
  excess_chars: null,
  genre: null,
  missing_target: null,
  reason: null,
};

describe('HealthCheckItemCard', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('en');
  });

  afterEach(() => {
    cleanup();
  });

  it('renders chapters, terms, block names and never exposes raw block keys', () => {
    renderCard({
      code: 'lexicon.genre_hits',
      severity: 'red',
      params: { total: 2, chapters: 1 },
      source: 'quick',
      evidence: baseEvidence,
      action_code: 'actions.open_lexicon_config',
      action_path: 'lexicon-config',
    });

    expect(screen.getByText('Ch. 3 (2 hits)')).toBeInTheDocument();
    expect(screen.getByText('Placeholder term ×2')).toBeInTheDocument();
    expect(screen.getByText('4 more chapters')).toBeInTheDocument();
    expect(screen.getByText('1 more terms')).toBeInTheDocument();
    expect(screen.getByText('Characters')).toBeInTheDocument();
    expect(screen.getByText('Chapter outline')).toBeInTheDocument();
    expect(CJK.test(document.body.textContent ?? '')).toBe(false);
  });

  it('falls back to a readable label for unknown block keys', () => {
    renderCard({
      code: 'prompt.source_not_injected',
      severity: 'info',
      params: {},
      source: 'quick',
      evidence: {
        ...baseEvidence,
        chapters: [],
        terms: [],
        pairs: [],
        block_keys: ['unknown_block'],
      },
    });

    expect(screen.getByText('Unrecognised source')).toBeInTheDocument();
    expect(screen.queryByText('unknown_block')).not.toBeInTheDocument();
  });

  it('renders the setup locator instead of leaving an empty shell', () => {
    renderCard({
      code: 'setup.style_missing',
      severity: 'yellow',
      params: {},
      source: 'quick',
      evidence: { ...baseEvidence, chapters: [], terms: [], pairs: [], block_keys: [], missing_target: 'writing_style' },
      action_code: 'actions.open_writing_styles',
      action_path: 'writing-styles',
    });

    expect(screen.getByText('Missing: default style')).toBeInTheDocument();
  });

  it('renders ban-zone lines, excess chars and names', () => {
    renderCard({
      code: 'ban_zone.over_limit',
      severity: 'red',
      params: { used: 120, limit: 100 },
      source: 'quick',
      evidence: {
        ...baseEvidence,
        chapters: [],
        terms: [],
        pairs: [],
        block_keys: [],
        chapter_id: null,
        chapter_number: null,
        ban_zone_lines: ['Placeholder bound one', 'Placeholder bound two'],
        excess_chars: 20,
        names: ['Placeholder name'],
        more_names: 3,
      },
      action_code: 'actions.open_world_setting',
      action_path: 'world-setting',
    });

    expect(screen.getByText('· Placeholder bound one')).toBeInTheDocument();
    expect(screen.getByText('· Placeholder bound two')).toBeInTheDocument();
    expect(screen.getByText('20 chars over')).toBeInTheDocument();
    expect(screen.getByText('Placeholder name')).toBeInTheDocument();
    expect(screen.getByText('3 more names')).toBeInTheDocument();
  });

  it('renders translated world field labels for truncated world settings', async () => {
    renderCard({
      code: 'world_fields.truncated',
      severity: 'yellow',
      params: { total: 2, max_chars: 350, limit: 300 },
      source: 'quick',
      evidence: {
        ...baseEvidence,
        chapters: [],
        terms: [],
        pairs: [],
        block_keys: [],
        chapter_id: null,
        chapter_number: null,
        world_fields: ['world_time_period', 'world_atmosphere'],
        excess_chars: 50,
      },
      action_code: 'actions.open_world_setting',
      action_path: 'world-setting',
    });

    expect(screen.getByText('Time period')).toBeInTheDocument();
    expect(screen.getByText('Atmosphere')).toBeInTheDocument();
    expect(screen.queryByText('world_time_period')).not.toBeInTheDocument();
    expect(CJK.test(document.body.textContent ?? '')).toBe(false);
  });

  it('keeps the info action clickable', () => {
    const onClickAction = vi.fn();
    renderCard(
      {
        code: 'prompt.duplicate_content',
        severity: 'info',
        params: {},
        source: 'quick',
        evidence: baseEvidence,
        action_code: 'actions.open_prompt_inspector',
        action_path: '/prompt-templates?tab=inspector',
      },
      onClickAction,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Open the inspector' }));
    expect(onClickAction).toHaveBeenCalledTimes(1);
  });

  it('renders oversized chapter char counts instead of hit counts', async () => {
    const oversized = {
      code: 'chapters.oversized',
      severity: 'yellow',
      params: { total: 1, max_chars: 85406, threshold: 50000 },
      source: 'quick',
      evidence: {
        ...baseEvidence,
        chapters: [
          {
            chapter_id: 'c9',
            chapter_number: 9,
            title: 'Placeholder chapter',
            hit_count: 0,
            char_count: 85406,
            samples: [],
          },
        ],
        more_chapters: 0,
        terms: [],
        pairs: [],
        block_keys: [],
        chapter_id: null,
        chapter_number: null,
      },
      action_code: 'actions.open_oversized_chapters',
      action_path: 'chapters?chapterId=c9',
    } as HealthCheckItem;

    renderCard(oversized, vi.fn());

    expect(screen.getByText('Ch. 9 (85406 chars)')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'View chapters' })).toBeInTheDocument();
    expect(screen.queryByText('Add the cast')).not.toBeInTheDocument();
    expect(screen.queryByText(/hits/)).not.toBeInTheDocument();
    expect(CJK.test(document.body.textContent ?? '')).toBe(false);
    cleanup();

    await i18n.changeLanguage('zh');
    renderCard(oversized, vi.fn());

    expect(screen.getByText('第 9 章（85406 字）')).toBeInTheDocument();
    expect(screen.queryByText(/处/)).not.toBeInTheDocument();
  });
});
