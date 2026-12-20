import { HelpTip } from './HelpTip';
import nfStyles from './NumberField.module.css';
import tfStyles from './TextField.module.css';

interface TextFieldProps {
  label: string;
  value: string;
  onChange?: (v: string) => void;
  help?: string;
  placeholder?: string;
  /** Render as a multi-line textarea (3+ rows). */
  multiline?: boolean;
  rows?: number;
  /** Use the monospace font (e.g., model IDs, URLs, JSON snippets). */
  mono?: boolean;
  stacked?: boolean;
}

export function TextField({
  label,
  value,
  onChange,
  help,
  placeholder,
  multiline,
  rows = 3,
  mono,
  stacked = false,
}: TextFieldProps) {
  const inputClass = [
    tfStyles.text,
    mono ? tfStyles.mono : '',
    multiline ? tfStyles.multi : '',
  ]
    .filter(Boolean)
    .join(' ');

  return (
    <div
      className={[
        nfStyles.row,
        tfStyles.row,
        multiline || stacked || !(label || help) ? tfStyles.rowStacked : "",
      ]
        .filter(Boolean)
        .join(" ")}
    >
      {label || help ? (
        <div className={nfStyles.labelWrap}>
          <span className={nfStyles.label}>{label}</span>
          {help ? <HelpTip>{help}</HelpTip> : null}
        </div>
      ) : null}
      <div className={tfStyles.inputWrap}>
        {multiline ? (
          <textarea
            className={inputClass}
            value={value}
            rows={rows}
            placeholder={placeholder}
            onChange={(e) => onChange?.(e.target.value)}
            spellCheck={false}
            readOnly={!onChange}
          />
        ) : (
          <input
            type="text"
            className={inputClass}
            value={value}
            placeholder={placeholder}
            onChange={(e) => onChange?.(e.target.value)}
            spellCheck={false}
            readOnly={!onChange}
          />
        )}
      </div>
    </div>
  );
}
