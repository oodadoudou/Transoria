import { useCallback, useEffect, useState } from "react";

import { BridgeError, type TaskProgress, type TaskStatus } from "@/bridge";
import { useMessages } from "@/locales";
import {
  asBridgeError,
  hasShownCleanCompletionToast,
  markCleanCompletionToastShown,
  usePollRunSnapshot,
  useRunSnapshot,
  useRuntimeStore,
  type RunKind,
} from "@/store/useRuntimeStore";
import { useToastStore } from "@/store/useToastStore";

const POLL_MS = 500;
const TERMINAL: ReadonlySet<string> = new Set(["completed", "failed", "stopped"]);

export interface FileFailure {
  path: string;
  reason: string;
}

interface Settled<A, R> {
  taskId: string;
  artifacts: A | null;
  report: R | null;
  failures: FileFailure[];
}

interface ToolBridge<A, R> {
  readArtifacts: (taskId: string) => Promise<A>;
  readReport: (taskId: string) => Promise<R>;
  stopTask: (taskId: string) => Promise<unknown>;
}

export interface ToolRun<A, R> {
  /** True until the files of the run are known, so no other state shows in between. */
  isRunning: boolean;
  progress: TaskProgress;
  result: { status: TaskStatus; artifacts: A; report: R | null; failures: FileFailure[] } | null;
  error: BridgeError | null;
  setError: (error: BridgeError | null) => void;
  /** Runs a request and shows whatever goes wrong with it. */
  attempt: (action: () => Promise<void>) => Promise<void>;
  /** Starts a task; ``null`` means the user backed out. */
  begin: (start: () => Promise<{ task_id: string } | null>) => Promise<void>;
  stop: () => Promise<void>;
  clear: () => void;
}

/** One run of a file tool: start it, follow it, and load what it produced. ``readFailures`` must be stable. */
export function useToolRun<A extends { output_files: string[] }, R>(
  kind: RunKind,
  bridge: ToolBridge<A, R>,
  readFailures: (report: R) => FileFailure[],
): ToolRun<A, R> {
  const messages = useMessages();
  const snapshot = useRunSnapshot(kind);
  usePollRunSnapshot(kind, POLL_MS);
  const activeTaskId = useRuntimeStore((state) => state[kind].activeTaskId);
  const setActiveTaskId = useRuntimeStore((state) => state.setActiveTaskId);
  const [settled, setSettled] = useState<Settled<A, R> | null>(null);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<BridgeError | null>(null);
  const crash = useRuntimeStore((state) => {
    const reason = state[kind].snapshot?.metadata?.last_error;
    return typeof reason === "string" ? reason : "";
  });
  const done = activeTaskId !== null && TERMINAL.has(snapshot.status);

  useEffect(() => {
    if (!activeTaskId || !done) return;
    let cancelled = false;
    void (async () => {
      const [artifacts, report] = await Promise.allSettled([
        bridge.readArtifacts(activeTaskId),
        bridge.readReport(activeTaskId),
      ]);
      if (cancelled) return;
      for (const outcome of [artifacts, report]) {
        if (outcome.status === "rejected") {
          const cause = asBridgeError(outcome.reason);
          // A task stopped or broken off early has written neither file.
          if (cause.code !== "bridge.not_found") setError(cause);
        }
      }
      setSettled({
        taskId: activeTaskId,
        artifacts: artifacts.status === "fulfilled" ? artifacts.value : null,
        report: report.status === "fulfilled" ? report.value : null,
        failures: report.status === "fulfilled" ? readFailures(report.value) : [],
      });
    })();
    return () => {
      cancelled = true;
    };
  }, [activeTaskId, done, bridge, readFailures]);

  const current = done && settled?.taskId === activeTaskId ? settled : null;
  const failures = !current || current.failures.length > 0
    ? current?.failures ?? []
    : snapshot.failures.map((failure) => ({ path: failure.source_file, reason: failure.message }));
  const isRunning =
    starting || (activeTaskId !== null && current === null);
  const produced = (current?.artifacts?.output_files.length ?? 0) > 0;
  const failed = current !== null && snapshot.status === "failed" && !produced && failures.length <= 1;
  const reason = failed ? failures[0]?.reason || crash || messages.status.failed : null;

  useEffect(() => {
    if (!current || snapshot.status !== "completed" || failures.length > 0) return;
    if (hasShownCleanCompletionToast(current.taskId)) return;
    markCleanCompletionToastShown(current.taskId);
    useToastStore.getState().push({ variant: "success", title: messages.runCompleted.title });
  }, [current, failures.length, snapshot.status, messages.runCompleted.title]);

  const clear = useCallback(() => {
    setError(null);
    const latest = useRuntimeStore.getState()[kind].snapshot;
    // A task still at work stays visible, whatever is edited meanwhile.
    if (latest && TERMINAL.has(latest.header.status)) setActiveTaskId(kind, null);
  }, [kind, setActiveTaskId]);

  const attempt = useCallback(async (action: () => Promise<void>) => {
    setError(null);
    try {
      await action();
    } catch (cause) {
      setError(asBridgeError(cause));
    }
  }, []);

  const begin = useCallback(
    async (start: () => Promise<{ task_id: string } | null>) => {
      clear();
      setStarting(true);
      await attempt(async () => {
        const started = await start();
        if (started) setActiveTaskId(kind, started.task_id);
      });
      setStarting(false);
    },
    [attempt, clear, kind, setActiveTaskId],
  );

  const stop = useCallback(
    () => attempt(async () => {
      if (activeTaskId) await bridge.stopTask(activeTaskId);
    }),
    [activeTaskId, attempt, bridge],
  );

  return {
    isRunning,
    progress: snapshot.progress,
    result: current?.artifacts && !failed ? {
        // Some files failed while others were written: the run itself is over.
        status: snapshot.status === "failed" && produced ? "completed" : snapshot.status,
        report: current.report, artifacts: current.artifacts, failures } : null,
    error:
      error ??
      (reason ? new BridgeError({ code: "", message: reason, retryable: false }) : null) ??
      (isRunning ? snapshot.lastError : null),
    setError,
    attempt,
    begin,
    stop,
    clear,
  };
}
