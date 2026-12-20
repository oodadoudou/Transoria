import styles from "./run.module.css";

export const NUM = new Intl.NumberFormat("en");

export function formatDuration(seconds: number): string {
  const m = Math.floor(seconds / 60);
  const s = Math.floor(seconds % 60);
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export function TaskId({ label, value }: { label: string; value: string }) {
  return (
    <span className={styles.taskId} title={value}>
      {label}
      <code>{value}</code>
    </span>
  );
}

export function Stat({ label, value, delta, bad = false }: { label: string; value: string; delta?: string; bad?: boolean }) {
  return (
    <div className={styles.stat}>
      <div className={styles.statLabel}>{label}</div>
      <b className={bad ? `tnum ${styles.bad}` : "tnum"}>
        {value}
        {delta ? <span className={styles.delta}>{delta}</span> : null}
      </b>
    </div>
  );
}
