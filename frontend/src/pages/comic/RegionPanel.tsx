import { useState } from "react";
import { AArrowDown, AArrowUp, Image as ImageIcon, ImageOff, Languages, Paintbrush, Trash2, Undo2 } from "lucide-react";
import type { ComicSnapshot, ComicText } from "@/bridge";
import { Button } from "@/components/Button";
import { IconButton } from "@/components/IconButton";
import { Select } from "@/components/Select";
import { format, useMessages } from "@/locales";
import type { Messages } from "@/locales/types";
import { useModelProfiles } from "@/store/useModelProfilesStore";
import { useTaskStore } from "@/store/useTaskStore";
import { useToastStore } from "@/store/useToastStore";
import { DraftField } from "./DraftField";
import { More } from "./More";
import { Refused } from "./Refused";
import { Speaker } from "./Speaker";
import { canPaint } from "./presets";
import { useComicStore } from "./useComicStore";
import { useEnvironment } from "./useEnvironment";
import { useTextActions } from "./useTexts";
import styles from "./comic.module.css";

const SIZE_STEP = 10;
const SMALLEST = 30;
const LARGEST = 300;
const MIXED = "mixed";

export function issueName(issue: string, t: Messages["comic"]): string {
  const names: Record<string, string> = t.issues;
  return names[issue.split(":")[0]] ?? issue;
}

/** That something failed says less than what is wrong because of it. */
export function shownIssues(issues: string[]): string[] {
  const plain = issues.filter((issue) => !issue.startsWith("failed: "));
  return plain.length > 0 ? plain : issues;
}

export const STILL_THERE = ["not_erased", "not_repainted"];
const PAINTING_IS_NO_HELP = new Set(["page_read_only", "does_not_fit", "missing_glyphs", "unsure_reading"]);

/** The list a text is kept in: what only painting can settle stays together. */
export function mainIssue(issues: string[]): string {
  const left = STILL_THERE.find((issue) => issues.includes(issue));
  if (left && !issues.some((issue) => PAINTING_IS_NO_HELP.has(issue))) return left;
  return shownIssues(issues)[0].split(":")[0];
}

function Lettering({ comic, regions }: { comic: ComicSnapshot; regions: ComicText[] }) {
  const t = useMessages().comic;
  const { edit } = useTextActions(comic);
  const [environment] = useEnvironment();
  const { size, face, direction } = regions[0];
  const isOneSize = regions.every((region) => region.size === size);
  const isOneFace = regions.every((region) => region.face === face);
  const isOneDirection = regions.every((region) => region.direction === direction);
  const resize = (by: number) => {
    for (const now of new Set(regions.map((region) => region.size))) {
      const members = regions.filter((region) => region.size === now);
      void edit(members, { size: Math.min(LARGEST, Math.max(SMALLEST, now + by)) });
    }
  };
  return (
    <div className={styles.field}>
      <span className={styles.label}>{t.lettering}</span>
      <div className={styles.lettering}>
        <IconButton label={t.smaller} disabled={regions.every((region) => region.size <= SMALLEST)} onClick={() => resize(-SIZE_STEP)}>
          <AArrowDown size={18} />
        </IconButton>
        <span className={styles.count}>{isOneSize ? `${size}%` : "—"}</span>
        <IconButton label={t.larger} disabled={regions.every((region) => region.size >= LARGEST)} onClick={() => resize(SIZE_STEP)}>
          <AArrowUp size={18} />
        </IconButton>
        <Select
          variant="field"
          aria-label={t.face}
          className={styles.letteringChoice}
          value={isOneFace ? face : MIXED}
          onChange={({ target }) => target.value !== MIXED && void edit(regions, { face: target.value })}
        >
          {isOneFace ? null : <option value={MIXED}>—</option>}
          <option value="">{t.faces.auto}</option>
          {(environment?.faces ?? []).map((name) => (
            <option key={name} value={name}>
              {(t.faces as Record<string, string>)[name] ?? name}
            </option>
          ))}
        </Select>
        {comic.settings?.target_language.startsWith("zh") ? (
          <Select
            variant="field"
            aria-label={t.direction}
            className={styles.letteringChoice}
            value={isOneDirection ? direction : MIXED}
            onChange={({ target }) =>
              target.value !== MIXED && void edit(regions, { direction: target.value as ComicText["direction"] })
            }
          >
            {isOneDirection ? null : <option value={MIXED}>—</option>}
            <option value="">{t.directions.auto}</option>
            <option value="vertical">{t.directions.vertical}</option>
            <option value="horizontal">{t.directions.horizontal}</option>
          </Select>
        ) : null}
      </div>
    </div>
  );
}

interface RegionPanelProps {
  comic: ComicSnapshot;
  regions: ComicText[];
  /** What is offered to be painted at once while nothing is chosen. */
  everything: ComicText[];
  isMore: boolean;
  onMore: (isMore: boolean) => void;
}

export const isAskedFor = (item: ComicText): boolean => item.painting || item.queued;

/** What can be changed about one text, or about several at once. */
export function RegionPanel({ comic, regions, everything, isMore, onMore }: RegionPanelProps) {
  const t = useMessages().comic;
  const { canRun, edit, redo, remove } = useTextActions(comic);
  const { imageModels, hydrated } = useModelProfiles();
  const repaint = (wanted: ComicText[]) => {
    if (!hydrated || canPaint(imageModels.find(({ id }) => id === comic.plan.painter))) return void redo(wanted, "patch");
    useToastStore.getState().push({
      variant: "warning",
      title: t.errors.no_image_model,
      durationMs: 8000,
      action: {
        label: t.setUp,
        run: () => {
          useTaskStore.getState().navigate({ module: "comic", page: "main" });
          useComicStore.getState().openSettings();
        },
      },
    });
  };
  const [wish, setWish] = useState<string | null>(null);
  const region = regions[0];
  if (!region) {
    return (
      <aside className={styles.panel}>
        {everything.length > 0 ? (
          <div className={styles.actions}>
            <Button icon={<Paintbrush size={16} />} disabled={!canRun} onClick={() => repaint(everything)}>
              {format(t.repaintEvery, { n: everything.length })}
            </Button>
          </div>
        ) : null}
      </aside>
    );
  }

  const isOne = regions.length === 1;
  const reason = region.issues.find((issue) => issue.startsWith("failed: "))?.slice("failed: ".length);
  const reasonText = reason && (t.reasons[reason] ?? reason);
  const isKept = regions.every((item) => item.keep_original);
  const asked = wish ?? (isOne ? region.wish : "");
  const paintable = regions.filter((item) => !item.keep_original && !item.as_it_is && !isAskedFor(item));
  const again = () => void redo(regions, "translation", isOne || wish !== null ? asked.trim() : undefined);
  const earlier = (texts: string[]) => (
    <ul className={styles.history}>
      {texts.map((text) => (
        <li key={text}>
          <span>{text}</span>
          <IconButton size="sm" label={t.restore} onClick={() => void edit(regions, { translation: text })}>
            <Undo2 size={15} />
          </IconButton>
        </li>
      ))}
    </ul>
  );
  const replaced = isOne && region.note ? region.history.slice(0, 1) : [];
  const older = isOne ? region.history.slice(replaced.length) : [];
  // What the list was narrowed to is what comes first.
  const second = { variant: "ghost", className: styles.soft } as const;
  const retranslateButton = (
    <Button
      key="translate"
      {...(everything.length > 0 ? second : {})}
      icon={<Languages size={16} />}
      disabled={!canRun || isKept}
      onClick={again}
    >
      {t.retranslate}
    </Button>
  );
  const repaintButton = (
    <Button
      key="paint"
      {...(everything.length > 0 ? {} : second)}
      icon={<Paintbrush size={16} />}
      disabled={!canRun || paintable.length === 0}
      onClick={() => repaint(paintable)}
    >
      {isOne ? t.repaint : format(t.repaintAll, { n: paintable.length })}
    </Button>
  );
  return (
    <aside className={styles.panel}>
      {isOne ? null : <span className={styles.label}>{format(t.selected, { n: regions.length })}</span>}
      {isOne && isAskedFor(region) ? (
        <span className={styles.quiet} role="status">
          {region.painting ? t.painting : t.queued}
        </span>
      ) : null}
      {isOne && region.issues.length > 0 ? (
        <ul className={styles.issues}>
          {shownIssues(region.issues).map((issue) => (
            <li key={issue} title={STILL_THERE.includes(issue) || issue.startsWith("failed: ") ? reasonText : undefined}>
              <span className={styles.mark} />
              {issueName(issue, t)}
            </li>
          ))}
        </ul>
      ) : null}
      {isOne && region.refused && !isAskedFor(region) ? <Refused comic={comic} region={region} /> : null}
      {isOne ? (
        <>
          <div className={styles.field}>
            <span className={styles.label}>{t.original}</span>
            <DraftField
              label={t.original}
              rows={2}
              value={region.source_text}
              onSave={(source_text) => edit(regions, { source_text })}
            />
          </div>
          <div className={styles.field}>
            <span className={styles.label}>{t.translation}</span>
            <DraftField
              label={t.translation}
              rows={2}
              value={region.translation}
              onSave={(translation) => edit(regions, { translation })}
            />
          </div>
        </>
      ) : null}
      {region.note && replaced.length > 0 ? (
        <div className={styles.replaced}>
          <span className={styles.label}>{t.notes[region.note]}</span>
          {earlier(replaced)}
        </div>
      ) : null}
      <div className={styles.actions} data-tour="again">
        {everything.length > 0 ? [repaintButton, retranslateButton] : [retranslateButton, repaintButton]}
        <Button
          variant="ghost"
          className={isKept ? styles.softOn : styles.soft}
          icon={isKept ? <ImageIcon size={16} /> : <ImageOff size={16} />}
          aria-pressed={isKept}
          onClick={() => void edit(regions, { keep_original: !isKept })}
        >
          {t.keep}
        </Button>
        <IconButton label={t.removeBox} onClick={() => void remove(regions)}>
          <Trash2 size={18} />
        </IconButton>
      </div>
      <More label={t.more} summary={isOne ? region.wish : ""} isOpen={isMore} onToggle={onMore}>
        <div className={styles.field}>
          <span className={styles.label}>{t.wish}</span>
          <textarea
            rows={2}
            aria-label={t.wish}
            value={asked}
            spellCheck={false}
            onChange={(event) => setWish(event.target.value)}
            onBlur={() => wish !== null && void edit(regions, { wish: wish.trim() })}
          />
        </div>
        <Lettering comic={comic} regions={regions} />
        {isOne ? (
          <div className={styles.field}>
            <span className={styles.label}>{t.speaker}</span>
            <Speaker comic={comic} regions={regions} value={region.speaker} isLookedFor={region.speaker_looked_for} />
          </div>
        ) : null}
        {isOne && region.terms.length > 0 ? (
          <div className={styles.field}>
            <span className={styles.label}>{t.used}</span>
            <div className={styles.used}>
              {region.terms.map((term) => (
                <span key={term.src}>
                  {term.src} <b>{term.dst}</b>
                </span>
              ))}
            </div>
          </div>
        ) : null}
        {older.length > 0 ? (
          <div className={styles.field}>
            <span className={styles.label}>{t.earlier}</span>
            {earlier(older)}
          </div>
        ) : null}
      </More>
    </aside>
  );
}
