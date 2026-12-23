import { Plus } from "lucide-react";
import type { ComicPreset } from "@/bridge";
import { Button } from "@/components/Button";
import { ItemList, ItemRow } from "@/components/ItemRow";
import { Panel } from "@/components/Panel";
import { format, useMessages } from "@/locales";
import { usePresetSummary } from "./Choices";
import { PresetModal } from "./PresetModal";
import { newPreset } from "./presets";
import { Problem } from "./Problem";
import { useComicPresets, usePresetEditor } from "./useComicPresets";
import styles from "./comic.module.css";

export function ComicPresetsPage() {
  const messages = useMessages();
  const labels = messages.workflowPresets;
  const { presets, remove } = useComicPresets();
  const summary = usePresetSummary();
  const { editing, edit, close, leave } = usePresetEditor();
  const copy = (preset: ComicPreset) =>
    edit({ ...preset, id: "", name: format(messages.comic.copyOf, { name: preset.name }) });
  return (
    <div className={styles.settings}>
      <Panel
        title={labels.pageTitle}
        titleExtra={
          <>
            {editing ? null : <Problem />}
            <Button icon={<Plus size={16} />} onClick={() => edit(newPreset(labels.defaultName))}>
              {labels.addAction}
            </Button>
          </>
        }
      />
      <ItemList>
        {(presets ?? []).map((preset) => (
          <ItemRow
            key={preset.id}
            name={preset.name}
            meta={summary(preset)}
            onEdit={() => edit(preset)}
            onDuplicate={() => copy(preset)}
            onDelete={() => void remove(preset.id)}
          />
        ))}
      </ItemList>
      {editing ? (
        <PresetModal
          seed={editing.seed}
          draft={editing.draft}
          onCancel={close}
          onSaved={close}
          onLeave={leave}
        />
      ) : null}
    </div>
  );
}
