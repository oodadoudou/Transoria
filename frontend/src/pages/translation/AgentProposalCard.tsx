import { useState, type MouseEvent, type ReactNode } from "react";
import type { ReviewSuggestion } from "@/bridge";
import { CheckIcon, ChevronDownIcon, CloseIcon, EditIcon, UndoIcon } from "@/components/Icon";
import { useMessages } from "@/locales";
import { splitDiff } from "./AiReviewPanel";
import styles from "./AgentPage.module.css";

export type ResolveAction = "accept" | "reject" | "undo";
export type Resolve = (action: ResolveAction, segmentIds: string[], editedDst?: string) => void;

const CONTEXT_CHARS = 40;

interface SelectableProps {
  selected: boolean;
  onSelect: (event: MouseEvent) => void;
  busy: boolean;
  onResolve: Resolve;
}

function isControl(event: MouseEvent): boolean {
  return (event.target as HTMLElement).closest("button, textarea, a") !== null;
}

function cardClass(selected: boolean, done: boolean): string {
  return [styles.card, done ? styles.cardDone : "", selected ? styles.cardSelected : ""].filter(Boolean).join(" ");
}

function InlineDiff({ before, after }: { before: string; after: string }) {
  const parts = splitDiff(before, after);
  const head = parts.before[0];
  const tail = parts.before[2];
  return (
    <p className={styles.inlineDiff} title={after}>
      {head.length > CONTEXT_CHARS ? `…${head.slice(-CONTEXT_CHARS)}` : head}
      {parts.before[1] ? <del>{parts.before[1]}</del> : null}
      {parts.after[1] ? <ins>{parts.after[1]}</ins> : null}
      {tail.length > CONTEXT_CHARS ? `${tail.slice(0, CONTEXT_CHARS)}…` : tail}
    </p>
  );
}

export function Action({
  label,
  onClick,
  disabled,
  primary,
  children,
}: {
  label: string;
  onClick: () => void;
  disabled?: boolean;
  primary?: boolean;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      className={primary ? styles.actionPrimary : styles.action}
      aria-label={label}
      title={label}
      disabled={disabled}
      onClick={onClick}
    >
      {children}
    </button>
  );
}

export function ProposalCard({
  suggestion,
  source,
  unitKey,
  selected,
  onSelect,
  busy,
  onResolve,
  onLocate,
}: SelectableProps & {
  suggestion: ReviewSuggestion;
  source: string;
  unitKey: string;
  onLocate: (segmentId: string) => void;
}) {
  const m = useMessages().translation.agentPage;
  const [draft, setDraft] = useState<string | null>(null);
  const accepted = suggestion.status === "accepted";
  const ids = [suggestion.segment_id];

  return (
    <article
      className={cardClass(selected, accepted)}
      data-unit={unitKey}
      onClick={(event) => !isControl(event) && onSelect(event)}
    >
      <div className={styles.cardHead}>
        <button
          type="button"
          className={styles.segmentLink}
          title={m.locate}
          onClick={() => onLocate(suggestion.segment_id)}
        >
          {suggestion.segment_id}
        </button>
        {accepted ? <CheckIcon size={13} className={styles.doneMark} aria-label={m.accepted} /> : null}
        <span className={styles.cardActions}>
          {accepted ? (
            <Action label={m.undo} disabled={busy} onClick={() => onResolve("undo", ids)}>
              <UndoIcon size={14} />
            </Action>
          ) : draft !== null ? (
            <>
              <Action label={m.cancel} disabled={busy} onClick={() => setDraft(null)}>
                <CloseIcon size={14} />
              </Action>
              <Action
                label={m.accept}
                primary
                disabled={busy || !draft.trim()}
                onClick={() => {
                  onResolve("accept", ids, draft);
                  setDraft(null);
                }}
              >
                <CheckIcon size={14} />
              </Action>
            </>
          ) : (
            <>
              <Action label={`${m.reject} (2)`} disabled={busy} onClick={() => onResolve("reject", ids)}>
                <CloseIcon size={14} />
              </Action>
              <Action label={m.edit} disabled={busy} onClick={() => setDraft(suggestion.suggested_dst)}>
                <EditIcon size={14} />
              </Action>
              <Action label={`${m.accept} (1)`} primary disabled={busy} onClick={() => onResolve("accept", ids)}>
                <CheckIcon size={14} />
              </Action>
            </>
          )}
        </span>
      </div>
      {draft === null ? (
        <InlineDiff before={suggestion.original_dst} after={suggestion.suggested_dst} />
      ) : (
        <textarea
          className={styles.editor}
          value={draft}
          rows={Math.min(8, Math.max(3, Math.ceil(draft.length / 22) + draft.split("\n").length - 1))}
          aria-label={m.edit}
          onChange={(event) => setDraft(event.target.value)}
        />
      )}
      {source ? (
        <p className={styles.source} title={source}>
          {source}
        </p>
      ) : null}
      {suggestion.reason ? <p className={styles.reason}>{suggestion.reason}</p> : null}
    </article>
  );
}

export function BatchCard({
  name,
  items,
  unitKey,
  expanded,
  onToggle,
  selected,
  onSelect,
  busy,
  onResolve,
}: SelectableProps & {
  name: string;
  items: ReviewSuggestion[];
  unitKey: string;
  expanded: boolean;
  onToggle: () => void;
}) {
  const m = useMessages().translation.agentPage;
  const pending = items.filter((item) => item.status === "pending").map((item) => item.segment_id);
  const done = items.length - pending.length;
  const first = items[0];

  return (
    <article
      className={cardClass(selected, pending.length === 0)}
      data-unit={unitKey}
      onClick={(event) => !isControl(event) && onSelect(event)}
    >
      <div className={styles.cardHead}>
        <button type="button" className={styles.batchName} aria-expanded={expanded} onClick={onToggle} title={m.expand}>
          <ChevronDownIcon size={13} className={expanded ? styles.chevronOpen : styles.chevronRight} />
          <span>{name}</span>
          <span className={styles.count}>{done > 0 ? `${done}/${items.length}` : items.length}</span>
        </button>
        {pending.length > 0 ? (
          <span className={styles.cardActions}>
            <Action label={`${m.rejectAll} (2)`} disabled={busy} onClick={() => onResolve("reject", pending)}>
              <CloseIcon size={14} />
            </Action>
            <Action label={`${m.acceptAll} (1)`} primary disabled={busy} onClick={() => onResolve("accept", pending)}>
              <CheckIcon size={14} />
            </Action>
          </span>
        ) : null}
      </div>
      {!expanded && first ? <InlineDiff before={first.original_dst} after={first.suggested_dst} /> : null}
      {first?.reason ? <p className={styles.reason}>{first.reason}</p> : null}
    </article>
  );
}
