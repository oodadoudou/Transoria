import { useState } from "react";
import { ModalOverlay } from "@/components/ModalOverlay";
import { Button } from "@/components/Button";
import { Segmented } from "@/components/Segmented";
import { RunConfigBar } from "@/components/RunConfigBar";
import { QuickSwitchModal } from "@/components/QuickSwitchModal";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { format, useI18n, useMessages } from "@/locales";
import { useModelProfiles, useModelProfilesStore } from "@/store/useModelProfilesStore";
import { usePromptPresets, usePromptPresetsStore } from "@/store/usePromptPresetsStore";
import { useModuleSettings } from "@/store/useSettingsStore";
import { useTaskStore } from "@/store/useTaskStore";
import styles from "./AiReviewDialog.module.css";

type Scope = "flagged" | "selected";

interface AiReviewDialogProps {
  flaggedIds: string[];
  selectedIds: string[];
  onStart: (segmentIds: string[]) => void;
  onClose: () => void;
}

export function AiReviewDialog({ flaggedIds, selectedIds, onStart, onClose }: AiReviewDialogProps) {
  const messages = useMessages();
  const m = messages.translation.proofreadingPage;
  const locale = useI18n((state) => state.locale);
  const navigate = useTaskStore((state) => state.navigate);
  const profiles = useModelProfiles();
  const prompts = usePromptPresets("translation_review").translation_review;
  const app = useModuleSettings("app").draft;
  const [scope, setScope] = useState<Scope>(selectedIds.length > 1 || flaggedIds.length === 0 ? "selected" : "flagged");
  const [picker, setPicker] = useState<"model" | "prompt" | null>(null);
  useEscapeKey(() => {
    if (!picker) onClose();
  });

  const ids = scope === "flagged" ? flaggedIds : selectedIds;
  const modelId = app?.active_translation_review_model_id ?? null;
  const model = modelId ? profiles.profiles.find((item) => item.id === modelId) : undefined;
  const fallbackPromptId = `default-translation-review-${locale}`;
  const promptId =
    app?.active_translation_review_prompt_id ??
    (prompts.presets.some((item) => item.id === fallbackPromptId) ? fallbackPromptId : null);
  const prompt = promptId ? prompts.presets.find((item) => item.id === promptId) : undefined;

  return (
    <ModalOverlay className={styles.overlay} role="dialog" aria-modal="true" aria-labelledby="ai-review-title" onClick={onClose}>
      <div className={styles.dialog} onClick={(event) => event.stopPropagation()}>
        <h2 id="ai-review-title" className={styles.title}>
          {m.aiReviewTitle}
        </h2>
        <Segmented<Scope>
          ariaLabel={m.aiReviewScope}
          options={[
            { id: "flagged", label: format(m.aiReviewScopeFlagged, { n: flaggedIds.length }) },
            { id: "selected", label: format(m.aiReviewScopeSelected, { n: selectedIds.length }) },
          ]}
          value={scope}
          onChange={setScope}
        />
        <div className={styles.config}>
          <RunConfigBar
            items={[
              {
                id: "model",
                label: m.aiReviewModel,
                primary: model?.display_name ?? messages.runConfig.missingModel,
                secondary: model?.model_id ?? "",
                actionLabel: messages.runConfig.switchAction,
                onClick: () => setPicker("model"),
              },
              {
                id: "prompt",
                label: m.aiReviewPrompt,
                primary: prompt?.name ?? messages.runConfig.missingPrompt,
                actionLabel: messages.runConfig.switchAction,
                onClick: () => setPicker("prompt"),
              },
            ]}
          />
        </div>
        <p className={styles.warning}>{format(m.aiReviewTokenWarning, { n: ids.length })}</p>
        <div className={styles.actions}>
          <Button variant="ghost" onClick={onClose}>
            {m.aiReviewCancel}
          </Button>
          <Button disabled={ids.length === 0 || !model} onClick={() => onStart(ids)}>
            {m.aiReviewStart}
          </Button>
        </div>
      </div>
      {picker === "model" ? (
        <QuickSwitchModal
          title={messages.quickSwitch.titleModel}
          items={profiles.profiles
            .filter((profile) => profile.api_key_status !== "missing")
            .map((profile) => ({ id: profile.id, name: profile.display_name, description: profile.model_id }))}
          activeId={modelId}
          emptyMessage={messages.quickSwitch.emptyModel}
          onSelect={async (id) => {
            await useModelProfilesStore.getState().selectActive("translation_review", id);
          }}
          onClose={() => setPicker(null)}
          onManage={() => navigate({ module: "model", page: "general" })}
        />
      ) : null}
      {picker === "prompt" ? (
        <QuickSwitchModal
          title={messages.quickSwitch.titlePrompt}
          items={prompts.presets
            .filter((preset) => !preset.is_system || preset.id === fallbackPromptId)
            .map((preset) => ({ id: preset.id, name: preset.name, description: preset.description }))}
          activeId={promptId}
          emptyMessage={messages.quickSwitch.emptyPrompt}
          onSelect={async (id) => {
            await usePromptPresetsStore.getState().selectActive("translation_review", id);
          }}
          onClose={() => setPicker(null)}
          onManage={() => navigate({ module: "translation", page: "prompt" })}
        />
      ) : null}
    </ModalOverlay>
  );
}
