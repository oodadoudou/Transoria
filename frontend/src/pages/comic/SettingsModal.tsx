import { useEffect, useRef } from "react";
import { X } from "lucide-react";
import type { ComicSettings, ComicSnapshot } from "@/bridge";
import { Button } from "@/components/Button";
import { askConfirm } from "@/components/confirm";
import { IconButton } from "@/components/IconButton";
import { ModalOverlay } from "@/components/ModalOverlay";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { useMessages } from "@/locales";
import { Languages, TranslationChoice, useInUse } from "./Choices";
import { shapeOf, withShape } from "./presets";
import { Problem } from "./Problem";
import { StageRows } from "./Stages";
import { useComicStore, type SettingsDraft } from "./useComicStore";
import styles from "./comic.module.css";
import modal from "./PresetModal.module.css";

const isSame = (one: unknown, other: unknown): boolean => JSON.stringify(one) === JSON.stringify(other);

interface SettingsModalProps {
  comic: ComicSnapshot;
  settings: ComicSettings;
  draft: SettingsDraft;
}

/** The settings of the comic that is open. */
export function SettingsModal({ comic, settings: known, draft }: SettingsModalProps) {
  const messages = useMessages();
  const { busy, reconfigure, draftSettings, closeSettings } = useComicStore();
  const inUse = useInUse();
  const settings = draft.settings ?? known;
  const plan = inUse(draft.plan ?? comic.plan);

  const closer = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    const opener = document.activeElement;
    closer.current?.focus();
    return () => {
      if (opener instanceof HTMLElement) opener.focus();
    };
  }, []);

  // A field reports what was typed when it is left, so what counts is read only then.
  const wanted = () => {
    const now = useComicStore.getState().settingsDraft ?? {};
    const next = now.settings && !isSame(now.settings, known) ? now.settings : null;
    const nextPlan = inUse(now.plan ?? comic.plan);
    return { now, settings: next, plan: nextPlan, isChanged: next !== null || !isSame(nextPlan, inUse(comic.plan)) };
  };
  const cancel = async () => {
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
    if (busy || !wanted().isChanged || (await askConfirm(messages.promptModal.unsavedChangesConfirm))) closeSettings();
  };
  useEscapeKey(() => void cancel());

  const submit = async () => {
    const { now, settings: next, plan: nextPlan, isChanged } = wanted();
    if (isChanged && !(await reconfigure(nextPlan, next))) return;
    // What was changed while it was being saved is still to be saved.
    if ((useComicStore.getState().settingsDraft ?? now) === now || !isChanged) closeSettings();
  };

  const title = messages.pages.comic.settings;
  return (
    <ModalOverlay className={modal.overlay} role="dialog" aria-modal="true" aria-label={title} onClick={() => void cancel()}>
      <div className={modal.modal} onClick={(event) => event.stopPropagation()}>
        <div className={modal.header}>
          <h2 className={modal.title}>{title}</h2>
          <IconButton ref={closer} label={messages.workflowPresets.cancelAction} onClick={() => void cancel()}>
            <X size={16} />
          </IconButton>
        </div>
        <div className={modal.body}>
          <div className={styles.settings}>
            <Languages
              value={{ ...settings, shape: shapeOf(settings) }}
              onChange={(next) => draftSettings({ settings: withShape(next, next.shape) })}
            />
            <TranslationChoice
              plan={plan}
              target={settings.target_language}
              onChange={(next) => {
                draftSettings({ plan: next });
                return Promise.resolve(true);
              }}
            />
            <StageRows plan={plan} target={settings.target_language} onChange={(next) => draftSettings({ plan: next })} />
          </div>
        </div>
        <div className={modal.footer}>
          <Problem />
          <Button variant="ghost" onClick={() => void cancel()}>
            {messages.workflowPresets.cancelAction}
          </Button>
          <Button disabled={busy} onClick={() => void submit()}>
            {busy ? messages.settingsToolbar.saving : messages.settingsToolbar.save}
          </Button>
        </div>
      </div>
    </ModalOverlay>
  );
}
