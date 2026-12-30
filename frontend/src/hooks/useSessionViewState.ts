import { useCallback, useRef, useState } from 'react';
import type { Dispatch, SetStateAction } from 'react';
import {
  readSessionJson,
  removeSessionKey,
  writeSessionJson,
} from '../utils/viewPositionStorage';

export interface UseSessionViewStateOptions<T> {
  sanitize?: (raw: unknown) => T;
  isEmpty?: (value: T) => boolean;
}

function readInitialValue<T>(
  storageKey: string | null,
  defaultValue: T,
  sanitize?: (raw: unknown) => T,
): T {
  if (!storageKey) {
    return defaultValue;
  }
  const raw = readSessionJson<unknown>(storageKey);
  if (raw === null) {
    return defaultValue;
  }
  return sanitize ? sanitize(raw) : (raw as T);
}

export function useSessionViewState<T>(
  storageKey: string | null,
  defaultValue: T,
  options?: UseSessionViewStateOptions<T>,
): [T, Dispatch<SetStateAction<T>>] {
  const activeKeyRef = useRef<string | null>(storageKey);
  activeKeyRef.current = storageKey;

  const defaultValueRef = useRef<T>(defaultValue);
  defaultValueRef.current = defaultValue;

  const optionsRef = useRef<UseSessionViewStateOptions<T> | undefined>(options);
  optionsRef.current = options;

  const [record, setRecord] = useState<{ key: string | null; value: T }>(() => ({
    key: storageKey,
    value: readInitialValue(storageKey, defaultValue, options?.sanitize),
  }));

  let currentValue = record.value;
  if (record.key !== storageKey) {
    currentValue = readInitialValue(storageKey, defaultValue, options?.sanitize);
    setRecord({ key: storageKey, value: currentValue });
  }

  const setValue = useCallback<Dispatch<SetStateAction<T>>>((action) => {
    const key = activeKeyRef.current;
    const currentOptions = optionsRef.current;
    const fallback = defaultValueRef.current;

    setRecord((prev) => {
      const baseValue =
        prev.key === key
          ? prev.value
          : readInitialValue(key, fallback, currentOptions?.sanitize);
      const nextValue =
        typeof action === 'function'
          ? (action as (prevState: T) => T)(baseValue)
          : action;

      if (key !== null) {
        if (currentOptions?.isEmpty?.(nextValue)) {
          removeSessionKey(key);
        } else {
          writeSessionJson(key, nextValue);
        }
      }

      return { key, value: nextValue };
    });
  }, []);

  return [currentValue, setValue];
}
