import { ArrowUp, ChevronLeft, Square, X } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { assistantBridge, type AssistantProposal, type AssistantUncertainty } from "@/bridge";
import type { DiscussionAction, DiscussionThread } from "@/bridge/client";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { useMessages } from "@/locales";
import { comparisonParts } from "./comparisonParts";
import { MiniMarkdown } from "./MiniMarkdown";
import { InlineDiff } from "./ProposalCard";
import styles from "./Discussion.module.css";

type Props = {
  sessionId: string;
  job: { id: string; goal: string } | null;
  threadKey: string;
  drafts: Map<string, string>;
  initial: string;
  proposals: AssistantProposal[];
  questions: AssistantUncertainty[];
  onSelect: (key: string) => void;
  onClose: () => void;
  onPublished: () => void;
  onDirected: () => void;
};

function errorText(error: unknown) {
  return error instanceof Error ? error.message : String(error);
}

function Topics({ sessionId, proposals, questions, onSelect }: Props) {
  const m = useMessages().assistant;
  const [topics, setTopics] = useState<Array<{ key: string; label: string; running: boolean }>>([]);
  const [query, setQuery] = useState("");
  const [error, setError] = useState("");
  useEffect(() => {
    void assistantBridge.listDiscussions(sessionId).then(r => setTopics(r.threads)).catch(e => setError(errorText(e)));
  }, [sessionId]);
  const running = new Set(topics.filter(t => t.running).map(t => t.key));
  const all = new Map(topics.map(t => [t.key, t.label]));
  for (const q of questions) {
    if (q.alignment_end_id && q.alignment_end_id !== q.segment_id) continue;
    all.set("question:" + q.id + ":" + q.segment_id, q.question);
  }
  for (const p of proposals) if (p.kind === "text") all.set("proposal:" + p.id, p.suggested_dst);
  const hits = [...all].filter(([, label]) => label.includes(query.trim()));
  return <>
    <input type="search" aria-label={m.askSearch} value={query} onChange={e => setQuery(e.target.value)} />
    <div className={styles.log}>
      {error && <div role="alert">{error}</div>}
      {!hits.length && <span>{m.askEmpty}</span>}
      {hits.map(([key, label]) => (
        <button key={key} type="button" className={styles.topic} onClick={() => onSelect(key)}>
          {running.has(key) && m.askWaiting}{label}
        </button>
      ))}
    </div>
  </>;
}

function Thread({ sessionId, job, threadKey, drafts, initial, onPublished, onDirected, proposals, questions }: Props) {
  const m = useMessages().assistant;
  const source = proposals.find(p => threadKey === "proposal:" + p.id);
  const question = questions.find(q => threadKey === "question:" + q.id + ":" + q.segment_id);
  const change = source?.kind === "text" ? comparisonParts(source.original_dst, source.suggested_dst, source.hunks)
    .filter(part => part.before !== part.after).map(part => part.before + " → " + part.after).join(" / ") : "";
  const subject = question?.question || change;
  const prompt = subject ? subject.slice(0, 120) + "\n" + m.askDraft : m.askDraft;
  const [thread, setThread] = useState<DiscussionThread>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [rule, setRule] = useState<{ jobId: string; text: string } | null>(null);
  const draftKey = sessionId + "/" + threadKey;
  const [draft, setText] = useState(initial || drafts.get(draftKey) || "");
  const log = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const inFlight = useRef(false);
  const didFocus = useRef(false);
  const atBottom = useRef(true);
  function edit(text: string) {
    setText(text);
    drafts.set(draftKey, text);
  }

  useEffect(() => {
    if (initial) drafts.set(draftKey, initial);
  }, [draftKey, drafts, initial]);
  useEffect(() => {
    if (busy || (thread && !thread.running)) return;
    let active = true;
    const timer = window.setTimeout(async () => {
      try {
        const next = await assistantBridge.discuss(sessionId, threadKey, "get");
        if (!active || inFlight.current) return;
        setThread(next);
        if (!thread) {
          const last = next.messages.at(-1);
          const fallback = last?.failed ? last.text : last ? "" : prompt;
          setText(value => value || (drafts.get(draftKey) ?? fallback));
        }
        if (next.error && next.messages.at(-1)?.failed) setText(value => value || next.messages.at(-1)!.text);
      } catch (e) {
        if (active) setError(errorText(e));
      }
    }, thread ? 750 : 0);
    return () => { active = false; clearTimeout(timer); };
  }, [busy, thread, sessionId, threadKey, drafts, draftKey, prompt]);

  useLayoutEffect(() => {
    const node = log.current;
    if (!node) return;
    atBottom.current = true;
    node.scrollTop = node.scrollHeight;
    const observer = new ResizeObserver(() => {
      if (atBottom.current) node.scrollTop = node.scrollHeight;
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, [thread?.messages.length, thread?.result, thread?.error, rule !== null, busy]);
  useEffect(() => {
    if (thread && (!didFocus.current || rule)) {
      didFocus.current = true;
      input.current?.focus({ preventScroll: true });
    }
  }, [!!thread, rule !== null]);

  async function act(action: DiscussionAction) {
    if (!thread || inFlight.current) return;
    const message = action === "direct" ? rule?.text.trim()
      : action === "generate" ? m.askRequest : action === "send" ? draft.trim() : undefined;
    inFlight.current = true;
    setBusy(true);
    setError("");
    try {
      const next = await assistantBridge.discuss(sessionId, threadKey, action, {
        version: thread.version, message, job_id: rule?.jobId,
      });
      setThread(next);
      if (action === "send") edit(next.error ? draft : "");
      if (action === "direct") { setRule(null); onDirected(); }
      if (action === "publish") onPublished();
    } catch (e) {
      setError(errorText(e));
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  const result = thread?.result && {
    pending: m.askPending, held: m.askHeld, skipped: m.askSkipped, directed: m.askSent, stopped: m.askStopped,
  }[thread.result];
  const answer = thread?.messages.at(-1);
  const ready = !busy && thread && !thread.running;
  return <>
    <div className={styles.log} ref={log} onScroll={e => {
      const node = e.currentTarget;
      atBottom.current = node.scrollHeight - node.clientHeight - node.scrollTop < 5;
    }}>
      {source?.kind === "text"
        ? <>
          {source.conflict_dst !== undefined && <>
            <div><strong>{m.currentTranslation}</strong> {source.conflict_dst ?? m.changedPassage}</div>
            <strong>{m.originalSuggestion}</strong>
          </>}
          <InlineDiff before={source.original_dst} after={source.suggested_dst} hunks={source.hunks} />
        </>
        : <strong>{thread?.label}</strong>}
      {(source?.kind === "text" ? source.src : question?.src) && (
        <span>{source?.kind === "text" ? source.src : question?.src}</span>
      )}
      {thread?.messages.map((message, index) => message.role === "user"
        ? <p key={index} className={styles.user}>{message.text}</p>
        : <MiniMarkdown key={index} text={message.text} />)}
      {thread?.preview && <InlineDiff {...thread.preview} />}
      {thread?.running && <span role="status">{m.askWaiting}</span>}
      {result && <span role="status">{result}</span>}
    </div>
    {(error || thread?.error) && <div role="alert">{error || thread?.error}</div>}
    {rule ? <>
      <strong>{m.askRule} · {job?.goal}</strong>
      <textarea ref={input} aria-label={m.askRule} rows={4} value={rule.text} disabled={busy}
        onChange={e => setRule({ ...rule, text: e.target.value })} />
      <footer>
        <button type="button" disabled={busy} onClick={() => setRule(null)}>{m.askCancel}</button>
        <button type="button" className={styles.primary} disabled={!ready || !rule.text.trim() || rule.jobId !== job?.id}
          onClick={() => void act("direct")}>{m.askConfirm}</button>
      </footer>
    </> : <>
      {ready && answer?.role === "assistant" && <footer>
        {job && thread.result !== "directed" && <button type="button"
          onClick={() => setRule({ jobId: job.id, text: answer.text })}>{m.askRule}</button>}
        {thread.preview
          ? <button type="button" className={styles.primary} onClick={() => void act("publish")}>{m.askPublish}</button>
          : <button type="button" onClick={() => void act("generate")}>{m.askGenerate}</button>}
      </footer>}
      <textarea aria-label={m.askAgain} ref={input} value={draft} rows={3} readOnly={busy || !thread}
        onChange={e => edit(e.target.value)} onKeyDown={e => {
          if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing || e.keyCode === 229) return;
          e.preventDefault();
          if (ready && draft.trim()) void act("send");
        }} />
      <footer>
        <span>{thread?.usage.total_tokens ? thread.usage.total_tokens.toLocaleString() + " Tokens" : ""}</span>
        {thread?.running
          ? <button type="button" title={m.askStop} aria-label={m.askStop} disabled={busy}
              onClick={() => void act("cancel")}><Square size={15} fill="currentColor" /></button>
          : <button type="button" className={styles.primary} title={m.askSend} aria-label={m.askSend}
              disabled={!ready || !draft.trim()} onClick={() => void act("send")}><ArrowUp size={16} /></button>}
      </footer>
    </>}
  </>;
}

export function Discussion(props: Props) {
  const m = useMessages().assistant;
  const dialog = useRef<HTMLDialogElement>(null);
  useEscapeKey(props.onClose);
  useLayoutEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);
  return (
    <dialog ref={dialog} className={styles.dialog} aria-label={m.askAgain}
      onCancel={e => { e.preventDefault(); props.onClose(); }}>
      <header>
        {props.threadKey && <button type="button" aria-label={m.askHistory} title={m.askHistory}
          onClick={() => props.onSelect("")}><ChevronLeft size={16} /></button>}
        <strong>{props.threadKey ? m.askAgain : m.askHistory}</strong>
        <button type="button" aria-label={m.askClose} title={m.askClose} onClick={props.onClose}><X size={16} /></button>
      </header>
      {props.threadKey ? <Thread key={props.threadKey} {...props} /> : <Topics {...props} />}
    </dialog>
  );
}
