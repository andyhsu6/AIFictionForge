import { useCallback, useEffect, useRef } from 'react';
import { useNavigationType, useSearchParams } from 'react-router-dom';
import {
  buildViewStorageKey,
  readSessionJson,
  removeSessionKey,
  writeSessionJson,
} from '../utils/viewPositionStorage';

export interface ParamCodec<T> {
  defaultValue: T;
  parse: (raw: string | null) => T;
  serialize: (value: T) => string | null;
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
export type ViewStateSchema = Record<string, ParamCodec<any>>;

export type ViewStateValues<TSchema extends ViewStateSchema> = {
  [K in keyof TSchema]: TSchema[K] extends ParamCodec<infer TValue> ? TValue : never;
};

export function positiveIntParam(defaultValue: number): ParamCodec<number> {
  return {
    defaultValue,
    parse: (raw) => {
      if (!raw || !/^\d+$/.test(raw)) {
        return defaultValue;
      }
      const parsed = Number.parseInt(raw, 10);
      return Number.isSafeInteger(parsed) && parsed >= 1 ? parsed : defaultValue;
    },
    serialize: (value) => {
      if (!Number.isSafeInteger(value) || value < 1 || value === defaultValue) {
        return null;
      }
      return String(value);
    },
  };
}

export function enumParam<T extends string | number>(
  allowed: readonly T[],
  defaultValue: T,
): ParamCodec<T> {
  const stringMap = new Map<string, T>(allowed.map((item) => [String(item), item]));
  return {
    defaultValue,
    parse: (raw) => {
      if (raw === null) {
        return defaultValue;
      }
      return stringMap.has(raw) ? (stringMap.get(raw) as T) : defaultValue;
    },
    serialize: (value) => {
      if (value === defaultValue || !allowed.includes(value)) {
        return null;
      }
      return String(value);
    },
  };
}

export function optionalEnumParam<T extends string>(
  allowed: readonly T[],
): ParamCodec<T | undefined> {
  const allowedSet = new Set<string>(allowed);
  return {
    defaultValue: undefined,
    parse: (raw) => {
      if (!raw || !allowedSet.has(raw)) {
        return undefined;
      }
      return raw as T;
    },
    serialize: (value) => {
      if (!value || !allowedSet.has(value)) {
        return null;
      }
      return value;
    },
  };
}

export function stringParam(defaultValue: string): ParamCodec<string> {
  return {
    defaultValue,
    parse: (raw) => (raw === null ? defaultValue : raw),
    serialize: (value) => (value === defaultValue ? null : value),
  };
}

function getDefaultValues<TSchema extends ViewStateSchema>(
  schema: TSchema,
): ViewStateValues<TSchema> {
  const result = {} as Record<string, unknown>;
  for (const key of Object.keys(schema)) {
    result[key] = schema[key].defaultValue;
  }
  return result as ViewStateValues<TSchema>;
}

function parseValuesFromParams<TSchema extends ViewStateSchema>(
  params: URLSearchParams,
  schema: TSchema,
): ViewStateValues<TSchema> {
  const result = {} as Record<string, unknown>;
  for (const key of Object.keys(schema)) {
    result[key] = schema[key].parse(params.get(key));
  }
  return result as ViewStateValues<TSchema>;
}

function serializeNonDefaultEntries<TSchema extends ViewStateSchema>(
  values: ViewStateValues<TSchema>,
  schema: TSchema,
): Record<string, string> {
  const entries: Record<string, string> = {};
  for (const key of Object.keys(schema)) {
    const serialized = schema[key].serialize(values[key]);
    if (serialized !== null) {
      entries[key] = serialized;
    }
  }
  return entries;
}

function hasAnyOwnParam(params: URLSearchParams, schema: ViewStateSchema): boolean {
  for (const key of Object.keys(schema)) {
    if (params.has(key)) {
      return true;
    }
  }
  return false;
}

function readStoredEntries<TSchema extends ViewStateSchema>(
  urlKey: string,
  schema: TSchema,
): { values: ViewStateValues<TSchema>; entries: Record<string, string> } | null {
  const raw = readSessionJson<Record<string, unknown>>(urlKey);
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return null;
  }
  const values = {} as Record<string, unknown>;
  const entries: Record<string, string> = {};
  for (const key of Object.keys(schema)) {
    const rawValue = typeof raw[key] === 'string' ? (raw[key] as string) : null;
    const parsed = schema[key].parse(rawValue);
    values[key] = parsed;
    const serialized = schema[key].serialize(parsed);
    if (serialized !== null) {
      entries[key] = serialized;
    }
  }
  if (Object.keys(entries).length === 0) {
    return null;
  }
  return {
    values: values as ViewStateValues<TSchema>,
    entries,
  };
}

function exactSchemaMatchParams<TSchema extends ViewStateSchema>(
  entries: Record<string, string>,
  params: URLSearchParams,
  schema: TSchema,
): boolean {
  for (const key of Object.keys(schema)) {
    const expected = key in entries ? entries[key] : null;
    if (params.get(key) !== expected) {
      return false;
    }
  }
  return true;
}

interface PendingSnapshot<TSchema extends ViewStateSchema> {
  mode: 'restore' | 'patch';
  scopeKey: string;
  sourceSearch: string;
  values: ViewStateValues<TSchema>;
  entries: Record<string, string>;
}

export function usePersistentViewState<TSchema extends ViewStateSchema>(
  scopeKey: string | null,
  schema: TSchema,
): {
  values: ViewStateValues<TSchema>;
  patchState: (partial: Partial<ViewStateValues<TSchema>>) => void;
  deleteExternalParams: (keys: string[]) => void;
} {
  const [searchParams, setSearchParams] = useSearchParams();
  const navigationType = useNavigationType();

  const schemaRef = useRef<TSchema>(schema);
  schemaRef.current = schema;

  // react-router-dom 6.28 的 setSearchParams 引用随 searchParams 变化而重建，
  // 经 ref 间接调用以保证 commitParams / deleteExternalParams 永久稳定、patchState 仅随 scopeKey 变化。
  const setSearchParamsRef = useRef(setSearchParams);
  setSearchParamsRef.current = setSearchParams;

  const currentSearch = searchParams.toString();
  const currentSearchRef = useRef<string>(currentSearch);
  currentSearchRef.current = currentSearch;

  const searchParamsRef = useRef<URLSearchParams>(searchParams);
  searchParamsRef.current = searchParams;

  const workingParamsRef = useRef<{ baseSearch: string; params: URLSearchParams }>({
    baseSearch: currentSearch,
    params: new URLSearchParams(currentSearch),
  });
  if (workingParamsRef.current.baseSearch !== currentSearch) {
    workingParamsRef.current = {
      baseSearch: currentSearch,
      params: new URLSearchParams(currentSearch),
    };
  }

  const initializedScopeRef = useRef<string | null>(null);
  const pendingSnapshotRef = useRef<PendingSnapshot<TSchema> | null>(null);
  const pendingPopClearKeyRef = useRef<string | null>(null);

  const urlKey = scopeKey ? buildViewStorageKey(scopeKey, 'url') : null;

  let effectiveValues: ViewStateValues<TSchema>;

  if (!scopeKey || !urlKey) {
    initializedScopeRef.current = null;
    pendingSnapshotRef.current = null;
    pendingPopClearKeyRef.current = null;
    effectiveValues = getDefaultValues(schema);
  } else {
    if (initializedScopeRef.current !== scopeKey) {
      initializedScopeRef.current = scopeKey;
      pendingPopClearKeyRef.current = null;
      if (hasAnyOwnParam(searchParams, schema)) {
        pendingSnapshotRef.current = null;
      } else if (navigationType !== 'POP') {
        const stored = readStoredEntries(urlKey, schema);
        pendingSnapshotRef.current = stored
          ? {
              mode: 'restore',
              scopeKey,
              sourceSearch: currentSearch,
              values: stored.values,
              entries: stored.entries,
            }
          : null;
      } else {
        pendingSnapshotRef.current = null;
        pendingPopClearKeyRef.current = urlKey;
      }
    }

    const pending = pendingSnapshotRef.current;
    if (pending && pending.scopeKey === scopeKey) {
      if (exactSchemaMatchParams(pending.entries, searchParams, schema)) {
        pendingSnapshotRef.current = null;
        effectiveValues = parseValuesFromParams(searchParams, schema);
      } else if (currentSearch !== pending.sourceSearch) {
        pendingSnapshotRef.current = null;
        effectiveValues = parseValuesFromParams(searchParams, schema);
      } else {
        effectiveValues = pending.values;
      }
    } else {
      pendingSnapshotRef.current = null;
      effectiveValues = parseValuesFromParams(searchParams, schema);
    }
  }

  const effectiveValuesRef = useRef<ViewStateValues<TSchema>>(effectiveValues);
  effectiveValuesRef.current = effectiveValues;

  const commitParams = useCallback((mutator: (params: URLSearchParams) => void): boolean => {
    if (workingParamsRef.current.baseSearch !== currentSearchRef.current) {
      workingParamsRef.current = {
        baseSearch: currentSearchRef.current,
        params: new URLSearchParams(currentSearchRef.current),
      };
    }
    const working = workingParamsRef.current.params;
    const before = working.toString();
    mutator(working);
    const after = working.toString();
    if (after !== before) {
      setSearchParamsRef.current(new URLSearchParams(working), { replace: true });
      return true;
    }
    return false;
  }, []);

  useEffect(() => {
    if (!scopeKey || !urlKey) {
      return;
    }

    if (pendingPopClearKeyRef.current === urlKey) {
      pendingPopClearKeyRef.current = null;
      removeSessionKey(urlKey);
    }

    const pending = pendingSnapshotRef.current;
    if (pending && pending.scopeKey === scopeKey) {
      if (pending.mode === 'restore') {
        const targetEntries = pending.entries;
        commitParams((params) => {
          for (const [key, value] of Object.entries(targetEntries)) {
            params.set(key, value);
          }
        });
      }
      return;
    }

    const entries = serializeNonDefaultEntries(
      parseValuesFromParams(searchParams, schemaRef.current),
      schemaRef.current,
    );
    if (Object.keys(entries).length > 0) {
      writeSessionJson(urlKey, entries);
    } else {
      removeSessionKey(urlKey);
    }
  }, [scopeKey, urlKey, searchParams, commitParams]);

  const patchState = useCallback(
    (partial: Partial<ViewStateValues<TSchema>>) => {
      if (!scopeKey || !urlKey) {
        return;
      }
      pendingPopClearKeyRef.current = null;
      const activeSchema = schemaRef.current;
      const nextValues = {
        ...effectiveValuesRef.current,
        ...partial,
      } as ViewStateValues<TSchema>;
      effectiveValuesRef.current = nextValues;

      const entries = serializeNonDefaultEntries(nextValues, activeSchema);
      if (Object.keys(entries).length > 0) {
        writeSessionJson(urlKey, entries);
      } else {
        removeSessionKey(urlKey);
      }

      const changed = commitParams((params) => {
        for (const key of Object.keys(activeSchema)) {
          if (key in entries) {
            params.set(key, entries[key]);
          } else {
            params.delete(key);
          }
        }
      });

      if (exactSchemaMatchParams(entries, searchParamsRef.current, activeSchema)) {
        pendingSnapshotRef.current = null;
      } else if (changed || pendingSnapshotRef.current?.scopeKey === scopeKey) {
        pendingSnapshotRef.current = {
          mode: 'patch',
          scopeKey,
          sourceSearch: currentSearchRef.current,
          values: nextValues,
          entries,
        };
      }
    },
    [scopeKey, urlKey, commitParams],
  );

  const deleteExternalParams = useCallback(
    (keys: string[]) => {
      if (keys.length === 0) {
        return;
      }
      commitParams((params) => {
        for (const key of keys) {
          params.delete(key);
        }
      });
    },
    [commitParams],
  );

  return {
    values: effectiveValues,
    patchState,
    deleteExternalParams,
  };
}
