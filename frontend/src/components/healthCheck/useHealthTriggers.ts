/**
 * 关键节点触发器数据源（零 LLM 接口 `/health-check/triggers`）。
 *
 * 为什么不是 Context：侧边栏角标、章节页、世界设定页、章节分析页都要用同一份数据，
 * 但它们分属不同路由树；用模块级「在途去重 + 60s 缓存」即可做到每个项目 60 秒内
 * 只发一次请求，且不改动 ProjectDetail 的渲染结构（炸点更小）。
 *
 * 免打扰：`localStorage` 键为 `healthCheckDismissed:<projectId>:<key>:<fingerprint>`，
 * 指纹由后端给（连续重写取最新任务 id、里程碑取章节区间号），同指纹不再弹出。
 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import { healthCheckApi } from '../../services/healthCheckApi';
import type { HealthTriggerItem, HealthTriggersResponse } from '../../services/healthCheckApi';

const CACHE_TTL_MS = 60_000;
const IMPORT_NOTICE_PREFIX = 'healthCheckImportNotice:';
const DISMISS_PREFIX = 'healthCheckDismissed:';
const LAST_CHECKED_PREFIX = 'healthCheckLastChecked:';

interface CacheEntry {
  at: number;
  data: HealthTriggersResponse;
}

const cache = new Map<string, CacheEntry>();
const inFlight = new Map<string, Promise<HealthTriggersResponse>>();

const PRIORITY: Record<HealthTriggerItem['key'], number> = {
  consecutive_rewrites: 1,
  post_import: 2,
  post_setup: 3,
  milestone_chapters: 4,
};

function safeGet(storage: 'local' | 'session', key: string): string | null {
  try {
    const target = storage === 'local' ? window.localStorage : window.sessionStorage;
    return target.getItem(key);
  } catch {
    return null;
  }
}

function safeSet(storage: 'local' | 'session', key: string, value: string): void {
  try {
    const target = storage === 'local' ? window.localStorage : window.sessionStorage;
    target.setItem(key, value);
  } catch {
    /* 隐私模式下写入失败可忽略：只是免打扰不生效 */
  }
}

function safeRemove(storage: 'local' | 'session', key: string): void {
  try {
    const target = storage === 'local' ? window.localStorage : window.sessionStorage;
    target.removeItem(key);
  } catch {
    /* 同上 */
  }
}

/** BookImport 三处跳转前写入的一次性标志（零时间戳猜测）。 */
export function markImportedProject(projectId: string): void {
  safeSet('session', `${IMPORT_NOTICE_PREFIX}${projectId}`, '1');
}

/** 完成一次快速体检后记录已体检章数，供里程碑免打扰使用。 */
export function markHealthChecked(projectId: string, writtenChapters: number): void {
  safeSet('local', `${LAST_CHECKED_PREFIX}${projectId}`, String(writtenChapters));
}

export function invalidateHealthTriggers(projectId?: string): void {
  if (projectId) {
    cache.delete(projectId);
    inFlight.delete(projectId);
    return;
  }
  cache.clear();
  inFlight.clear();
}

async function fetchTriggers(projectId: string, force: boolean): Promise<HealthTriggersResponse> {
  const cached = cache.get(projectId);
  if (!force && cached && Date.now() - cached.at < CACHE_TTL_MS) {
    return cached.data;
  }
  const pending = inFlight.get(projectId);
  if (!force && pending) return pending;
  const request = healthCheckApi
    .triggers(projectId)
    .then((data) => {
      cache.set(projectId, { at: Date.now(), data });
      return data;
    })
    .finally(() => {
      inFlight.delete(projectId);
    });
  inFlight.set(projectId, request);
  return request;
}

function readImportNotice(projectId: string): HealthTriggerItem | null {
  if (safeGet('session', `${IMPORT_NOTICE_PREFIX}${projectId}`) !== '1') return null;
  return {
    key: 'post_import',
    priority: PRIORITY.post_import,
    fingerprint: 'import',
    params: {},
  };
}

function isDismissed(projectId: string, trigger: HealthTriggerItem): boolean {
  return (
    safeGet('local', `${DISMISS_PREFIX}${projectId}:${trigger.key}:${trigger.fingerprint}`) === '1'
  );
}

function readLastChecked(projectId: string): number {
  const raw = safeGet('local', `${LAST_CHECKED_PREFIX}${projectId}`);
  const parsed = raw === null ? 0 : Number.parseInt(raw, 10);
  return Number.isFinite(parsed) ? parsed : 0;
}

function shouldShowMilestone(projectId: string, trigger: HealthTriggerItem): boolean {
  const written = Number(trigger.params.written ?? 0);
  const lastChecked = readLastChecked(projectId);
  if (!written) return true;
  return written - lastChecked >= Number(trigger.params.step ?? 5);
}

export interface UseHealthTriggersResult {
  /** 当前应展示的最高优先级触发器（daily-limit 内最多一条）。 */
  trigger: HealthTriggerItem | null;
  loading: boolean;
  refresh: (force?: boolean) => Promise<void>;
  dismiss: (trigger: HealthTriggerItem) => void;
}

export function useHealthTriggers(
  projectId: string | undefined,
  options: { enabled?: boolean } = {},
): UseHealthTriggersResult {
  const enabled = options.enabled !== false && Boolean(projectId);
  const [triggers, setTriggers] = useState<HealthTriggerItem[]>(() =>
    projectId ? [readImportNotice(projectId)].filter(Boolean) as HealthTriggerItem[] : [],
  );
  const [loading, setLoading] = useState(false);
  const [dismissedVersion, setDismissedVersion] = useState(0);
  const [refreshVersion, setRefreshVersion] = useState(0);

  const refresh = useCallback((force = false) => {
    if (force) {
      if (projectId) invalidateHealthTriggers(projectId);
    }
    setRefreshVersion((value) => value + 1);
    return Promise.resolve();
  }, [projectId]);

  // 项目切换/卸载时的过期响应守卫：A→B 快速切换不能让 A 的在途结果覆盖 B。
  useEffect(() => {
    if (!enabled || !projectId) return;
    let cancelled = false;
    setLoading(true);
    fetchTriggers(projectId, refreshVersion > 0)
      .then((data) => {
        if (cancelled) return;
        const merged = [readImportNotice(projectId), ...data.triggers].filter(
          Boolean,
        ) as HealthTriggerItem[];
        setTriggers(merged);
      })
      .catch(() => {
        // 触发器是锦上添花：接口失败静默不展示，绝不阻塞页面
        if (!cancelled) setTriggers([]);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [enabled, projectId, refreshVersion]);

  const trigger = useMemo(() => {
    if (!projectId) return null;
    return (
      [...triggers]
        .filter((item) => !isDismissed(projectId, item))
        .filter((item) => (item.key === 'milestone_chapters' ? shouldShowMilestone(projectId, item) : true))
        .sort((a, b) => PRIORITY[a.key] - PRIORITY[b.key])[0] ?? null
    );
    // dismissedVersion 让 dismiss() 后重新计算
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId, triggers, dismissedVersion]);

  const dismiss = useCallback(
    (target: HealthTriggerItem) => {
      if (!projectId) return;
      safeSet('local', `${DISMISS_PREFIX}${projectId}:${target.key}:${target.fingerprint}`, '1');
      if (target.key === 'post_import') {
        safeRemove('session', `${IMPORT_NOTICE_PREFIX}${projectId}`);
      }
      if (target.key === 'milestone_chapters') {
        markHealthChecked(projectId, Number(target.params.written ?? 0));
      }
      setDismissedVersion((value) => value + 1);
    },
    [projectId],
  );

  return { trigger, loading, refresh, dismiss };
}

export const HEALTH_CHECK_TRIGGER_PRIORITY = PRIORITY;
