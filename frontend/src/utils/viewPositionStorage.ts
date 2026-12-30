const STORAGE_PREFIX = 'aff:view:v1';

export function buildViewStorageKey(scopeKey: string, bucket: string): string {
  return `${STORAGE_PREFIX}:${scopeKey}:${bucket}`;
}

export function readSessionJson<T>(key: string): T | null {
  if (typeof window === 'undefined') {
    return null;
  }
  try {
    const raw = window.sessionStorage.getItem(key);
    if (raw === null) {
      return null;
    }
    return JSON.parse(raw) as T;
  } catch {
    return null;
  }
}

export function writeSessionJson(key: string, value: unknown): void {
  if (typeof window === 'undefined') {
    return;
  }
  try {
    window.sessionStorage.setItem(key, JSON.stringify(value));
  } catch {
    // 隐私模式或配额超限时静默降级
  }
}

export function removeSessionKey(key: string): void {
  if (typeof window === 'undefined') {
    return;
  }
  try {
    window.sessionStorage.removeItem(key);
  } catch {
    // 隐私模式或存储不可用时静默降级
  }
}
