import type { ReactNode } from "react";
import { Button } from "./Button";
import styles from "./GuidedEmptyState.module.css";

interface GuidedEmptyStateProps {
  label?: string;
  title: string;
  body: string;
  actionLabel?: string;
  onAction?: () => void;
  children?: ReactNode;
}

export function GuidedEmptyState({
  label,
  title,
  body,
  actionLabel,
  onAction,
  children,
}: GuidedEmptyStateProps) {
  return (
    <section className={styles.root}>
      <div className={styles.copy}>
        {label ? <div className={styles.label}>{label}</div> : null}
        <h3>{title}</h3>
        <p>{body}</p>
      </div>
      <div className={styles.actions}>
        {children}
      {actionLabel && onAction ? (
        <Button variant="primary" onClick={onAction}>
          {actionLabel}
        </Button>
      ) : null}
      </div>
    </section>
  );
}
