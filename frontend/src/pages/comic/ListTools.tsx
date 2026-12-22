import { useState, type ReactNode } from "react";
import { ListFilter, Replace, X } from "lucide-react";
import type { ComicSnapshot, ComicText } from "@/bridge";
import { Button } from "@/components/Button";
import { IconButton } from "@/components/IconButton";
import { Select } from "@/components/Select";
import { format, useMessages } from "@/locales";
import { amounts, ANY, replaceable, type TextFilter } from "./textFilter";
import type { TextList } from "./useTextList";
import { useTextActions } from "./useTexts";
import styles from "./comic.module.css";

export function ListButtons({ list, onReplace }: { list: TextList; onReplace: () => void }) {
  const t = useMessages().comic;
  return (
    <>
      <IconButton label={t.filter} aria-pressed={list.isFilterOpen} active={list.isFilterOpen} onClick={list.toggleFilter}>
        <ListFilter size={18} />
      </IconButton>
      <IconButton
        label={t.replaceMany}
        aria-pressed={list.old !== null}
        active={list.old !== null}
        onClick={() => {
          onReplace();
          list.setOld(list.old === null ? "" : null);
        }}
      >
        <Replace size={18} />
      </IconButton>
    </>
  );
}

export interface QuickState {
  state: string;
  label: string;
  icon: ReactNode;
}

/** The states most looked for, one press away. */
export function QuickStates({ list, quick }: { list: TextList; quick: readonly QuickState[] }) {
  const { items, states, filter, setFilter } = list;
  return quick.map(({ state, label, icon }) => {
    const n = items.filter(states[state]).length;
    const isOn = filter.state === state;
    return n > 0 || isOn ? (
      <IconButton
        key={state}
        className={styles.quick}
        label={format(label, { n })}
        active={isOn}
        aria-pressed={isOn}
        onClick={() => setFilter({ ...filter, state: isOn ? ANY : state })}
      >
        {icon}
        <small>{n}</small>
      </IconButton>
    ) : null;
  });
}

/** That something is wrong; what it is shows when pointed at. */
export function Mark({ label, isCalm = false }: { label: string; isCalm?: boolean }) {
  return <span className={isCalm ? `${styles.mark} ${styles.calm}` : styles.mark} role="img" aria-label={label} title={label} />;
}

type Choice = [keyof TextFilter, string, Record<string, string>, Map<string, number>];

interface SelectAllProps {
  shown: readonly string[];
  chosen: number;
  onPick: (all: boolean) => void;
}

export function SelectAll({ shown, chosen, onPick }: SelectAllProps) {
  const t = useMessages().comic;
  return (
    <input
      type="checkbox"
      aria-label={t.selectAll}
      disabled={shown.length === 0}
      checked={chosen > 0 && chosen === shown.length}
      ref={(box) => {
        if (box) box.indeterminate = chosen > 0 && chosen < shown.length;
      }}
      onChange={() => onPick(chosen < shown.length)}
    />
  );
}

/** The choices of the filter, with how many texts each has. */
export function FilterRow({
  comic,
  list,
  stateNames,
}: {
  comic: ComicSnapshot;
  list: TextList;
  stateNames: Record<string, string>;
}) {
  const t = useMessages().comic;
  const { items, states, filter, setFilter } = list;
  if (!list.isFilterOpen) return null;
  const people: Record<string, string> = { "": t.nobody, ...Object.fromEntries(comic.people.map(({ id, name }) => [id, name])) };
  const byState = new Map(Object.keys(states).map((state) => [state, items.filter(states[state]).length]));
  const choices: Choice[] = [
    ["state", t.state, stateNames, byState],
    ["speaker", t.speaker, people, amounts(items, (item) => item.speaker)],
    ["kind", t.kind, t.kinds, amounts(items, (item) => item.kind)],
  ];
  const isUseful = ([key, , , counts]: Choice) => filter[key] !== ANY || [...counts.values()].some((n) => n > 0);
  return (
    <div className={styles.filters}>
      {choices.filter(isUseful).map(([key, label, names, counts]) => (
        <Select
          key={key}
          variant="field"
          aria-label={label}
          value={filter[key]}
          onChange={({ target }) => setFilter({ ...filter, [key]: target.value })}
        >
          <option value={ANY}>{label}</option>
          {Object.entries(names)
            .filter(([value]) => (counts.get(value) ?? 0) > 0 || filter[key] === value)
            .map(([value, name]) => (
              <option key={value} value={value}>
                {`${name} ${counts.get(value) ?? 0}`}
              </option>
            ))}
        </Select>
      ))}
    </div>
  );
}

/** One wording for another, in what is chosen or else in everything that is in sight. */
export function ReplaceRow({ comic, list, chosen }: { comic: ComicSnapshot; list: TextList; chosen: ComicText[] }) {
  const t = useMessages().comic;
  const { replace } = useTextActions(comic);
  const [now, setNow] = useState("");
  const [wantsTerms, setWantsTerms] = useState<boolean | null>(null);
  const { old, setOld, field, items, shown } = list;
  if (old === null) return null;
  const found = replaceable(chosen.length > 0 ? chosen : shown, field, old, now);
  const isInTerms =
    field === "translation" && old !== "" && found.some((item) => item.terms.some(({ dst }) => dst.includes(old)));
  // A name that changes everywhere is written that way from now on.
  const withTerms = isInTerms && (wantsTerms ?? found.length === replaceable(items, field, old, now).length);
  return (
    <form
      className={styles.replace}
      onSubmit={(event) => {
        event.preventDefault();
        if (found.length === 0) return;
        void replace(found, field, old, now, withTerms).then((done) => {
          if (!done) return;
          setOld("");
          setNow("");
          setWantsTerms(null);
        });
      }}
      onKeyDown={(event) => event.key === "Escape" && setOld(null)}
    >
      <label>
        {t.find}
        <input type="text" autoFocus spellCheck={false} value={old} onChange={({ target }) => setOld(target.value)} />
      </label>
      <label>
        {t.replaceTo}
        <input type="text" spellCheck={false} value={now} onChange={({ target }) => setNow(target.value)} />
      </label>
      {isInTerms ? (
        <label>
          <input type="checkbox" checked={withTerms} onChange={({ target }) => setWantsTerms(target.checked)} />
          {t.alsoTerms}
        </label>
      ) : null}
      <span className={styles.replaceDo}>
        <Button type="submit" variant="ghost" className={styles.soft} icon={<Replace size={16} />} disabled={found.length === 0}>
          {format(t.replaceTexts, { n: found.length })}
        </Button>
        <IconButton label={t.close} onClick={() => setOld(null)}>
          <X size={18} />
        </IconButton>
      </span>
    </form>
  );
}
