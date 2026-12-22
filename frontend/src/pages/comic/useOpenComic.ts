import { useEffect } from "react";
import { isRunning } from "./steps";
import { useComicStore } from "./useComicStore";

const POLL_MS = 1500;

/** Brings the comic that was open back and keeps it up to date while something runs. */
export function useOpenComic(): void {
  const { comic, returning, refresh, comeBack } = useComicStore();
  const running = comic !== null && (isRunning(comic) || comic.exporting !== null);
  const taskId = comic?.task_id;

  useEffect(() => {
    if (returning) void comeBack();
  }, [returning, comeBack]);
  useEffect(() => {
    if (taskId) void refresh();
  }, [taskId, refresh]);
  useEffect(() => {
    if (!running) return;
    let timer = 0;
    let stopped = false;
    const poll = async () => {
      await refresh();
      if (!stopped) timer = window.setTimeout(() => void poll(), POLL_MS);
    };
    timer = window.setTimeout(() => void poll(), POLL_MS);
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [running, refresh]);
}
