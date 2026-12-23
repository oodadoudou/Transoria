import { useMemo, useRef, useState } from "react";
import { ArrowDown, ArrowUp, BookText, Download, Ellipsis, ListFilter, ListPlus, Pencil, Plus, ScanSearch, Trash2, Upload, X } from "lucide-react";
import { comicBridge, dialogsBridge, glossaryBridge, type ComicSnapshot, type ComicTerm, type ComicTermEntry } from "@/bridge";
import { Button } from "@/components/Button";
import { IconButton } from "@/components/IconButton";
import { SearchField } from "@/components/SearchField";
import { Select } from "@/components/Select";
import { format, useMessages } from "@/locales";
import { useModuleSettings } from "@/store/useSettingsStore";
import { useToastStore } from "@/store/useToastStore";
import { AddTerms } from "./AddTerms";
import { DraftField } from "./DraftField";
import { Footer } from "./Footer";
import { Menu } from "./Menu";
import { usePreset, usePromptEditor } from "./Stages";
import { isRunning, settingsOf } from "./steps";
import { report, tell } from "./tables";
import { TermBatch } from "./TermBatch";
import { completed, matching, nextSort, removable, sorted, ticked, type Sort, type SortKey } from "./termList";
import { useComicStore } from "./useComicStore";
import { useLatest } from "./useLatest";
import { bookName, bookOf } from "./books";
import { amounts as amountsBy, ANY } from "./textFilter";
import { regionKey, useTexts } from "./useTexts";
import styles from "./comic.module.css";

const NONE: ComicTerm[] = [];
const EMPTY: ComicTermEntry = { src: "", dst: "", kind: "", note: "" };
const entryOf = ({ src, dst, kind, note }: ComicTermEntry): ComicTermEntry => ({ src, dst, kind, note });

interface NewTermProps {
  onSave: (entry: ComicTermEntry) => void;
  /** Several lines are several terms. */
  onPasteMany: (text: string) => void;
  onClose: () => void;
}

function NewTerm({ onSave, onPasteMany, onClose }: NewTermProps) {
  const t = useMessages().comic;
  const [draft, setDraft] = useState(EMPTY);
  const isReady = Boolean(draft.src.trim() && draft.dst.trim());
  const labels = { src: t.term, dst: t.written, kind: t.category, note: t.note };
  return (
    <form
      className={styles.termRow}
      data-picked
      onSubmit={(event) => {
        event.preventDefault();
        if (isReady) onSave(draft);
      }}
      onKeyDown={(event) => event.key === "Escape" && onClose()}
      onPaste={(event) => {
        const text = event.clipboardData.getData("text");
        if (!text.trim().includes("\n")) return;
        event.preventDefault();
        onPasteMany(text);
      }}
      onBlur={(event) => {
        if (event.currentTarget.contains(event.relatedTarget)) return;
        if (isReady) onSave(draft);
        else if (Object.values(draft).every((value) => !value.trim())) onClose();
      }}
    >
      {(Object.keys(labels) as (keyof ComicTermEntry)[]).map((key) => (
        <input
          key={key}
          type="text"
          aria-label={labels[key]}
          autoFocus={key === "src"}
          spellCheck={false}
          value={draft[key]}
          onChange={(event) => setDraft({ ...draft, [key]: event.target.value })}
        />
      ))}
      <button type="submit" hidden />
    </form>
  );
}

export function Terms({ comic }: { comic: ComicSnapshot }) {
  const t = useMessages().comic;
  const { apply, save, busy, go } = useComicStore();
  const glossary = useModuleSettings("translation").draft?.translation_glossary ?? [];
  const taskId = comic.task_id;
  const found = useLatest(taskId, comic.revision, () => comicBridge.terms(taskId));
  const { items: texts } = useTexts(comic);
  const [search, setSearch] = useState("");
  const [kind, setKind] = useState(ANY);
  const [picked, setPicked] = useState<string | null>(null);
  const [isAdding, setIsAdding] = useState(false);
  const [pasted, setPasted] = useState<string | null>(null);
  const [checked, setChecked] = useState<ReadonlySet<string>>(new Set());
  const lastChecked = useRef<string | null>(null);
  const [sort, setSort] = useState<Sort>(null);
  const [fewerThan, setFewerThan] = useState<string | null>(null);
  const { shown: prompt } = usePreset("comic_terms", comic.plan.stages.terms.prompt_id, settingsOf(comic).target_language);

  const { open: openPrompt, modal: promptModal } = usePromptEditor("comic_terms", (prompt_id) =>
    void save(({ task_id, plan }) =>
      comicBridge.plan(task_id, { ...plan, stages: { ...plan.stages, terms: { ...plan.stages.terms, prompt_id } } }),
    ),
  );

  const items = found.value?.items ?? NONE;
  const isCutting = fewerThan !== null;
  const shown = useMemo(() => {
    const found = matching(items, search).filter((item) => kind === ANY || item.kind === kind);
    return sorted(fewerThan === null ? found : removable(found, fewerThan ? Number(fewerThan) : null), sort);
  }, [items, search, kind, fewerThan, sort]);
  const kinds = useMemo(() => [...amountsBy(items, (item) => item.kind)], [items]);
  const byKey = useMemo(() => new Map(texts.map((text) => [regionKey(text), text])), [texts]);
  const names = useMemo(() => new Map(comic.people.map((person) => [person.id, person.name])), [comic.people]);
  const term = items.find((item) => item.src === picked) ?? null;
  const canRun = !busy && !isRunning(comic) && Boolean(comic.plan.profile_id);

  // Only what is in sight: nothing hidden by a search is changed or deleted.
  const chosen = isCutting ? NONE : shown.filter((item) => checked.has(item.src));

  const tick = (key: string, isRange: boolean) => {
    setChecked(ticked(checked, key, lastChecked.current, isRange, shown.map((item) => item.src)));
    lastChecked.current = key;
  };
  const change = (entry: ComicTermEntry) => save(() => comicBridge.setTerms(taskId, [entryOf(entry)]));
  /** As they were, with what a person had decided and what not; `added` were not there. */
  const putBack = async (before: ComicTerm[], added: string[]) => {
    if (added.length > 0) await comicBridge.dropTerms(taskId, added);
    for (const isDecided of [true, false]) {
      const group = before.filter((item) => item.decided === isDecided);
      if (group.length > 0) await comicBridge.setTerms(taskId, group.map(entryOf), isDecided);
    }
    await useComicStore.getState().refresh();
  };
  // An older undo would also take back what was changed after it.
  const lastUndo = useRef("");
  const offerUndo = (title: string, before: ComicTerm[], added: string[] = []) => {
    const { push, dismiss } = useToastStore.getState();
    dismiss(lastUndo.current);
    lastUndo.current = push({
      variant: "success",
      title,
      durationMs: 8000,
      action: { label: t.undo, run: () => void putBack(before, added).catch(report) },
    });
  };
  const changeMany = async (changed: ComicTerm[]) => {
    const now = new Map(changed.map((item) => [item.src, item]));
    const before = items.filter((item) => now.has(item.src));
    if (!(await save(() => comicBridge.setTerms(taskId, changed.map(entryOf))))) return false;
    offerUndo(format(t.changedTerms, { n: changed.length }), before);
    return true;
  };
  const addMany = async (entries: ComicTermEntry[]) => {
    if (!(await save(() => comicBridge.setTerms(taskId, completed(entries, items))))) return false;
    setSearch("");
    setKind(ANY);
    const names = new Set(entries.map((entry) => entry.src));
    const before = items.filter((item) => names.has(item.src));
    const known = new Set(before.map((item) => item.src));
    setChecked(names);
    offerUndo(format(t.addedTerms, { n: names.size }), before, [...names].filter((name) => !known.has(name)));
    return true;
  };
  const drop = async (gone: ComicTerm[]) => {
    if (!(await save(() => comicBridge.dropTerms(taskId, gone.map((item) => item.src))))) return;
    setPicked(null);
    setFewerThan(null);
    setChecked(new Set());
    offerUndo(format(t.removedTerms, { n: gone.length }), gone);
  };
  const adopt = (entries: Parameters<typeof comicBridge.adoptTerms>[1]) =>
    apply(async () => {
      const answer = await comicBridge.adoptTerms(taskId, entries);
      tell(format(t.usedTerms, { n: answer.used }));
      return answer;
    });
  const importTerms = async () => {
    try {
      const { path } = await dialogsBridge.chooseGlossaryFile();
      if (path) await adopt((await glossaryBridge.importRules(path)).entries);
    } catch (error) {
      report(error);
    }
  };
  const exportTerms = async () => {
    try {
      const { path } = await dialogsBridge.chooseSavePath(`${comic.title} ${t.termTable}.xlsx`, ["xlsx", "json"]);
      if (!path) return;
      const entries = items.map(({ src, dst, info, places }) => ({
        src,
        dst,
        info,
        regex: false,
        case_sensitive: false,
        enabled: true,
        frequency: places.length,
      }));
      await glossaryBridge.exportRules(path, entries);
    } catch (error) {
      report(error);
    }
  };

  const heads: [SortKey | null, string][] = [
    ["src", t.term],
    ["dst", t.written],
    ["kind", t.category],
    [null, t.note],
    ["times", t.times],
  ];

  return (
    <div className={styles.terms}>
      <section
        className={styles.tableSide}
        onKeyDown={(event) => {
          const isTyping = event.target instanceof HTMLInputElement && event.target.type !== "checkbox";
          if (isTyping || chosen.length === 0 || !["Delete", "Backspace"].includes(event.key)) return;
          event.preventDefault();
          void drop(chosen);
        }}
      >
        <div className={styles.tools}>
          <SearchField label={t.search} value={search} onChange={setSearch} />
          {kinds.length > 1 || kind !== ANY ? (
            <Select
              variant="field"
              className={styles.kindFilter}
              aria-label={t.category}
              value={kind}
              onChange={({ target }) => setKind(target.value)}
            >
              <option value={ANY}>{t.category}</option>
              {kinds.map(([name, n]) => (
                <option key={name} value={name}>
                  {`${name || "—"} ${n}`}
                </option>
              ))}
            </Select>
          ) : null}
          <IconButton label={t.addTerm} onClick={() => setIsAdding(true)}>
            <Plus size={18} />
          </IconButton>
          <IconButton
            label={t.cutTerms}
            aria-pressed={isCutting}
            disabled={items.length === 0 && !isCutting}
            onClick={() => setFewerThan(isCutting ? null : "2")}
          >
            <ListFilter size={18} />
          </IconButton>
          <span className={styles.space} />
          {term && chosen.length === 0 ? (
            <IconButton label={t.removeBox} onClick={() => void drop([term])}>
              <Trash2 size={18} />
            </IconButton>
          ) : null}
          <Button
            variant="ghost"
            className={styles.soft}
            icon={<ScanSearch size={16} />}
            disabled={!canRun}
            onClick={() => void apply(() => comicBridge.extractTerms(taskId))}
          >
            {t.extractAgain}
          </Button>
          <Menu
            label={t.more}
            icon={<Ellipsis size={18} />}
            items={[
              { label: t.addTerms, icon: <ListPlus size={16} />, onPick: () => setPasted("") },
              { label: t.termPrompt, icon: <Pencil size={16} />, onPick: () => openPrompt(prompt) },
              {
                label: t.useGlossary,
                icon: <BookText size={16} />,
                disabled: busy || glossary.length === 0,
                onPick: () => void adopt(glossary),
              },
              { label: t.importTerms, icon: <Download size={16} />, onPick: () => void importTerms() },
              { label: t.exportTerms, icon: <Upload size={16} />, disabled: items.length === 0, onPick: () => void exportTerms() },
            ]}
          />
          {promptModal}
        </div>
        {isCutting ? (
          <div className={styles.cut}>
            <label>
              {t.fewerThan}
              <input
                type="text"
                inputMode="numeric"
                autoFocus
                value={fewerThan}
                onChange={({ target }) => setFewerThan(target.value.replace(/\D/g, "").slice(0, 4))}
                onKeyDown={({ key }) => key === "Escape" && setFewerThan(null)}
              />
            </label>
            <Button
              variant="ghost"
              className={styles.soft}
              icon={<Trash2 size={16} />}
              disabled={shown.length === 0 || (!fewerThan && !search.trim() && kind === ANY)}
              onClick={() => void drop(shown)}
            >
              {format(t.cut, { n: shown.length })}
            </Button>
            <IconButton label={t.close} onClick={() => setFewerThan(null)}>
              <X size={18} />
            </IconButton>
          </div>
        ) : null}
        {chosen.length > 0 ? (
          <TermBatch items={chosen} onChange={changeMany} onDrop={() => void drop(chosen)} onClose={() => setChecked(new Set())} />
        ) : null}
        <div className={styles.termHead} role="row">
          <input
            type="checkbox"
            aria-label={t.selectAll}
            disabled={isCutting || shown.length === 0}
            checked={chosen.length > 0 && chosen.length === shown.length}
            ref={(box) => {
              if (box) box.indeterminate = chosen.length > 0 && chosen.length < shown.length;
            }}
            onChange={() => setChecked(chosen.length > 0 ? new Set() : new Set(shown.map((item) => item.src)))}
          />
          {heads.map(([key, label]) =>
            key ? (
              <span
                key={label}
                role="columnheader"
                aria-sort={sort?.key !== key ? "none" : sort.isDown ? "descending" : "ascending"}
              >
                <button type="button" data-on={sort?.key === key || undefined} onClick={() => setSort(nextSort(sort, key))}>
                  {label}
                  {sort?.key !== key ? null : sort.isDown ? <ArrowDown size={12} aria-hidden /> : <ArrowUp size={12} aria-hidden />}
                </button>
              </span>
            ) : (
              <span key={label} role="columnheader">
                {label}
              </span>
            ),
          )}
        </div>
        <div className={styles.table} data-tour="terms">
          {isAdding ? (
            <NewTerm
              onClose={() => setIsAdding(false)}
              onPasteMany={(text) => {
                setIsAdding(false);
                setPasted(text);
              }}
              onSave={(entry) => {
                setIsAdding(false);
                void change(entry).then((saved) => saved && setPicked(entry.src.trim()));
              }}
            />
          ) : null}
          {shown.map((item) => (
            <div key={item.src} className={styles.termLine} data-picked={item.src === picked || undefined}>
              <label className={styles.tick}>
                <input
                  type="checkbox"
                  aria-label={item.src}
                  disabled={isCutting}
                  checked={!isCutting && checked.has(item.src)}
                  onChange={(event) => tick(item.src, (event.nativeEvent as MouseEvent).shiftKey)}
                />
              </label>
              {item.src === picked ? (
                <div className={styles.termRow}>
                  <strong>{item.src}</strong>
                  <DraftField
                    label={t.written}
                    value={item.dst}
                    onSave={(dst) => (dst.trim() ? change({ ...item, dst }) : Promise.resolve(false))}
                  />
                  <DraftField label={t.category} value={item.kind} onSave={(kind) => change({ ...item, kind })} />
                  <DraftField label={t.note} value={item.note} onSave={(note) => change({ ...item, note })} />
                  <span className={styles.count}>{item.places.length}</span>
                </div>
              ) : (
                <button
                  type="button"
                  className={styles.termRow}
                  onClick={(event) => {
                    if (!isCutting && (event.shiftKey || event.metaKey || event.ctrlKey)) tick(item.src, event.shiftKey);
                    else setPicked(item.src);
                  }}
                >
                  <strong>{item.src}</strong>
                  <span>{item.dst}</span>
                  <span className={styles.quiet}>{item.kind}</span>
                  <span>{item.note}</span>
                  <span className={styles.count}>{item.places.length}</span>
                </button>
              )}
            </div>
          ))}
        </div>
      </section>
      {term && term.places.length > 0 ? (
        <aside className={styles.panel}>
          <div className={styles.field}>
            <span className={styles.label}>{t.occurs}</span>
            <div className={styles.occurs}>
              {term.places.map((place) => {
                const text = byKey.get(regionKey(place));
                if (!text) return null;
                const book = comic.books.length > 1 ? bookOf(comic.books, text.page) : null;
                const pages = comic.pages.filter((item) => !book || item.book === book.id);
                const page = pages.findIndex((item) => item.path === text.page) + 1;
                return (
                  <button key={regionKey(place)} type="button" onClick={() => go("texts", regionKey(place))}>
                    <span>{text.source_text}</span>
                    <small>{[book && bookName(book), format(t.page, { n: page }), names.get(text.speaker)].filter(Boolean).join(" · ")}</small>
                  </button>
                );
              })}
            </div>
          </div>
        </aside>
      ) : null}
      {pasted !== null ? <AddTerms text={pasted} onAdd={addMany} onClose={() => setPasted(null)} /> : null}
      <Footer comic={comic} screen="terms" />
    </div>
  );
}
