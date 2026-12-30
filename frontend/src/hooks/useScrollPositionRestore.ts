import { useEffect, useRef } from 'react';
import {
  readSessionJson,
  removeSessionKey,
  writeSessionJson,
} from '../utils/viewPositionStorage';

export interface UseScrollPositionRestoreOptions {
  storageKey: string | null;
  signature: string;
  ready: boolean;
  resolveElement: () => HTMLElement | null;
}

interface SavedScrollEntry {
  sig: string;
  top: number;
}

const THROTTLE_MS = 150;
const COMPENSATION_WINDOW_MS = 500;
const RESOLVE_RETRY_INTERVAL_MS = 16;

function scrollToInstant(el: HTMLElement, top: number): void {
  if (typeof el.scrollTo === 'function') {
    try {
      el.scrollTo({ top, behavior: 'instant' as ScrollBehavior });
      return;
    } catch {
      // 降级到直接赋值 scrollTop
    }
  }
  el.scrollTop = top;
}

export function useScrollPositionRestore({
  storageKey,
  signature,
  ready,
  resolveElement,
}: UseScrollPositionRestoreOptions): void {
  const resolveElementRef = useRef(resolveElement);
  resolveElementRef.current = resolveElement;

  const settledRef = useRef(false);
  const activeSignatureRef = useRef<string | null>(null);
  const pendingResetToTopRef = useRef(false);
  const latestTopRef = useRef(0);
  const hasUserScrolledRef = useRef(false);
  const lastReadyRef = useRef(false);

  const flushKey = (key: string | null, sig: string | null) => {
    if (
      !key ||
      !sig ||
      !settledRef.current ||
      !hasUserScrolledRef.current ||
      !lastReadyRef.current
    ) {
      return;
    }
    const top = Math.max(0, Math.round(latestTopRef.current));
    if (top > 0) {
      writeSessionJson(key, { sig, top } satisfies SavedScrollEntry);
    } else {
      removeSessionKey(key);
    }
  };

  useEffect(() => {
    settledRef.current = false;
    activeSignatureRef.current = null;
    pendingResetToTopRef.current = false;
    latestTopRef.current = 0;
    hasUserScrolledRef.current = false;
    lastReadyRef.current = false;

    return () => {
      flushKey(storageKey, activeSignatureRef.current);
      settledRef.current = false;
      activeSignatureRef.current = null;
      pendingResetToTopRef.current = false;
      latestTopRef.current = 0;
      hasUserScrolledRef.current = false;
      lastReadyRef.current = false;
    };
  }, [storageKey]);

  useEffect(() => {
    if (!storageKey) {
      return;
    }

    if (!ready) {
      // 首次 ready 锁定基线前忽略一切 signature 变化；锁定后即便仍在恢复/补偿窗口内也立即进入重置归零态。
      if (activeSignatureRef.current !== null && signature !== activeSignatureRef.current) {
        settledRef.current = true;
        activeSignatureRef.current = signature;
        latestTopRef.current = 0;
        hasUserScrolledRef.current = false;
        removeSessionKey(storageKey);
        pendingResetToTopRef.current = true;
      }
      lastReadyRef.current = false;
      return;
    }

    lastReadyRef.current = true;

    let disposed = false;
    let raf1: number | null = null;
    let raf2: number | null = null;
    let resolveTimer: number | null = null;
    let throttleTimer: number | null = null;
    let compensationTimer: number | null = null;
    let resizeObserver: ResizeObserver | null = null;
    let attachedEl: HTMLElement | null = null;
    let detachInteraction: (() => void) | null = null;
    let listenersAttached = false;

    const clearThrottleTimer = () => {
      if (throttleTimer !== null) {
        window.clearTimeout(throttleTimer);
        throttleTimer = null;
      }
    };

    const clearResolveTimer = () => {
      if (resolveTimer !== null) {
        window.clearTimeout(resolveTimer);
        resolveTimer = null;
      }
    };

    const flush = () => {
      clearThrottleTimer();
      if (attachedEl && settledRef.current && lastReadyRef.current && attachedEl.scrollTop > 0) {
        latestTopRef.current = attachedEl.scrollTop;
        hasUserScrolledRef.current = true;
      }
      flushKey(storageKey, activeSignatureRef.current);
    };

    const onScroll = () => {
      if (!attachedEl || disposed || !settledRef.current) {
        return;
      }
      latestTopRef.current = attachedEl.scrollTop;
      hasUserScrolledRef.current = true;
      if (throttleTimer === null) {
        throttleTimer = window.setTimeout(() => {
          throttleTimer = null;
          flushKey(storageKey, activeSignatureRef.current);
        }, THROTTLE_MS);
      }
    };

    const attachScrollListeners = (el: HTMLElement | null) => {
      if (!el || disposed || listenersAttached) {
        return;
      }
      listenersAttached = true;
      attachedEl = el;
      el.addEventListener('scroll', onScroll, { passive: true });
      window.addEventListener('pagehide', flush);
    };

    const stopCompensation = () => {
      if (compensationTimer !== null) {
        window.clearTimeout(compensationTimer);
        compensationTimer = null;
      }
      if (resizeObserver) {
        resizeObserver.disconnect();
        resizeObserver = null;
      }
      if (detachInteraction) {
        detachInteraction();
        detachInteraction = null;
      }
    };

    // 若已锁定初始基线但 signature 发生变更（无论是否已完成阶段 1 补偿），一律立即归零并清理旧档。
    if (activeSignatureRef.current !== null && signature !== activeSignatureRef.current) {
      settledRef.current = true;
      activeSignatureRef.current = signature;
      latestTopRef.current = 0;
      hasUserScrolledRef.current = false;
      removeSessionKey(storageKey);
      pendingResetToTopRef.current = true;
    }

    if (!settledRef.current) {
      activeSignatureRef.current = signature;
      const saved = readSessionJson<SavedScrollEntry>(storageKey);
      const hasValidSaved =
        Boolean(saved) &&
        saved?.sig === signature &&
        typeof saved.top === 'number' &&
        Number.isFinite(saved.top) &&
        saved.top > 0;

      const applyInitialRestore = (el: HTMLElement) => {
        if (disposed) {
          return;
        }
        if (!hasValidSaved || !saved) {
          settledRef.current = true;
          attachScrollListeners(el);
          return;
        }

        scrollToInstant(el, saved.top);
        const maxScroll = Math.max(0, el.scrollHeight - el.clientHeight);
        if (saved.top <= maxScroll) {
          settledRef.current = true;
          latestTopRef.current = el.scrollTop;
          attachScrollListeners(el);
          return;
        }

        const finishCompensation = () => {
          if (disposed) {
            return;
          }
          stopCompensation();
          settledRef.current = true;
          latestTopRef.current = el.scrollTop;
          attachScrollListeners(el);
        };

        const tryApplySavedTop = () => {
          if (disposed || settledRef.current) {
            return;
          }
          scrollToInstant(el, saved.top);
          const currentMax = Math.max(0, el.scrollHeight - el.clientHeight);
          if (saved.top <= currentMax) {
            finishCompensation();
          }
        };

        const onUserInteract = () => {
          finishCompensation();
        };

        const elEvents = ['wheel', 'pointerdown', 'touchstart'] as const;
        for (const eventName of elEvents) {
          el.addEventListener(eventName, onUserInteract, { passive: true, once: true });
        }
        window.addEventListener('keydown', onUserInteract, { passive: true, once: true });
        detachInteraction = () => {
          for (const eventName of elEvents) {
            el.removeEventListener(eventName, onUserInteract);
          }
          window.removeEventListener('keydown', onUserInteract);
        };

        if (typeof ResizeObserver !== 'undefined') {
          resizeObserver = new ResizeObserver(() => {
            tryApplySavedTop();
          });
          resizeObserver.observe(el);
          if (el.firstElementChild) {
            resizeObserver.observe(el.firstElementChild);
          }
        }

        compensationTimer = window.setTimeout(() => {
          finishCompensation();
        }, COMPENSATION_WINDOW_MS);
      };

      const startTime = Date.now();
      const attemptResolve = () => {
        if (disposed) {
          return;
        }
        const el = resolveElementRef.current();
        if (el) {
          applyInitialRestore(el);
          return;
        }
        if (Date.now() - startTime >= COMPENSATION_WINDOW_MS) {
          settledRef.current = true;
          return;
        }
        resolveTimer = window.setTimeout(attemptResolve, RESOLVE_RETRY_INTERVAL_MS);
      };

      raf1 = window.requestAnimationFrame(() => {
        if (disposed) {
          return;
        }
        raf2 = window.requestAnimationFrame(() => {
          attemptResolve();
        });
      });
    } else if (pendingResetToTopRef.current) {
      raf1 = window.requestAnimationFrame(() => {
        if (disposed) {
          return;
        }
        const el = resolveElementRef.current();
        if (el) {
          scrollToInstant(el, 0);
        }
        pendingResetToTopRef.current = false;
        attachScrollListeners(el);
      });
    } else {
      attachScrollListeners(resolveElementRef.current());
    }

    return () => {
      disposed = true;
      if (raf1 !== null) {
        window.cancelAnimationFrame(raf1);
      }
      if (raf2 !== null) {
        window.cancelAnimationFrame(raf2);
      }
      clearResolveTimer();
      stopCompensation();
      flush();
      if (attachedEl) {
        attachedEl.removeEventListener('scroll', onScroll);
      }
      window.removeEventListener('pagehide', flush);
    };
  }, [storageKey, signature, ready]);
}
