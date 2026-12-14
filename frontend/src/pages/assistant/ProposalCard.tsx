import { BookOpen } from "lucide-react";
import { Fragment, useState, type MouseEvent, type ReactNode } from "react";
import type { AssistantProposal, OpProposal, RowProposal } from "@/bridge";
import { CheckIcon, ChevronDownIcon, CloseIcon, EditIcon, UndoIcon } from "@/components/Icon";
import { format, useMessages } from "@/locales";
import { splitDiff } from "../translation/AiReviewPanel";
import styles from "./Panels.module.css";

export type ResolveAction = "accept" | "reject" | "undo";
export type Resolve = (action: ResolveAction, ids: string[], editedDst?: string, expectedDst?: string) => void;

const CONTEXT_CHARS = 40;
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

function cardClass(selected: boolean, done: boolean): string {
  return [styles.card, done ? styles.cardDone : "", selected ? styles.cardSelected : ""].filter(Boolean).join(" ");
}

export function localId(segmentId: string): string {
  return segmentId.slice(segmentId.indexOf("/") + 1);
}

export function InlineDiff({ before, after, hunks }: { before: string; after: string; hunks?: [number, number, string][] }) {
  if (hunks && hunks.length > 1) {
    // Offsets count code points, as the backend does.
    const chars = Array.from(before);
    const cut = (start: number, end?: number) => chars.slice(start, end).join("");
    const head = cut(0, hunks[0][0]);
    const tail = cut(hunks[hunks.length - 1][1]);
    return (
      <p className={styles.inlineDiff} title={after}>
        {head.length > CONTEXT_CHARS ? `…${head.slice(-CONTEXT_CHARS)}` : head}
        {hunks.map(([start, end, text], index) => (
          <Fragment key={start}>
            {index > 0 ? cut(hunks[index - 1][1], start) : null}
            {end > start ? <del>{cut(start, end)}</del> : null}
            {text ? <ins>{text}</ins> : null}
          </Fragment>
        ))}
        {tail.length > CONTEXT_CHARS ? `${tail.slice(0, CONTEXT_CHARS)}…` : tail}
      </p>
    );
  }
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
  onLocate,
}: SelectableProps & {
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
    <article className={cardClass(selected, accepted)} data-unit={unitKey} onClick={(event) => !isControl(event) && onSelect(event)}>
      <div className={styles.cardHead}>
        {item.kind !== "text" && <span className={styles.cardTitle}>{headline(item, m)}</span>}
        {item.kind === "text" && !item.src?.trim() && <span className={styles.targetMeta}>{m.contextOnly}</span>}
        {item.kind === "text" && item.basis && (
          <span className={styles.confirmedTag} title={m.confirmedBy[item.basis]}>
            <CheckIcon size={11} />
            {m.confirmed}
          </span>
        )}
        {item.source_label ? (
          <span className={styles.targetMeta} title={item.source_label}>
            {item.source_label}
          </span>
        ) : null}
        {accepted ? <CheckIcon size={13} className={styles.doneMark} aria-label={m.accepted} /> : null}
        <span className={styles.cardActions}>
          {onLocate && <Action label={m.locate} onClick={onLocate}><BookOpen size={14} /></Action>}
          {item.kind === "text" && item.already_current ? <span className={styles.targetMeta}>{m.alreadyCurrent}</span> :
           item.kind === "text" && item.superseded_by ? <span className={styles.targetMeta}>{m.otherVersionTaken}</span> :
           item.status === "rejected" ? null : accepted ? (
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
                  onResolve("accept", ids, draft, current ?? undefined);
                  setDraft(null);
                }}
              >
                <CheckIcon size={14} />
              </Action>
            </>
          ) : (
            <>
              <Action label={conflict ? m.keepAsIs : `${m.reject} (2)`} disabled={busy} onClick={() => onResolve("reject", ids)}>
                <CloseIcon size={14} />
              </Action>
              {item.kind === "text" && (!conflict || (typeof current === "string" && !item.stale)) ? (
                <Action label={m.edit} disabled={busy} onClick={() => setDraft(conflict ? current ?? "" : item.suggested_dst)}>
                  <EditIcon size={14} />
                </Action>
              ) : null}
              {!conflict && <Action label={`${m.accept} (1)`} primary disabled={busy} onClick={() =>
                item.kind === "text" && item.alternative && current === item.original_dst
                  ? onResolve("accept", ids, item.suggested_dst, current)
                  : onResolve("accept", ids)}>
                <CheckIcon size={14} />
              </Action>}
            </>
          )}
        </span>
      </div>
      {conflict && item.kind === "text" && <div className={styles.doubtBasis}>
        {item.core_conflict && <p><strong>{m.core.relations}</strong> {item.term && item.term !== item.core_conflict && item.term + " → "}{item.core_conflict}</p>}
        <p><strong>{m.currentTranslation}</strong>{current ?? m.changedPassage}</p>
        <p><strong>{m.originalSuggestion}</strong></p>
        <InlineDiff before={item.original_dst} after={item.suggested_dst} hunks={item.hunks} />
      </div>}
      {(!conflict || draft !== null) && <Body item={item} draft={draft} onDraft={setDraft} />}
      {item.kind === "text" && item.src ? (
        <p className={styles.source} title={item.src}>
          {item.reference_kind === "candidate" && <strong>{m.core.candidate} · </strong>}{item.src}
        </p>
      ) : null}
      {item.reason ? <p className={styles.reason}>{item.reason}</p> : null}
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
    <article className={cardClass(selected, pending.length === 0)} data-unit={unitKey} onClick={(event) => !isControl(event) && onSelect(event)}>
      <div className={styles.cardHead}>
        <button type="button" className={styles.batchName} aria-expanded={expanded} onClick={onToggle} title={m.expand}>
          <ChevronDownIcon size={13} className={expanded ? styles.chevronOpen : styles.chevronRight} />
          <span>{name}</span>
          <span className={styles.count}>{done > 0 ? `${done}/${items.length}` : items.length}</span>
          {bases.length > 0 && (
            <span className={styles.confirmedTag} title={bases.map((basis) => m.confirmedBy[basis]).join(" · ")}>
              <CheckIcon size={11} />
              {m.confirmed}
            </span>
          )}
        </button>
        <span className={styles.cardActions}>
          {pending.length > 0 ? (
            <>
              <Action label={`${m.rejectAll} (2)`} disabled={busy} onClick={() => onResolve("reject", pending)}>
                <CloseIcon size={14} />
              </Action>
              <Action label={`${m.acceptAll} (1)`} primary disabled={busy} onClick={() => onResolve("accept", pending)}>
                <CheckIcon size={14} />
              </Action>
            </>
          ) : first?.status === "accepted" && items.some(item => item.change) ? (
            <Action label={m.undo} disabled={busy} onClick={() => onResolve("undo", items.map((item) => item.id))}>
              <UndoIcon size={14} />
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
