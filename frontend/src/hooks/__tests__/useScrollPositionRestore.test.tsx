import { useRef } from 'react';
import { act, cleanup, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useScrollPositionRestore } from '../useScrollPositionRestore';
import { readSessionJson, writeSessionJson } from '../../utils/viewPositionStorage';

function setScrollMetrics(el: HTMLElement, { scrollHeight, clientHeight, scrollTop = 0 }: {
  scrollHeight: number;
  clientHeight: number;
  scrollTop?: number;
}) {
  Object.defineProperty(el, 'scrollHeight', { value: scrollHeight, configurable: true });
  Object.defineProperty(el, 'clientHeight', { value: clientHeight, configurable: true });
  let currentTop = scrollTop;
  Object.defineProperty(el, 'scrollTop', {
    get: () => currentTop,
    set: (v: number) => {
      currentTop = v;
    },
    configurable: true,
  });
  el.scrollTo = vi.fn((options?: ScrollToOptions | number, y?: number) => {
    if (typeof options === 'object' && options !== null && typeof options.top === 'number') {
      currentTop = options.top;
    } else if (typeof y === 'number') {
      currentTop = y;
    }
  }) as unknown as typeof el.scrollTo;
}

function ScrollProbe({
  storageKey,
  signature,
  ready,
  resolveOverride,
  onElementReady,
}: {
  storageKey: string | null;
  signature: string;
  ready: boolean;
  resolveOverride?: () => HTMLElement | null;
  onElementReady?: (el: HTMLDivElement) => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useScrollPositionRestore({
    storageKey,
    signature,
    ready,
    resolveElement: resolveOverride ?? (() => ref.current),
  });
  return (
    <div
      data-testid="scroller"
      ref={(node) => {
        (ref as React.MutableRefObject<HTMLDivElement | null>).current = node;
        if (node) {
          onElementReady?.(node);
        }
      }}
    >
      <div />
    </div>
  );
}

describe('useScrollPositionRestore', () => {
  let rafCallbacks: FrameRequestCallback[] = [];
  let nextRafId = 1;
  const originalRaf = window.requestAnimationFrame;
  const originalCancelRaf = window.cancelAnimationFrame;

  const flushRafs = () => {
    const queue = rafCallbacks;
    rafCallbacks = [];
    queue.forEach((cb) => cb(performance.now()));
  };

  beforeEach(() => {
    vi.useFakeTimers();
    window.sessionStorage.clear();
    rafCallbacks = [];
    nextRafId = 1;
    window.requestAnimationFrame = vi.fn((cb: FrameRequestCallback) => {
      rafCallbacks.push(cb);
      return nextRafId++;
    });
    window.cancelAnimationFrame = vi.fn();
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    window.requestAnimationFrame = originalRaf;
    window.cancelAnimationFrame = originalCancelRaf;
  });

  it('ignores signature changes before first ready and restores saved position once ready', () => {
    const key = 'aff:view:v1:p1:analysis:list-scroll';
    writeSessionJson(key, { sig: 'list:10', top: 320 });
    let scroller: HTMLDivElement | null = null;

    const { rerender } = render(
      <ScrollProbe
        storageKey={key}
        signature="list:0"
        ready={false}
        onElementReady={(el) => {
          if (!scroller) {
            scroller = el;
            setScrollMetrics(el, { scrollHeight: 1200, clientHeight: 400, scrollTop: 0 });
          }
        }}
      />,
    );

    expect(readSessionJson(key)).toEqual({ sig: 'list:10', top: 320 });

    rerender(<ScrollProbe storageKey={key} signature="list:10" ready={true} />);

    act(() => {
      flushRafs();
      flushRafs();
    });

    expect(scroller!.scrollTop).toBe(320);
  });

  it('does not overwrite saved scroll with 0 when ready turns false during skeleton collapse', () => {
    const key = 'aff:view:v1:p1:analysis:content-scroll';
    let scroller: HTMLDivElement | null = null;

    const { rerender } = render(
      <ScrollProbe
        storageKey={key}
        signature="c1"
        ready={true}
        onElementReady={(el) => {
          if (!scroller) {
            scroller = el;
            setScrollMetrics(el, { scrollHeight: 1200, clientHeight: 400, scrollTop: 0 });
          }
        }}
      />,
    );

    act(() => {
      flushRafs();
      flushRafs();
      scroller!.scrollTop = 260;
      scroller!.dispatchEvent(new Event('scroll'));
      vi.advanceTimersByTime(160);
    });
    expect(readSessionJson(key)).toEqual({ sig: 'c1', top: 260 });

    rerender(<ScrollProbe storageKey={key} signature="c1" ready={false} />);
    act(() => {
      scroller!.scrollTop = 0;
      scroller!.dispatchEvent(new Event('scroll'));
      window.dispatchEvent(new Event('pagehide'));
    });

    expect(readSessionJson(key)).toEqual({ sig: 'c1', top: 260 });
  });

  it('flushes on pagehide and unmount, and never writes previous scroll into new storageKey', () => {
    const key1 = 'aff:view:v1:p1:outline:scroll';
    const key2 = 'aff:view:v1:p2:outline:scroll';
    let scroller: HTMLDivElement | null = null;

    const { rerender, unmount } = render(
      <ScrollProbe
        storageKey={key1}
        signature="all|1|20"
        ready={true}
        onElementReady={(el) => {
          if (!scroller) {
            scroller = el;
            setScrollMetrics(el, { scrollHeight: 1500, clientHeight: 400, scrollTop: 0 });
          }
        }}
      />,
    );

    act(() => {
      flushRafs();
      flushRafs();
      scroller!.scrollTop = 410;
      scroller!.dispatchEvent(new Event('scroll'));
      window.dispatchEvent(new Event('pagehide'));
    });
    expect(readSessionJson(key1)).toEqual({ sig: 'all|1|20', top: 410 });

    // 切换 storageKey 前更新滚动，应 flush 到 key1 且不污染 key2
    act(() => {
      scroller!.scrollTop = 520;
      scroller!.dispatchEvent(new Event('scroll'));
    });
    rerender(<ScrollProbe storageKey={key2} signature="all|1|20" ready={true} />);
    expect(readSessionJson(key1)).toEqual({ sig: 'all|1|20', top: 520 });
    expect(readSessionJson(key2)).toBeNull();

    // 在 key2 上滚动后直接卸载（150ms 内），unmount 仍应 flush 到 key2
    act(() => {
      flushRafs();
      flushRafs();
      scroller!.scrollTop = 180;
      scroller!.dispatchEvent(new Event('scroll'));
    });
    unmount();
    expect(readSessionJson(key2)).toEqual({ sig: 'all|1|20', top: 180 });
  });

  it('aborts compensation on window keydown and does not pull scroll back', () => {
    const key = 'aff:view:v1:p1:foreshadows:scroll';
    writeSessionJson(key, { sig: 'all|1|20', top: 500 });
    let scroller: HTMLDivElement | null = null;
    let resizeCallback: ResizeObserverCallback | null = null;
    const disconnectSpy = vi.fn();

    const originalRO = globalThis.ResizeObserver;
    class MockResizeObserver {
      constructor(cb: ResizeObserverCallback) {
        resizeCallback = cb;
      }
      observe() {}
      disconnect = disconnectSpy;
      unobserve() {}
    }
    globalThis.ResizeObserver = MockResizeObserver as unknown as typeof ResizeObserver;

    try {
      render(
        <ScrollProbe
          storageKey={key}
          signature="all|1|20"
          ready={true}
          onElementReady={(el) => {
            if (!scroller) {
              scroller = el;
              setScrollMetrics(el, { scrollHeight: 500, clientHeight: 400, scrollTop: 0 });
            }
          }}
        />,
      );

      act(() => {
        flushRafs();
        flushRafs();
      });
      expect(resizeCallback).not.toBeNull();

      // 用户按键交互中止补偿
      act(() => {
        scroller!.scrollTop = 40;
        window.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown' }));
      });
      expect(disconnectSpy).toHaveBeenCalledTimes(1);

      act(() => {
        Object.defineProperty(scroller!, 'scrollHeight', { value: 1200, configurable: true });
        resizeCallback!([], {} as ResizeObserver);
      });
      expect(scroller!.scrollTop).toBe(40);
    } finally {
      globalThis.ResizeObserver = originalRO;
    }
  });

  it('resets to top and clears saved entry if signature changes during compensation window', () => {
    const key = 'aff:view:v1:p1:foreshadows:scroll';
    writeSessionJson(key, { sig: 'all|1|20', top: 500 });
    let scroller: HTMLDivElement | null = null;
    const disconnectSpy = vi.fn();

    const originalRO = globalThis.ResizeObserver;
    class MockResizeObserver {
      observe() {}
      disconnect = disconnectSpy;
      unobserve() {}
    }
    globalThis.ResizeObserver = MockResizeObserver as unknown as typeof ResizeObserver;

    try {
      const { rerender } = render(
        <ScrollProbe
          storageKey={key}
          signature="all|1|20"
          ready={true}
          onElementReady={(el) => {
            if (!scroller) {
              scroller = el;
              setScrollMetrics(el, { scrollHeight: 500, clientHeight: 400, scrollTop: 0 });
            }
          }}
        />,
      );

      act(() => {
        flushRafs();
        flushRafs();
      });
      expect(scroller!.scrollTop).toBe(500);

      // 补偿窗口内翻页，应中止补偿、清旧档并归零
      rerender(<ScrollProbe storageKey={key} signature="all|2|20" ready={true} />);
      act(() => {
        flushRafs();
      });
      expect(disconnectSpy).toHaveBeenCalledTimes(1);
      expect(readSessionJson(key)).toBeNull();
      expect(scroller!.scrollTop).toBe(0);
    } finally {
      globalThis.ResizeObserver = originalRO;
    }
  });

  it('retries resolving delayed container element before restoring scroll and attaching listener', () => {
    const key = 'aff:view:v1:p1:foreshadows:delayed-scroll';
    writeSessionJson(key, { sig: 'all|1|20', top: 240 });
    let targetEl: HTMLDivElement | null = null;
    let resolvedEl: HTMLDivElement | null = null;

    render(
      <ScrollProbe
        storageKey={key}
        signature="all|1|20"
        ready={true}
        resolveOverride={() => resolvedEl}
        onElementReady={(el) => {
          if (!targetEl) {
            targetEl = el;
            setScrollMetrics(el, { scrollHeight: 1200, clientHeight: 400, scrollTop: 0 });
          }
        }}
      />,
    );

    act(() => {
      flushRafs();
      flushRafs();
    });
    // 此时容器尚未挂载，scrollTop 仍是 0
    expect(targetEl!.scrollTop).toBe(0);

    // 模拟延迟挂载完成，定时器重试应成功解析并恢复
    act(() => {
      resolvedEl = targetEl;
      vi.advanceTimersByTime(32);
    });
    expect(targetEl!.scrollTop).toBe(240);

    // 且已成功绑定滚动监听
    act(() => {
      targetEl!.scrollTop = 360;
      targetEl!.dispatchEvent(new Event('scroll'));
      window.dispatchEvent(new Event('pagehide'));
    });
    expect(readSessionJson(key)).toEqual({ sig: 'all|1|20', top: 360 });
  });
});
