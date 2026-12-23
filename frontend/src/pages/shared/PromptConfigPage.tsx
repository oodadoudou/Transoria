import { useEffect, useState, type ReactNode } from "react";
import { Copy, Plus } from "lucide-react";
import { useMessages, useI18n } from "@/locales";
import {
  usePromptPresets,
  usePromptPresetsStore,
} from "@/store/usePromptPresetsStore";
import { Panel } from "@/components/Panel";
import { Button } from "@/components/Button";
import { ErrorNotice } from "@/components/ErrorNotice";
import { ItemList, ItemRow } from "@/components/ItemRow";
import { PromptPresetModal } from "@/components/PromptPresetModal";
import type { PromptKind, PromptPresetBody } from "@/bridge";
import styles from "./PromptConfigPage.module.css";

interface PromptConfigPageProps {
  kind: PromptKind;
  stageSwitch: ReactNode;
  /** False when something else says which prompt is used, so none is marked here. */
  isChosenHere?: boolean;
}

function defaultPromptId(kind: PromptKind, locale: string): string {
  return `default-${kind.replace("_", "-")}-${locale}`;
}

type ModalState =
  | { mode: "create"; seed: PromptPresetBody | null }
  | { mode: "edit"; presetId: string }
  | null;

export function PromptConfigPage({ kind, stageSwitch, isChosenHere = true }: PromptConfigPageProps) {
  const messages = useMessages();
  const { prompt: p } = messages;
  const store = usePromptPresets(kind);
  const slice = store[kind];
  const [modalState, setModalState] = useState<ModalState>(null);
  const [editBody, setEditBody] = useState<PromptPresetBody | null>(null);

  const locale = useI18n((state) => state.locale);
  const localeDefaultId = defaultPromptId(kind, locale);
  // Only the locale-matching system preset is shown — users picked
  // their UI language, so we surface the system prompt phrased in
  // that language. The non-matching system preset is still resolved
  // by id behind the scenes (e.g. if the user selected it before
  // switching locale).
  const visiblePresets = slice.presets.filter((preset) => {
    if (!preset.is_system) return true;
    return preset.id === localeDefaultId;
  });
  const fallbackSummary =
    visiblePresets.find((preset) => preset.id === localeDefaultId) ??
    visiblePresets[0];
  const displayedActiveId = slice.activeId ?? fallbackSummary?.id ?? null;
  const activeSummary =
    slice.presets.find((preset) => preset.id === displayedActiveId) ??
    fallbackSummary;

  // Load the preset body when the modal opens in edit mode. Use the
  // raw store getter so the effect identity does not depend on the
  // ``usePromptPresets`` snapshot (which mutates on every store
  // change and would otherwise reset ``editBody`` to null on each
  // render, defeating the load).
  useEffect(() => {
    if (modalState?.mode !== "edit") {
      setEditBody(null);
      return;
    }
    let cancelled = false;
    void usePromptPresetsStore
      .getState()
      .read(modalState.presetId)
      .then((preset) => {
        if (!cancelled) setEditBody(preset);
      });
    return () => {
      cancelled = true;
    };
  }, [modalState]);

  const duplicate = async (presetId: string) => {
    const body = await store.read(presetId);
    if (body) setModalState({ mode: "create", seed: body });
  };

  return (
    <>
      <Panel
        title={p.pageTitle}
        subtitle={p.pageSub}
        titleExtra={
          <>
            {activeSummary && isChosenHere ? (
              <Button
                variant="ghost"
                icon={<Copy size={16} />}
                onClick={() => void duplicate(activeSummary.id)}
              >
                {p.actions.duplicate}
              </Button>
            ) : null}
            <Button
              icon={<Plus size={16} />}
              onClick={() => setModalState({ mode: "create", seed: null })}
            >
              {p.actions.add}
            </Button>
          </>
        }
      />

      {slice.loadError && slice.loadError.code !== "bridge.io_error" ? (
        <ErrorNotice
          error={slice.loadError}
          action={messages.errors.retry}
          onAction={() => void store.refresh(kind)}
        />
      ) : null}

      <section>
        <div className={styles.stages}>{stageSwitch}</div>
        <ItemList>
          {visiblePresets.map((preset) => {
            const isActive = preset.id === displayedActiveId;
            return (
              <ItemRow
                key={preset.id}
                name={preset.name}
                meta={preset.system_prompt.replace(/\s+/g, " ").trim()}
                metaTitle={preset.system_prompt}
                badge={
                  preset.is_system
                    ? messages.rowMenu.systemBadge
                    : isActive && isChosenHere
                      ? messages.workflowPresets.activeBadge
                      : p.badgeCustom
                }
                selected={isChosenHere ? isActive : undefined}
                onSelect={() => void store.selectActive(kind, preset.id)}
                onEdit={() =>
                  setModalState({ mode: "edit", presetId: preset.id })
                }
                readOnly={preset.is_system}
                onDuplicate={() => void duplicate(preset.id)}
                onDelete={
                  preset.is_system
                    ? undefined
                    : () => void store.deletePreset(preset.id)
                }
              />
            );
          })}
        </ItemList>
      </section>

      {modalState ? (
        <PromptPresetModal
          mode={modalState.mode}
          kind={kind}
          seed={modalState.mode === "edit" ? editBody : modalState.seed}
          onSaved={async () => {
            await store.refresh(kind);
            setModalState(null);
          }}
          onCancel={() => setModalState(null)}
        />
      ) : null}
    </>
  );
}
