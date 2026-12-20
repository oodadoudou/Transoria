import type { HTMLAttributes, ReactNode } from 'react';
import { HelpTip } from './HelpTip';
import styles from './Panel.module.css';

interface PanelProps extends HTMLAttributes<HTMLElement> {
  label?: string;
  title?: string;
  subtitle?: string;
  labelExtra?: ReactNode;
  labelHelp?: string;
  titleExtra?: ReactNode;
  children?: ReactNode;
}

export function Panel({
  label,
  title,
  subtitle,
  labelExtra,
  labelHelp,
  titleExtra,
  children,
  className,
  ...rest
}: PanelProps) {
  return (
    <section className={`${styles.section} ${className ?? ""}`.trim()} {...rest}>
      {label ? (
        <div className={styles.labelRow}>
          <div className={styles.labelGroup}>
            <h3 className={styles.label}>{label}</h3>
            {labelHelp ? <HelpTip>{labelHelp}</HelpTip> : null}
          </div>
          {labelExtra ? <div className={styles.labelExtra}>{labelExtra}</div> : null}
        </div>
      ) : null}
      {title ? (
        <div className={styles.titleRow}>
          <h1 className={styles.title}>{title}</h1>
          {subtitle ? <HelpTip>{subtitle}</HelpTip> : null}
          {titleExtra ? <div className={styles.titleExtra}>{titleExtra}</div> : null}
        </div>
      ) : null}
      {children}
    </section>
  );
}
