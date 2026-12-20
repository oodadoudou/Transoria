import { forwardRef, useImperativeHandle, useRef, type KeyboardEvent } from "react";
import { Search, X } from "lucide-react";
import { useMessages } from "@/locales";
import styles from "./SearchField.module.css";

interface SearchFieldProps {
  value: string;
  onChange: (value: string) => void;
  label: string;
  className?: string;
  autoFocus?: boolean;
  disabled?: boolean;
  onKeyDown?: (event: KeyboardEvent<HTMLInputElement>) => void;
}

export const SearchField = forwardRef<HTMLInputElement, SearchFieldProps>(function SearchField(
  { value, onChange, label, className, ...rest },
  ref,
) {
  const clearLabel = useMessages().common.clear;
  const input = useRef<HTMLInputElement>(null);
  useImperativeHandle(ref, () => input.current as HTMLInputElement);
  return (
    <span className={`${styles.wrap} ${className ?? ""}`.trim()}>
      <Search size={15} aria-hidden className={styles.icon} />
      <input
        {...rest}
        ref={input}
        type="search"
        aria-label={label}
        title={label}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        spellCheck={false}
        className={styles.input}
      />
      {value ? (
        <button
          type="button"
          className={styles.clear}
          aria-label={clearLabel}
          title={clearLabel}
          onClick={() => {
            onChange("");
            input.current?.focus();
          }}
        >
          <X size={14} aria-hidden />
        </button>
      ) : null}
    </span>
  );
});
