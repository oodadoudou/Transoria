import { HelpTip } from './HelpTip';
import styles from './ToggleSwitch.module.css';

interface ToggleSwitchProps {
  label: string;
  checked: boolean;
  onChange: (next: boolean) => void;
  help?: string;
  /** Optional inline control rendered next to the toggle when checked (e.g., a value input). */
  trailing?: React.ReactNode;
}

export function ToggleSwitch({
  label,
  checked,
  onChange,
  help,
  trailing,
}: ToggleSwitchProps) {

  return (
    <div className={styles.wrap}>
      <div className={styles.row}>
        <div className={styles.labelWrap}>
          <span className={styles.label}>{label}</span>
          {help ? <HelpTip>{help}</HelpTip> : null}
        </div>
        <div className={styles.controls}>
          {checked && trailing ? <div className={styles.trailing}>{trailing}</div> : null}
          <button
            type="button"
            role="switch"
            aria-label={label}
            aria-checked={checked}
            className={`${styles.switch} ${checked ? styles.on : ''}`.trim()}
            onClick={() => onChange(!checked)}
          >
            <span className={styles.thumb} aria-hidden />
          </button>
        </div>
      </div>
    </div>
  );
}
