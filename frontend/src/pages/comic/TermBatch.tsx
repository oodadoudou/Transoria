import { useState } from "react";
import { Replace, Trash2, X } from "lucide-react";
import type { ComicTerm } from "@/bridge";
import { Button } from "@/components/Button";
import { IconButton } from "@/components/IconButton";
import { format, useMessages } from "@/locales";
import { DraftField } from "./DraftField";
import { replacedIn } from "./termList";
import styles from "./comic.module.css";

interface TermBatchProps {
  items: ComicTerm[];
  onChange: (changed: ComicTerm[]) => Promise<boolean>;
  onDrop: () => void;
  onClose: () => void;
}

/** What can be done with several terms at once. */
export function TermBatch({ items, onChange, onDrop, onClose }: TermBatchProps) {
  const t = useMessages().comic;
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const replaced = replacedIn(items, from, to);
  const kinds = new Set(items.map((item) => item.kind));
  return (
    <div className={styles.cut}>
      <strong>{format(t.selectedTerms, { n: items.length })}</strong>
      <label>
        {t.category}
        <DraftField
          key={items.map((item) => item.src).join("\n")}
          label={t.category}
          value={kinds.size === 1 ? [...kinds][0] : ""}
          onSave={(kind) => onChange(items.map((item) => ({ ...item, kind })))}
        />
      </label>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (replaced.length === 0) return;
          void onChange(replaced).then((done) => done && setFrom(""));
        }}
      >
        <label>
          {t.replaceFrom}
          <input type="text" spellCheck={false} value={from} onChange={({ target }) => setFrom(target.value)} />
        </label>
        <label>
          {t.replaceTo}
          <input type="text" spellCheck={false} value={to} onChange={({ target }) => setTo(target.value)} />
        </label>
        <Button type="submit" variant="ghost" className={styles.soft} icon={<Replace size={16} />} disabled={replaced.length === 0}>
          {format(t.replaceCount, { n: replaced.length })}
        </Button>
      </form>
      <span className={styles.space} />
      <IconButton label={t.removeBox} onClick={onDrop}>
        <Trash2 size={18} />
      </IconButton>
      <IconButton label={t.close} onClick={onClose}>
        <X size={18} />
      </IconButton>
    </div>
  );
}
