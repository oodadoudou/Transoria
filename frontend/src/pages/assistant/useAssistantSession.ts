import { useCallback, useEffect, useRef, useState } from "react";
import {
  BridgeError,
  assistantBridge,
  type AmbiguousWork,
  type AssistantEvent,
  type AssistantJobSnapshot,
  type AssistantPoll,
  type AssistantSessionSummary,
  type AssistantSource,
  type AssistantTermDecision,
  type AssistantUsage,
} from "@/bridge";

const POLL_MS = 700;
const EMPTY_USAGE: AssistantUsage = { input_tokens: 0, output_tokens: 0, cached_input_tokens: 0 };
const LAST_SESSION_KEY = "transoria.assistant.session";

export function errorText(error: unknown): string {
  return BridgeError.isBridgeError(error) ? error.message : String(error);
}

function rememberSession(id: string | null) {
  try {
    if (id) window.localStorage.setItem(LAST_SESSION_KEY, id);
    else window.localStorage.removeItem(LAST_SESSION_KEY);
  } catch {
    // Reopening the last session is a convenience only.
  }
}

function lastSession(): string | null {
  try {
    return window.localStorage.getItem(LAST_SESSION_KEY);
  } catch {
    return null;
  }
}

export function useAssistantSession(onProposed: () => void, onUncertainties?: () => void) {
  const [sessions, setSessions] = useState<AssistantSessionSummary[]>([]);
  const [sessionId, setSessionIdState] = useState<string | null>(null);
  const [events, setEvents] = useState<AssistantEvent[]>([]);
  const [running, setRunning] = useState(false);
  const [activity, setActivity] = useState<AssistantPoll["activity"]>(null);
  const [stopping, setStopping] = useState(false);
  const [doing, setDoing] = useState<AssistantPoll["doing"]>({});
  const [usage, setUsage] = useState<AssistantUsage>(EMPTY_USAGE);
  const [context, setContext] = useState({ tokens: 0, window: 0 });
  const [sources, setSources] = useState<AssistantSource[]>([]);
  const [backup, setBackup] = useState<boolean | null>(null);
  const [identity, setIdentity] = useState("");
  const [job, setJob] = useState<AssistantJobSnapshot | null>(null);
  const [ambiguousWorks, setAmbiguousWorks] = useState<AmbiguousWork[]>([]);
  const [uncertaintyCount, setUncertaintyCount] = useState(0);
  const [termDecisions, setTermDecisions] = useState<AssistantTermDecision[]>([]);
  const [error, setError] = useState<string | null>(null);
  const cursorRef = useRef(0);
  const activeSession = useRef<string | null>(null);
  const generation = useRef(0);
  const nextPoll = useRef(0);
  const lastPoll = useRef(0);
  const doneRef = useRef(0);
  const onProposedRef = useRef(onProposed);
  onProposedRef.current = onProposed;
  const onUncertaintiesRef = useRef(onUncertainties);
  onUncertaintiesRef.current = onUncertainties;

  const setSessionId = useCallback((id: string | null) => {
    if (activeSession.current !== id) {
      generation.current++;
      activeSession.current = id;
    }
    rememberSession(id);
    setSessionIdState(id);
  }, []);

  const refreshSessions = useCallback(async () => {
    const result = await assistantBridge.sessions();
    setSessions(result.sessions);
    return result.sessions;
  }, []);

  useEffect(() => {
    let cancelled = false;
    const initialGeneration = generation.current;
    refreshSessions()
      .then((list) => {
        if (cancelled || initialGeneration !== generation.current) return;
        const remembered = lastSession();
        setSessionId(list.find((item) => item.session_id === remembered)?.session_id ?? list[0]?.session_id ?? null);
      })
      .catch((err) => !cancelled && setError(errorText(err)));
    return () => {
      cancelled = true;
    };
  }, [refreshSessions, setSessionId]);

  const applyPoll = useCallback((poll: AssistantPoll) => {
    const fresh = poll.events.filter((event) => event.seq > cursorRef.current);
    cursorRef.current = poll.cursor;
    if (fresh.length > 0) {
      setEvents((current) => [...current, ...fresh]);
      if (fresh.some((event) => (event.kind === "proposals" && event.count > 0) || event.kind === "job_summary")) {
        onProposedRef.current();
      }
      if (fresh.some((event) => event.kind === "uncertainties" || event.kind === "job_summary")) {
        onUncertaintiesRef.current?.();
      }
    }
    const done = poll.doing.done ?? 0;
    if (done > 0 && done !== doneRef.current) onProposedRef.current();
    doneRef.current = done;
    setRunning(poll.running);
    setActivity(poll.activity);
    setStopping(poll.stopping);
    setDoing(poll.doing);
    setUsage(poll.usage);
    setContext({ tokens: poll.context_tokens, window: poll.context_window });
    setSources(poll.sources);
    setBackup(poll.backup);
    setIdentity(poll.identity);
    setJob(poll.job ?? null);
    setAmbiguousWorks(poll.ambiguous_works ?? []);
    setUncertaintyCount(poll.uncertainty_count ?? 0);
    setTermDecisions(poll.term_decisions ?? []);
  }, []);

  const pollSession = useCallback(async (id: string, cursor: number) => {
    const version = generation.current;
    const ticket = ++nextPoll.current;
    const result = await assistantBridge.poll(id, cursor);
    if (activeSession.current !== id || generation.current !== version || result.cursor < cursorRef.current ||
        (result.cursor === cursorRef.current && ticket < lastPoll.current)) return;
    lastPoll.current = ticket;
    applyPoll(result);
    return result;
  }, [applyPoll]);

  useEffect(() => {
    cursorRef.current = 0;
    doneRef.current = 0;
    setSources([]);
    setIdentity("");
    setEvents([]);
    setRunning(false);
    setActivity(null);
    setStopping(false);
    setDoing({});
    setUsage(EMPTY_USAGE);
    setContext({ tokens: 0, window: 0 });
    setBackup(null);
    setJob(null);
    setAmbiguousWorks([]);
    setUncertaintyCount(0);
    setTermDecisions([]);
    setError(null);
    if (!sessionId) return;
    let cancelled = false;
    pollSession(sessionId, 0)
      .catch((err) => !cancelled && setError(errorText(err)));
    return () => {
      cancelled = true;
    };
  }, [sessionId, pollSession]);

  useEffect(() => {
    if (!sessionId || !running) return;
    let cancelled = false;
    let timer = 0;
    const tick = async () => {
      try {
        const poll = await pollSession(sessionId, cursorRef.current);
        if (cancelled) return;
        if (poll && !poll.running) {
          void refreshSessions();
          return;
        }
      } catch (err) {
        if (cancelled) return;
        setError(errorText(err));
      }
      timer = window.setTimeout(tick, POLL_MS);
    };
    timer = window.setTimeout(tick, POLL_MS);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [sessionId, running, pollSession, refreshSessions]);

  const catchUp = useCallback(async () => {
    if (!sessionId) return;
    const version = generation.current;
    try {
      await pollSession(sessionId, cursorRef.current);
    } catch (err) {
      if (version === generation.current) setError(errorText(err));
    }
  }, [sessionId, pollSession]);

  const outbox = useRef({ version: -1, tail: Promise.resolve() });
  const send = useCallback(
    (text: string, budget: number, wholeBook: boolean): Promise<boolean> => {
      if (outbox.current.version !== generation.current) {
        outbox.current = { version: generation.current, tail: Promise.resolve() };
      }
      const queue = outbox.current;
      const request = queue.tail.then(async () => {
        if (queue.version !== generation.current) return false;
        const id = activeSession.current;
        setError(null);
        try {
          const started = await assistantBridge.send(text, id, sources, identity, budget, wholeBook);
          if (queue.version !== generation.current) { void refreshSessions(); return true; }
          if (started.session_id !== id) {
            setSessionId(started.session_id);
            queue.version = generation.current;
            void refreshSessions();
          } else {
            void catchUp();
          }
          setRunning(true);
          return true;
        } catch (err) {
          if (queue.version === generation.current) setError(errorText(err));
          return false;
        }
      });
      queue.tail = request.then(() => undefined);
      return request;
    },
    [sources, identity, catchUp, refreshSessions, setSessionId],
  );

  const run = useCallback(async <T,>(work: () => Promise<T>): Promise<T | null> => {
    setError(null);
    const version = generation.current;
    try {
      const result = await work();
      return version === generation.current ? result : null;
    } catch (err) {
      if (version === generation.current) setError(errorText(err));
      return null;
    }
  }, []);

  const changeSources = useCallback(
    async (next: AssistantSource[]) => {
      if (!sessionId) {
        setSources(next);
        return;
      }
      const result = await run(() => assistantBridge.setSources(sessionId, next));
      if (result) {
        setSources(result.sources);
        setAmbiguousWorks(result.ambiguous_works ?? []);
      }
    },
    [sessionId, run],
  );

  const relocateSource = useCallback(
    async (sourceId: string, path: string, confirmVersionChange = false) => {
      if (!sessionId) return null;
      const result = await run(() => assistantBridge.relocateSource(sessionId, sourceId, path, confirmVersionChange));
      if (result?.relocated) {
        setSources((current) => current.map((item) => (item.id === sourceId ? result.source : item)));
        await catchUp();
      }
      return result;
    },
    [sessionId, run, catchUp],
  );

  const runJobAction = useCallback(
    async (
      action: "resume" | "pause" | "cancel" | "retry_failed" | "confirm_targets" | "confirm_version_change",
      extra?: { target_ids?: string[]; budget_tokens?: number },
    ) => {
      if (!sessionId) return;
      const result = await run(() => assistantBridge.jobAction(sessionId, action, { ...extra, job_id: job?.id }));
      if (!result) return;
      if (result.sources) setSources(result.sources);
      if (result.job !== undefined) setJob(result.job);
      if (
        action === "resume" ||
        action === "retry_failed" ||
        action === "confirm_targets" ||
        action === "confirm_version_change"
      ) {
        setRunning(true);
      }
      await catchUp();
    },
    [sessionId, job?.id, run, catchUp],
  );

  const changeIdentity = useCallback(
    async (next: string) => {
      if (!sessionId) {
        setIdentity(next);
        return;
      }
      const result = await run(() => assistantBridge.setIdentity(sessionId, next));
      if (result) setIdentity(result.identity);
    },
    [sessionId, run],
  );

  const compact = useCallback(async () => {
    if (!sessionId) return;
    if (await run(() => assistantBridge.compact(sessionId))) {
      setRunning(true);
      await catchUp();
    }
  }, [sessionId, run, catchUp]);

  const remove = useCallback(
    async (ids: string[]) => {
      const result = await run(() => assistantBridge.remove(ids));
      if (!result) return;
      const list = await refreshSessions();
      if (activeSession.current && result.deleted.includes(activeSession.current)) setSessionId(list[0]?.session_id ?? null);
    },
    [run, refreshSessions, setSessionId],
  );

  const rename = useCallback(
    async (id: string, title: string) => {
      if (await run(() => assistantBridge.rename(id, title))) await refreshSessions();
    },
    [run, refreshSessions],
  );

  return {
    sessions,
    sessionId,
    selectSession: setSessionId,
    newSession: () => setSessionId(null),
    events,
    running,
    activity,
    stopping,
    doing,
    usage,
    context,
    sources,
    backup,
    setBackup,
    job,
    ambiguousWorks,
    setAmbiguousWorks,
    uncertaintyCount,
    termDecisions,
    error,
    setError,
    send,
    stop: () => sessionId && run(() => assistantBridge.stop(sessionId, activity)),
    compact,
    remove,
    rename,
    changeSources,
    relocateSource,
    runJobAction,
    identity,
    changeIdentity,
    catchUp,
  };
}
