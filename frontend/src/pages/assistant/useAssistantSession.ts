import { useCallback, useEffect, useRef, useState } from "react";
import {
  BridgeError,
  assistantBridge,
  type AmbiguousWork,
  type AssistantCheckpoint,
  type AssistantEvent,
  type AssistantJobSnapshot,
  type AssistantPoll,
  type AssistantSessionSummary,
  type AssistantSource,
  type AssistantTermDecision,
  type AssistantUsage,
} from "@/bridge";
import { format, useMessages } from "@/locales";
import { reloadGate } from "./reloadGate";

const POLL_MS = 700;
const RELOAD_PAUSE_MS = 3000;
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

export function useAssistantSession(onProposed: () => Promise<void>, onUncertainties?: () => Promise<void>) {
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
  const [checkpoint, setCheckpoint] = useState<(AssistantCheckpoint & {
    choose: (action: "open" | "fresh" | "cancel") => void;
  }) | null>(null);
  useEffect(() => () => checkpoint?.choose("cancel"), [checkpoint, sessionId]);
  const [backup, setBackup] = useState<boolean | null>(null);
  const [job, setJob] = useState<AssistantJobSnapshot | null>(null);
  const [ambiguousWorks, setAmbiguousWorks] = useState<AmbiguousWork[]>([]);
  const [termDecisions, setTermDecisions] = useState<AssistantTermDecision[]>([]);
  const m = useMessages().assistant;
  const [error, setError] = useState<string | null>(null);
  const cursorRef = useRef(0);
  const activeSession = useRef<string | null>(null);
  const generation = useRef(0);
  const sourceRevision = useRef(0);
  const nextPoll = useRef(0);
  const lastPoll = useRef(0);
  const doneRef = useRef(0);
  const onProposedRef = useRef(onProposed);
  onProposedRef.current = onProposed;
  const onUncertaintiesRef = useRef(onUncertainties);
  onUncertaintiesRef.current = onUncertainties;
  const [reloads] = useState(() => ({
    proposals: reloadGate(() => onProposedRef.current(), RELOAD_PAUSE_MS),
    uncertainties: reloadGate(() => onUncertaintiesRef.current?.(), RELOAD_PAUSE_MS),
  }));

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

  const applyPoll = useCallback((poll: AssistantPoll, revision: number) => {
    const fresh = poll.events.filter((event) => event.seq > cursorRef.current);
    cursorRef.current = poll.cursor;
    if (fresh.length > 0) {
      setEvents((current) => [...current, ...fresh]);
      if (fresh.some((event) => (event.kind === "proposals" && event.count > 0) || event.kind === "job_summary")) {
        reloads.proposals.request(!poll.running);
      }
      if (fresh.some((event) => event.kind === "uncertainties" || event.kind === "job_summary")) {
        reloads.uncertainties.request(!poll.running);
      }
    }
    const done = poll.doing.what === "cast" ? 0 : poll.doing.done ?? 0;
    if (done > 0 && done !== doneRef.current) reloads.proposals.request(!poll.running);
    doneRef.current = done;
    setRunning(poll.running);
    setActivity(poll.activity);
    setStopping(poll.stopping);
    setDoing(poll.doing);
    setUsage(poll.usage);
    setContext({ tokens: poll.context_tokens, window: poll.context_window });
    // A poll sent before a successful edit may still carry the old draft list.
    if (revision === sourceRevision.current) setSources(poll.sources);
    setBackup(poll.backup);
    setJob(poll.job ?? null);
    setAmbiguousWorks(poll.ambiguous_works ?? []);
    setTermDecisions(poll.term_decisions ?? []);
  }, [reloads]);

  const pollSession = useCallback(async (id: string, cursor: number) => {
    const version = generation.current;
    const revision = sourceRevision.current;
    const ticket = ++nextPoll.current;
    const result = await assistantBridge.poll(id, cursor);
    if (activeSession.current !== id || generation.current !== version || result.cursor < cursorRef.current ||
        (result.cursor === cursorRef.current && ticket < lastPoll.current)) return;
    lastPoll.current = ticket;
    applyPoll(result, revision);
    return result;
  }, [applyPoll]);

  useEffect(() => {
    cursorRef.current = 0;
    doneRef.current = 0;
    setSources([]);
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
    setTermDecisions([]);
    setError(null);
    if (!sessionId) return;
    let cancelled = false;
    pollSession(sessionId, 0)
      .catch((err) => !cancelled && setError(errorText(err)));
    return () => {
      cancelled = true;
      reloads.proposals.cancel();
      reloads.uncertainties.cancel();
    };
  }, [sessionId, pollSession, reloads]);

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

  const outbox = useRef({ version: -1, tail: Promise.resolve(), pending: new Set<string>() });
  const send = useCallback(
    (text: string, budget: number, wholeBook: boolean, proofread: boolean | "sample"): Promise<boolean> => {
      if (outbox.current.version !== generation.current) {
        outbox.current = { version: generation.current, tail: Promise.resolve(), pending: new Set<string>() };
      }
      const queue = outbox.current;
      if (queue.pending.has(text)) return Promise.resolve(true);
      queue.pending.add(text);
      const request = queue.tail.then(async () => {
        if (queue.version !== generation.current) return false;
        const id = activeSession.current;
        setError(null);
        try {
          if (!id && sources.length) {
            const result = await assistantBridge.findCheckpoint(sources, text, proofread === true);
            if (queue.version !== generation.current) return false;
            const found = result.checkpoint;
            if (found) {
              // Hold the outbox until the user decides. Opening an old job never resumes it automatically.
              const action = await new Promise<"open" | "fresh" | "cancel">((choose) => setCheckpoint({ ...found, choose }));
              setCheckpoint(null);
              if (queue.version !== generation.current || action === "cancel") return false;
              if (action === "open") {
                setSessionId(found.session_id);
                return true;
              }
            }
          }
          const started = await assistantBridge.send(text, id, sources, undefined, budget, wholeBook, proofread);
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
      queue.tail = request.then(() => { queue.pending.delete(text); });
      return request;
    },
    [sources, catchUp, refreshSessions, setSessionId],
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

  const changeRelations = useCallback(async (original: AssistantSource, next: AssistantSource) => {
    if (!sessionId || !original.id || activeSession.current !== sessionId) return;
    const version = generation.current;
    const { source } = await assistantBridge.setRelations(
      sessionId, original.id, next.core_relations ?? [], original.core_relations ?? [],
    );
    if (version !== generation.current) return;
    sourceRevision.current++;
    setSources(current => current.map(item => item.id === source.id ? source : item));
    void catchUp();
  }, [sessionId, catchUp]);

  const changeSources = useCallback(
    async (next: AssistantSource[], reportInDialog = false) => {
      if (!sessionId) {
        setSources(next);
        return;
      }
      const version = generation.current;
      const save = () => assistantBridge.setSources(sessionId, next);
      const result = reportInDialog ? await save() : await run(save);
      if (result && version === generation.current) {
        sourceRevision.current++;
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
      action: "resume" | "pause" | "cancel" | "retry_failed" | "retry_refused" | "confirm_targets" | "confirm_version_change",
      extra?: { target_ids?: string[]; budget_tokens?: number },
    ) => {
      if (!sessionId) return;
      const result = await run(() => assistantBridge.jobAction(sessionId, action, { ...extra, job_id: job?.id }));
      if (!result) return;
      if (result.sources) setSources(result.sources);
      if (result.job !== undefined) setJob(result.job);
      if (
        action === "resume" ||
        action === "retry_failed" || action === "retry_refused" ||
        action === "confirm_targets" ||
        action === "confirm_version_change"
      ) {
        setRunning(true);
      }
      await catchUp();
    },
    [sessionId, job?.id, run, catchUp],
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
      const kept = ids.length - result.deleted.length;
      if (kept > 0) setError(format(m.deleteFailed, { n: kept }));
      if (activeSession.current && result.deleted.includes(activeSession.current)) setSessionId(list[0]?.session_id ?? null);
    },
    [run, refreshSessions, setSessionId, m.deleteFailed],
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
    checkpoint,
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
    termDecisions,
    error,
    setError,
    send,
    stop: () => sessionId && run(() => assistantBridge.stop(sessionId, activity)),
    compact,
    remove,
    rename,
    changeSources,
    changeRelations,
    relocateSource,
    runJobAction,
    catchUp,
  };
}
