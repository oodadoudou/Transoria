import type { RefusedPassage } from "@/bridge/client";
import { AskButton } from "./DiscussionContext";
import { useEffect, useState, type ReactNode } from "react";
import { assistantBridge, dialogsBridge, type AssistantChange, type AssistantContext, type QuickPrompt } from "@/bridge";
import { Button } from "@/components/Button";
import { ChevronDownIcon, CloseIcon, FolderIcon, UndoIcon } from "@/components/Icon";
import { ModalOverlay } from "@/components/ModalOverlay";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { format, useI18n, useMessages } from "@/locales";
import { errorText } from "./useAssistantSession";
import { InlineDiff, RowDiff, OpBody } from "./ProposalCard";
import styles from "./Panels.module.css";

export function compactNumber(value: number): string {
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(1)}M`;
  if (value >= 10_000) return `${Math.round(value / 1000)}k`;
  if (value >= 1000) return `${(value / 1000).toFixed(1)}k`;
  return String(value);
}

function time(at: string, locale: string): string {
  const date = new Date(at);
  return Number.isNaN(date.getTime())
    ? ""
    : date.toLocaleString(locale === "zh" ? "zh-CN" : "en", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

function changeLabel(change: AssistantChange, m: ReturnType<typeof useMessages>["assistant"]): string {
  if (change.items?.some(item => item.proposal?.startsWith("refused-"))) return m.refusedTitle + " · " + m.manualEdit;
  if (change.kind === "op") return m.operations[change.label as keyof typeof m.operations] ?? change.label;
  return change.label || (change.kind === "row" ? m.rowEdits : m.textEdits);
}

function ChangeItem({ item, kind, partial, onReveal }: {
  item: AssistantChange["items"][number];
  kind: AssistantChange["kind"];
  partial: boolean;
  onReveal?: (path: string) => void;
}) {
  const m = useMessages().assistant;
  let content: ReactNode;
  let label: string | undefined;
  if (kind === "text" && typeof item.before === "string" && typeof item.after === "string") {
    content = <InlineDiff before={item.before} after={item.after} />;
  } else if (kind === "row" && (Array.isArray(item.before) || Array.isArray(item.after))) {
    const before = Array.isArray(item.before) ? item.before : null;
    const after = Array.isArray(item.after) ? item.after : null;
    label = before && after ? m.rowUpdate : after ? m.rowAdd : m.rowDelete;
    content = <RowDiff item={{ before, after, headers: item.headers ?? [] }} />;
  } else if (item.detail) {
    label = m.operations[item.detail.operation] ?? item.detail.operation;
    content = <OpBody item={item.detail} />;
  } else if (!item.output) {
    content = m.changeUnavailable;
  }
  return <div className={styles.historyItem}>
    {(label || (partial && item.undone)) && <span className={styles.changeMeta}>
      {[label, partial && item.undone ? m.undone : ""].filter(Boolean).join(" · ")}
    </span>}
    {content}
    {kind === "text" && item.proposal && !item.proposal.startsWith("refused-") && <AskButton threadKey={"proposal:" + item.proposal} />}
    {item.output && <div className={styles.historyOutput}>
      <span className={styles.changeMeta}>{item.output}</span>
      {onReveal && !item.undone && <button type="button" className={styles.action}
        title={m.revealOutput} aria-label={m.revealOutput + " · " + item.output}
        onClick={() => item.output && onReveal(item.output)}><FolderIcon size={14} /></button>}
    </div>}
  </div>;
}

export function Shell({ title, onClose, children, foot, compact }: { compact?: boolean; title: string; onClose: () => void; children: ReactNode; foot?: ReactNode }) {
  const m = useMessages().assistant;
  useEscapeKey(onClose);
  return (
    <ModalOverlay className={styles.dialogOverlay} role="dialog" aria-modal="true" aria-label={title} onClick={onClose}>
      <div className={`${styles.dialog} ${children && !compact ? styles.dialogResizable : ""}`.trim()} onClick={(event) => event.stopPropagation()}>
        <div className={styles.dialogHead}>
          <span>{title}</span>
          <button type="button" className={styles.dialogClose} aria-label={m.close} title={m.close} onClick={onClose}>
            <CloseIcon size={14} />
          </button>
        </div>
        {children ? <div className={styles.dialogBody}>{children}</div> : null}
        {foot ? <div className={styles.dialogFoot}>{foot}</div> : null}
      </div>
    </ModalOverlay>
  );
}

export function ChangesDialog({
  sessionId,
  version,
  busy,
  onUndo,
  onClose,
}: {
  sessionId: string;
  version: number;
  busy: boolean;
  onUndo: (changeIds: string[]) => void;
  onClose: () => void;
}) {
  const m = useMessages().assistant;
  const locale = useI18n((state) => state.locale);
  const [changes, setChanges] = useState<AssistantChange[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    assistantBridge
      .changes(sessionId)
      .then((result) => !cancelled && setChanges(result.changes))
      .catch((err) => !cancelled && setError(errorText(err)));
    return () => {
      cancelled = true;
    };
  }, [sessionId, version]);

  const reveal = (path: string) => void dialogsBridge.revealFile(path).catch((err) => setError(errorText(err)));
  const list = [...(changes ?? [])].reverse();
  return (
    <Shell title={m.changes} onClose={onClose}>
      {error ? <p className={styles.error}>{error}</p> : null}
      {changes && list.length === 0 ? <p className={styles.empty}>{m.noChanges}</p> : null}
      <ul className={styles.changeList}>
        {list.map((change) => {
          const undone = change.undone || change.items.every((item) => item.undone);
          const live = change.items.filter((item) => !item.undone).length;
          const first = change.items.find((item) => !item.undone) ?? change.items[0];
          const rest = change.items.filter((item) => item !== first);
          const undoLabel = live > 1 ? format(m.undoChanges, { n: live }) : m.undo;
          return (
            <li key={change.id} className={styles.change} data-undone={undone || undefined}>
              <div className={styles.changeMain}>
                <span className={styles.changeLabel}>{changeLabel(change, m)}</span>
                <span className={styles.changeMeta}>
                  {change.source_label} · {format(m.changeItems, { n: undone ? change.items.length : live })} · {time(change.at, locale)}
                </span>
                {first && <ChangeItem kind={change.kind} item={first} partial={!undone} onReveal={undone ? undefined : reveal} />}
                {rest.length > 0 && <details className={styles.historyMore}>
                  <summary>{format(m.moreChanges, { n: rest.length })}</summary>
                  {rest.map((item) => <ChangeItem key={item.proposal} kind={change.kind} item={item} partial={!undone} onReveal={undone ? undefined : reveal} />)}
                </details>}
              </div>
              {undone ? (
                <span className={styles.changeMeta}>{m.undone}</span>
              ) : (
                <button
                  type="button"
                  className={styles.action}
                  aria-label={undoLabel}
                  title={undoLabel}
                  disabled={busy}
                  onClick={() => onUndo([change.id])}
                >
                  <UndoIcon size={14} />
                </button>
              )}
            </li>
          );
        })}
      </ul>
    </Shell>
  );
}

export function ContextDialog({
  sessionId,
  running,
  onCompact,
  onClose,
}: {
  sessionId: string;
  running: boolean;
  onCompact: () => void;
  onClose: () => void;
}) {
  const m = useMessages().assistant;
  const [context, setContext] = useState<AssistantContext | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [prompt, setPrompt] = useState(false);

  useEffect(() => {
    let cancelled = false;
    assistantBridge
      .context(sessionId)
      .then((result) => !cancelled && setContext(result))
      .catch((err) => !cancelled && setError(errorText(err)));
    return () => {
      cancelled = true;
    };
  }, [sessionId, running]);

  const share = context && context.context_window ? Math.min(1, context.context_tokens / context.context_window) : 0;
  return (
    <Shell
      title={m.context}
      onClose={onClose}
      foot={
        <Button disabled={running || !context || context.messages === 0} onClick={onCompact}>
          {m.compact}
        </Button>
      }
    >
      {error ? <p className={styles.error}>{error}</p> : null}
      {context ? (
        <div className={styles.contextBody}>
          <div className={styles.meterRow}>
            <div className={styles.meter}>
              <span style={{ width: `${share * 100}%` }} />
            </div>
            <span className={styles.changeMeta}>
              {compactNumber(context.context_tokens)} / {compactNumber(context.context_window)}
            </span>
          </div>
          <div className={styles.changeMeta}>
            {[
              format(m.contextMessages, { n: context.messages }),
              `${m.tokensIn} ${compactNumber(context.usage.input_tokens)}`,
              `${m.tokensOut} ${compactNumber(context.usage.output_tokens)}`,
              `${m.tokensCached} ${compactNumber(context.usage.cached_input_tokens)}`,
            ].join(" · ")}
          </div>
          {context.summary ? (
            <section className={styles.contextSection}>
              <h3>{m.summary}</h3>
              <pre className={styles.pre}>{context.summary}</pre>
            </section>
          ) : null}
          <section className={styles.contextSection}>
            <button type="button" className={styles.stepsHead} aria-expanded={prompt} onClick={() => setPrompt((value) => !value)}>
              {m.systemPrompt}
              <ChevronDownIcon size={13} className={prompt ? styles.chevronOpen : styles.chevron} />
            </button>
            {prompt ? <pre className={styles.pre}>{context.system_prompt}</pre> : null}
          </section>
        </div>
      ) : null}
    </Shell>
  );
}

export function CheckpointDialog({ title, reviewed, resume, choose, sampled }: {
  title: string; reviewed: number; resume: boolean; sampled?: boolean; choose: (action: "open" | "fresh" | "cancel") => void;
}) {
  const m = useMessages().assistant;
  return (
    <Shell compact title={sampled ? m.sampleFound : m.checkpointFound} onClose={() => choose("cancel")} foot={<>
      {!resume && <Button variant="ghost" onClick={() => choose("fresh")}>{m.checkpointFresh}</Button>}
      <Button onClick={() => choose("open")}>{m.checkpointOpen}</Button>
    </>}>
      <div style={{ overflowWrap: "anywhere" }}>{title}</div>
      <span>{m.checkpointReviewed.replace("{n}", reviewed.toLocaleString())}</span>
    </Shell>
  );
}

export function BackupDialog({ onChoose, onClose }: { onChoose: (backup: boolean) => void; onClose: () => void }) {
  const m = useMessages().assistant;
  return (
    <Shell
      title={m.backupTitle}
      onClose={onClose}
      foot={
        <>
          <Button variant="ghost" onClick={() => onChoose(false)}>
            {m.backupNo}
          </Button>
          <Button onClick={() => onChoose(true)}>{m.backupYes}</Button>
        </>
      }
    >
      {null}
    </Shell>
  );
}

export function QuickPromptDialog({ initial, existing, onSave, onCancel, onRemove }: {
  initial: QuickPrompt;
  existing: readonly QuickPrompt[];
  onSave: (prompt: QuickPrompt) => void;
  onCancel: () => void;
  onRemove?: () => void;
}) {
  const m = useMessages().assistant;
  const [label, setLabel] = useState(initial.label ?? "");
  const [text, setText] = useState(initial.text);
  return (
    <Shell title={m.savePrompt} onClose={onCancel} foot={<>
      {onRemove && <Button variant="quiet" onClick={onRemove}>{m.removePrompt}</Button>}
      <span className={styles.spacer} />
      <Button variant="ghost" onClick={onCancel}>{m.cancel}</Button>
      <Button disabled={!text.trim() || existing.some((prompt) => prompt.text.trim() === text.trim())} onClick={() => onSave({ label: label.trim(), text: initial.template_id ? text : text.trim() })}>{m.save}</Button>
    </>}>
      <label htmlFor="quick-prompt-name">{m.promptName}</label>
      <input id="quick-prompt-name" autoFocus className={styles.termInput} value={label} onChange={(e) => setLabel(e.target.value)} />
      <label htmlFor="quick-prompt-text">{m.promptText}</label>
      <textarea id="quick-prompt-text" className={styles.textInput} value={text} onChange={(e) => setText(e.target.value)} />
    </Shell>
  );
}

export function RefusalsDialog({
  sessionId, jobId, running, backup, onBackup, onClose, onChanged, onRetry,
}: {
  sessionId: string; jobId: string; running: boolean; backup: boolean | null;
  onBackup: (value: boolean) => void; onClose: () => void; onChanged: () => void; onRetry: () => void;
}) {
  const m = useMessages().assistant;
  const [data, setData] = useState<Awaited<ReturnType<typeof assistantBridge.refusals>>>();
  const [editing, setEditing] = useState("");
  const [draft, setDraft] = useState("");
  const [chooseBackup, setChooseBackup] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    setError("");
    setData(undefined);
    assistantBridge.refusals(sessionId, jobId).then(result => {
      if (active) setData(result);
    }).catch(err => { if (active) setError(errorText(err)); });
    return () => { active = false; };
  }, [sessionId, jobId, running]);

  async function resolve(row: RefusedPassage, action: "edit_refused" | "skip_refused" | "restore_refused", choice?: boolean) {
    if (busy || running) return;
    if (action === "edit_refused" && backup === null && choice === undefined) {
      setChooseBackup(true);
      return;
    }
    setBusy(true);
    setError("");
    try {
      if (choice !== undefined) {
        await assistantBridge.setBackup(sessionId, choice);
        onBackup(choice);
        setChooseBackup(false);
      }
      const result = await assistantBridge.refusals(sessionId, jobId, action, {
        segment_id: row.segment_id, expected_dst: row.dst,
        ...(action === "edit_refused" ? { dst: draft } : {}),
      });
      setData(result);
      setEditing("");
      onChanged();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  }

  const open = data?.job.refusals?.open ?? 0;
  const readOnly = running || data?.job.status === "cancelled";
  const retry = !readOnly && open > 0 && data?.job.status === "partial" && data.job.retryable === false;
  const notice = error || data?.warnings.join(" ");
  return <Shell title={m.refusedTitle} onClose={() => { if (!busy) onClose(); }}
    foot={notice || running || retry ? <>
      {notice && <span role="alert" className={styles.error}>{notice}</span>}
      {running && <span className={styles.changeMeta}>{m.refusedPause}</span>}
      {retry && <Button variant="ghost" size="sm" disabled={busy || !!editing} onClick={onRetry}>
        {format(m.refusedRetry, { n: open })}
      </Button>}
    </> : undefined}>
    {!data && !error && <span className={styles.empty}>{m.loading}</span>}
    {data?.passages.map(row => {
      const current = editing === row.segment_id;
      return <section key={row.segment_id} className={styles.refusedRow}>
        <div className={styles.changeMeta}>{row.book}</div>
        <div><span>{row.src ? row.reliable ? m.doubtSource : m.refusedCandidate : m.refusedNoSource}</span>{row.src}</div>
        <div><span>{m.doubtTranslation}</span>{row.dst}</div>
        {current && <textarea className={styles.editor} rows={4} aria-label={m.manualEdit}
          value={draft} disabled={busy || chooseBackup} onChange={e => setDraft(e.target.value)} />}
        <footer>
          {row.status === "edited" ? <span>{m.refusedSaved}</span> :
            row.status === "skipped" ? <>
              <span>{format(m.refusedSkipped, { n: 1 })}</span>
              {!readOnly && <Button size="sm" variant="quiet" disabled={busy || !!editing}
                onClick={() => resolve(row, "restore_refused")}>{m.refusedRestore}</Button>}
            </> : readOnly ? null : current ? <>
              {chooseBackup && <strong>{m.backupTitle}</strong>}
              <Button size="sm" variant="quiet" disabled={busy} onClick={() => {
                if (chooseBackup) setChooseBackup(false);
                else setEditing("");
              }}>{m.cancel}</Button>
              {chooseBackup ? <>
                <Button size="sm" variant="ghost" disabled={busy} onClick={() => resolve(row, "edit_refused", false)}>{m.backupNo}</Button>
                <Button size="sm" disabled={busy} onClick={() => resolve(row, "edit_refused", true)}>{m.backupYes}</Button>
              </> : <Button size="sm" disabled={busy || !draft.trim() || draft === row.dst}
                onClick={() => resolve(row, "edit_refused")}>{m.save}</Button>}
            </> : <>
              <Button size="sm" variant="quiet" disabled={busy || !!editing}
                onClick={() => resolve(row, "skip_refused")}>{m.refusedSkip}</Button>
              <Button size="sm" variant="ghost" disabled={busy || !!editing}
                onClick={() => { setEditing(row.segment_id); setDraft(row.dst); }}>{m.manualEdit}</Button>
            </>}
        </footer>
      </section>;
    })}
  </Shell>;
}
