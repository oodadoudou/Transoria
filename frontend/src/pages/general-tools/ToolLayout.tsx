import type { ReactNode } from "react";
import { ChevronLeft, File } from "lucide-react";

import type { BridgeError } from "@/bridge";
import { Field, fieldStyles } from "@/components/Field";
import { HelpTip } from "@/components/HelpTip";
import { IconButton } from "@/components/IconButton";
import { useMessages } from "@/locales";
import { useTaskStore } from "@/store/useTaskStore";
import styles from "./ToolLayout.module.css";

export const toolStyles = styles;

/** Results on the left, options and actions on the right. */
export function ToolLayout({ title, help, options, actions, status, error, floating, children }: {
  title: string;
  help: string;
  options: ReactNode;
  actions: ReactNode;
  status?: ReactNode;
  error?: BridgeError | null;
  /** Bar for the selected rows, drawn over the end of the list. */
  floating?: ReactNode;
  children: ReactNode;
}) {
  const messages = useMessages();
  const navigate = useTaskStore((state) => state.navigate);
  return (
    <div className={styles.layout}>
      <div className={styles.main}>
        <div className={styles.header}>
          <IconButton
            label={messages.pages.generalTools.epubTools}
            onClick={() => navigate({ module: "general-tools", page: "epubTools" })}
          >
            <ChevronLeft size={16} />
          </IconButton>
          <h1>{title}</h1>
          <HelpTip>{help}</HelpTip>
        </div>
        <div className={styles.body}>{children}</div>
        {floating}
        {error ? (
          <div className={styles.error} role="alert"><code>{error.code}</code> {error.message}</div>
        ) : status && !floating ? (
          <div className={styles.status} role="status">{status}</div>
        ) : null}
      </div>
      <aside className={styles.panel}>
        <div className={styles.options}>{options}</div>
        <div className={styles.actions}>{actions}</div>
      </aside>
    </div>
  );
}

export function FileField({ label, value, onChange, chooseLabel, onChoose, icon, disabled, fallback, inline = false }: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  chooseLabel: string;
  onChoose: () => void;
  icon?: ReactNode;
  disabled?: boolean;
  /** The path used while the field is empty. */
  fallback?: string;
  /** Label left, field right. */
  inline?: boolean;
}) {
  const control = (
      <span className={fieldStyles.inline}>
        <input
          type="text"
          value={value}
          title={value || undefined}
          placeholder={fallback}
          onChange={(event) => onChange(event.target.value)}
          spellCheck={false}
        />
        <IconButton label={chooseLabel} onClick={onChoose} disabled={disabled}>
          {icon ?? <File size={16} />}
        </IconButton>
      </span>
  );
  return inline ? (
    <label className={styles.line}><span>{label}</span>{control}</label>
  ) : (
    <Field label={label}>{control}</Field>
  );
}

export function ToolStats({ items }: { items: Array<{ label: string; value: ReactNode }> }) {
  return (
    <dl className={styles.stats}>
      {items.map((item) => (
        <div key={item.label}>
          <dt>{item.label}</dt>
          <dd>{item.value}</dd>
        </div>
      ))}
    </dl>
  );
}

export function ToolProgress({ percent }: { percent: number }) {
  return (
    <div className={styles.progress}>
      <div
        className={styles.track}
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent}
      >
        <div className={styles.fill} style={{ width: `${percent}%` }} />
      </div>
      <span>{percent}%</span>
    </div>
  );
}

export function ToolEmpty({ children }: { children: ReactNode }) {
  return <div className={styles.empty}>{children}</div>;
}

interface OutcomeText {
  success: string;
  successWithWarnings: string;
  failed: string;
}

export function outcomeLabel(status: string, text: OutcomeText): string {
  if (status === "ok" || status === "success") return text.success;
  if (status === "warning" || status === "success_with_warnings") return text.successWithWarnings;
  return text.failed;
}

export function Outcome({ status, text }: { status: string; text: OutcomeText }) {
  const label = outcomeLabel(status, text);
  const tone = label === text.success ? styles.good : label === text.failed ? styles.bad : styles.warn;
  return <span className={tone}>{label}</span>;
}
