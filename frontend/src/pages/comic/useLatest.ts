import { useCallback, useEffect, useRef, useState } from "react";
import type { BridgeError } from "@/bridge";
import { asError } from "./useComicStore";

interface Latest<T> {
  value: T | null;
  error: BridgeError | null;
}

const NOTHING = { value: null, error: null };

/**
 * What belongs to `key`, loaded again when `revision` changes. The old value stays until the new one is
 * here, and only one load runs at a time: a running job changes far more often than a page can be drawn.
 */
export function useLatest<T>(key: string, revision: string, load: () => Promise<T>): Latest<T> {
  const [state, setState] = useState<Latest<T> & { key: string }>({ key, ...NOTHING });
  const wanted = useRef({ key, revision, load });
  wanted.current = { key, revision, load };
  const loading = useRef<string | null>(null);
  const isShown = useRef(true);

  const run = useCallback(async () => {
    const asked = wanted.current;
    const name = `${asked.key}\n${asked.revision}`;
    if (loading.current?.startsWith(`${asked.key}\n`)) return;
    loading.current = name;
    let answer: Latest<T>;
    try {
      answer = { value: await asked.load(), error: null };
    } catch (error) {
      answer = { value: null, error: asError(error) };
    }
    if (loading.current !== name) return;
    loading.current = null;
    if (!isShown.current || wanted.current.key !== asked.key) return;
    setState({ key: asked.key, ...answer });
    if (wanted.current.revision !== asked.revision) void run();
  }, []);

  useEffect(() => {
    isShown.current = true;
    return () => {
      isShown.current = false;
      loading.current = null;
    };
  }, []);

  useEffect(() => {
    void run();
  }, [key, revision, run]);

  return state.key === key ? state : NOTHING;
}
