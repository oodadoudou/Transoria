import { useCallback, useEffect, useRef, useState } from "react";
import {
  BridgeError,
  proofreadingAgentBridge,
  type AgentEvent,
  type AgentPoll,
  type AgentSessionSummary,
  type AgentUsage,
} from "@/bridge";

const POLL_MS = 700;
const EMPTY_USAGE: AgentUsage = { input_tokens: 0, output_tokens: 0, cached_input_tokens: 0 };

function errorText(error: unknown): string {
  return BridgeError.isBridgeError(error) ? error.message : String(error);
}

export function useAgentSession(taskId: string | null, onProposed: () => void) {
  const [sessions, setSessions] = useState<AgentSessionSummary[]>([]);
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [events, setEvents] = useState<AgentEvent[]>([]);
  const [running, setRunning] = useState(false);
  const [doing, setDoing] = useState<AgentPoll["doing"]>({});
  const doneRef = useRef(0);
  const [usage, setUsage] = useState<AgentUsage>(EMPTY_USAGE);
  const [error, setError] = useState<string | null>(null);
  const cursorRef = useRef(0);
  const onProposedRef = useRef(onProposed);
  onProposedRef.current = onProposed;

  const refreshSessions = useCallback(async (id: string) => {
    const result = await proofreadingAgentBridge.sessions(id);
    setSessions(result.sessions);
    return result.sessions;
  }, []);

  useEffect(() => {
    setSessions([]);
    setSessionId(null);
    if (!taskId) return;
    let cancelled = false;
    refreshSessions(taskId)
      .then((list) => {
        if (!cancelled) setSessionId(list[0]?.session_id ?? null);
      })
      .catch((err) => !cancelled && setError(errorText(err)));
    return () => {
      cancelled = true;
    };
  }, [taskId, refreshSessions]);

  const applyPoll = useCallback((poll: AgentPoll) => {
    cursorRef.current = poll.cursor;
    if (poll.events.length > 0) {
      setEvents((current) => [...current, ...poll.events]);
      if (poll.events.some((event) => event.kind === "tool" && event.proposed.length > 0)) {
        onProposedRef.current();
      }
    }
    const done = poll.doing.done ?? 0;
    if (done > 0 && done !== doneRef.current) onProposedRef.current();
    doneRef.current = done;
    setRunning(poll.running);
    setDoing(poll.doing);
    setUsage(poll.usage);
  }, []);

  useEffect(() => {
    cursorRef.current = 0;
    setEvents([]);
    setRunning(false);
    setDoing({});
    setUsage(EMPTY_USAGE);
    setError(null);
    if (!taskId || !sessionId) return;
    let cancelled = false;
    proofreadingAgentBridge
      .poll(taskId, sessionId, 0)
      .then((poll) => !cancelled && applyPoll(poll))
      .catch((err) => !cancelled && setError(errorText(err)));
    return () => {
      cancelled = true;
    };
  }, [taskId, sessionId, applyPoll]);

  useEffect(() => {
    if (!taskId || !sessionId || !running) return;
    let cancelled = false;
    let timer = 0;
    const tick = async () => {
      try {
        const poll = await proofreadingAgentBridge.poll(taskId, sessionId, cursorRef.current);
        if (cancelled) return;
        applyPoll(poll);
        if (!poll.running) {
          void refreshSessions(taskId);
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
  }, [taskId, sessionId, running, applyPoll, refreshSessions]);

  const send = useCallback(
    async (text: string): Promise<boolean> => {
      if (!taskId) return false;
      setError(null);
      try {
        const started = await proofreadingAgentBridge.send(taskId, text, sessionId);
        if (started.session_id !== sessionId) {
          setSessionId(started.session_id);
          void refreshSessions(taskId);
          return true;
        }
        const poll = await proofreadingAgentBridge.poll(taskId, started.session_id, cursorRef.current);
        applyPoll(poll);
        setRunning(true);
        return true;
      } catch (err) {
        setError(errorText(err));
        return false;
      }
    },
    [taskId, sessionId, applyPoll, refreshSessions],
  );

  const stop = useCallback(async () => {
    if (!taskId || !sessionId) return;
    try {
      await proofreadingAgentBridge.stop(taskId, sessionId);
    } catch (err) {
      setError(errorText(err));
    }
  }, [taskId, sessionId]);

  const remove = useCallback(async () => {
    if (!taskId || !sessionId) return;
    try {
      await proofreadingAgentBridge.deleteSession(taskId, sessionId);
      const list = await refreshSessions(taskId);
      setSessionId(list[0]?.session_id ?? null);
    } catch (err) {
      setError(errorText(err));
    }
  }, [taskId, sessionId, refreshSessions]);

  return {
    sessions,
    sessionId,
    selectSession: setSessionId,
    newSession: () => setSessionId(null),
    events,
    running,
    doing,
    usage,
    error,
    send,
    stop,
    remove,
  };
}
