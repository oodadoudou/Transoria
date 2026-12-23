import { useState } from "react";
import { X } from "lucide-react";
import type { ComicPreset } from "@/bridge";
import { Button } from "@/components/Button";
import { askConfirm } from "@/components/confirm";
import { IconButton } from "@/components/IconButton";
import { ModalOverlay } from "@/components/ModalOverlay";
import { TextField } from "@/components/TextField";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { useMessages } from "@/locales";
import { useTaskStore } from "@/store/useTaskStore";
import { Languages, useInUse } from "./Choices";
import { Problem } from "./Problem";
import { StageRows } from "./Stages";
import { useComicPresetsStore } from "./useComicPresets";
import styles from "./PresetModal.module.css";

interface PresetModalProps {
  seed: ComicPreset;
  /** What was typed before the person left to add a model. */
  draft?: ComicPreset;
  onCancel: () => void;
  onSaved: (preset: ComicPreset) => void;
  onLeave: (draft: ComicPreset) => void;
}

/** Everything a comic is translated with, under one name. */
export function PresetModal({ seed, draft, onCancel, onSaved, onLeave }: PresetModalProps) {
  const messages = useMessages();
  const labels = messages.workflowPresets;
  const save = useComicPresetsStore((state) => state.save);
  const inUse = useInUse();
  const [preset, setPreset] = useState(draft ?? seed);
  const [busy, setBusy] = useState(false);

  const cancel = async () => {
    const isChanged = JSON.stringify(preset) !== JSON.stringify(seed);
    if (!isChanged || (await askConfirm(messages.promptModal.unsavedChangesConfirm))) onCancel();
  };
  useEscapeKey(() => void cancel());

  const submit = async () => {
    setBusy(true);
    const saved = await save(preset);
    setBusy(false);
    if (saved) onSaved(saved);
  };
  const addModel = () => {
    onLeave(preset);
    useTaskStore.getState().navigate({ module: "model", page: "general" });
  };
  const title = seed.id ? labels.formTitleEdit : labels.formTitleCreate;
  return (
    <ModalOverlay className={styles.overlay} role="dialog" aria-modal="true" aria-label={title} onClick={() => void cancel()}>
      <div className={styles.modal} onClick={(event) => event.stopPropagation()}>
        <div className={styles.header}>
          <h2 className={styles.title}>{title}</h2>
          <IconButton label={labels.cancelAction} onClick={() => void cancel()}>
            <X size={16} />
          </IconButton>
        </div>
        <div className={styles.body}>
          <TextField label={labels.nameLabel} value={preset.name} onChange={(name) => setPreset({ ...preset, name })} />
          <Languages value={preset} canGuess onChange={(next) => setPreset({ ...preset, ...next })} />
          <StageRows
            withTranslation
            plan={inUse(preset.plan)}
            target={preset.target_language}
            onChange={(plan) => setPreset({ ...preset, plan })}
            onAddModel={addModel}
          />
        </div>
        <div className={styles.footer}>
          <Problem />
          <Button variant="ghost" onClick={() => void cancel()}>
            {labels.cancelAction}
          </Button>
          <Button disabled={busy || !preset.name.trim()} onClick={() => void submit()}>
            {labels.saveAction}
          </Button>
        </div>
      </div>
    </ModalOverlay>
  );
}
