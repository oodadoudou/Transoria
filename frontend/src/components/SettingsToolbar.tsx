import { RotateCcw } from "lucide-react";
import { useMessages } from '@/locales';
import type { BridgeError } from '@/bridge';
import type { SaveState } from '@/store/useSettingsStore';
import { Button } from './Button';
import { askConfirm } from './confirm';
import styles from './SettingsToolbar.module.css';

interface SettingsToolbarProps {
  saveState: SaveState;
  lastError: BridgeError | null;
  onSave: () => void;
  onReset: () => void;
}

export function SettingsToolbar({
  saveState,
  lastError,
  onSave,
  onReset,
}: SettingsToolbarProps) {
  const messages = useMessages();
  const { settingsToolbar } = messages;

  const stateLabel = (() => {
    switch (saveState) {
      case 'saving':
        return settingsToolbar.saving;
      case 'saved':
        return settingsToolbar.saved;
      case 'error':
        return settingsToolbar.error;
      case 'idle':
      default:
        return settingsToolbar.idle;
    }
  })();

  const errorText = lastError?.message || lastError?.code || "";

  const handleReset = async () => {
    if (saveState === 'saving') return;
    if (!(await askConfirm(settingsToolbar.resetConfirm))) return;
    onReset();
  };

  return (
    <div className={styles.toolbar}>
      <span
        className={`${styles.state} ${lastError ? styles.error : ''}`.trim()}
        title={lastError ? `${lastError.code}: ${errorText}` : undefined}
        role="status"
      >
        {lastError ? `${stateLabel} · ${errorText}` : stateLabel}
      </span>
      <Button variant="ghost" icon={<RotateCcw size={16} />} onClick={() => void handleReset()} disabled={saveState === 'saving'}>
        {settingsToolbar.reset}
      </Button>
      <Button onClick={onSave} disabled={saveState === 'saving'}>
        {settingsToolbar.save}
      </Button>
    </div>
  );
}
