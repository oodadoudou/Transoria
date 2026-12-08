import { type CSSProperties, type ReactNode, useState } from "react";
import { HelpTip } from "./HelpTip";
import styles from "./NumberField.module.css";

const NUM = new Intl.NumberFormat("en");

interface NumberFieldProps {
  label: string;
  labelExtra?: ReactNode;
  value: number;
  onChange?: (v: number) => void;
  /** When set, a `?` button toggles this hint inline below the row. */
  help?: string;
  /** Optional trailing unit (e.g. "s", "/min"). */
  unit?: string;
  min?: number;
  max?: number;
  /** Width of the input; defaults to 96 px so 6-digit numbers fit cleanly. */
  inputWidth?: string;
}

/**
 * Label · ? · numeric input. Replaces the previous slider grammar — desktop
 * users want to type exact values, and the slider's pixel-precision rarely
 * matched the values they had in mind. The `?` toggle reveals a short hint
 * paragraph explaining what the parameter does.
 */
export function NumberField({
  label,
  labelExtra,
  value,
  onChange,
  help,
  unit,
  min,
  max,
  inputWidth = "96px",
}: NumberFieldProps) {
  // Local "draft" so the user can clear the field, type a partial
  // value, or pause mid-edit without the controlled-component cycle
  // snapping the visible text back to the last committed number on
  // every keystroke. ``null`` means "follow the prop value".
  const [draft, setDraft] = useState<string | null>(null);

  const display = draft ?? NUM.format(value);

  const handleChange = (raw: string) => {
    if (!onChange) return;
    const stripped = raw.replace(/[^\d.-]/g, "");
    setDraft(stripped);
    // Only commit upstream when the draft parses to a real number;
    // empty / lone sign / lone dot are valid intermediate states the
    // user is still editing.
    if (stripped === "" || stripped === "-" || stripped === ".") return;
    const num = Number(stripped);
    if (Number.isNaN(num)) return;
    let clamped = num;
    if (min !== undefined) clamped = Math.max(min, clamped);
    if (max !== undefined) clamped = Math.min(max, clamped);
    onChange(clamped);
  };

  const handleBlur = () => {
    // On blur, hand the display back to the prop value. If the user
    // left the field empty / partial, the last committed number wins
    // — but no surprise default is forced; the input just rejoins
    // what the parent already has.
    setDraft(null);
  };

  return (
    <div className={styles.field}>
      <div className={styles.row}>
        <div className={styles.labelWrap}>
          <span className={styles.label}>{label}</span>
          {labelExtra}
          {help ? <HelpTip>{help}</HelpTip> : null}
        </div>
        <div className={styles.inputWrap}>
          <input
            type="text"
            aria-label={label}
            inputMode="numeric"
            className={`${styles.input} tnum`}
            value={display}
            style={{ width: inputWidth } as CSSProperties}
            onChange={(e) => handleChange(e.target.value)}
            onBlur={handleBlur}
            spellCheck={false}
            readOnly={!onChange}
          />
          {unit ? <span className={styles.unit}>{unit}</span> : null}
        </div>
      </div>
    </div>
  );
}
