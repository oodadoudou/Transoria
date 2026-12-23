import { Check } from "lucide-react";
import { comicBridge, type ComicSnapshot, type ComicText } from "@/bridge";
import { Button } from "@/components/Button";
import { useMessages } from "@/locales";
import { useLatest } from "./useLatest";
import { useTextActions } from "./useTexts";
import styles from "./comic.module.css";

const WIDTH = 720;

/** The painting that was paid for but not taken, to be taken all the same. */
export function Refused({ comic, region }: { comic: ComicSnapshot; region: ComicText }) {
  const t = useMessages().comic;
  const { takeRefused } = useTextActions(comic);
  const { value } = useLatest(`${comic.task_id}\n${region.refused}`, "", () =>
    comicBridge.refusedPicture(comic.task_id, region, WIDTH),
  );
  if (!value) return null;
  return (
    <div className={styles.refused}>
      <img src={value.data_url} alt={t.repaint} />
      <Button variant="ghost" className={styles.soft} icon={<Check size={16} />} onClick={() => void takeRefused(region)}>
        {t.takeRefused}
      </Button>
    </div>
  );
}
