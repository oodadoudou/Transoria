import { Trash2, Undo2 } from "lucide-react";
import type { ComicPage, ComicPageState } from "@/bridge";
import { IconButton } from "@/components/IconButton";
import { format, useMessages } from "@/locales";
import { useToastStore } from "@/store/useToastStore";
import { Thumbnail } from "./Thumbnail";
import styles from "./comic.module.css";

interface PageGridProps {
  taskId: string;
  pages: readonly ComicPage[];
  disabled?: boolean;
  onChange: (paths: string[], state: ComicPageState) => void;
}

const pathsOf = (pages: readonly ComicPage[]) => pages.map((page) => page.path);

/** Every picture, with a tick for those to be translated. The others stay as they are. */
export function PageGrid({ taskId, pages, disabled, onChange }: PageGridProps) {
  const t = useMessages().comic;
  const listed = pages.filter((page) => page.state !== "removed");
  const removed = pages.filter((page) => page.state === "removed");
  const off = listed.filter((page) => page.state === "off");
  const isAll = listed.length > 0 && off.length === 0;
  const chapters = [...new Set(listed.map((page) => page.chapter))];

  const remove = (gone: readonly ComicPage[]) => {
    onChange(pathsOf(gone), "removed");
    useToastStore.getState().push({
      variant: "success",
      title: format(t.removedPages, { n: gone.length }),
      durationMs: 8000,
      action: {
        label: t.undo,
        run: () => {
          for (const state of ["on", "off"] as const) {
            const back = gone.filter((page) => page.state === state);
            if (back.length > 0) onChange(pathsOf(back), state);
          }
        },
      },
    });
  };
  return (
    <div className={styles.grid} data-tour="pages">
      <div className={styles.gridHead}>
        <label className={styles.allPages}>
          <input
            type="checkbox"
            aria-label={t.all}
            checked={isAll}
            ref={(box) => {
              if (box) box.indeterminate = !isAll && off.length < listed.length;
            }}
            disabled={disabled || listed.length === 0}
            onChange={() => onChange(pathsOf(isAll ? listed : off), isAll ? "off" : "on")}
          />
          {format(t.pagesOf, { n: listed.length - off.length, all: listed.length })}
        </label>
        <span className={styles.space} />
        {removed.length > 0 ? (
          <IconButton
            label={format(t.restorePages, { n: removed.length })}
            disabled={disabled}
            onClick={() => onChange(pathsOf(removed), "on")}
          >
            <Undo2 size={16} />
          </IconButton>
        ) : null}
        {off.length > 0 ? (
          <IconButton label={format(t.removeOff, { n: off.length })} disabled={disabled} onClick={() => remove(off)}>
            <Trash2 size={16} />
          </IconButton>
        ) : null}
      </div>
      {chapters.map((chapter) => (
        <section key={chapter}>
          {chapters.length > 1 ? <h2 className={styles.label}>{chapter}</h2> : null}
          <ul className={styles.thumbs}>
            {listed
              .filter((page) => page.chapter === chapter)
              .map((page) => (
                <li key={page.path} data-off={page.state === "off" || undefined}>
                  <label>
                    <Thumbnail taskId={taskId} page={page} />
                    <input
                      type="checkbox"
                      aria-label={format(t.page, { n: pages.indexOf(page) + 1 })}
                      checked={page.state === "on"}
                      disabled={disabled}
                      onChange={() => onChange([page.path], page.state === "on" ? "off" : "on")}
                    />
                  </label>
                  <IconButton
                    size="sm"
                    label={t.delete}
                    className={styles.thumbRemove}
                    disabled={disabled}
                    onClick={() => remove([page])}
                  >
                    <Trash2 size={14} />
                  </IconButton>
                </li>
              ))}
          </ul>
        </section>
      ))}
    </div>
  );
}
