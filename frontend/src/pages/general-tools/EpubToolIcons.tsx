import type { ReactNode } from "react";
import styles from "./EpubToolsPage.module.css";

export type EpubToolIconId =
  | "epubCompress"
  | "epubMerge"
  | "epubConvert"
  | "txtToEpub"
  | "epubMetadata"
  | "epubContent"
  | "epubRepair"
  | "batchReplacement";

function sparkle(cx: number, cy: number, r: number): string {
  const k = r * 0.18;
  return [
    `M${cx} ${cy - r}`,
    `C${cx + k} ${cy - k} ${cx + k} ${cy - k} ${cx + r} ${cy}`,
    `C${cx + k} ${cy + k} ${cx + k} ${cy + k} ${cx} ${cy + r}`,
    `C${cx - k} ${cy + k} ${cx - k} ${cy + k} ${cx - r} ${cy}`,
    `C${cx - k} ${cy - k} ${cx - k} ${cy - k} ${cx} ${cy - r}Z`,
  ].join("");
}

const book = (
  <>
    <path className={styles.iconInk} d="M5.5 4.5h9.5a1 1 0 0 1 1 1v12.5H6.5a1 1 0 0 0 0 2H16" />
    <path className={styles.iconInk} d="M5.5 4.5v14.5" />
  </>
);

const GLYPHS: Record<EpubToolIconId, ReactNode> = {
  epubCompress: (
    <>
      <path className={styles.iconInk} d="M8.5 5h7a1 1 0 0 1 1 1v11.5h-7a1 1 0 0 0 0 2h7" />
      <path className={styles.iconInk} d="M8.5 5v13.5" />
      <path className={styles.iconGold} d="M2.5 12h3.2M4.4 10.2 6 12l-1.6 1.8" />
      <path className={styles.iconGold} d="M21.5 12h-3.2M19.6 10.2 18 12l1.6 1.8" />
    </>
  ),
  epubMerge: (
    <>
      <path className={styles.iconInk} d="M3 4h5l2 2v6H3z" />
      <path className={styles.iconInk} d="M5 8h3" />
      <path className={styles.iconInk} d="M14 4h5l2 2v6h-7z" />
      <path className={styles.iconInk} d="M16 8h3" />
      <path className={styles.iconGold} d="M6.5 13.5c0 2 2.5 2.5 5.5 3.5 3-1 5.5-1.5 5.5-3.5" />
      <path className={styles.iconInk} d="M9 17.5h4.5l1.5 1.5v2.5H9z" />
    </>
  ),
  epubConvert: (
    <>
      <path className={styles.iconInk} d="M3.5 5h5.5a1 1 0 0 1 1 1v10.5H4.5a1 1 0 0 0 0 2H10" />
      <path className={styles.iconInk} d="M3.5 5v12.5" />
      <path className={styles.iconGold} d="M12 12h3.6M14.2 10.4 15.8 12l-1.6 1.6" />
      <path className={styles.iconInk} d="M18 8h3M18 12h3M18 16h2" />
    </>
  ),
  txtToEpub: (
    <>
      <path className={styles.iconInk} d="M3 8h3M3 12h3M3 16h2" />
      <path className={styles.iconGold} d="M8.2 12h3.6M10.4 10.4 12 12l-1.6 1.6" />
      <path className={styles.iconInk} d="M14 5h5.5a1 1 0 0 1 1 1v10.5H15a1 1 0 0 0 0 2h5.5" />
      <path className={styles.iconInk} d="M14 5v12.5" />
    </>
  ),
  epubMetadata: (
    <>
      <path className={styles.iconInk} d="M4 4.5h9.5a1 1 0 0 1 1 1V10M14.5 19H5a1 1 0 0 1 0-2h4" />
      <path className={styles.iconInk} d="M4 4.5V18" />
      <path className={styles.iconGold} d="M12 12.5h5.5l3 3.25-3 3.25H12z" />
      <circle className={styles.iconGoldFill} cx="14.6" cy="15.75" r="1" />
    </>
  ),
  epubContent: (
    <>
      <path className={styles.iconInk} d="M5 3.5h8l3.5 3.5v4" />
      <path className={styles.iconInk} d="M5 3.5v17h6" />
      <path className={styles.iconInk} d="M8 9h5M8 12.5h4" />
      <path className={styles.iconGold} d="M14.5 20.5 15 18l5-5 2 2-5 5z" />
      <path className={styles.iconGold} d="M18.8 14.2l2 2" />
    </>
  ),
  epubRepair: (
    <>
      {book}
      <path className={styles.iconGoldFill} d={sparkle(18.5, 4.8, 3.3)} />
      <path className={styles.iconGoldFill} d={sparkle(21, 10.2, 1.5)} />
    </>
  ),
  batchReplacement: (
    <>
      <text className={styles.iconLetter} x="2.6" y="11">A</text>
      <text className={styles.iconLetter} x="13.4" y="21.2">B</text>
      <path className={styles.iconGold} d="M12 5.5h5.5a2 2 0 0 1 2 2v2.7M17.9 8.6l1.6 1.6 1.6-1.6" />
      <path className={styles.iconGold} d="M11 18.5H5.5a2 2 0 0 1-2-2v-2.7M5.1 15.4l-1.6-1.6-1.6 1.6" />
    </>
  ),
};

export function EpubToolIcon({ id }: { id: EpubToolIconId }) {
  return (
    <span className={styles.toolIcon} aria-hidden>
      <svg viewBox="0 0 24 24">{GLYPHS[id]}</svg>
    </span>
  );
}
