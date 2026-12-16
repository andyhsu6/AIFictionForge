import { App } from 'antd';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ThemeProvider } from '../../theme/ThemeProvider';
import i18n from '../../i18n';

const healthCheckApiMock = vi.hoisted(() => ({
  quick: vi.fn(),
  deep: vi.fn(),
  tunePlan: vi.fn(),
  tuneApply: vi.fn(),
  triggers: vi.fn(),
  cleanup: vi.fn(),
}));

vi.mock('../../services/healthCheckApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../services/healthCheckApi')>();
  return {
    ...actual,
    healthCheckApi: healthCheckApiMock,
  };
});

const apiMock = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn() }));
vi.mock('../../services/api', () => ({ default: apiMock }));

import WritingHealthCheck from '../WritingHealthCheck';
import { eventBus, EventNames } from '../../store/eventBus';

const stats = {
  written_chapters: 1,
  total_chapters: 1,
  analyzed_chapters: 1,
  ban_zone_used: 0,
  ban_zone_limit: 100,
  world_rules_chars: 0,
  world_rules_limit: 1000,
  active_overlays: 0,
  characters: 1,
  has_outline: false,
  has_default_style: false,
  genre: '',
};

const evidence = {
  chapters: [],
  more_chapters: 0,
  terms: [],
  more_terms: 0,
  chapter_id: 'c1',
  chapter_number: 1,
  names: [],
  more_names: 0,
  block_keys: ['characters'],
  pairs: [],
  inspector: { project_id: 'p1', chapter_id: 'c1', scene: 'chapter_generation' },
  ban_zone_lines: [],
  excess_chars: null,
  genre: null,
  missing_target: null,
  reason: null,
};

function LocationView() {
  const location = useLocation();
  return (
    <div data-testid="location">
      {location.pathname}
      {location.search}
    </div>
  );
}

describe('WritingHealthCheck', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    healthCheckApiMock.quick.mockReset();
    healthCheckApiMock.deep.mockReset();
    healthCheckApiMock.tunePlan.mockReset();
    healthCheckApiMock.cleanup.mockReset();
    apiMock.post.mockReset();
    apiMock.get.mockReset();
    healthCheckApiMock.quick.mockResolvedValue({
      overall_status: 'red',
      mode: 'normal',
      items: [
        {
          code: 'characters.ok',
          severity: 'green',
          params: { chapter_number: 1, matched: 1, total: 1 },
          source: 'quick',
          evidence,
        },
        {
          code: 'lexicon.genre_hits',
          severity: 'red',
          params: { total: 2, chapters: 1 },
          source: 'quick',
          evidence: { ...evidence, terms: [], block_keys: [] },
          action_code: 'actions.open_lexicon_config',
          action_path: 'lexicon-config',
        },
        {
          code: 'setup.outline_missing',
          severity: 'yellow',
          params: {},
          source: 'quick',
          evidence: { ...evidence, block_keys: [], missing_target: 'outline' },
          action_code: 'actions.open_outline',
          action_path: 'outline',
        },
        {
          code: 'prompt.duplicate_content',
          severity: 'info',
          params: {},
          source: 'quick',
          evidence,
          action_code: 'actions.open_prompt_inspector',
          action_path: '/prompt-templates?tab=inspector',
        },
      ],
      stats,
      notes: [],
    });
  });

  afterEach(() => {
    cleanup();
  });

  it('owns a full-height scroll container so long content is not clipped by the layout', async () => {
    render(
      <MemoryRouter initialEntries={['/project/p1/health-check']}>
        <App>
          <ThemeProvider>
            <Routes>
              <Route path="/project/:projectId/health-check" element={<WritingHealthCheck />} />
            </Routes>
          </ThemeProvider>
        </App>
      </MemoryRouter>,
    );

    const scroll = await screen.findByTestId('health-check-scroll');
    expect(scroll.style.height).toBe('100%');
    expect(scroll.style.overflowY).toBe('auto');
  });

  it('sorts by severity, folds info into technical details and excludes it from counts', async () => {
    const { container } = render(
      <MemoryRouter initialEntries={['/project/p1/health-check']}>
        <App>
          <ThemeProvider>
            <Routes>
              <Route path="/project/:projectId/health-check" element={<WritingHealthCheck />} />
              <Route path="*" element={<LocationView />} />
            </Routes>
          </ThemeProvider>
        </App>
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByText('1 项建议先修 · 1 项值得留意')).toBeInTheDocument();
    });
    expect(screen.getByText('另有 1 项技术详情')).toBeInTheDocument();
    // 折叠态不渲染 info 卡片。
    expect(screen.queryByText('有内容被重复塞进了提示词')).not.toBeInTheDocument();

    const text = container.textContent ?? '';
    expect(text.indexOf('发现 2 处题材违和词，涉及 1 章')).toBeLessThan(
      text.indexOf('还没有大纲'),
    );
    expect(text.indexOf('还没有大纲')).toBeLessThan(
      text.indexOf('第 1 章的出场人物都对得上'),
    );

    fireEvent.click(screen.getByText('技术详情 (1)'));
    expect(await screen.findByText('有内容被重复塞进了提示词')).toBeInTheDocument();

    fireEvent.click(screen.getByText('去透视台查看'));
    expect(await screen.findByTestId('location')).toHaveTextContent(
      /^\/prompt-templates\?tab=inspector$/,
    );
  });

  it('keeps non-technical info in the main list and folds only prompt info into technical details', async () => {
    healthCheckApiMock.quick.mockResolvedValue({
      overall_status: 'green',
      mode: 'normal',
      items: [
        {
          code: 'setup.style_is_preset',
          severity: 'info',
          params: {},
          source: 'quick',
          evidence: { ...evidence, block_keys: [], missing_target: 'custom_writing_style' },
          action_code: 'actions.open_writing_styles',
          action_path: 'writing-styles',
        },
        {
          code: 'prompt.duplicate_content',
          severity: 'info',
          params: {},
          source: 'quick',
          evidence,
          action_code: 'actions.open_prompt_inspector',
          action_path: '/prompt-templates?tab=inspector',
        },
        {
          code: 'characters.ok',
          severity: 'green',
          params: { chapter_number: 1, matched: 1, total: 1 },
          source: 'quick',
          evidence,
        },
      ],
      stats,
      notes: [],
    });

    const { container } = render(
      <MemoryRouter initialEntries={['/project/p1/health-check']}>
        <App>
          <ThemeProvider>
            <Routes>
              <Route path="/project/:projectId/health-check" element={<WritingHealthCheck />} />
              <Route path="*" element={<LocationView />} />
            </Routes>
          </ThemeProvider>
        </App>
      </MemoryRouter>,
    );

    const styleTitle = await screen.findByText('当前仍在使用系统通用预设文风');
    expect(styleTitle.closest('.ant-card')?.textContent ?? '').not.toContain('技术详情');
    expect(screen.getByText('状态良好')).toBeInTheDocument();
    expect(screen.getByText('另有 1 项技术详情')).toBeInTheDocument();

    const text = container.textContent ?? '';
    expect(text.indexOf('当前仍在使用系统通用预设文风')).toBeLessThan(
      text.indexOf('第 1 章的出场人物都对得上'),
    );
    // 技术折叠区收起时不渲染 prompt.* 条目。
    expect(text.indexOf('有内容被重复塞进了提示词')).toBe(-1);

    fireEvent.click(screen.getByText('技术详情 (1)'));
    expect(await screen.findByText('有内容被重复塞进了提示词')).toBeInTheDocument();
  });

  it('renders the analyzed chapters statistic card', async () => {
    render(
      <MemoryRouter initialEntries={['/project/p1/health-check']}>
        <App>
          <ThemeProvider>
            <Routes>
              <Route path="/project/:projectId/health-check" element={<WritingHealthCheck />} />
            </Routes>
          </ThemeProvider>
        </App>
      </MemoryRouter>,
    );

    expect(await screen.findByText('已分析章数')).toBeInTheDocument();
    expect(screen.getByText('1 / 1 章')).toBeInTheDocument();
  });

  it('renders coverage lagging and stale profile items in the main list', async () => {
    healthCheckApiMock.quick.mockResolvedValueOnce({
      overall_status: 'yellow',
      mode: 'normal',
      items: [
        {
          code: 'analysis.coverage_lagging',
          severity: 'yellow',
          params: { analyzed: 4, written: 8, missing: 4 },
          source: 'quick',
          evidence: {
            ...evidence,
            chapters: [
              { chapter_id: 'c8', chapter_number: 8, title: '占位章节8', hit_count: 0, char_count: 100, samples: [] },
              { chapter_id: 'c7', chapter_number: 7, title: '占位章节7', hit_count: 0, char_count: 100, samples: [] },
            ],
            more_chapters: 2,
          },
          action_code: 'actions.open_chapters_analysis',
          action_path: 'chapters',
        },
        {
          code: 'style.profile_stale',
          severity: 'info',
          params: { sampled_max_chapter: 5, max_written_chapter: 25, written_chapters: 25 },
          source: 'quick',
          evidence: { ...evidence, block_keys: [], missing_target: 'stale_style_profile' },
          action_code: 'actions.open_writing_styles',
          action_path: 'writing-styles',
        },
        {
          code: 'characters.ok',
          severity: 'green',
          params: { chapter_number: 1, matched: 1, total: 1 },
          source: 'quick',
          evidence,
        },
      ],
      stats,
      notes: [],
    });

    render(
      <MemoryRouter initialEntries={['/project/p1/health-check']}>
        <App>
          <ThemeProvider>
            <Routes>
              <Route path="/project/:projectId/health-check" element={<WritingHealthCheck />} />
            </Routes>
          </ThemeProvider>
        </App>
      </MemoryRouter>,
    );

    expect(
      await screen.findByText('剧情分析进度滞后：已分析 4 / 8 章'),
    ).toBeInTheDocument();
    expect(
      screen.getByText('仍有 4 章未做剧情分析，伏笔追踪和前文记忆召回会落后于最新正文'),
    ).toBeInTheDocument();
    expect(screen.getByText('文笔画像采样已落后于近期进度')).toBeInTheDocument();
    expect(
      screen.getByText(
        '当前画像只采样到第 5 章，目前已写到第 25 章（共 25 章），建议重抽以贴合近期写法',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/技术详情/)).not.toBeInTheDocument();

    cleanup();
    healthCheckApiMock.quick.mockResolvedValueOnce({
      overall_status: 'green',
      mode: 'normal',
      items: [
        {
          code: 'style.profile_stale',
          severity: 'info',
          params: { sampled_max_chapter: 5, max_written_chapter: 25, written_chapters: 25 },
          source: 'quick',
          evidence: { ...evidence, block_keys: [], missing_target: 'stale_style_profile' },
          action_code: 'actions.open_writing_styles',
          action_path: 'writing-styles',
        },
        {
          code: 'characters.ok',
          severity: 'green',
          params: { chapter_number: 1, matched: 1, total: 1 },
          source: 'quick',
          evidence,
        },
      ],
      stats,
      notes: [],
    });

    render(
      <MemoryRouter initialEntries={['/project/p1/health-check']}>
        <App>
          <ThemeProvider>
            <Routes>
              <Route path="/project/:projectId/health-check" element={<WritingHealthCheck />} />
            </Routes>
          </ThemeProvider>
        </App>
      </MemoryRouter>,
    );

    expect(await screen.findByText('状态良好')).toBeInTheDocument();
    expect(screen.getByText('文笔画像采样已落后于近期进度')).toBeInTheDocument();
  });

  it('passes deep item action paths through so each card links to its own scope page', async () => {
    healthCheckApiMock.deep.mockResolvedValue({
      items: [
        {
          code: 'deep.style_rule_conflict',
          severity: 'yellow',
          params: {},
          source: 'deep_ai',
          title: '两条规则要求相反',
          detail: '一条要求长句，另一条要求短句。',
          action_code: 'actions.open_writing_rules',
          action_path: '/prompt-templates?tab=overlays&projectId=p1',
        },
        {
          code: 'deep.other',
          severity: 'yellow',
          params: {},
          source: 'deep_ai',
          title: '两处要求都过于笼统',
          detail: '无法归入具体作用域。',
          action_code: null,
          action_path: null,
        },
      ],
      checked_scopes: ['style', 'overlays'],
      notes: [],
    });

    render(
      <MemoryRouter initialEntries={['/project/p1/health-check']}>
        <App>
          <ThemeProvider>
            <Routes>
              <Route path="/project/:projectId/health-check" element={<WritingHealthCheck />} />
              <Route path="*" element={<LocationView />} />
            </Routes>
          </ThemeProvider>
        </App>
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: /深度冲突体检/ }));

    const scopeLink = await screen.findByRole('button', { name: '去写作规范' });
    expect(screen.getAllByText('让 AI 帮我改')).toHaveLength(2);

    const noPathCard = screen
      .getByText('两处要求都过于笼统')
      .closest('.ant-card') as HTMLElement;
    expect(noPathCard.textContent ?? '').toContain('让 AI 帮我改');
    expect(within(noPathCard).queryByRole('button', { name: '去写作规范' })).toBeNull();

    fireEvent.click(scopeLink);
    expect(await screen.findByTestId('location')).toHaveTextContent(
      /^\/prompt-templates\?tab=overlays&projectId=p1$/,
    );
  }, 20000);

  it('shows a plain-language message when the deep check times out', async () => {
    healthCheckApiMock.deep.mockRejectedValue({
      code: 'ECONNABORTED',
      message: 'timeout of 300000ms exceeded',
    });

    render(
      <MemoryRouter initialEntries={['/project/p1/health-check']}>
        <App>
          <ThemeProvider>
            <Routes>
              <Route path="/project/:projectId/health-check" element={<WritingHealthCheck />} />
            </Routes>
          </ThemeProvider>
        </App>
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: /深度冲突体检/ }));

    const notice = await screen.findByText(
      '这次深度检查花的时间太长，连接断开了；建议先精简规则后再试',
    );
    expect(notice).toBeInTheDocument();
    const noticeText = notice.textContent ?? '';
    expect(noticeText).not.toMatch(/timeout|API|token/);
  }, 20000);

  it('shows a plain-language message when drafting tune changes times out', async () => {
    healthCheckApiMock.tunePlan.mockRejectedValue({ code: 'ECONNABORTED' });

    render(
      <MemoryRouter initialEntries={['/project/p1/health-check']}>
        <App>
          <ThemeProvider>
            <Routes>
              <Route path="/project/:projectId/health-check" element={<WritingHealthCheck />} />
            </Routes>
          </ThemeProvider>
        </App>
      </MemoryRouter>,
    );

    await screen.findByPlaceholderText(/例如：少用 AI 套话/);
    fireEvent.click(screen.getByText('少用 AI 套话'));
    await waitFor(() =>
      expect(
        (screen.getByPlaceholderText(/例如：少用 AI 套话/) as HTMLTextAreaElement).value,
      ).toBe('少用 AI 套话'),
    );
    fireEvent.click(screen.getByRole('button', { name: /生成修改方案/ }));
    await waitFor(() => {
      expect(healthCheckApiMock.tunePlan).toHaveBeenCalledTimes(1);
    });

    const notice = await screen.findByText(
      '这次生成修改方案花的时间太长，连接断开了；建议把意见拆短后再试',
    );
    expect(notice).toBeInTheDocument();
    expect(notice.textContent ?? '').not.toMatch(/timeout|API|token/);
  }, 20000);

  it('renders new zero-LLM cleanup detectors in plain language in the main list', async () => {
    healthCheckApiMock.quick.mockResolvedValue({
      overall_status: 'yellow',
      mode: 'normal',
      items: [
        {
          code: 'world.plot_log_detected',
          severity: 'yellow',
          params: { total: 2 },
          source: 'quick',
          evidence: {
            ...evidence,
            block_keys: [],
            chapter_id: null,
            chapter_number: null,
            inspector: null,
            world_fields: ['world_time_period', 'world_rules'],
          },
          action_code: 'actions.open_world_setting',
          action_path: 'world-setting',
          cleanup_action: null,
        },
        {
          code: 'relationships.symmetric_duplicates',
          severity: 'yellow',
          params: { pairs: 2, redundant: 3 },
          source: 'quick',
          evidence: {
            ...evidence,
            block_keys: [],
            chapter_id: null,
            chapter_number: null,
            inspector: null,
            names: ['占位甲', '占位乙'],
            more_names: 1,
          },
          action_code: 'actions.open_characters',
          action_path: 'characters',
          cleanup_action: 'dedup_symmetric_relationships',
        },
        {
          code: 'world_facts.bloated',
          severity: 'info',
          params: { total: 85, per_field_limit: 80, limit: 320, after_compact: 80 },
          source: 'quick',
          evidence: {
            ...evidence,
            block_keys: [],
            chapter_id: null,
            chapter_number: null,
            inspector: null,
            world_fields: ['world_rules'],
          },
          cleanup_action: 'compact_world_facts',
        },
      ],
      stats,
      notes: [],
    });

    const { container } = render(
      <MemoryRouter initialEntries={['/project/p1/health-check']}>
        <App>
          <ThemeProvider>
            <Routes>
              <Route path="/project/:projectId/health-check" element={<WritingHealthCheck />} />
            </Routes>
          </ThemeProvider>
        </App>
      </MemoryRouter>,
    );

    expect(
      await screen.findByText('部分世界观设定混入了单章剧情流水账（共 2 项）'),
    ).toBeInTheDocument();
    expect(
      screen.getByText('有 2 对人物存在重复的双向关系（多余 3 条）'),
    ).toBeInTheDocument();
    expect(
      screen.getByText('世界设定事实条目过多：当前 85 条（单项上限 80 条，总上限 320 条）'),
    ).toBeInTheDocument();
    expect(screen.getByText('时间背景')).toBeInTheDocument();
    expect(screen.getAllByText('世界规则')).toHaveLength(2);
    expect(
      screen.getByText('可一键去重并精简至 80 条，保持背景资料清爽'),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '一键合并重复关系' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '一键精简设定条目' })).toBeInTheDocument();
    expect(screen.queryByText(/技术详情/)).not.toBeInTheDocument();
    expect(container.textContent ?? '').not.toMatch(/prompt|overlay|token|lexicon|world_facts/i);
  });

  it('previews, confirms and executes relationship cleanup then refreshes quick check', async () => {
    healthCheckApiMock.quick.mockResolvedValue({
      overall_status: 'yellow',
      mode: 'normal',
      items: [
        {
          code: 'relationships.symmetric_duplicates',
          severity: 'yellow',
          params: { pairs: 2, redundant: 3 },
          source: 'quick',
          evidence: {
            ...evidence,
            block_keys: [],
            chapter_id: null,
            chapter_number: null,
            inspector: null,
            names: ['占位甲', '占位乙'],
          },
          action_code: 'actions.open_characters',
          action_path: 'characters',
          cleanup_action: 'dedup_symmetric_relationships',
        },
      ],
      stats,
      notes: [],
    });
    healthCheckApiMock.cleanup
      .mockResolvedValueOnce({
        action: 'dedup_symmetric_relationships',
        dry_run: true,
        changed: true,
        before_count: 3,
        after_count: 2,
        removed_count: 1,
        affected_resources: ['relationships'],
      })
      .mockResolvedValueOnce({
        action: 'dedup_symmetric_relationships',
        dry_run: false,
        changed: true,
        before_count: 3,
        after_count: 2,
        removed_count: 1,
        affected_resources: ['relationships'],
      });
    const emitSpy = vi.spyOn(eventBus, 'emit');

    render(
      <MemoryRouter initialEntries={['/project/p1/health-check']}>
        <App>
          <ThemeProvider>
            <Routes>
              <Route path="/project/:projectId/health-check" element={<WritingHealthCheck />} />
            </Routes>
          </ThemeProvider>
        </App>
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '一键合并重复关系' }));
    await waitFor(() => {
      expect(healthCheckApiMock.cleanup).toHaveBeenCalledWith(
        'p1',
        'dedup_symmetric_relationships',
        true,
      );
    });
    expect(
      await screen.findByText(
        '整理后将把重复的双向人物关系从 3 条合并为 2 条（清理 1 条冗余记录），不会删除你手动维护的关系。确认执行吗？',
      ),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '确认清理' }));
    await waitFor(() => {
      expect(healthCheckApiMock.cleanup).toHaveBeenCalledWith(
        'p1',
        'dedup_symmetric_relationships',
        false,
      );
    });
    await waitFor(() => {
      expect(emitSpy).toHaveBeenCalledWith(EventNames.AGENT_DATA_CHANGED, {
        projectId: 'p1',
        resources: ['relationships'],
      });
    });
    await waitFor(() => {
      expect(healthCheckApiMock.quick).toHaveBeenCalledTimes(2);
    });
    emitSpy.mockRestore();
  }, 20000);

  it('resets cleanup loading without executing or emitting when cancelled, unchanged or dry run fails', async () => {
    const quickPayload = {
      overall_status: 'yellow',
      mode: 'normal',
      items: [
        {
          code: 'relationships.symmetric_duplicates',
          severity: 'yellow',
          params: { pairs: 2, redundant: 3 },
          source: 'quick',
          evidence: {
            ...evidence,
            block_keys: [],
            chapter_id: null,
            chapter_number: null,
            inspector: null,
            names: ['占位甲', '占位乙'],
          },
          action_code: 'actions.open_characters',
          action_path: 'characters',
          cleanup_action: 'dedup_symmetric_relationships',
        },
      ],
      stats,
      notes: [],
    };
    const emitSpy = vi.spyOn(eventBus, 'emit');

    const renderPage = () =>
      render(
        <MemoryRouter initialEntries={['/project/p1/health-check']}>
          <App>
            <ThemeProvider>
              <Routes>
                <Route path="/project/:projectId/health-check" element={<WritingHealthCheck />} />
              </Routes>
            </ThemeProvider>
          </App>
        </MemoryRouter>,
      );

    const assertStopped = async () => {
      expect(healthCheckApiMock.cleanup).not.toHaveBeenCalledWith(
        'p1',
        'dedup_symmetric_relationships',
        false,
      );
      expect(emitSpy).not.toHaveBeenCalled();
      await waitFor(() => {
        expect(screen.getByRole('button', { name: '一键合并重复关系' }).className).not.toContain(
          'ant-btn-loading',
        );
      });
    };

    // 路径 1：取消确认弹窗
    healthCheckApiMock.quick.mockResolvedValue(quickPayload);
    healthCheckApiMock.cleanup.mockResolvedValueOnce({
      action: 'dedup_symmetric_relationships',
      dry_run: true,
      changed: true,
      before_count: 3,
      after_count: 2,
      removed_count: 1,
      affected_resources: ['relationships'],
    });
    emitSpy.mockClear();
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: '一键合并重复关系' }));
    await screen.findByText(
      '整理后将把重复的双向人物关系从 3 条合并为 2 条（清理 1 条冗余记录），不会删除你手动维护的关系。确认执行吗？',
    );
    fireEvent.click(screen.getByRole('button', { name: /取\s*消/ }));
    await assertStopped();
    cleanup();

    // 路径 2：干跑返回 removed_count === 0
    healthCheckApiMock.quick.mockReset();
    healthCheckApiMock.quick.mockResolvedValue(quickPayload);
    healthCheckApiMock.cleanup.mockReset();
    healthCheckApiMock.cleanup.mockResolvedValueOnce({
      action: 'dedup_symmetric_relationships',
      dry_run: true,
      changed: false,
      before_count: 0,
      after_count: 0,
      removed_count: 0,
      affected_resources: [],
    });
    emitSpy.mockClear();
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: '一键合并重复关系' }));
    expect(await screen.findByText('当前没有需要整理的多余记录')).toBeInTheDocument();
    await assertStopped();
    cleanup();

    // 路径 3：干跑请求失败
    healthCheckApiMock.quick.mockReset();
    healthCheckApiMock.quick.mockResolvedValue(quickPayload);
    healthCheckApiMock.cleanup.mockReset();
    healthCheckApiMock.cleanup.mockRejectedValueOnce(new Error('network error'));
    emitSpy.mockClear();
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: '一键合并重复关系' }));
    expect(await screen.findByText('请求失败，请稍后再试')).toBeInTheDocument();
    await assertStopped();
    cleanup();
    emitSpy.mockRestore();
  }, 20000);
});
