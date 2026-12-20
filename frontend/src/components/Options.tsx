import type { ReactNode } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";
import { HelpTip } from "./HelpTip";
import styles from "./Options.module.css";

export function OptionGroup({ title, help, fields = false, children }: {
  title: string;
  help?: string;
  /** Holds inputs and switches, which need more room than rows. */
  fields?: boolean;
  children: ReactNode;
}) {
  return (
    <section className={fields ? styles.fields : styles.group}>
      <h3>{title}{help ? <HelpTip>{help}</HelpTip> : null}</h3>
      {children}
    </section>
  );
}

export function OptionRow({ icon, label, value, title, active, disabled, expanded, opens, onClick }: {
  icon?: ReactNode;
  label: ReactNode;
  value?: ReactNode;
  title?: string;
  active?: boolean;
  disabled?: boolean;
  /** Set when the row unfolds content below itself. */
  expanded?: boolean;
  /** Draws the arrow of a row that leads somewhere else. */
  opens?: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      className={`${styles.row} ${active ? styles.active : ""}`.trim()}
      title={title}
      disabled={disabled}
      aria-expanded={expanded}
      aria-current={active || undefined}
      onClick={onClick}
    >
      <span className={styles.icon} aria-hidden="true">{icon}</span>
      <span className={styles.label}>{label}</span>
      {value !== undefined && value !== "" ? <span className={styles.value}>{value}</span> : null}
      {expanded !== undefined ? (
        expanded ? <ChevronDown size={14} aria-hidden /> : <ChevronRight size={14} aria-hidden />
      ) : opens ? <ChevronRight size={14} aria-hidden /> : null}
    </button>
  );
}

export function OptionControl({ icon, label, help, children }: {
  icon: ReactNode;
  label: string;
  help?: ReactNode;
  children: ReactNode;
}) {
  return (
    <div className={`${styles.row} ${styles.control}`}>
      <span className={styles.icon} aria-hidden="true">{icon}</span>
      <span className={styles.label}>{label}{help}</span>
      {children}
    </div>
  );
}
