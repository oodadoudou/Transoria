import { FileWarning } from "lucide-react";
import { format, useMessages } from "@/locales";
import styles from "./comic.module.css";
import { pageRanges } from "./pageRanges";

export function KeptPages({ pages }: { pages: readonly number[] }) {
  const t = useMessages().comic;
  if (pages.length === 0) return null;
  return (
    <p className={styles.kept}>
      <FileWarning size={16} aria-hidden />
      <span>{format(t.keptPages, { pages: pageRanges(pages, t.pageJoiner) })}</span>
    </p>
  );
}
