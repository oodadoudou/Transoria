import type { ReactNode } from "react";
import { ChevronLeft, File } from "lucide-react";

import type { BridgeError, TaskProgress } from "@/bridge";
import { CompactPath } from "@/components/CompactPath";
import { Field, fieldStyles } from "@/components/Field";
import { HelpTip } from "@/components/HelpTip";
import { IconButton } from "@/components/IconButton";
import { useMessages } from "@/locales";
import { useTaskStore } from "@/store/useTaskStore";
import { classifyToolFailure, withoutExceptionName } from "./toolFailure";
import type { FileFailure } from "./useToolRun";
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
          <div className={styles.error} role="alert"><FailureReason message={error.message} detail /></div>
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

/** Sits in the status line, so the list above it does not move when a run starts or ends. */
export function ToolRunning({ progress }: { progress: TaskProgress }) {
  const label = useMessages().status.running;
  const settled = progress.completed + progress.failed;
  if (progress.total < 2) return <>{label}</>;
  return (
    <div className={styles.running}>
      <span>{label} · {settled} / {progress.total}</span>
      <ToolProgress percent={Math.floor((settled / progress.total) * 100)} />
    </div>
  );
}

/** Says what went wrong in plain words; ``detail`` adds the original message. */
export function FailureReason({ message, detail = false }: { message: string; detail?: boolean }) {
  const reasons = useMessages().toolFailure;
  const kind = classifyToolFailure(message);
  const original = withoutExceptionName(message);
  if (kind === "unknown") return <>{original}</>;
  return detail ? (
    <>{reasons[kind]} <span className={styles.failureDetail}>{original}</span></>
  ) : (
    <span title={original}>{reasons[kind]}</span>
  );
}

export function ToolFailures({ title, failures }: { title: string; failures: FileFailure[] }) {
  const copyLabel = useMessages().common.copyPath;
  if (failures.length === 0) return null;
  return (
    <section className={styles.failures} role="alert">
      <h2>{title} {failures.length}</h2>
      <ul className={styles.files}>
        {failures.map((failure, index) => (
          <li key={index}>
            {failure.path ? <CompactPath value={failure.path} displayMode="filename" copyLabel={copyLabel} /> : null}
            <span className={styles.failureReason}><FailureReason message={failure.reason} /></span>
          </li>
        ))}
      </ul>
    </section>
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
