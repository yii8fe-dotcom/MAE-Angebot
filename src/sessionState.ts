import { useCallback, useSyncExternalStore, type SetStateAction } from "react";

const prefix = "mae-session-v1:";
const legacyPrefix = "mea-session-v1:";
const cache = new Map<string, unknown>();
const listeners = new Map<string, Set<() => void>>();
const failures = new Set<string>();
let pendingFiles = 0;

export function persistenceStatus(key: string, ok: boolean) {
  if (ok) failures.delete(key); else failures.add(key);
  window.dispatchEvent(new Event("mae-persistence-status"));
}
export const persistenceFailed = () => failures.size > 0;
export function fileWritePending(delta: number) { pendingFiles += delta; }
export const fileWritesPending = () => pendingFiles > 0;
window.addEventListener("beforeunload", event => {
  if (persistenceFailed() || pendingFiles > 0) event.preventDefault();
});

function compatible(value: unknown, fallback: unknown): boolean {
  if (fallback == null) return true;
  if (Array.isArray(fallback)) return Array.isArray(value);
  if (typeof fallback === "object") {
    return !!value && typeof value === "object" && !Array.isArray(value)
      && Object.entries(fallback).every(([key, item]) =>
        compatible((value as Record<string, unknown>)[key], item));
  }
  return typeof value === typeof fallback
    && (typeof value !== "number" || Number.isFinite(value));
}

export function readSession<T>(key: string, fallback: T): T {
  try {
    const raw = sessionStorage.getItem(prefix + key) ?? sessionStorage.getItem(legacyPrefix + key);
    if (raw == null) return fallback;
    const value: unknown = JSON.parse(raw);
    return compatible(value, fallback) ? value as T : fallback;
  } catch {
    return fallback;
  }
}

export function writeSession<T>(key: string, value: T) {
  try {
    sessionStorage.setItem(prefix + key, JSON.stringify(value));
    persistenceStatus(key, true);
  } catch {
    persistenceStatus(key, false);
  }
}

function publish(key: string) {
  listeners.get(key)?.forEach(notify => notify());
}

/** Sets a draft that belongs to another key, e.g. when a draft moves to a new chat. */
export function updateSession<T>(key: string, value: T) {
  cache.set(key, value);
  writeSession(key, value);
  publish(key);
}

/** Deletes a draft completely; mounted readers fall back to their initial value. */
export function removeSession(key: string) {
  try {
    sessionStorage.removeItem(prefix + key);
    sessionStorage.removeItem(legacyPrefix + key);
  } catch {
    /* storage unavailable: nothing persisted to remove */
  }
  cache.delete(key);
  if (failures.has(key)) persistenceStatus(key, true);
  publish(key);
}

/** Per-tab drafts survive F5. Server data and live-task state are always fetched fresh. */
export function useSessionState<T>(key: string, initial: T | (() => T)) {
  const snapshot = useCallback((): T => {
    if (!cache.has(key)) {
      const fallback = typeof initial === "function" ? (initial as () => T)() : initial;
      cache.set(key, readSession(key, fallback));
    }
    return cache.get(key) as T;
  }, [key]);
  const subscribe = useCallback((notify: () => void) => {
    const group = listeners.get(key) ?? new Set();
    listeners.set(key, group);
    group.add(notify);
    return () => { group.delete(notify); };
  }, [key]);
  const value = useSyncExternalStore(subscribe, snapshot);
  const setValue = useCallback((action: SetStateAction<T>) => {
    const next = typeof action === "function"
      ? (action as (current: T) => T)(snapshot()) : action;
    // Write in the input handler, before another reload/navigation event can run.
    updateSession(key, next);
  }, [key, snapshot]);
  return [value, setValue] as const;
}
