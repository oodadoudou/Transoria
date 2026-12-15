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
    {kind === "text" && item.proposal && <AskButton threadKey={"proposal:" + item.proposal} />}
    {item.output && <div className={styles.historyOutput}>
      <span className={styles.changeMeta}>{item.output}</span>
      {onReveal && !item.undone && <button type="button" className={styles.action}
        title={m.revealOutput} aria-label={m.revealOutput + " · " + item.output}
        onClick={() => item.output && onReveal(item.output)}><FolderIcon size={14} /></button>}
    </div>}
  </div>;
}

function Shell({ title, onClose, children, foot }: { title: string; onClose: () => void; children: ReactNode; foot?: ReactNode }) {
  const m = useMessages().assistant;
  useEscapeKey(onClose);
  return (
    <ModalOverlay className={styles.dialogOverlay} role="dialog" aria-modal="true" aria-label={title} onClick={onClose}>
      <div className={`${styles.dialog} ${children ? styles.dialogResizable : ""}`.trim()} onClick={(event) => event.stopPropagation()}>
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
      <Button disabled={!text.trim() || existing.some((prompt) => prompt.text.trim() === text.trim())} onClick={() => onSave({ label: label.trim(), text: text.trim() })}>{m.save}</Button>
    </>}>
      <label htmlFor="quick-prompt-name">{m.promptName}</label>
      <input id="quick-prompt-name" autoFocus className={styles.termInput} value={label} onChange={(e) => setLabel(e.target.value)} />
      <label htmlFor="quick-prompt-text">{m.promptText}</label>
      <textarea id="quick-prompt-text" className={styles.textInput} value={text} onChange={(e) => setText(e.target.value)} />
    </Shell>
  );
}
