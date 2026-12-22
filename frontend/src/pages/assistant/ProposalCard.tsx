import { AskButton } from "./DiscussionContext";
import { BookOpen, Check, ChevronDown, ChevronRight, Pencil, Undo2, X } from "lucide-react";
import { useState, type MouseEvent, type ReactNode } from "react";
import type { AssistantProposal, OpProposal, RowProposal } from "@/bridge";
import { IconButton } from "@/components/IconButton";
import { format, useMessages } from "@/locales";
import { comparisonParts } from "./comparisonParts";
import styles from "./Panels.module.css";

export type ResolveAction = "accept" | "reject" | "undo";
export type Resolve = (action: ResolveAction, ids: string[], editedDst?: string, expectedDst?: string) => void;

const SHOWN_FILES = 3;

interface SelectableProps {
  selected: boolean;
  onSelect: (event: MouseEvent) => void;
  busy: boolean;
  onResolve: Resolve;
}

function isControl(event: MouseEvent): boolean {
  return (event.target as HTMLElement).closest("button, textarea, a") !== null;
}

export function cardEvents(onSelect: (event: MouseEvent) => void) {
  return {
    // Shift-click picks a range of cards; without this it would also stretch a text selection.
    onMouseDown: (event: MouseEvent) => {
      if (event.shiftKey && !isControl(event)) event.preventDefault();
    },
    onClick: (event: MouseEvent) => {
      if (isControl(event) || (!event.shiftKey && window.getSelection()?.isCollapsed === false)) return;
      onSelect(event);
    },
  };
}

function cardClass(selected: boolean, done: boolean): string {
  return [styles.card, done ? styles.cardDone : "", selected ? styles.cardSelected : ""].filter(Boolean).join(" ");
}

export function localId(segmentId: string): string {
  return segmentId.slice(segmentId.indexOf("/") + 1);
}

export function InlineDiff({ before, after, hunks }: { before: string; after: string; hunks?: [number, number, string][] }) {
  const m = useMessages().assistant;
  const parts = comparisonParts(before, after, hunks);
  return (
    <div className={styles.inlineDiff}>
      {before && <p className={styles.diffOld} aria-label={m.diffBefore} title={before}>
        {parts.map(({ before, after }, i) => before !== after && before ? <del key={i}>{before}</del> : before)}
      </p>}
      {after && <p className={styles.diffNew} aria-label={m.diffAfter} title={after}>
        {parts.map(({ before, after }, i) => before !== after && after ? <ins key={i}>{after}</ins> : after)}
      </p>}
    </div>
  );
}

export function RowDiff({ item }: { item: Pick<RowProposal, "before" | "after" | "headers"> }) {
  const m = useMessages().assistant;
  const width = Math.max(item.headers.length, item.before?.length ?? 0, item.after?.length ?? 0);
  const cells = Array.from({ length: width }, (_, index) => ({
    header: item.headers[index] || format(m.column, { n: index + 1 }),
    before: item.before?.[index] ?? "",
    after: item.after?.[index] ?? "",
  })).filter((cell) => cell.before || cell.after);
  return (
    <dl className={styles.rowDiff}>
      {cells.map((cell) => (
        <div key={cell.header} className={styles.rowCell}>
          <dt>{cell.header}</dt>
          <dd>
            {item.before && item.after ? (
              cell.before === cell.after ? (
                cell.before
              ) : (
                <InlineDiff before={cell.before} after={cell.after} />
              )
            ) : item.after ? (
              <ins>{cell.after}</ins>
            ) : (
              <del>{cell.before}</del>
            )}
          </dd>
        </div>
      ))}
    </dl>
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
    <IconButton label={label} className={primary ? styles.accept : undefined} disabled={disabled} onClick={onClick}>
      {children}
    </IconButton>
  );
}

function headline(item: RowProposal | OpProposal, m: ReturnType<typeof useMessages>["assistant"]): string {
  if (item.kind === "row") return item.before && item.after ? m.rowUpdate : item.after ? m.rowAdd : m.rowDelete;
  return m.operations[item.operation as keyof typeof m.operations] ?? item.operation;
}

function Body({ item, draft, onDraft }: { item: AssistantProposal; draft: string | null; onDraft: (text: string) => void }) {
  const m = useMessages().assistant;
  if (item.kind === "row") return <RowDiff item={item} />;
  if (item.kind === "op") return <OpBody item={item} />;
  if (draft !== null) {
    return (
      <textarea
        className={styles.editor}
        value={draft}
        rows={Math.min(8, Math.max(3, Math.ceil(draft.length / 22) + draft.split("\n").length - 1))}
        aria-label={m.edit}
        onChange={(event) => onDraft(event.target.value)}
      />
    );
  }
  return <InlineDiff before={item.original_dst} after={item.suggested_dst} hunks={item.hunks} />;
}

export function OpBody({ item }: { item: Pick<OpProposal, "files" | "options" | "count"> }) {
  const m = useMessages().assistant;
  const more = item.files.length - SHOWN_FILES;
  const { hashes, books, output, ...parameters } = item.options ?? {};
  return (
    <div className={styles.opBody}>
      {typeof output === "string" && <div>{output}</div>}
      {format(m.opCount, { n: item.count })}
      {item.files.length > 0 ? ` · ${item.files.slice(0, SHOWN_FILES).join("、")}${more > 0 ? format(m.moreFiles, { n: more }) : ""}` : ""}
      {Object.keys(parameters).length > 0 && <details><summary>{m.opDetails}</summary><pre>{JSON.stringify(parameters, null, 2)}</pre></details>}
    </div>
  );
}

export function ProposalCard({
  item,
  unitKey,
  selected,
  onSelect,
  busy,
  onResolve,
  onLocate, selector,
}: SelectableProps & {
  selector?: ReactNode;
  item: AssistantProposal;
  unitKey: string;
  onLocate?: () => void;
}) {
  const m = useMessages().assistant;
  const [draft, setDraft] = useState<string | null>(null);
  const accepted = item.status === "accepted";
  const conflict = item.kind === "text" && item.status === "pending" && !item.alternative && (item.conflict_dst !== undefined || item.core_conflict || item.stale);
  const current = item.kind === "text" ? (item.conflict_dst === undefined && item.core_conflict ? item.original_dst : item.conflict_dst) : null;
  const ids = [item.id];

  return (
    <article className={cardClass(selected, accepted)} data-unit={unitKey} {...cardEvents(onSelect)}>
      <div className={styles.proposalRow}>
        {selector}
        <div className={styles.proposalMain}>
          <div className={styles.proposalTags}>
            {item.kind !== "text" && <span className={styles.cardTitle}>{headline(item, m)}</span>}
            {item.kind === "text" && !item.src?.trim() && <span className={styles.targetMeta}>{m.contextOnly}</span>}
            {item.kind === "text" && item.basis && (
              <span className={styles.confirmedTag} title={m.confirmedBy[item.basis]}>
                <Check size={11} />
                {m.confirmed}
              </span>
            )}
          </div>
          {conflict && item.kind === "text" && <div className={styles.doubtBasis}>
            {item.core_conflict && <p><strong>{m.core.relations}</strong> {item.term && item.term !== item.core_conflict && item.term + " → "}{item.core_conflict}</p>}
            <p><strong>{m.currentTranslation}</strong>{current ?? m.changedPassage}</p>
            <p><strong>{m.originalSuggestion}</strong></p>
            <InlineDiff before={item.original_dst} after={item.suggested_dst} hunks={item.hunks} />
          </div>}
          {(!conflict || draft !== null) && <Body item={item} draft={draft} onDraft={setDraft} />}
          {item.reason || (item.kind === "text" && item.src) ? (
            <div className={styles.proposalBasis}>
              {item.reason ? <p className={styles.reason}>{item.reason}</p> : null}
              {item.kind === "text" && item.src ? (
                <p className={styles.source} title={item.src}>
                  {item.reference_kind === "candidate" && <strong>{m.core.candidate} · </strong>}{item.src}
                </p>
              ) : null}
            </div>
          ) : null}
        </div>
        {accepted ? <Check size={13} className={styles.doneMark} aria-label={m.accepted} /> : null}
        <span className={styles.cardActions}>
          {item.kind === "text" && <AskButton threadKey={"proposal:" + item.id} />}
          {onLocate && <Action label={m.locate} onClick={onLocate}><BookOpen size={16} /></Action>}
          {item.kind === "text" && item.already_current ? <span className={styles.targetMeta}>{m.alreadyCurrent}</span> :
           item.kind === "text" && item.superseded_by ? <span className={styles.targetMeta}>{m.otherVersionTaken}</span> :
           item.status === "rejected" ? null : accepted ? (
            <Action label={m.undo} disabled={busy} onClick={() => onResolve("undo", ids)}>
              <Undo2 size={16} />
            </Action>
          ) : draft !== null ? (
            <>
              <Action label={m.cancel} disabled={busy} onClick={() => setDraft(null)}>
                <X size={16} />
              </Action>
              <Action
                label={m.accept}
                primary
                disabled={busy || !draft.trim()}
                onClick={() => {
                  onResolve("accept", ids, draft, current ?? undefined);
                  setDraft(null);
                }}
              >
                <Check size={16} />
              </Action>
            </>
          ) : (
            <>
              {item.kind === "text" && (!conflict || (typeof current === "string" && !item.stale)) ? (
                <Action label={m.edit} disabled={busy} onClick={() => setDraft(conflict ? current ?? "" : item.suggested_dst)}>
                  <Pencil size={16} />
                </Action>
              ) : null}
              <Action label={conflict ? m.keepAsIs : `${m.reject} (2)`} disabled={busy} onClick={() => onResolve("reject", ids)}>
                <X size={16} />
              </Action>
              {!conflict && <Action label={`${m.accept} (1)`} primary disabled={busy} onClick={() =>
                item.kind === "text" && item.alternative && current === item.original_dst
                  ? onResolve("accept", ids, item.suggested_dst, current)
                  : onResolve("accept", ids)}>
                <Check size={16} />
              </Action>}
            </>
          )}
        </span>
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
  items: AssistantProposal[];
  unitKey: string;
  expanded: boolean;
  onToggle: () => void;
}) {
  const m = useMessages().assistant;
  const pending = items.filter((item) => item.status === "pending").map((item) => item.id);
  const done = items.length - pending.length;
  const first = items[0];
  const bases = items.every((item) => item.kind === "text" && item.basis)
    ? [...new Set(items.map((item) => (item.kind === "text" ? item.basis! : "decision")))]
    : [];

  return (
    <article className={cardClass(selected, pending.length === 0)} data-unit={unitKey} {...cardEvents(onSelect)}>
      <div className={styles.cardHead}>
        <button type="button" className={styles.batchName} aria-expanded={expanded} onClick={onToggle} title={m.expand}>
          {expanded ? <ChevronDown size={14} aria-hidden /> : <ChevronRight size={14} aria-hidden />}
          <span>{name}</span>
          <span className={styles.count}>{done > 0 ? `${done}/${items.length}` : items.length}</span>
          {bases.length > 0 && (
            <span className={styles.confirmedTag} title={bases.map((basis) => m.confirmedBy[basis]).join(" · ")}>
              <Check size={11} />
              {m.confirmed}
            </span>
          )}
        </button>
        <span className={styles.cardActions}>
          {pending.length > 0 ? (
            <>
              <Action label={`${m.rejectAll} (2)`} disabled={busy} onClick={() => onResolve("reject", pending)}>
                <X size={16} />
              </Action>
              <Action label={`${m.acceptAll} (1)`} primary disabled={busy} onClick={() => onResolve("accept", pending)}>
                <Check size={16} />
              </Action>
            </>
          ) : first?.status === "accepted" && items.some(item => item.change) ? (
            <Action label={m.undo} disabled={busy} onClick={() => onResolve("undo", items.map((item) => item.id))}>
              <Undo2 size={16} />
            </Action>
          ) : null}
        </span>
      </div>
      {!expanded && first?.kind === "text" && !first.src?.trim() && <span className={styles.targetMeta}>{m.contextOnly}</span>}
      {!expanded && first ? <Body item={first} draft={null} onDraft={() => undefined} /> : null}
      {first?.reason ? <p className={styles.reason}>{first.reason}</p> : null}
    </article>
  );
}
