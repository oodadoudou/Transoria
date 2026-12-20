import { ChevronDown } from "lucide-react";
import styles from "./RunConfigBar.module.css";

export interface RunConfigBarItem {
  id: string;
  label: string;
  primary: string;
  secondary?: string;
  actionLabel: string;
  active?: boolean;
  onClick: () => void;
}

interface RunConfigBarProps {
  items: RunConfigBarItem[];
  framed?: boolean;
}

export function RunConfigBar({ items, framed = false }: RunConfigBarProps) {
  return (
    <div className={framed ? styles.framed : styles.bar}>
      {items.map((item) => (
        <button
          key={item.id}
          type="button"
          className={`${styles.item} ${item.active === false ? styles.itemInactive : ""}`.trim()}
          onClick={item.onClick}
          title={[item.actionLabel, item.primary, item.secondary].filter(Boolean).join("\n")}
        >
          <span className={styles.label}>{item.label}</span>
          <span className={styles.value}>
            <span className={styles.primary}>{item.primary}</span>
            <ChevronDown size={14} aria-hidden />
          </span>
          {item.secondary ? <span className={styles.secondary}>{item.secondary}</span> : null}
        </button>
      ))}
    </div>
  );
}
