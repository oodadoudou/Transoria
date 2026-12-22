import { useEffect, useRef, useState } from "react";

interface DraftFieldProps {
  label: string;
  value: string;
  /** Lines of a longer text; without it the field has one line. */
  rows?: number;
  autoFocus?: boolean;
  className?: string;
  style?: React.CSSProperties;
  onSave: (value: string) => Promise<boolean>;
  onLeave?: () => void;
}

/** Saves when it is left; Escape gives up what was typed. */
export function DraftField({ label, value, rows, autoFocus, className, style, onSave, onLeave }: DraftFieldProps) {
  const [draft, setDraft] = useState(value);
  // What the text was when the typing began; null while nobody types.
  const before = useRef<string | null>(null);
  const isDropped = useRef(false);
  useEffect(() => {
    if (before.current === null) setDraft(value);
  }, [value]);

  const leave = () => {
    const changed = !isDropped.current && before.current !== null && draft !== before.current;
    before.current = null;
    isDropped.current = false;
    if (!changed) {
      setDraft(value);
      return;
    }
    void onSave(draft).then((saved) => {
      if (!saved && before.current === null) setDraft(value);
    });
  };
  const latest = useRef(leave);
  latest.current = leave;
  // A field that goes away while it is typed in gets no blur.
  useEffect(() => () => latest.current(), []);

  const field = {
    "aria-label": label,
    className,
    style,
    value: draft,
    autoFocus,
    spellCheck: false,
    onFocus: (event: React.FocusEvent<HTMLInputElement | HTMLTextAreaElement>) => {
      before.current = draft;
      if (autoFocus) event.currentTarget.setSelectionRange(draft.length, draft.length);
    },
    onChange: (event: { target: { value: string } }) => setDraft(event.target.value),
    onBlur: () => {
      leave();
      onLeave?.();
    },
    onKeyDown: (event: React.KeyboardEvent<HTMLElement>) => {
      if (event.nativeEvent.isComposing) return;
      const isDone = event.key === "Enter" && (!rows || event.metaKey || event.ctrlKey);
      if (event.key !== "Escape" && !isDone) return;
      event.preventDefault();
      event.stopPropagation();
      isDropped.current = event.key === "Escape";
      event.currentTarget.blur();
    },
  };
  return rows ? <textarea rows={rows} {...field} /> : <input type="text" {...field} />;
}
