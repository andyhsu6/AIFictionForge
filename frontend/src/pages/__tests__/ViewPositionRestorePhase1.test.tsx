import { App } from 'antd';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import i18n from '../../i18n';
import { ThemeProvider } from '../../theme/ThemeProvider';
import { useStore } from '../../store';
import { buildViewStorageKey, writeSessionJson } from '../../utils/viewPositionStorage';
import type { Chapter, Outline as OutlineType, Project } from '../../types';

const apiMocks = vi.hoisted(() => ({
  defaultGet: vi.fn(),
  defaultPost: vi.fn(),
  getProject: vi.fn(),
  getChapters: vi.fn(),
  getCharacters: vi.fn(),
  getOutlines: vi.fn(),
  getVolumes: vi.fn(),
  getProjectForeshadows: vi.fn(),
  getForeshadowStats: vi.fn(),
  getWritingStyles: vi.fn(),
  getProjectTasks: vi.fn(),
  deleteVolume: vi.fn(),
  getChapterAnalysis: vi.fn(),
  getLexiconAudit: vi.fn(),
}));

vi.mock('../../services/api', async () => ({
  default: {
    get: apiMocks.defaultGet,
    post: apiMocks.defaultPost,
  },
  projectApi: {
    getProject: apiMocks.getProject,
  },
  chapterApi: {
    getChapters: apiMocks.getChapters,
    getChapter: vi.fn().mockResolvedValue({}),
    getChaptersByOutline: vi.fn().mockResolvedValue([]),
  },
  characterApi: {
    getCharacters: apiMocks.getCharacters,
  },
  outlineApi: {
    getOutlines: apiMocks.getOutlines,
    getOutlineChapters: vi.fn().mockResolvedValue([]),
  },
  volumeApi: {
    getVolumes: apiMocks.getVolumes,
    listVolumes: apiMocks.getVolumes,
    deleteVolume: apiMocks.deleteVolume,
    createVolume: vi.fn(),
    updateVolume: vi.fn(),
    reorderVolumes: vi.fn(),
  },
  foreshadowApi: {
    getProjectForeshadows: apiMocks.getProjectForeshadows,
    getForeshadowStats: apiMocks.getForeshadowStats,
  },
  writingStyleApi: {
    getProjectStyles: apiMocks.getWritingStyles,
    getStyles: apiMocks.getWritingStyles,
  },
  settingsApi: {
    probeModel: vi.fn(),
    getSettings: vi.fn().mockResolvedValue({}),
  },
  lexiconApi: {
    getChapterAudit: apiMocks.getLexiconAudit,
  },
}));

vi.mock('../../services/backgroundTaskService', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../services/backgroundTaskService')>();
  return {
    ...actual,
    getProjectTasks: apiMocks.getProjectTasks,
  };
});

vi.mock('../../components/ChapterAnalysis', () => ({
  default: () => <div data-testid="chapter-analysis-modal" />,
}));
vi.mock('../../components/ExpansionPlanEditor', () => ({
  default: ({ visible }: { visible: boolean }) =>
    visible ? <div data-testid="expansion-plan-editor" /> : null,
}));
vi.mock('../../components/lexicons/ChapterLexiconAuditCard', () => ({
  ChapterLexiconAuditCard: () => null,
}));
vi.mock('../../components/project-agent/ProjectAgentPanel', () => ({
  default: () => null,
}));
vi.mock('../../components/FloatingTaskPanel', () => ({
  default: () => null,
}));

import Outline from '../Outline';
import Chapters from '../Chapters';
import Foreshadows from '../Foreshadows';
import ChapterAnalysis from '../ChapterAnalysis';
import ProjectDetail from '../ProjectDetail';

const sampleProject: Project = {
  id: 'p1',
  title: 'Test Book',
  genre: 'fantasy',
  status: 'writing',
  outline_mode: 'one-to-one',
  world_time_period: '',
  world_location: '',
  world_atmosphere: '',
  world_rules: '',
  chapter_count: 15,
  current_words: 15000,
  target_words: 50000,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
};

function makeOutlines(count: number): OutlineType[] {
  return Array.from({ length: count }, (_, idx) => ({
    id: `o${idx + 1}`,
    project_id: 'p1',
    title: `Outline Item ${idx + 1}`,
    content: `Outline body ${idx + 1}`,
    order_index: idx + 1,
    volume_id: null,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
  }));
}

function makeChapters(count: number): Chapter[] {
  return Array.from({ length: count }, (_, idx) => ({
    id: `c${idx + 1}`,
    project_id: 'p1',
    outline_id: `o${idx + 1}`,
    chapter_number: idx + 1,
    title: `Chapter Item ${idx + 1}`,
    content: `Chapter body ${idx + 1}`,
    summary: '',
    status: 'completed',
    word_count: 1000,
    volume_id: null,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
  }));
}

function SearchSpy() {
  const location = useLocation();
  return <div data-testid="search-spy">{location.search}</div>;
}

function renderWithProviders(initialEntry: string, routePath: string, element: React.ReactNode) {
  return render(
    <ThemeProvider>
      <App>
        <MemoryRouter initialEntries={[initialEntry]}>
          <SearchSpy />
          <Routes>
            <Route path={routePath} element={element} />
          </Routes>
        </MemoryRouter>
      </App>
    </ThemeProvider>,
  );
}

describe('view position restore phase 1 regressions', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    window.sessionStorage.clear();
    vi.clearAllMocks();

    apiMocks.getProject.mockResolvedValue(sampleProject);
    apiMocks.getChapters.mockResolvedValue([]);
    apiMocks.getCharacters.mockResolvedValue([]);
    apiMocks.getOutlines.mockResolvedValue([]);
    apiMocks.getVolumes.mockResolvedValue([]);
    apiMocks.getWritingStyles.mockResolvedValue({ styles: [] });
    apiMocks.getProjectTasks.mockResolvedValue({ items: [] });
    apiMocks.getForeshadowStats.mockResolvedValue({
      total: 0,
      pending: 0,
      planted: 0,
      resolved: 0,
      partially_resolved: 0,
      abandoned: 0,
    });
    apiMocks.getProjectForeshadows.mockResolvedValue({ items: [], total: 0 });
    apiMocks.defaultGet.mockResolvedValue({ items: [] });
    apiMocks.getLexiconAudit.mockResolvedValue(null);

    useStore.setState({
      currentProject: sampleProject,
      outlines: [],
      chapters: [],
      volumes: [],
      characters: [],
      loading: false,
    });
  });

  afterEach(() => {
    cleanup();
  });

  it('Outline keeps ?page=2&pageSize=10 and falls back stale ?vol=missing when volumes are empty', async () => {
    const outlines = makeOutlines(15);
    apiMocks.getOutlines.mockResolvedValue(outlines);
    useStore.setState({
      currentProject: sampleProject,
      outlines,
      volumes: [],
    });

    renderWithProviders(
      '/project/p1/outline?page=2&pageSize=10&vol=missing',
      '/project/:projectId/outline',
      <Outline />,
    );

    await waitFor(() => {
      const search = screen.getByTestId('search-spy').textContent || '';
      expect(search).not.toContain('vol=missing');
    });
    // 失效 vol 回退会重置为 page=1；再直接验证合法 ?page=2&pageSize=10 不归 1
    cleanup();

    renderWithProviders(
      '/project/p1/outline?page=2&pageSize=10',
      '/project/:projectId/outline',
      <Outline />,
    );

    await waitFor(() => {
      expect(screen.getByText(/Outline Item 11/)).toBeTruthy();
    });
    expect(screen.queryByText(/Outline Item 1$/)).toBeNull();
    expect(screen.getByTestId('search-spy').textContent).toContain('page=2');
    expect(screen.getByTestId('search-spy').textContent).toContain('pageSize=10');
  }, 20000);

  it('Outline resets vol filter to all after deleting the last volume', async () => {
    const lastVolume = {
      id: 'v-last',
      project_id: 'p1',
      volume_number: 1,
      title: 'Only Volume',
      status: 'writing' as const,
      order_index: 1,
      outline_count: 1,
      chapter_count: 0,
      word_count: 0,
      start_chapter_number: 1,
      end_chapter_number: 1,
    };
    const outlines = [{ ...makeOutlines(1)[0], volume_id: 'v-last' }];
    apiMocks.getOutlines.mockResolvedValue(outlines);
    apiMocks.getVolumes
      .mockResolvedValueOnce([lastVolume])
      .mockResolvedValue([]);
    apiMocks.deleteVolume.mockResolvedValue({});
    useStore.setState({
      currentProject: sampleProject,
      outlines,
      volumes: [lastVolume],
    });

    renderWithProviders(
      '/project/p1/outline?vol=v-last',
      '/project/:projectId/outline',
      <Outline />,
    );

    await waitFor(() => {
      expect(screen.getByTestId('volume-header-delete')).toBeTruthy();
    });
    fireEvent.click(screen.getByTestId('volume-header-delete'));

    const confirmButtons = await screen.findAllByRole('button', { name: /删\s*除/ });
    fireEvent.click(confirmButtons[confirmButtons.length - 1]);

    await waitFor(() => {
      expect(apiMocks.deleteVolume).toHaveBeenCalledWith('p1', 'v-last');
      expect(screen.getByTestId('search-spy').textContent).not.toContain('vol=');
    });
  }, 20000);

  it('Chapters keeps ?page=2&pageSize=10 and merges deep link cleanup with PUSH restore', async () => {
    const chapters = makeChapters(15);
    apiMocks.getChapters.mockResolvedValue(chapters);
    useStore.setState({
      currentProject: sampleProject,
      chapters,
      volumes: [],
    });

    renderWithProviders(
      '/project/p1/chapters?page=2&pageSize=10',
      '/project/:projectId/chapters',
      <Chapters />,
    );

    await waitFor(() => {
      expect(screen.getByText(/Chapter Item 11/)).toBeTruthy();
    });
    expect(screen.getByTestId('search-spy').textContent).toContain('page=2');
    cleanup();

    // 模拟 PUSH 深链进入且 sessionStorage 已有 page=2&pageSize=10
    writeSessionJson(buildViewStorageKey('p1:chapters', 'url'), {
      page: '2',
      pageSize: '10',
    });

    function PushDeepLinkHost() {
      const navigate = useNavigate();
      return (
        <div>
          <button
            onClick={() => navigate('/project/p1/chapters?chapterId=c1&open=plan')}
          >
            go-deep-link
          </button>
          <SearchSpy />
          <Routes>
            <Route path="/project/:projectId/other" element={<div>other</div>} />
            <Route path="/project/:projectId/chapters" element={<Chapters />} />
          </Routes>
        </div>
      );
    }

    render(
      <ThemeProvider>
        <App>
          <MemoryRouter initialEntries={['/project/p1/other']}>
            <PushDeepLinkHost />
          </MemoryRouter>
        </App>
      </ThemeProvider>,
    );

    act(() => {
      fireEvent.click(screen.getByText('go-deep-link'));
    });

    await waitFor(() => {
      expect(screen.getByTestId('expansion-plan-editor')).toBeTruthy();
      const search = screen.getByTestId('search-spy').textContent || '';
      expect(search).toContain('page=2');
      expect(search).toContain('pageSize=10');
      expect(search).not.toContain('chapterId=');
      expect(search).not.toContain('open=');
    });
  }, 20000);

  it('Foreshadows preserves ?page=3&status=planted across async load and resets page on filter change', async () => {
    apiMocks.getProjectForeshadows.mockResolvedValue({
      items: [
        {
          id: 'f1',
          project_id: 'p1',
          title: 'Secret Key',
          description: 'desc',
          status: 'planted',
          category: 'item',
          source_type: 'manual',
          importance: 0.8,
          created_at: '2026-01-01T00:00:00Z',
          updated_at: '2026-01-01T00:00:00Z',
        },
      ],
      total: 60,
    });

    renderWithProviders(
      '/project/p1/foreshadows?page=3&status=planted',
      '/project/:projectId/foreshadows',
      <Foreshadows />,
    );

    await waitFor(() => {
      expect(apiMocks.getProjectForeshadows).toHaveBeenCalledWith(
        'p1',
        expect.objectContaining({ page: 3, limit: 20, status: 'planted' }),
      );
    });
    expect(screen.getByTestId('search-spy').textContent).toContain('page=3');
    expect(screen.getByTestId('search-spy').textContent).toContain('status=planted');

    // 修改筛选应重置到第 1 页
    const comboboxes = screen.getAllByRole('combobox');
    fireEvent.mouseDown(comboboxes[0]);
    const resolvedOption = await screen.findByText('已回收');
    fireEvent.click(resolvedOption);

    await waitFor(() => {
      expect(apiMocks.getProjectForeshadows).toHaveBeenLastCalledWith(
        'p1',
        expect.objectContaining({ page: 1, limit: 20, status: 'resolved' }),
      );
    });
    expect(screen.getByTestId('search-spy').textContent).not.toContain('page=');
    expect(screen.getByTestId('search-spy').textContent).toContain('status=resolved');
  }, 20000);

  it('Foreshadows avoids duplicate request on PUSH restore and corrects out-of-range page', async () => {
    writeSessionJson(buildViewStorageKey('p1:foreshadows', 'url'), {
      page: '3',
      status: 'planted',
    });
    apiMocks.getProjectForeshadows.mockImplementation(async (_projectId: string, params: { page: number }) => ({
      items: [],
      total: params.page === 3 ? 25 : 25,
    }));

    function PushHost() {
      const navigate = useNavigate();
      return (
        <div>
          <button onClick={() => navigate('/project/p1/foreshadows')}>go-foreshadows</button>
          <SearchSpy />
          <Routes>
            <Route path="/project/:projectId/other" element={<div>other</div>} />
            <Route path="/project/:projectId/foreshadows" element={<Foreshadows />} />
          </Routes>
        </div>
      );
    }

    render(
      <ThemeProvider>
        <App>
          <MemoryRouter initialEntries={['/project/p1/other']}>
            <PushHost />
          </MemoryRouter>
        </App>
      </ThemeProvider>,
    );

    act(() => {
      fireEvent.click(screen.getByText('go-foreshadows'));
    });

    await waitFor(() => {
      // total=25, pageSize=20 -> maxPage=2，应从第 3 页自动纠正到第 2 页
      expect(screen.getByTestId('search-spy').textContent).toContain('page=2');
      expect(screen.getByTestId('search-spy').textContent).toContain('status=planted');
    });

    const requestedPages = apiMocks.getProjectForeshadows.mock.calls.map(
      (call) => (call[1] as { page: number }).page,
    );
    expect(requestedPages[0]).toBe(3);
    expect(requestedPages).not.toContain(1);
    expect(requestedPages).toContain(2);
  }, 20000);

  it('ChapterAnalysis restores ?chapterId=c2 and falls back on invalid chapterId without 404 request', async () => {
    const chapterList = [
      { id: 'c1', chapter_number: 1, title: 'Ch 1', content: 'Content 1', word_count: 10 },
      { id: 'c2', chapter_number: 2, title: 'Ch 2', content: 'Content 2', word_count: 10 },
    ];
    apiMocks.defaultGet.mockImplementation(async (url: string) => {
      if (url === '/chapters/project/p1') {
        return { items: chapterList };
      }
      if (url === '/chapters/c1') {
        return chapterList[0];
      }
      if (url === '/chapters/c2') {
        return chapterList[1];
      }
      if (url.endsWith('/annotations')) {
        return { annotations: [], has_analysis: false };
      }
      if (url.endsWith('/navigation')) {
        return { previous: null, next: null };
      }
      return {};
    });

    renderWithProviders(
      '/project/p1/analysis?chapterId=c2',
      '/project/:projectId/analysis',
      <ChapterAnalysis />,
    );

    await waitFor(() => {
      expect(apiMocks.defaultGet).toHaveBeenCalledWith('/chapters/c2');
    });
    cleanup();
    apiMocks.defaultGet.mockClear();

    renderWithProviders(
      '/project/p1/analysis?chapterId=missing',
      '/project/:projectId/analysis',
      <ChapterAnalysis />,
    );

    await waitFor(() => {
      expect(apiMocks.defaultGet).toHaveBeenCalledWith('/chapters/c1');
      expect(screen.getByTestId('search-spy').textContent).not.toContain('chapterId=missing');
    });
    expect(apiMocks.defaultGet).not.toHaveBeenCalledWith('/chapters/missing');
  }, 20000);

  it('ChapterAnalysis reloads only content and never refetches chapter list when switching chapters', async () => {
    const chapterList = [
      { id: 'c1', chapter_number: 1, title: 'First Chapter', content: 'Body 1', word_count: 10 },
      { id: 'c2', chapter_number: 2, title: 'Second Chapter', content: 'Body 2', word_count: 10 },
    ];
    apiMocks.defaultGet.mockImplementation(async (url: string) => {
      if (url === '/chapters/project/p1') {
        return { items: chapterList };
      }
      if (url === '/chapters/c1') {
        return chapterList[0];
      }
      if (url === '/chapters/c2') {
        return chapterList[1];
      }
      if (url.endsWith('/annotations')) {
        return { annotations: [], has_analysis: false };
      }
      if (url.endsWith('/navigation')) {
        const isC1 = url.includes('/c1/');
        return {
          previous: isC1 ? null : { id: 'c1', chapter_number: 1, title: 'First Chapter' },
          next: isC1 ? { id: 'c2', chapter_number: 2, title: 'Second Chapter' } : null,
        };
      }
      return {};
    });

    renderWithProviders(
      '/project/p1/analysis',
      '/project/:projectId/analysis',
      <ChapterAnalysis />,
    );

    await waitFor(() => {
      expect(apiMocks.defaultGet).toHaveBeenCalledWith('/chapters/c1');
      expect(screen.getByText(/Second Chapter/)).toBeTruthy();
    });

    // 点击左侧第 2 章
    fireEvent.click(screen.getByText(/Second Chapter/));
    await waitFor(() => {
      expect(apiMocks.defaultGet).toHaveBeenCalledWith('/chapters/c2');
      expect(screen.getByTestId('search-spy').textContent).toContain('chapterId=c2');
    });

    // 点击上一章回到第 1 章
    fireEvent.click(screen.getByRole('button', { name: /上一章/ }));
    await waitFor(() => {
      expect(screen.getByTestId('search-spy').textContent).toContain('chapterId=c1');
    });

    // 点击下一章去第 2 章
    fireEvent.click(screen.getByRole('button', { name: /下一章/ }));
    await waitFor(() => {
      expect(screen.getByTestId('search-spy').textContent).toContain('chapterId=c2');
    });

    const listCalls = apiMocks.defaultGet.mock.calls.filter(
      (call) => call[0] === '/chapters/project/p1',
    );
    expect(listCalls).toHaveLength(1);
  }, 20000);

  it('ProjectDetail blocks Outlet render until project data finishes loading', async () => {
    let resolveVolumes: () => void = () => {};
    apiMocks.getVolumes.mockReturnValue(
      new Promise((resolve) => {
        resolveVolumes = () => resolve([]);
      }),
    );

    render(
      <ThemeProvider>
        <App>
          <MemoryRouter initialEntries={['/project/p2/outline']}>
            <Routes>
              <Route path="/project/:projectId" element={<ProjectDetail />}>
                <Route path="outline" element={<div data-testid="outlet-content">ready</div>} />
              </Route>
            </Routes>
          </MemoryRouter>
        </App>
      </ThemeProvider>,
    );

    // 即使 store 里残留了旧 currentProject，在 p2 数据未就绪前绝不能渲染 Outlet
    expect(screen.queryByTestId('outlet-content')).toBeNull();

    await act(async () => {
      resolveVolumes();
    });

    await waitFor(() => {
      expect(screen.getByTestId('outlet-content')).toBeTruthy();
    });
  }, 20000);
});
