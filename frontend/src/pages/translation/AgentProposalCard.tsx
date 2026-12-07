import { useState, type MouseEvent } from "react";
import type { ReviewSuggestion } from "@/bridge";
import { Button } from "@/components/Button";
import { ChevronDownIcon } from "@/components/Icon";
import { IconButton } from "@/components/IconButton";
import { useMessages } from "@/locales";
import { splitDiff } from "./AiReviewPanel";
import styles from "./AgentPage.module.css";

export type ResolveAction = "accept" | "reject" | "undo";
export type Resolve = (action: ResolveAction, segmentIds: string[], editedDst?: string) => void;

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

function Diff({ before, after }: { before: string; after: string }) {
  const parts = splitDiff(before, after);
  return (
    <div className={styles.diff}>
      <div className={styles.diffBefore}>
        {parts.before[0]}
        <del>{parts.before[1]}</del>
        {parts.before[2]}
      </div>
      <div className={styles.diffAfter}>
        {parts.after[0]}
        <ins>{parts.after[1]}</ins>
        {parts.after[2]}
      </div>
    </div>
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
        {accepted ? <span className={styles.doneTag}>{m.accepted}</span> : null}
      </div>
      {source ? <p className={styles.source}>{source}</p> : null}
      {draft === null ? (
        <Diff before={suggestion.original_dst} after={suggestion.suggested_dst} />
      ) : (
        <textarea
          className={styles.editor}
          value={draft}
          rows={Math.min(8, Math.max(3, Math.ceil(draft.length / 22) + draft.split("\n").length - 1))}
          aria-label={m.edit}
          onChange={(event) => setDraft(event.target.value)}
        />
      )}
      {suggestion.reason ? <p className={styles.reason}>{suggestion.reason}</p> : null}
      <div className={styles.cardActions}>
        {accepted ? (
          <Button size="sm" variant="quiet" disabled={busy} onClick={() => onResolve("undo", ids)}>
            {m.undo}
          </Button>
        ) : draft !== null ? (
          <>
            <Button size="sm" variant="quiet" disabled={busy} onClick={() => setDraft(null)}>
              {m.cancel}
            </Button>
            <Button
              size="sm"
              disabled={busy || !draft.trim()}
              onClick={() => {
                onResolve("accept", ids, draft);
                setDraft(null);
              }}
            >
              {m.accept}
            </Button>
          </>
        ) : (
          <>
            <Button size="sm" variant="quiet" title={`${m.reject} (2)`} disabled={busy} onClick={() => onResolve("reject", ids)}>
              {m.reject}
            </Button>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => setDraft(suggestion.suggested_dst)}>
              {m.edit}
            </Button>
            <Button size="sm" title={`${m.accept} (1)`} disabled={busy} onClick={() => onResolve("accept", ids)}>
              {m.accept}
            </Button>
          </>
        )}
      </div>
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
  const first = items[0];

  return (
    <article
      className={cardClass(selected, pending.length === 0)}
      data-unit={unitKey}
      onClick={(event) => !isControl(event) && onSelect(event)}
    >
      <div className={styles.cardHead}>
        <span className={styles.batchName}>{name}</span>
        <span className={styles.count}>
          {items.length - pending.length > 0 ? `${items.length - pending.length} / ${items.length}` : items.length}
        </span>
        <IconButton
          label={m.expand}
          className={expanded ? styles.batchToggleOpen : styles.batchToggle}
          aria-expanded={expanded}
          onClick={onToggle}
        >
          <ChevronDownIcon size={14} />
        </IconButton>
      </div>
      {!expanded && first ? <Diff before={first.original_dst} after={first.suggested_dst} /> : null}
      {first?.reason ? <p className={styles.reason}>{first.reason}</p> : null}
      {pending.length > 0 ? (
        <div className={styles.cardActions}>
          <Button size="sm" variant="quiet" title={`${m.rejectAll} (2)`} disabled={busy} onClick={() => onResolve("reject", pending)}>
            {m.rejectAll}
          </Button>
          <Button size="sm" title={`${m.acceptAll} (1)`} disabled={busy} onClick={() => onResolve("accept", pending)}>
            {m.acceptAll}
          </Button>
        </div>
      ) : null}
    </article>
  );
}
