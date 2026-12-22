import { useCallback, useEffect, useMemo, useRef } from "react";
import { CircleHelp, ScanText, Trash2, UserRoundX, X } from "lucide-react";
import type { ComicBook, ComicSnapshot, ComicText } from "@/bridge";
import { IconButton } from "@/components/IconButton";
import { SearchField } from "@/components/SearchField";
import { Select } from "@/components/Select";
import { format, useMessages } from "@/locales";
import { DraftField } from "./DraftField";
import { Footer } from "./Footer";
import { FilterRow, ListButtons, Mark, QuickStates, ReplaceRow, SelectAll } from "./ListTools";
import { PageView } from "./PageView";
import { issueName } from "./RegionPanel";
import { Speaker } from "./Speaker";
import { TableMenu } from "./TableMenu";
import type { States } from "./textFilter";
import { useComicStore } from "./useComicStore";
import { useTextList } from "./useTextList";
import { allPicked, regionKey, tickOf, usePath, usePicked, useTextActions, useTexts } from "./useTexts";
import styles from "./comic.module.css";

const DOUBTS = new Set(["unsure_reading", "not_recognized"]);
const isUnread = (item: ComicText) => item.issues.includes("not_read");
const doubts = (item: ComicText) => item.issues.filter((issue) => DOUBTS.has(issue.split(":")[0]));
const STATES: States = {
  unsure: (item) => doubts(item).length > 0,
  unread: (item) => item.speaker_unread,
};

function Kind({ regions, onChange }: { regions: ComicText[]; onChange: (kind: string) => void }) {
  const t = useMessages().comic;
  const { kind } = regions[0];
  const isMixed = regions.some((item) => item.kind !== kind);
  return (
    <Select
      variant="field"
      aria-label={t.kind}
      value={isMixed ? "" : kind}
      onChange={({ target }) => target.value && onChange(target.value)}
    >
      {isMixed ? <option value="">{t.kind}</option> : null}
      {Object.entries(t.kinds).map(([value, name]) => (
        <option key={value} value={value}>
          {name}
        </option>
      ))}
    </Select>
  );
}

export function byPage(items: ComicText[]): [string, ComicText[]][] {
  const pages = new Map<string, ComicText[]>();
  for (const item of items) {
    const members = pages.get(item.page);
    if (members) members.push(item);
    else pages.set(item.page, [item]);
  }
  return [...pages];
}

export function Texts({ comic, book }: { comic: ComicSnapshot; book: ComicBook | null }) {
  const t = useMessages().comic;
  const wanted = useComicStore((state) => state.wanted);
  const { items, numbers, isLoaded } = useTexts(comic, book?.id);
  const { picked, setPicked, pick } = usePicked(wanted);
  const { canRun, edit, redo, remove } = useTextActions(comic);
  const [path, setPath] = usePath(comic, book?.id);
  const table = useRef<HTMLDivElement>(null);

  const names = useMemo(() => new Map(comic.people.map((person) => [person.id, person.name])), [comic.people]);
  const wordsOf = useCallback((item: ComicText) => `${item.source_text}\n${names.get(item.speaker) ?? ""}`, [names]);
  const list = useTextList(items, STATES, "source_text", wordsOf);
  const { shown } = list;
  const pages = useMemo(() => byPage(shown), [shown]);
  const order = useMemo(() => shown.map(regionKey), [shown]);
  const isPicked = useMemo(() => new Set(picked), [picked]);
  // Of several only what is in sight, so nothing hidden is changed.
  const chosen = (picked.length > 1 ? shown : items).filter((item) => isPicked.has(regionKey(item)));
  const last = chosen.find((item) => regionKey(item) === picked[picked.length - 1]);

  // The page and the row follow what was picked, wherever that was.
  const lastPage = last?.page;
  const lastKey = last ? regionKey(last) : null;
  useEffect(() => {
    if (lastPage) setPath(lastPage);
  }, [lastPage, lastKey]);
  useEffect(() => {
    if (lastKey) table.current?.querySelector(`[data-row="${CSS.escape(lastKey)}"]`)?.scrollIntoView({ block: "nearest" });
  }, [lastKey]);

  // Coming back, the list stands at the same page as the picture.
  useEffect(() => {
    if (isLoaded && !wanted)
      table.current?.querySelector(`[data-page="${CSS.escape(path)}"]`)?.scrollIntoView({ block: "start" });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isLoaded]);

  const turn = (next: string) => {
    setPath(next);
    setPicked([]);
    table.current?.querySelector(`[data-page="${CSS.escape(next)}"]`)?.scrollIntoView({ block: "start" });
  };

  return (
    <div className={styles.texts}>
      <PageView comic={comic} path={path} frame="box" picked={picked} numbers={numbers} onPick={setPicked} onTurn={turn} />
      <section className={styles.tableSide}>
        <div className={styles.tools}>
          <SearchField label={t.search} value={list.search} onChange={list.setSearch} />
          <ListButtons list={list} onReplace={() => setPicked([])} />
          <span className={styles.space} />
          <QuickStates
            list={list}
            quick={[
              { state: "unsure", label: t.unsure, icon: <CircleHelp size={16} /> },
              { state: "unread", label: t.unread, icon: <UserRoundX size={16} /> },
            ]}
          />
          {chosen.length > 0 ? (
            <>
              <IconButton label={t.readAgain} disabled={!canRun} onClick={() => void redo(chosen, "source_text")}>
                <ScanText size={18} />
              </IconButton>
              <IconButton label={t.removeBox} onClick={() => void remove(chosen)}>
                <Trash2 size={18} />
              </IconButton>
            </>
          ) : null}
          <TableMenu comic={comic} isEmpty={items.length === 0} />
        </div>
        <FilterRow comic={comic} list={list} stateNames={{ unsure: t.issues.unsure_reading, unread: t.issues.speaker_unread }} />
        <ReplaceRow comic={comic} list={list} chosen={chosen} />
        {chosen.length > 1 ? (
          <div className={styles.cut}>
            <strong>{format(t.selected, { n: chosen.length })}</strong>
            <Speaker
              key={picked.join("\n")}
              comic={comic}
              regions={chosen}
              value={chosen[0].speaker}
              isLookedFor={chosen[0].speaker_looked_for}
              isMixed={chosen.some((item) => item.speaker !== chosen[0].speaker)}
            />
            <Kind regions={chosen} onChange={(kind) => void edit(chosen, { kind })} />
            <span className={styles.space} />
            <IconButton label={t.close} onClick={() => setPicked([])}>
              <X size={18} />
            </IconButton>
          </div>
        ) : null}
        <div className={styles.textHead}>
          <SelectAll shown={order} chosen={chosen.length} onPick={(isAll) => setPicked(isAll ? allPicked(shown, path) : [])} />
          <span />
          <span>{t.original}</span>
          <span>{t.speaker}</span>
          <span>{t.kind}</span>
        </div>
        <div ref={table} className={styles.table} data-tour="texts">
          {pages.map(([page, members]) => (
            <section key={page} data-page={page}>
              <h3 className={styles.label}>{format(t.page, { n: comic.pages.findIndex((item) => item.path === page) + 1 })}</h3>
              {members.map((item) => {
                const key = regionKey(item);
                const row =
                  isPicked.has(key) && picked.length === 1 ? (
                    <div className={styles.textRow}>
                      <span className={styles.count}>{numbers.get(key)}</span>
                      <DraftField
                        label={t.original}
                        rows={Math.min(5, Math.max(1, Math.ceil(item.source_text.length / 48)))}
                        value={item.source_text}
                        onSave={(source_text) => edit([item], { source_text })}
                      />
                      <Speaker comic={comic} regions={[item]} value={item.speaker} isLookedFor={item.speaker_looked_for} />
                      <Kind regions={[item]} onChange={(kind) => void edit([item], { kind })} />
                    </div>
                  ) : (
                    <button
                      type="button"
                      className={styles.textRow}
                      aria-pressed={isPicked.has(key)}
                      onClick={(event) => pick(key, event, order)}
                    >
                      <span className={styles.count}>{numbers.get(key)}</span>
                      <span>
                        {item.source_text || (isUnread(item) ? <span className={styles.quiet}>{t.issues.not_read}</span> : "—")}
                        {doubts(item).map((issue) => (
                          <Mark key={issue} label={issueName(issue, t)} />
                        ))}
                      </span>
                      {item.speaker_unread ? (
                        <span>
                          <Mark label={t.issues.speaker_unread} />
                        </span>
                      ) : (
                        <span className={item.speaker ? undefined : styles.quiet}>
                          {names.get(item.speaker) ?? (item.speaker_looked_for ? t.nobody : "—")}
                        </span>
                      )}
                      <span className={styles.quiet}>{(t.kinds as Record<string, string>)[item.kind] ?? item.kind}</span>
                    </button>
                  );
                return (
                  <div key={key} data-row={key} className={styles.termLine} data-picked={isPicked.has(key) || undefined}>
                    <label className={styles.tick}>
                      <input
                        type="checkbox"
                        aria-label={item.source_text || String(numbers.get(key))}
                        checked={isPicked.has(key)}
                        onChange={(event) => pick(key, tickOf(event), order)}
                      />
                    </label>
                    {row}
                  </div>
                );
              })}
            </section>
          ))}
        </div>
      </section>
      <Footer comic={comic} screen="texts" />
    </div>
  );
}
