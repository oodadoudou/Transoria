import { Button } from "./Button";
import styles from "./ErrorNotice.module.css";

interface ErrorNoticeProps {
  error: { code: string; message: string };
  action: string;
  onAction: () => void;
}

export function ErrorNotice({ error, action, onAction }: ErrorNoticeProps) {
  return (
    <div className={styles.notice} role="alert">
      <code>{error.code}</code>
      <span className={styles.message}>{error.message}</span>
      <Button variant="ghost" onClick={onAction}>
        {action}
      </Button>
    </div>
  );
}
