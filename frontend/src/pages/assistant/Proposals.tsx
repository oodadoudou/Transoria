import { discussionKey } from "./discussionTopic";
import { AskButton, DiscussionContext } from "./DiscussionContext";
import { ArrowLeft, BookA, Check, Copy, MessageCircleQuestion, Pencil, X } from "lucide-react";
import { useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, type MouseEvent, type ReactNode } from "react";
import type { AssistantProposal, AssistantUncertainty, ReviewIssue, TextProposal } from "@/bridge";
import { Button } from "@/components/Button";
import { CheckboxRow } from "@/components/CheckboxRow";
import { IconButton } from "@/components/IconButton";
import { Select } from "@/components/Select";
import { format, useMessages } from "@/locales";
import { useCopy } from "./CopyMessageButton";
import { doubtContent, doubtText } from "./doubtText";
import { nameReplacement } from "./nameReplacement";
import { proposalText } from "./proposalText";
import { MiniMarkdown } from "./MiniMarkdown";
import { splitDiff } from "../translation/AiReviewPanel";
import { Action, BatchCard, ProposalCard, type Resolve } from "./ProposalCard";
import { ReviewSlot } from "./ReviewSlot";
import { proposalCounts, reviewLabel, readReviewView, saveReviewView, type ReviewFilter, type ReviewTab } from "./reviewView";
import styles from "./Panels.module.css";

export type ResolveUncertainty = (
  id: string,
  action: "keep" | "edit" | "decide_term" | "confirm_relation",
  extra?: {
    relation?: string;
    dst?: string; term_src?: string; term_dst?: string; note?: string; work?: string; scope?: "work" | "global";
    same_person?: boolean;
  },
) => void;

export type ReviewOutline = { key: string; title: string; count: number }[];

interface ProposalsProps {
  sessionId: string;
  rejected: AssistantProposal[];
  notice: string | null;
  blocked: boolean;
  proposals: AssistantProposal[];
  uncertainties?: AssistantUncertainty[];
  tab: ReviewTab;
  onTab: (tab: ReviewTab) => void;
  headerActions?: ReactNode;
  onOutline?: (sections: ReviewOutline) => void;
  busy: boolean;
  onResolve: Resolve;
  onResolveUncertainty?: ResolveUncertainty;
  onAcceptQuestions: (items: AssistantUncertainty[]) => void;
  locateFor?: (item: TextProposal) => (() => void) | undefined;
  onClose: () => void;
}

const ISSUE_ORDER: ReviewIssue[] = ["name", "gender", "pronoun", "omission", "mistranslation", "address", "style", "residue", "other"];

const FIRST_CARDS = 12;
const CARD_HEIGHT = 132;
const QUESTION_HEIGHT = 190;
const SAVE_SCROLL_MS = 200;

function unitNode(list: Element | null, key: string) {
  return list?.querySelector<HTMLElement>(`[data-unit="${CSS.escape(key)}"]`);
}

type Entry = { kind: "single"; item: AssistantProposal } | { kind: "batch"; name: string; items: AssistantProposal[] };

interface Section {
  key: string;
  title: string;
  items: AssistantProposal[];
  entries: Entry[];
}

interface Unit {
  key: string;
  ids: string[];
}

function sectionKey(item: AssistantProposal, multiBook: boolean): string {
  if (item.kind !== "text") return `${item.kind}:${item.source}`;
  const issue = item.group_issue ?? (ISSUE_ORDER.includes(item.issue) ? item.issue : "other");
  return multiBook ? `text:${item.source}:${issue}` : `text:${issue}`;
}

function rank(key: string): number {
  const issue = key.split(":").at(-1) as ReviewIssue;
  return key.startsWith("text:") ? ISSUE_ORDER.indexOf(issue) : key.startsWith("row:") ? 100 : 200;
}

export function buildSections(
  proposals: AssistantProposal[],
  titleOf: (item: AssistantProposal, multiBook: boolean) => string,
): Section[] {
  const multiBook = new Set(proposals.filter((item) => item.kind === "text").map((item) => item.source)).size > 1;
  const sections = new Map<string, Section>();
  const batches = new Map<string, AssistantProposal[]>();
  const names = new Map<string, { key: string; label: string }>();
  const totals = new Map<string, number>();
  for (const item of proposals) {
    if (item.kind !== "text" || item.group) continue;
    const label = nameReplacement(item);
    if (!label) continue;
    const key = JSON.stringify([item.source, item.term, label, item.status, item.reference_kind]);
    names.set(item.id, { key, label });
    totals.set(key, (totals.get(key) ?? 0) + 1);
  }
  for (const item of proposals) {
    const key = sectionKey(item, multiBook);
    let section = sections.get(key);
    if (!section) {
      section = { key, title: titleOf(item, multiBook), items: [], entries: [] };
      sections.set(key, section);
    }
    section.items.push(item);
    const match = names.get(item.id);
    const inferred = match && (totals.get(match.key) ?? 0) > 1 ? match : null;
    const group = item.kind === "op" ? "" : item.group || inferred?.label;
    if (!group) {
      section.entries.push({ kind: "single", item });
      continue;
    }
    const term = item.kind === "text" && item.group_issue === "name" ? item.term : "";
    const batchId = inferred?.key ?? JSON.stringify([key, group, term, item.kind === "text" && !!item.group_issue]);
    const members = batches.get(batchId);
    if (members) {
      members.push(item);
    } else {
      const created = [item];
      batches.set(batchId, created);
      section.entries.push({ kind: "batch", name: group, items: created });
    }
  }
  return [...sections.values()].sort((a, b) => rank(a.key) - rank(b.key) || a.key.localeCompare(b.key));
}

function batchKey(name: string, items: AssistantProposal[]): string {
  return `group:${items[0]?.id ?? ""}:${name}`;
}

function isTyping(target: EventTarget | null): boolean {
  const element = target as HTMLElement | null;
  return !!element && (element.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(element.tagName));
}

export function Proposals({
  sessionId, rejected, notice, blocked,
  proposals,
  uncertainties = [],
  tab,
  onTab,
  headerActions,
  onOutline,
  busy,
  onResolve,
  onResolveUncertainty, onAcceptQuestions,
  locateFor,
  onClose,
}: ProposalsProps) {
  const messages = useMessages();
  const m = messages.assistant;
  const issues = messages.translation.proofreadingPage.aiReviewIssues;
  const [view] = useState(() => readReviewView(sessionId));
  const [filter, setFilter] = useState<ReviewFilter>(view.filter);
  const [expanded, setExpanded] = useState(() => new Set(view.expanded));
  const [selected, setSelected] = useState(() => new Set(view.selected));
  const [anchor, setAnchor] = useState(view.anchor);
  useEffect(() => {
    saveReviewView(sessionId, { selected: [...selected], anchor });
  }, [sessionId, selected, anchor]);
  const listRef = useRef<HTMLDivElement>(null);
  const openUncertainties = uncertainties.filter((item) => item.status === "open").length;
  const doubts = [...uncertainties].sort((a, b) => Number(a.status !== "open") - Number(b.status !== "open"));
  const counts = useMemo(() => proposalCounts(proposals, rejected), [proposals, rejected]);
  const { choices, conflicts, visible } = useMemo(() => {
    const choices = new Map<string, TextProposal[]>();
    const conflicts: TextProposal[] = [];
    const visible: AssistantProposal[] = [];
    if (filter === "rejected") return { choices, conflicts, visible: rejected };
    for (const item of proposals) {
      if (item.status !== filter) continue;
      if (item.kind !== "text" || filter !== "pending") {
        visible.push(item);
      } else if (item.alternative) {
        const group = choices.get(item.segment_id) ?? [];
        group.push(item);
        choices.set(item.segment_id, group);
      } else if (item.conflict_dst !== undefined || item.core_conflict || item.stale) {
        conflicts.push(item);
      } else {
        visible.push(item);
      }
    }
    return { choices, conflicts, visible };
  }, [filter, proposals, rejected]);
  const briefNotice = notice && !notice.includes("\n") && notice.length <= 64;
  const positionKey = tab === "uncertainties" ? tab : filter;
  const restored = useRef("");
  const resume = useMemo(() => readReviewView(sessionId).resume[positionKey], [sessionId, positionKey]);
  const count = tab === "uncertainties" ? uncertainties.length : counts[filter];
  useLayoutEffect(() => {
    if (!count || !listRef.current || restored.current === positionKey) return;
    const node = listRef.current;
    const saved = readReviewView(sessionId);
    const target = saved.offsets[positionKey] ?? 0;
    const restore = () => {
      if (target > 0 && node.scrollHeight <= node.clientHeight) return false;
      const unit = target > 0 && resume ? unitNode(node, resume.unit) : null;
      node.scrollTop = unit
        ? node.scrollTop + unit.getBoundingClientRect().top - node.getBoundingClientRect().top + resume!.past
        : target;
      restored.current = positionKey;
      return true;
    };
    if (restore()) return;
    // The desktop webview may lay out a portal before its scroll container is sized.
    const observer = new ResizeObserver(() => {
      if (restore()) observer.disconnect();
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, [sessionId, positionKey, count]);
  const scrollTimer = useRef(0);
  const saveScroll = () => {
    window.clearTimeout(scrollTimer.current);
    scrollTimer.current = 0;
    const node = listRef.current;
    if (!node || restored.current !== positionKey) return;
    const top = node.getBoundingClientRect().top;
    const first = [...node.querySelectorAll<HTMLElement>("[data-unit]")].find((unit) => unit.getBoundingClientRect().bottom > top);
    saveReviewView(sessionId, {
      offsets: { [positionKey]: node.scrollTop },
      ...(first && { resume: { [positionKey]: { unit: first.dataset.unit!, past: top - first.getBoundingClientRect().top } } }),
    });
  };
  const rememberScroll = () => {
    if (!scrollTimer.current) scrollTimer.current = window.setTimeout(() => saveScrollRef.current(), SAVE_SCROLL_MS);
  };
  const saveScrollRef = useRef(saveScroll);
  saveScrollRef.current = saveScroll;
  useLayoutEffect(() => () => {
    if (scrollTimer.current) saveScrollRef.current();
  }, []);
  const changeView = (nextTab: ReviewTab, nextFilter = filter) => {
    if (nextTab === tab && nextFilter === filter) return;
    if (scrollTimer.current) saveScroll();
    restored.current = "";
    setSelected(new Set());
    setAnchor(null);
    onTab(nextTab);
    setFilter(nextFilter);
    saveReviewView(sessionId, { tab: nextTab, filter: nextFilter });
  };
  const sections = useMemo(
    () =>
      buildSections(visible, (item, multiBook) => {
        if (item.kind === "row") return item.source_label || m.table;
        if (item.kind === "op") return `${m.epubOps} · ${item.source_label}`;
        const issue = issues[item.group_issue ?? (ISSUE_ORDER.includes(item.issue) ? item.issue : "other")];
        return multiBook ? `${item.source_label} · ${issue}` : issue;
      }),
    [visible, issues, m.table, m.epubOps],
  );
  useEffect(() => {
    onOutline?.(sections.map((section) => ({ key: section.key, title: section.title, count: section.items.length })));
  }, [sections, onOutline]);
  const status = useMemo(() => new Map(proposals.map((item) => [item.id, item.status])), [proposals]);
  const pendingCount = counts.pending;
  const complete = filter === "pending" && !pendingCount && counts.accepted + counts.rejected > 0;

  const units = useMemo(() => {
    const list: Unit[] = [...[...choices.values()].flat(), ...conflicts].map(({ id }) => ({ key: id, ids: [id] }));
    for (const section of sections) {
      for (const entry of section.entries) {
        if (entry.kind === "single") {
          list.push({ key: entry.item.id, ids: [entry.item.id] });
          continue;
        }
        const key = batchKey(entry.name, entry.items);
        list.push({ key, ids: entry.items.map((item) => item.id) });
        if (expanded.has(key)) {
          for (const item of entry.items) list.push({ key: item.id, ids: [item.id] });
        }
      }
    }
    return list;
  }, [choices, conflicts, sections, expanded]);

  const idsByUnit = useMemo(() => new Map(units.map((unit) => [unit.key, unit.ids])), [units]);
  const pendingIn = (keys: Iterable<string>) => {
    const ids = new Set<string>();
    for (const key of keys) {
      for (const id of idsByUnit.get(key) ?? []) {
        if (status.get(id) === "pending") ids.add(id);
      }
    }
    return [...ids];
  };

  const select = (key: string, event: { shiftKey: boolean; metaKey: boolean; ctrlKey: boolean }) => {
    const keys = units.map((unit) => unit.key);
    if (event.shiftKey && anchor && keys.includes(anchor)) {
      const [from, to] = [keys.indexOf(anchor), keys.indexOf(key)].sort((a, b) => a - b);
      setSelected(new Set(keys.slice(from, to + 1)));
      return;
    }
    if (event.metaKey || event.ctrlKey) {
      setSelected((current) => {
        const next = new Set(current);
        if (next.has(key)) next.delete(key);
        else next.add(key);
        return next;
      });
    } else {
      setSelected(new Set([key]));
    }
    setAnchor(key);
  };

  const resolveSelected = (action: "accept" | "reject") => {
    const ids = pendingIn(selected);
    if (ids.length === 0 || busy) return;
    const keys = units.map((unit) => unit.key);
    const last = Math.max(...[...selected].map((key) => keys.indexOf(key)));
    const next = units.slice(last + 1).find((unit) => unit.ids.some((id) => status.get(id) === "pending" && !ids.includes(id)));
    onResolve(action, ids);
    setSelected(next ? new Set([next.key]) : new Set());
    setAnchor(next?.key ?? null);
  };

  const follow = useRef<string | null>(null);
  useLayoutEffect(() => {
    if (!anchor || follow.current !== anchor) return;
    follow.current = null;
    unitNode(listRef.current, anchor)?.scrollIntoView({ block: "nearest" });
  }, [anchor]);

  const keyboard = tab === "proposals" && filter === "pending";
  const latest = useRef({ units, selected, anchor, resolveSelected, select, onClose, keyboard, blocked });
  latest.current = { units, selected, anchor, resolveSelected, select, onClose, keyboard, blocked };

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented || isTyping(event.target) || event.altKey || latest.current.blocked) return;
      if (document.querySelector('[aria-modal="true"], dialog[open]')) return;
      const { units: list, selected: chosen, anchor: from, resolveSelected: resolveNow, select: pick, onClose: close } = latest.current;
      if (event.key === "Escape") {
        event.preventDefault();
        if (chosen.size > 0) setSelected(new Set());
        else close();
        return;
      }
      if (!latest.current.keyboard) return;
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "a") {
        event.preventDefault();
        setSelected(new Set(list.map((unit) => unit.key)));
        return;
      }
      if (event.key === "1" || event.key === "2") {
        if (chosen.size === 0) return;
        event.preventDefault();
        resolveNow(event.key === "1" ? "accept" : "reject");
        return;
      }
      const step = event.key === "ArrowDown" || event.key === "j" ? 1 : event.key === "ArrowUp" || event.key === "k" ? -1 : 0;
      if (step === 0 || list.length === 0 || event.metaKey || event.ctrlKey) return;
      event.preventDefault();
      const keys = list.map((unit) => unit.key);
      const cursor = from && keys.includes(from) ? keys.indexOf(from) : step > 0 ? -1 : keys.length;
      const target = keys[Math.min(keys.length - 1, Math.max(0, cursor + step))];
      if (event.shiftKey) {
        const anchorKey = from && keys.includes(from) ? from : target;
        const [start, end] = [keys.indexOf(anchorKey), keys.indexOf(target)].sort((a, b) => a - b);
        setSelected(new Set([...chosen, ...keys.slice(start, end + 1)]));
        setAnchor(target);
      } else {
        pick(target, { shiftKey: false, metaKey: false, ctrlKey: false });
      }
      const node = unitNode(listRef.current, target);
      if (node) node.scrollIntoView({ block: "nearest" });
      else follow.current = target;
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const openDiscussion = useContext(DiscussionContext);
  const pendingSelected = pendingIn(selected).length;
  const questionKey = (q: AssistantUncertainty) => "question:" + q.id + ":" + q.segment_id;
  const openQuestions = uncertainties.filter(q => q.status === "open" && (!q.alignment_end_id || q.alignment_end_id === q.segment_id));
  const checked = openQuestions.filter(q => selected.has(questionKey(q)));
  const targets = (checked.length ? checked : openQuestions).filter(q => q.bulk_dst);
  const eligible = targets.length;
  const copy = useCopy();
  const copyDoubts = (items: AssistantUncertainty[]) => void copy(items.map((item) => doubtText(item, m)).join("\n\n"));
  const chosenIds = new Set([...selected].flatMap(k => idsByUnit.get(k) ?? [k]));
  const shown = [...[...choices.values()].flat(), ...conflicts,
    ...sections.flatMap((section) => section.entries.flatMap((entry) => entry.kind === "single" ? [entry.item] : entry.items))];
  const picked = shown.filter((item) => chosenIds.has(item.id));
  const copyProposals = (items: AssistantProposal[]) => void copy(items.map((item) => proposalText(item, m)).join("\n\n"));
  const keysToAsk = tab === "uncertainties" ? checked.map(questionKey)
    : picked.filter((item) => item.kind === "text").map((item) => "proposal:" + item.id);
  const askSelected = openDiscussion && keysToAsk.length > 0 ? (
    <Button variant="ghost" icon={<MessageCircleQuestion size={16} />} disabled={busy} onClick={() => openDiscussion(discussionKey(keysToAsk))}>
      {m.askAgain}
    </Button>
  ) : null;
  const check = (key: string) => (
    <input type="checkbox" className={styles.reviewCheck} aria-label={m.askSelect} checked={selected.has(key)}
      onClick={event => event.stopPropagation()}
      onChange={() => select(key, { metaKey: true, ctrlKey: false, shiftKey: false })} />
  );
  const toggle = (key: string) => {
    const next = new Set(expanded);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    setExpanded(next);
    saveReviewView(sessionId, { expanded: [...next] });
  };
  const onSelectOf = (key: string) => (event: MouseEvent) => select(key, event);
  let drawn = 0;
  const slot = (key: string, unit: string, content: () => ReactNode, height = CARD_HEIGHT) => (
    <ReviewSlot key={key} height={height} eager={drawn++ < FIRST_CARDS} pinned={unit === anchor || unit === resume?.unit}>
      {content}
    </ReviewSlot>
  );
  const card = (item: AssistantProposal) => slot(
    item.kind === "text" && item.conflict_dst !== undefined ? JSON.stringify([item.id, item.conflict_dst]) : item.id,
    item.id,
    () => (
      <ProposalCard
        unitKey={item.id}
        item={item}
        selector={item.kind === "text" ? check(item.id) : null}
        selected={selected.has(item.id)}
        onSelect={onSelectOf(item.id)}
        busy={busy}
        onResolve={onResolve}
        onLocate={item.kind === "text" ? locateFor?.(item) : undefined}
      />
    ),
  );

  return (
    <section className={styles.review} aria-label={m.reviewHub}>
      <header className={styles.reviewHeader}>
        <IconButton label={m.back} className={styles.back} onClick={onClose}>
          <ArrowLeft size={16} />
        </IconButton>
        <div className={styles.reviewTabs} role="tablist">
          {([["proposals", m.proposals, pendingCount], ["uncertainties", m.uncertainties, openUncertainties]] as const).map(
            ([key, label, n]) => (
              <button key={key} type="button" role="tab" aria-selected={tab === key} onClick={() => changeView(key)}>
                {label}{n ? <span className={styles.count}>{n}</span> : null}
              </button>
            ),
          )}
        </div>
        {tab === "proposals" && !complete ? (
          <Select aria-label={m.reviewStatus} title={m.reviewStatus} value={filter}
            onChange={(event) => changeView(tab, event.target.value as ReviewFilter)}>
            <option value="pending">{m.reviewPending} {pendingCount}</option>
            <option value="accepted">{m.accepted} {counts.accepted}</option>
            <option value="rejected">{m.reviewRejected} {rejected.length}</option>
          </Select>
        ) : null}
        {tab === "proposals" && shown.length > 0 ? (
          <Action label={`${m.copyAllDoubts} ${shown.length}`} onClick={() => copyProposals(shown)}><Copy size={16} /></Action>
        ) : null}
        {tab === "proposals" && filter === "pending" && pendingCount > 0 ? (
          <Button variant="ghost" disabled={busy}
            onClick={() => onResolve("accept", proposals.filter((item) => item.status === "pending").map((item) => item.id))}>
            {m.acceptAll} {pendingCount}
          </Button>
        ) : null}
        {tab === "uncertainties" && openUncertainties > 0 ? (
          <Action label={`${m.copyAllDoubts} ${openUncertainties}`}
            onClick={() => copyDoubts(uncertainties.filter((item) => item.status === "open"))}><Copy size={16} /></Action>
        ) : null}
        {tab === "uncertainties" && openQuestions.length > 0 && !checked.length ? (
          <Button variant="ghost" disabled={busy || !eligible} onClick={() => onAcceptQuestions(targets)}>
            {m.askAll} {eligible}
          </Button>
        ) : null}
        {headerActions}
      </header>
      {briefNotice && <p role="status" className={styles.reviewNotice}>{notice}</p>}
      <div key={positionKey} className={styles.proposalsList} ref={listRef} data-review-list onScroll={rememberScroll}>
        {notice && !briefNotice && <p role="status" className={styles.reviewNotice}>{notice}</p>}
        {tab === "uncertainties" ? <>
          {uncertainties.length === 0 ? <p className={styles.empty}>{m.noUncertainties}</p> : null}
          {doubts.map((item) => slot(questionKey(item), questionKey(item), () => (
            <UncertaintyCard unitKey={questionKey(item)} item={item} busy={busy} onResolve={onResolveUncertainty} onAccept={onAcceptQuestions}
              selector={item.status === "open" ? check(questionKey(item)) : null} />
          ), QUESTION_HEIGHT))}
        </> : <>
          {complete ? (
            <div className={styles.reviewComplete}>
              <strong role="status"><Check size={16} />{reviewLabel(m, counts)}</strong>
              <div>
                {counts.accepted > 0 && <Button variant="ghost" onClick={() => changeView(tab, "accepted")}>{m.accepted} ({counts.accepted})</Button>}
                {counts.rejected > 0 && <Button variant="ghost" onClick={() => changeView(tab, "rejected")}>{m.reviewRejected} ({counts.rejected})</Button>}
                {openUncertainties > 0 && <Button variant="ghost" onClick={() => changeView("uncertainties")}>{m.uncertainties} ({openUncertainties})</Button>}
              </div>
            </div>
          ) : count === 0 ? <p className={styles.empty}>{m.noProposals}</p> : null}
          {filter === "pending" && [...choices].map(([key, group]) => (
            <section key={key} className={styles.group}>
              <strong className={styles.groupTitle}>{m.competingEdits} ({group.length})</strong>
              {group.map(card)}
            </section>
          ))}
          {filter === "pending" && conflicts.length > 0 && <section className={styles.group}>
            <strong className={styles.groupTitle}>{m.conflictingEdits} ({conflicts.length})</strong>
            {conflicts.map(card)}
          </section>}
          {sections.map((section) => {
            const pending = section.items.filter((item) => item.status === "pending").map((item) => item.id);
            return (
              <section key={section.key} className={styles.group} data-section={section.key}>
                <div className={styles.groupHead}>
                  <span className={styles.groupTitle}>
                    {section.title} <span className={styles.count}>{section.items.length}</span>
                  </span>
                  {pending.length > 1 ? (
                    <span className={styles.groupActions}>
                      <Button size="sm" variant="quiet" disabled={busy} onClick={() => onResolve("reject", pending)}>{m.rejectAll}</Button>
                      <Button size="sm" variant="quiet" disabled={busy} onClick={() => onResolve("accept", pending)}>{m.acceptAll}</Button>
                    </span>
                  ) : null}
                </div>
                {section.entries.map((entry) => {
                  if (entry.kind === "single") return card(entry.item);
                  const key = batchKey(entry.name, entry.items);
                  return (
                    <div key={key} className={styles.batch}>
                      {slot(key, key, () => (
                        <BatchCard
                          name={entry.name}
                          items={entry.items}
                          unitKey={key}
                          expanded={expanded.has(key)}
                          onToggle={() => toggle(key)}
                          selected={selected.has(key)}
                          onSelect={onSelectOf(key)}
                          busy={busy}
                          onResolve={onResolve}
                        />
                      ))}
                      {expanded.has(key) ? entry.items.map(card) : null}
                    </div>
                  );
                })}
              </section>
            );
          })}
        </>}
      </div>
      {tab === "uncertainties" && checked.length > 0 ? (
        <div className={styles.selectionBar}>
          <span role="status">{format(m.selected, { n: checked.length })}</span>
          <Action label={m.copySelectedDoubts} onClick={() => copyDoubts(checked)}><Copy size={16} /></Action>
          {askSelected}
          <Button disabled={busy || !eligible} onClick={() => onAcceptQuestions(targets)}>
            {m.askSelected}{eligible !== checked.length ? ` ${eligible}` : ""}
          </Button>
        </div>
      ) : null}
      {tab === "proposals" && picked.length > 0 ? (
        <div className={styles.selectionBar}>
          <span role="status">{format(m.selected, { n: picked.length })}</span>
          <Action label={m.copySelectedDoubts} onClick={() => copyProposals(picked)}><Copy size={16} /></Action>
          {askSelected}
          {pendingSelected > 0 ? (
            <>
              <Button variant="ghost" icon={<X size={16} />} disabled={busy} title={`${m.reject} (2)`} onClick={() => resolveSelected("reject")}>
                {m.reject}
              </Button>
              <Button disabled={busy} title={`${m.accept} (1)`} onClick={() => resolveSelected("accept")}>
                {m.accept}{pendingSelected !== picked.length ? ` ${pendingSelected}` : ""}
              </Button>
            </>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}

function UncertaintyCard({
  item, selector, unitKey,
  busy,
  onResolve, onAccept,
}: {
  onAccept: (items: AssistantUncertainty[]) => void;
  item: AssistantUncertainty;
  unitKey: string;
  selector: ReactNode;
  busy: boolean;
  onResolve?: ResolveUncertainty;
}) {
  const m = useMessages().assistant;
  const copy = useCopy();
  const [mode, setMode] = useState<"none" | "edit" | "term">("none");
  const [draft, setDraft] = useState(item.dst);
  const [termSrc, setTermSrc] = useState(item.term ?? "");
  const [termDst, setTermDst] = useState(item.candidates[0] ?? "");
  const [termNote, setTermNote] = useState("");
  const [termGlobal, setTermGlobal] = useState(false);
  const [samePerson, setSamePerson] = useState(false);
  const alignment = item.origin === "alignment";
  const isRange = item.alignment_end_id && item.alignment_end_id !== item.segment_id;
  const resolved = item.status !== "open";
  const { tags, relations, src, dst, options, names, candidates, reason, quotes } = doubtContent(item, m);
  const removed = options.length === 1 ? splitDiff(item.dst, options[0]).before : null;
  const resolve = !resolved && mode === "none" ? onResolve : undefined;

  return (
    <article data-unit={unitKey} className={`${styles.card} ${styles.doubtCard} ${resolved ? styles.cardDone : ""}`.trim()}>
      <div className={styles.cardHead}>
        {!isRange && selector}
        <h3 className={styles.uncertaintyQuestion} title={item.source_label}>
          {tags.map(text => <span key={text} className={styles.doubtTag}>{text}</span>)}
          {item.question}
        </h3>
        <span className={styles.cardActions}>
          <Action label={m.copyDoubt} onClick={() => void copy(doubtText(item, m))}><Copy size={16} /></Action>
          {!isRange && <AskButton threadKey={"question:" + item.id + ":" + item.segment_id} />}
          {resolve && <>
            {!alignment && !relations.length && <Action label={m.decideTerm} disabled={busy} onClick={() => setMode("term")}><BookA size={16} /></Action>}
            {!isRange && !relations.length && <Action label={m.manualEdit} disabled={busy} onClick={() => setMode("edit")}><Pencil size={16} /></Action>}
            <Action label={m.keepAsIs} disabled={busy} onClick={() => resolve(item.id, "keep")}><X size={16} /></Action>
          </>}
        </span>
      </div>

      <dl className={styles.doubtText}>
        {relations.map(row => <div key={row.relation} className={styles.doubtFix}>
          <dt>{row.relation}</dt>
          <dd>{row.quote}</dd>
          {resolve && <Action label={m.accept} primary disabled={busy}
            onClick={() => resolve(item.id, "confirm_relation", { relation: row.relation })}><Check size={16} /></Action>}
        </div>)}
        {src && <div>
          <dt>{m.doubtSource}</dt>
          <dd className={styles.doubtSrc}>{src}</dd>
        </div>}
        {dst && <div>
          <dt>{m.doubtTranslation}</dt>
          <dd>{removed ? <>{removed[0]}<del>{removed[1]}</del>{removed[2]}</> : dst}</dd>
        </div>}
        {options.map(text => {
          const added = splitDiff(item.dst, text).after;
          return <div key={text} className={styles.doubtFix}>
            <dt>{m.doubtFix}</dt>
            <dd>{added[0]}{added[1] && <ins>{added[1]}</ins>}{added[2]}</dd>
            {resolve && <Action label={m.accept} primary disabled={busy}
              onClick={() => text === item.bulk_dst ? onAccept([item]) : resolve(item.id, "edit", { dst: text })}><Check size={16} /></Action>}
          </div>;
        })}
        {names.map(name => <div key={name} className={styles.doubtFix}>
          <dt>{m.doubtFix}</dt>
          <dd>{item.term} → {name}</dd>
          {resolve && <Action label={m.accept} primary disabled={busy} onClick={() => name === item.bulk_dst ? onAccept([item])
            : resolve(item.id, "decide_term", { term_src: item.term, term_dst: name, work: item.work, scope: "work" })}><Check size={16} /></Action>}
        </div>)}
        {candidates.length > 0 && <div>
          <dt>{m.doubtOptions}</dt>
          <dd className={styles.doubtCandidates}>{candidates.map(text => <span key={text}>{text}</span>)}</dd>
        </div>}
      </dl>

      {reason && <details className={styles.doubtReason}>
        <summary onClick={(event) => {
          if (event.detail && window.getSelection()?.isCollapsed === false) event.preventDefault();
        }}><strong>{m.doubtReason}</strong>{reason}</summary>
        {item.missing_evidence && <p><strong>{m.missingEvidence}</strong>{item.missing_evidence}</p>}
        {quotes.map(text => <blockquote key={text}>{text}</blockquote>)}
        {item.model_reply && <MiniMarkdown text={item.model_reply} />}
      </details>}
      {!resolved && onResolve ? (
        mode === "edit" ? (
          <div className={styles.uncertaintyForm}>
            <textarea
              className={styles.editor}
              value={draft}
              rows={3}
              aria-label={m.manualEdit}
              onChange={(event) => setDraft(event.target.value)}
            />
            <div className={styles.uncertaintyActions}>
              <Button size="sm" variant="quiet" disabled={busy} onClick={() => setMode("none")}>
                {m.cancel}
              </Button>
              <Button
                size="sm"
                disabled={busy || !draft.trim()}
                onClick={() => {
                  onResolve(item.id, "edit", { dst: draft });
                  setMode("none");
                }}
              >
                {m.save}
              </Button>
            </div>
          </div>
        ) : mode === "term" ? (
          <div className={styles.uncertaintyForm}>
            <div className={styles.termFields}>
              <label>
                {m.termSrc}
                <input value={termSrc} onChange={(event) => setTermSrc(event.target.value)} />
              </label>
              <label>
                {m.termDst}
                <input value={termDst} onChange={(event) => setTermDst(event.target.value)} />
              </label>
              <label>
                {m.termNote}
                <input value={termNote} onChange={(event) => setTermNote(event.target.value)} />
              </label>
            </div>
            <div className={styles.uncertaintyActions}>
              <div className={styles.termChecks}>
                {item.olds?.length ? (
                  <CheckboxRow label={m.termSamePerson} checked={samePerson && !termGlobal} disabled={termGlobal} onChange={setSamePerson} />
                ) : null}
                <CheckboxRow label={m.termGlobal} checked={termGlobal} onChange={setTermGlobal} />
              </div>
              <Button size="sm" variant="quiet" disabled={busy} onClick={() => setMode("none")}>
                {m.cancel}
              </Button>
              <Button
                size="sm"
                disabled={busy || !termDst.trim() || !termSrc.trim()}
                onClick={() => {
                  onResolve(item.id, "decide_term", {
                    term_src: termSrc,
                    term_dst: termDst,
                    note: termNote,
                    work: item.work,
                    scope: termGlobal ? "global" : "work",
                    same_person: samePerson && !termGlobal && !!item.olds?.length && termSrc === item.term,
                  });
                  setMode("none");
                }}
              >
                {m.save}
              </Button>
            </div>
          </div>
        ) : null
      ) : null}
    </article>
  );
}
