import { useEffect, useRef, useState } from "react";
import { fileWritePending, persistenceStatus, readSession, writeSession } from "../../shared/sessionState";

let database: Promise<IDBDatabase> | undefined;
function openDatabase() {
  return database ??= indexedDB.databases().then(databases => new Promise<IDBDatabase>((resolve, reject) => {
    // Reuse an existing draft store so selected files survive the spelling correction.
    const current = "mae-upload-drafts", legacy = "mea-upload-drafts";
    const name = !databases.some(item => item.name === current)
      && databases.some(item => item.name === legacy) ? legacy : current;
    const request = indexedDB.open(name, 1);
    request.onupgradeneeded = () => request.result.createObjectStore("files");
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  })).catch(error => { database = undefined; throw error; });
}

/** Forget the opened store so the next use selects the current or legacy name again. */
export async function resetDraftDatabase() {
  const db = await database?.catch(() => undefined);
  db?.close();
  database = undefined;
}

function fileKey(key: string) {
  const session = readSession("file-session", "") || crypto.randomUUID();
  writeSession("file-session", session);
  return `${session}:${key}`;
}

export function useSessionFiles(key: string) {
  const [storageKey] = useState(() => fileKey(key));
  const [files, setFiles] = useState<File[]>([]);
  const [ready, setReady] = useState(false);
  const edited = useRef(false);
  useEffect(() => {
    let active = true;
    void openDatabase().then(db => new Promise<File[]>((resolve, reject) => {
      const request = db.transaction("files").objectStore("files").get(storageKey);
      request.onsuccess = () => resolve(request.result ?? []);
      request.onerror = () => reject(request.error);
    })).then(value => {
      if (active && !edited.current) setFiles(value.filter(file => file instanceof File));
    }).catch(() => persistenceStatus(storageKey, false))
      .finally(() => { if (active) setReady(true); });
    return () => { active = false; };
  }, [storageKey]);
  function update(next: File[]) {
    edited.current = true;
    setFiles(next);
    fileWritePending(1);
    void openDatabase().then(db => new Promise<void>((resolve, reject) => {
      const transaction = db.transaction("files", "readwrite");
      const store = transaction.objectStore("files");
      if (next.length) store.put(next, storageKey); else store.delete(storageKey);
      transaction.oncomplete = () => resolve();
      transaction.onabort = () => reject(transaction.error);
      transaction.onerror = () => reject(transaction.error);
    })).then(() => persistenceStatus(storageKey, true))
      .catch(() => persistenceStatus(storageKey, false))
      .finally(() => fileWritePending(-1));
  }
  return [files, update, ready] as const;
}
