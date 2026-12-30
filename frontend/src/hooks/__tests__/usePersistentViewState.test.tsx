import { useEffect, useState } from 'react';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, useLocation, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import {
  enumParam,
  optionalEnumParam,
  positiveIntParam,
  stringParam,
  usePersistentViewState,
} from '../usePersistentViewState';
import {
  buildViewStorageKey,
  readSessionJson,
  writeSessionJson,
} from '../../utils/viewPositionStorage';

const ALLOWED_STATUS = ['pending', 'planted', 'resolved'] as const;
const ITEMS_SCHEMA = {
  page: positiveIntParam(1),
  pageSize: enumParam([10, 20, 50] as const, 20),
  vol: stringParam('all'),
  status: optionalEnumParam(ALLOWED_STATUS),
};

function Probe({
  scopeKey,
  onRenderValues,
  onRefs,
}: {
  scopeKey: string | null;
  onRenderValues?: (values: {
    page: number;
    pageSize: number;
    vol: string;
    status: (typeof ALLOWED_STATUS)[number] | undefined;
  }) => void;
  onRefs?: (refs: {
    patchState: (partial: Partial<typeof ITEMS_SCHEMA extends never ? never : {
      page: number;
      pageSize: 10 | 20 | 50;
      vol: string;
      status: (typeof ALLOWED_STATUS)[number] | undefined;
    }>) => void;
    deleteExternalParams: (keys: string[]) => void;
  }) => void;
}) {
  const location = useLocation();
  const navigate = useNavigate();
  const { values, patchState, deleteExternalParams } = usePersistentViewState(
    scopeKey,
    ITEMS_SCHEMA,
  );

  onRenderValues?.(values);
  onRefs?.({ patchState, deleteExternalParams });

  return (
    <div>
      <div data-testid="values">{JSON.stringify(values)}</div>
      <div data-testid="search">{location.search}</div>
      <button onClick={() => patchState({ page: 3, status: 'planted' })}>patch-page-3</button>
      <button onClick={() => patchState({ page: 1, pageSize: 20, vol: 'all', status: undefined })}>
        reset-defaults
      </button>
      <button onClick={() => navigate('/projects/p1/items?page=4&pageSize=50')}>nav-page-4</button>
      <button onClick={() => navigate('/projects/p1/items')}>push-bare</button>
      <button onClick={() => navigate(-1)}>go-back</button>
    </div>
  );
}

describe('usePersistentViewState', () => {
  beforeEach(() => {
    window.sessionStorage.clear();
  });

  afterEach(() => {
    cleanup();
  });

  it('parses valid URL params, falls back on invalid values, and omits defaults from URL', () => {
    render(
      <MemoryRouter initialEntries={['/projects/p1/items?page=0&pageSize=99&vol=v1&status=bogus']}>
        <Probe scopeKey="p1:items" />
      </MemoryRouter>,
    );

    expect(JSON.parse(screen.getByTestId('values').textContent || '{}')).toEqual({
      page: 1,
      pageSize: 20,
      vol: 'v1',
    });

    act(() => {
      screen.getByText('reset-defaults').click();
    });
    expect(screen.getByTestId('search').textContent).toBe('');
    expect(window.sessionStorage.getItem(buildViewStorageKey('p1:items', 'url'))).toBeNull();
  });

  it('restores stored entries on PUSH bare route and stays stable across renders', () => {
    const pagesDuringPush: number[] = [];

    function PushHost() {
      const navigate = useNavigate();
      const location = useLocation();
      return (
        <div>
          <button onClick={() => navigate('/projects/p1/items')}>go-items</button>
          {location.pathname === '/projects/p1/items' && (
            <Probe scopeKey="p1:items" onRenderValues={(v) => pagesDuringPush.push(v.page)} />
          )}
        </div>
      );
    }

    writeSessionJson(buildViewStorageKey('p1:items', 'url'), {
      page: '3',
      pageSize: '50',
      vol: 'v2',
    });

    render(
      <MemoryRouter initialEntries={['/projects/p1/other']}>
        <PushHost />
      </MemoryRouter>,
    );

    act(() => {
      screen.getByText('go-items').click();
    });

    expect(pagesDuringPush.length).toBeGreaterThan(0);
    expect(pagesDuringPush.every((p) => p === 3)).toBe(true);
    const search = screen.getByTestId('search').textContent || '';
    expect(search).toContain('page=3');
    expect(search).toContain('pageSize=50');
    expect(search).toContain('vol=v2');
  });

  it('respects bare URL on POP navigation and clears stored snapshot', () => {
    writeSessionJson(buildViewStorageKey('p1:items', 'url'), {
      page: '5',
      vol: 'v1',
    });

    render(
      <MemoryRouter initialEntries={['/projects/p1/items']}>
        <Probe scopeKey="p1:items" />
      </MemoryRouter>,
    );

    expect(JSON.parse(screen.getByTestId('values').textContent || '{}')).toEqual({
      page: 1,
      pageSize: 20,
      vol: 'all',
    });
    expect(screen.getByTestId('search').textContent).toBe('');
    expect(window.sessionStorage.getItem(buildViewStorageKey('p1:items', 'url'))).toBeNull();
  });

  it('merges deleteExternalParams with same-cycle PUSH restore in the same mount effect', () => {
    writeSessionJson(buildViewStorageKey('p1:chapters', 'url'), {
      page: '3',
      pageSize: '50',
    });

    const chaptersSchema = {
      page: positiveIntParam(1),
      pageSize: enumParam([10, 20, 50] as const, 20),
    };

    function DeepLinkHost() {
      const navigate = useNavigate();
      const location = useLocation();
      return (
        <div>
          <button
            onClick={() => navigate('/projects/p1/chapters?chapterId=c1&open=plan')}
          >
            open-deeplink
          </button>
          {location.pathname === '/projects/p1/chapters' && <DeepLinkConsumer />}
        </div>
      );
    }

    function DeepLinkConsumer() {
      const location = useLocation();
      const { values, deleteExternalParams } = usePersistentViewState(
        'p1:chapters',
        chaptersSchema,
      );

      useEffect(() => {
        deleteExternalParams(['chapterId', 'open']);
      }, [deleteExternalParams]);

      return (
        <div>
          <div data-testid="dl-values">{JSON.stringify(values)}</div>
          <div data-testid="dl-search">{location.search}</div>
        </div>
      );
    }

    render(
      <MemoryRouter initialEntries={['/projects/p1/other']}>
        <DeepLinkHost />
      </MemoryRouter>,
    );

    act(() => {
      screen.getByText('open-deeplink').click();
    });

    expect(JSON.parse(screen.getByTestId('dl-values').textContent || '{}')).toEqual({
      page: 3,
      pageSize: 50,
    });
    const search = screen.getByTestId('dl-search').textContent || '';
    expect(search).toContain('page=3');
    expect(search).toContain('pageSize=50');
    expect(search).not.toContain('chapterId=');
    expect(search).not.toContain('open=');
  });

  it('keeps patchState and deleteExternalParams references stable across URL changes', () => {
    const patchRefs: Array<unknown> = [];
    const deleteRefs: Array<unknown> = [];

    render(
      <MemoryRouter initialEntries={['/projects/p1/items']}>
        <Probe
          scopeKey="p1:items"
          onRefs={({ patchState, deleteExternalParams }) => {
            patchRefs.push(patchState);
            deleteRefs.push(deleteExternalParams);
          }}
        />
      </MemoryRouter>,
    );

    act(() => {
      screen.getByText('patch-page-3').click();
    });
    expect(screen.getByTestId('search').textContent).toContain('page=3');

    act(() => {
      screen.getByText('nav-page-4').click();
    });
    expect(screen.getByTestId('search').textContent).toContain('page=4');

    expect(patchRefs.length).toBeGreaterThanOrEqual(3);
    expect(new Set(patchRefs).size).toBe(1);
    expect(new Set(deleteRefs).size).toBe(1);
  });

  it('retains consecutive patchState updates without rollback under v7_startTransition', async () => {
    function TransitionConsumer() {
      const location = useLocation();
      const [tick, setTick] = useState(0);
      const { values, patchState } = usePersistentViewState('p1:items', ITEMS_SCHEMA);
      return (
        <div>
          <div data-testid="tr-values">{JSON.stringify(values)}</div>
          <div data-testid="tr-search">{location.search}</div>
          <div data-testid="tr-tick">{tick}</div>
          <button
            onClick={() => {
              patchState({ page: 3 });
              patchState({ status: 'planted' });
              setTick((n) => n + 1);
            }}
          >
            multi-patch
          </button>
        </div>
      );
    }

    render(
      <MemoryRouter
        future={{ v7_startTransition: true }}
        initialEntries={['/projects/p1/items']}
      >
        <TransitionConsumer />
      </MemoryRouter>,
    );

    act(() => {
      screen.getByText('multi-patch').click();
    });

    await waitFor(() => {
      expect(JSON.parse(screen.getByTestId('tr-values').textContent || '{}')).toEqual({
        page: 3,
        pageSize: 20,
        vol: 'all',
        status: 'planted',
      });
      const search = screen.getByTestId('tr-search').textContent || '';
      expect(search).toContain('page=3');
      expect(search).toContain('status=planted');
    });

    expect(readSessionJson(buildViewStorageKey('p1:items', 'url'))).toEqual({
      page: '3',
      status: 'planted',
    });
    expect(screen.getByTestId('tr-tick').textContent).toBe('1');
  });

  it('isolates snapshots between different project scopeKeys', () => {
    writeSessionJson(buildViewStorageKey('p1:items', 'url'), { page: '4' });
    writeSessionJson(buildViewStorageKey('p2:items', 'url'), { page: '2' });

    function SwitchHost() {
      const navigate = useNavigate();
      const location = useLocation();
      const activeScope = location.pathname.includes('/p2/') ? 'p2:items' : 'p1:items';
      return (
        <div>
          <button onClick={() => navigate('/projects/p1/items')}>to-p1</button>
          <button onClick={() => navigate('/projects/p2/items')}>to-p2</button>
          {location.pathname.endsWith('/items') && <Probe scopeKey={activeScope} />}
        </div>
      );
    }

    render(
      <MemoryRouter initialEntries={['/projects/p1/other']}>
        <SwitchHost />
      </MemoryRouter>,
    );

    act(() => {
      screen.getByText('to-p1').click();
    });
    expect(JSON.parse(screen.getByTestId('values').textContent || '{}').page).toBe(4);

    act(() => {
      screen.getByText('to-p2').click();
    });
    expect(JSON.parse(screen.getByTestId('values').textContent || '{}').page).toBe(2);
  });
});
