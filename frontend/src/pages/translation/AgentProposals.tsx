import { useEffect, useMemo, useRef, useState, type MouseEvent } from "react";
import type { ReviewIssue, ReviewSuggestion } from "@/bridge";
import { Button } from "@/components/Button";
import { format, useMessages } from "@/locales";
import { CheckIcon, CloseIcon } from "@/components/Icon";
import { Action, BatchCard, ProposalCard, type Resolve } from "./AgentProposalCard";
import styles from "./AgentPage.module.css";

interface AgentProposalsProps {
  suggestions: ReviewSuggestion[];
  sourceOf: (segmentId: string) => string;
  busy: boolean;
  onResolve: Resolve;
  onLocate: (segmentId: string) => void;
}

const ISSUE_ORDER: ReviewIssue[] = ["name", "gender", "pronoun", "omission", "mistranslation", "residue", "other"];

type Entry = { kind: "single"; item: ReviewSuggestion } | { kind: "batch"; name: string; items: ReviewSuggestion[] };

interface Unit {
  key: string;
  ids: string[];
}

export function buildSections(suggestions: ReviewSuggestion[]): { issue: ReviewIssue; items: ReviewSuggestion[]; entries: Entry[] }[] {
  return ISSUE_ORDER.map((issue) => {
    const items = suggestions.filter((item) => (ISSUE_ORDER.includes(item.issue) ? item.issue : "other") === issue);
    const entries: Entry[] = [];
    const batches = new Map<string, ReviewSuggestion[]>();
    for (const item of items) {
      if (!item.group) {
        entries.push({ kind: "single", item });
        continue;
      }
      const members = batches.get(item.group);
      if (members) {
        members.push(item);
      } else {
        const created = [item];
        batches.set(item.group, created);
        entries.push({ kind: "batch", name: item.group, items: created });
      }
    }
    return { issue, items, entries };
  }).filter((section) => section.items.length > 0);
}

function batchKey(name: string): string {
  return `group:${name}`;
}

function isTyping(target: EventTarget | null): boolean {
  const element = target as HTMLElement | null;
  return !!element && (element.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(element.tagName));
}

export function AgentProposals({ suggestions, sourceOf, busy, onResolve, onLocate }: AgentProposalsProps) {
  const messages = useMessages();
  const m = messages.translation.agentPage;
  const issues = messages.translation.proofreadingPage.aiReviewIssues;
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [anchor, setAnchor] = useState<string | null>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const sections = useMemo(() => buildSections(suggestions), [suggestions]);
  const status = useMemo(() => new Map(suggestions.map((item) => [item.segment_id, item.status])), [suggestions]);

  const units = useMemo(() => {
    const list: Unit[] = [];
    for (const section of sections) {
      for (const entry of section.entries) {
        if (entry.kind === "single") {
          list.push({ key: entry.item.segment_id, ids: [entry.item.segment_id] });
          continue;
        }
        list.push({ key: batchKey(entry.name), ids: entry.items.map((item) => item.segment_id) });
        if (expanded.has(entry.name)) {
          for (const item of entry.items) list.push({ key: item.segment_id, ids: [item.segment_id] });
        }
      }
    }
    return list;
  }, [sections, expanded]);

  const pendingIn = (keys: Iterable<string>) => {
    const ids = new Set<string>();
    for (const key of keys) {
      for (const id of units.find((unit) => unit.key === key)?.ids ?? []) {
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

  const latest = useRef({ units, selected, anchor, resolveSelected, select });
  latest.current = { units, selected, anchor, resolveSelected, select };

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (isTyping(event.target) || event.altKey) return;
      const { units: list, selected: chosen, anchor: from, resolveSelected: resolveNow, select: pick } = latest.current;
      if (event.key === "1" || event.key === "2") {
        if (chosen.size === 0) return;
        event.preventDefault();
        resolveNow(event.key === "1" ? "accept" : "reject");
        return;
      }
      if (event.key === "Escape" && chosen.size > 0) {
        setSelected(new Set());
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
      listRef.current?.querySelector(`[data-unit="${CSS.escape(target)}"]`)?.scrollIntoView({ block: "nearest" });
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const pendingSelected = pendingIn(selected).length;
  const toggle = (name: string) =>
    setExpanded((current) => {
      const next = new Set(current);
      if (next.has(name)) next.delete(name);
      else next.add(name);
      return next;
    });
  const onSelectOf = (key: string) => (event: MouseEvent) => select(key, event);

  return (
    <aside className={styles.proposals} aria-label={m.proposals}>
      <div className={styles.proposalsHead}>
        {selected.size > 1 ? (
          <>
            <span>{format(m.selected, { n: pendingSelected })}</span>
            <span className={styles.groupActions}>
              <Button size="sm" variant="quiet" title={`${m.reject} (2)`} disabled={busy || !pendingSelected} onClick={() => resolveSelected("reject")}>
                {m.reject}
              </Button>
              <Button size="sm" title={`${m.accept} (1)`} disabled={busy || !pendingSelected} onClick={() => resolveSelected("accept")}>
                {m.accept}
              </Button>
            </span>
          </>
        ) : (
          <span>
            {m.proposals} <span className={styles.count}>{suggestions.filter((item) => item.status === "pending").length || ""}</span>
          </span>
        )}
      </div>
      <div className={styles.proposalsList} ref={listRef}>
        {sections.length === 0 ? <p className={styles.empty}>{m.noProposals}</p> : null}
        {sections.map((section) => {
          const pending = section.items.filter((item) => item.status === "pending").map((item) => item.segment_id);
          return (
            <section key={section.issue} className={styles.group}>
              <div className={styles.groupHead}>
                <span className={styles.groupTitle}>
                  {issues[section.issue]} <span className={styles.count}>{section.items.length}</span>
                </span>
                {pending.length > 1 ? (
                  <span className={styles.groupActions}>
                    <Action label={m.rejectAll} disabled={busy} onClick={() => onResolve("reject", pending)}>
                      <CloseIcon size={14} />
                    </Action>
                    <Action label={m.acceptAll} disabled={busy} onClick={() => onResolve("accept", pending)}>
                      <CheckIcon size={14} />
                    </Action>
                  </span>
                ) : null}
              </div>
              {section.entries.map((entry) =>
                entry.kind === "single" ? (
                  <ProposalCard
                    key={entry.item.segment_id}
                    unitKey={entry.item.segment_id}
                    suggestion={entry.item}
                    source={sourceOf(entry.item.segment_id)}
                    selected={selected.has(entry.item.segment_id)}
                    onSelect={onSelectOf(entry.item.segment_id)}
                    busy={busy}
                    onResolve={onResolve}
                    onLocate={onLocate}
                  />
                ) : (
                  <div key={batchKey(entry.name)} className={styles.batch}>
                    <BatchCard
                      name={entry.name}
                      items={entry.items}
                      unitKey={batchKey(entry.name)}
                      expanded={expanded.has(entry.name)}
                      onToggle={() => toggle(entry.name)}
                      selected={selected.has(batchKey(entry.name))}
                      onSelect={onSelectOf(batchKey(entry.name))}
                      busy={busy}
                      onResolve={onResolve}
                    />
                    {expanded.has(entry.name)
                      ? entry.items.map((item) => (
                          <ProposalCard
                            key={item.segment_id}
                            unitKey={item.segment_id}
                            suggestion={item}
                            source={sourceOf(item.segment_id)}
                            selected={selected.has(item.segment_id)}
                            onSelect={onSelectOf(item.segment_id)}
                            busy={busy}
                            onResolve={onResolve}
                            onLocate={onLocate}
                          />
                        ))
                      : null}
                  </div>
                ),
              )}
            </section>
          );
        })}
      </div>
    </aside>
  );
}
