import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { CircleAlert, ImageOff, Paintbrush, WandSparkles } from "lucide-react";
import { comicBridge, type ComicBook, type ComicSnapshot, type ComicText } from "@/bridge";
import { Button } from "@/components/Button";
import { SearchField } from "@/components/SearchField";
import { format, useMessages } from "@/locales";
import { Footer } from "./Footer";
import { FilterRow, ListButtons, Mark, QuickStates, ReplaceRow, SelectAll } from "./ListTools";
import { PageView } from "./PageView";
import { isAskedFor, issueName, mainIssue, RegionPanel, STILL_THERE } from "./RegionPanel";
import { isRunning } from "./steps";
import { TableMenu } from "./TableMenu";
import type { States } from "./textFilter";
import { byPage } from "./Texts";
import { useComicStore } from "./useComicStore";
import { useTextList } from "./useTextList";
import { allPicked, regionKey, tickOf, usePath, usePicked, useTexts } from "./useTexts";
import styles from "./comic.module.css";

const REPAINT = "repaint";
const OTHERS = "others";

const wordsOf = (item: ComicText) => `${item.translation}\n${item.source_text}`;
const isStillThere = (item: ComicText) => STILL_THERE.includes(mainIssue(item.issues));

export function Translation({ comic, book }: { comic: ComicSnapshot; book: ComicBook | null }) {
  const t = useMessages().comic;
  const { apply, busy, wanted } = useComicStore();
  const { items, numbers, isLoaded } = useTexts(comic, book?.id);
  const { picked, setPicked, pick } = usePicked(wanted);
  const [path, setPath] = usePath(comic, book?.id);
  const [isMore, setIsMore] = useState(false);
  const table = useRef<HTMLDivElement>(null);

  // While the whole job runs, everything it has not reached yet would look like a problem.
  const marks = (book?.ready || !isRunning(comic) || comic.run === "part") && (comic.counts.translated ?? 0) > 0;
  const isStillToCome = !["", "translate"].includes(comic.paused_at);
  const isDoubtful = useCallback(
    ({ issues, translation }: ComicText) => marks && issues.length > 0 && !(isStillToCome && !translation),
    [marks, isStillToCome],
  );
  const { states, stateNames } = useMemo(() => {
    const kinds = [...new Set(items.filter(isDoubtful).map((item) => mainIssue(item.issues)))].filter(
      (kind) => !STILL_THERE.includes(kind),
    );
    const states: States = {
      [REPAINT]: (item) => isDoubtful(item) && isStillThere(item),
      [OTHERS]: (item) => isDoubtful(item) && !isStillThere(item) && !isAskedFor(item),
      ...Object.fromEntries(
        kinds.map((kind) => [kind, (item: ComicText) => isDoubtful(item) && mainIssue(item.issues) === kind]),
      ),
      changed: (item) => item.note !== "",
      typed: (item) => item.typed,
      kept: (item) => item.keep_original,
    };
    const names = { changed: t.corrected, typed: t.typedByHand, kept: t.keep };
    const stateNames = {
      [REPAINT]: t.toRepaint,
      [OTHERS]: t.otherIssues,
      ...Object.fromEntries(kinds.map((kind) => [kind, issueName(kind, t)])),
      ...names,
    };
    return { states, stateNames };
  }, [items, isDoubtful, t]);
  const list = useTextList(items, states, "translation", wordsOf);
  const { shown, filter } = list;
  const pages = useMemo(() => byPage(shown), [shown]);
  const order = useMemo(() => shown.map(regionKey), [shown]);
  const isPicked = useMemo(() => new Set(picked), [picked]);
  // Of several only what is in sight, so nothing hidden is changed.
  const chosen = (picked.length > 1 ? shown : items).filter((item) => isPicked.has(regionKey(item)));
  const last = chosen.find((item) => regionKey(item) === picked[picked.length - 1]);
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
  const hasDoubts = items.some(isDoubtful);

  return (
    <div className={styles.viewer}>
      <nav className={styles.list}>
        <div className={styles.tools}>
          <SearchField label={t.search} value={list.search} onChange={list.setSearch} />
          <ListButtons list={list} onReplace={() => setPicked([])} />
        </div>
        <FilterRow comic={comic} list={list} stateNames={stateNames} />
        <ReplaceRow comic={comic} list={list} chosen={chosen} />
        <div className={styles.tools}>
          <label className={styles.tick}>
            <SelectAll shown={order} chosen={chosen.length} onPick={(isAll) => setPicked(isAll ? allPicked(shown, path) : [])} />
          </label>
          <QuickStates
            list={list}
            quick={[
              { state: REPAINT, label: `${t.toRepaint} {n}`, icon: <Paintbrush size={16} /> },
              { state: OTHERS, label: `${t.otherIssues} {n}`, icon: <CircleAlert size={16} /> },
              { state: "changed", label: `${t.corrected} {n}`, icon: <WandSparkles size={16} /> },
            ]}
          />
          <span className={styles.space} />
          <TableMenu comic={comic} isEmpty={items.length === 0} />
        </div>
        <div ref={table} className={styles.table} data-tour="list">
          {pages.map(([page, members]) => (
            <section key={page} data-page={page}>
              <h3 className={styles.label}>{format(t.page, { n: comic.pages.findIndex((item) => item.path === page) + 1 })}</h3>
              {members.map((item) => {
                const id = regionKey(item);
                return (
                  <div key={id} data-row={id} className={styles.termLine} data-picked={isPicked.has(id) || undefined}>
                    <label className={styles.tick}>
                      <input
                        type="checkbox"
                        aria-label={item.translation || item.source_text}
                        checked={isPicked.has(id)}
                        onChange={(event) => pick(id, tickOf(event), order)}
                      />
                    </label>
                    <button
                      type="button"
                      className={styles.item}
                      aria-current={isPicked.has(id) || undefined}
                      onClick={(event) => pick(id, event, order)}
                    >
                      <span className={item.translation && !item.as_it_is ? styles.name : `${styles.name} ${styles.quiet}`}>
                        {item.translation || item.source_text || "—"}
                      </span>
                      {isAskedFor(item) ? (
                        <Mark label={item.painting ? t.painting : t.queued} isCalm />
                      ) : isDoubtful(item) ? (
                        <Mark label={issueName(mainIssue(item.issues), t)} />
                      ) : null}
                    </button>
                  </div>
                );
              })}
            </section>
          ))}
        </div>
      </nav>
      <PageView
        comic={comic}
        path={path}
        frame="area"
        marksDoubts={comic.status === "completed" || Boolean(book?.ready)}
        picked={picked}
        numbers={numbers}
        onPick={setPicked}
        onTurn={turn}
      />
      <RegionPanel
        key={picked.join("\n")}
        comic={comic}
        regions={chosen}
        everything={filter.state === REPAINT ? shown : []}
        isMore={isMore}
        onMore={setIsMore}
      />
      <Footer comic={comic} screen="translation">
        {hasDoubts && comic.status === "completed" ? (
          <Button
            variant="ghost"
            className={styles.soft}
            icon={<ImageOff size={16} />}
            disabled={busy}
            onClick={() => void apply(({ task_id }) => comicBridge.keepOriginals(task_id, book?.id))}
          >
            {t.keepAll}
          </Button>
        ) : null}
      </Footer>
    </div>
  );
}
