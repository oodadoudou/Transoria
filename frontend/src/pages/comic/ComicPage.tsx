import { useMemo, useState } from "react";
import { ArrowLeft, Check, CircleHelp, Settings } from "lucide-react";
import { IconButton } from "@/components/IconButton";
import { useMessages } from "@/locales";
import { BookSwitch } from "./BookSwitch";
import { shownBook } from "./books";
import { Export } from "./Export";
import { Home } from "./Home";
import { SettingsModal } from "./SettingsModal";
import { Setup } from "./Setup";
import { Tour } from "./Tour";
import { reachable, SCREENS } from "./steps";
import { Terms } from "./Terms";
import { Texts } from "./Texts";
import { Translation } from "./Translation";
import { useComicStore } from "./useComicStore";
import { useOpenComic } from "./useOpenComic";
import styles from "./comic.module.css";

export function ComicPage() {
  const messages = useMessages();
  const t = messages.comic;
  const { comic, screen, book: wantedBook, returning, settingsDraft, go, close, openSettings } = useComicStore();
  const [replay, setReplay] = useState(0);
  const taskId = comic?.task_id;
  useOpenComic();

  const book = comic ? shownBook(comic, wantedBook) : null;
  const bookId = book?.id;
  // After the first screen there are only the pages that are translated, and for one book only its own.
  const all = useMemo(() => comic && { ...comic, pages: comic.pages.filter((page) => page.state === "on") }, [comic]);
  const view = useMemo(
    () => (all && bookId !== undefined ? { ...all, pages: all.pages.filter((page) => page.book === bookId) } : all),
    [all, bookId],
  );
  const viewKey = `${taskId}\n${bookId ?? ""}`;
  const open = comic ? reachable(comic) : [];
  return (
    <div className={styles.page}>
      <header className={styles.header}>
        <div className={styles.title} data-books={book && (screen === "texts" || screen === "translation") ? "" : undefined}>
          {comic ? (
            <>
              <IconButton label={t.home} onClick={close}>
                <ArrowLeft size={18} />
              </IconButton>
              <h1 className={styles.name} title={comic.title}>
                {comic.title}
              </h1>
              {book && (screen === "texts" || screen === "translation") ? <BookSwitch comic={comic} book={book} /> : null}
            </>
          ) : null}
        </div>
        {comic ? (
          <ol className={styles.steps}>
            {SCREENS.map((item) => {
              const done = SCREENS.indexOf(item) < SCREENS.indexOf(screen);
              return (
                <li key={item}>
                  <button
                    type="button"
                    aria-current={item === screen ? "step" : undefined}
                    disabled={!open.includes(item)}
                    onClick={() => go(item)}
                  >
                    {done ? <Check size={14} aria-hidden /> : null}
                    {t.steps[item]}
                  </button>
                </li>
              );
            })}
          </ol>
        ) : (
          <span />
        )}
        <div className={styles.headTools}>
          {comic?.settings ? (
            <IconButton label={messages.pages.comic.settings} onClick={openSettings}>
              <Settings size={18} />
            </IconButton>
          ) : null}
          <IconButton label={t.tour} onClick={() => setReplay((count) => count + 1)}>
            <CircleHelp size={18} />
          </IconButton>
        </div>
      </header>
      {comic === null && !returning ? <Home /> : null}
      {comic && screen === "confirm" ? <Setup key={comic.task_id} comic={comic} /> : null}
      {view && screen === "texts" ? <Texts key={viewKey} comic={view} book={book} /> : null}
      {all && screen === "terms" ? <Terms key={all.task_id} comic={all} /> : null}
      {view && screen === "translation" ? <Translation key={viewKey} comic={view} book={book} /> : null}
      {comic && screen === "export" ? <Export key={comic.task_id} comic={comic} /> : null}
      {comic?.settings && settingsDraft ? <SettingsModal comic={comic} settings={comic.settings} draft={settingsDraft} /> : null}
      {returning ? null : <Tour screen={comic ? screen : "home"} replay={replay} />}
    </div>
  );
}
