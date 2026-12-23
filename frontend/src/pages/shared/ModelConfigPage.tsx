import { useState } from "react";
import { Plus } from "lucide-react";
import type { ModelProfile } from "@/bridge";
import { useMessages } from "@/locales";
import { useModelProfiles } from "@/store/useModelProfilesStore";
import { Panel } from "@/components/Panel";
import { Button } from "@/components/Button";
import { ModelProfileModal } from "@/components/ModelProfileModal";
import { ErrorNotice } from "@/components/ErrorNotice";
import { ItemList, ItemRow } from "@/components/ItemRow";
import styles from "./ModelConfigPage.module.css";

type ModalState =
  | { mode: "create" }
  | { mode: "edit"; profileId: string }
  | null;

export function ModelConfigPage() {
  const messages = useMessages();
  const { model: m, modelExtra } = messages;
  const store = useModelProfiles();

  const [modalState, setModalState] = useState<ModalState>(null);
  const editingProfile =
    modalState?.mode === "edit"
      ? (store.all.find((p) => p.id === modalState.profileId) ?? null)
      : null;

  const edit = (profileId: string) => setModalState({ mode: "edit", profileId });
  const seeded = store.profiles.filter((p) => p.id.startsWith("preset-"));
  const configured = store.profiles.filter((p) => !p.id.startsWith("preset-"));

  const rows = (profiles: ModelProfile[], format: (profile: ModelProfile) => string) => (
    <ItemList>
      {profiles.map((profile) => (
        <ItemRow
          key={profile.id}
          name={profile.display_name}
          meta={format(profile)}
          onEdit={() => edit(profile.id)}
          onDuplicate={() => {
            void store.duplicateProfile(profile.id).then((copy) => {
              if (copy) edit(copy.id);
            });
          }}
          onDelete={() => void store.deleteProfile(profile.id)}
        />
      ))}
    </ItemList>
  );

  return (
    <>
      <Panel
        title={m.pageTitle}
        subtitle={m.pageSub}
        titleExtra={
          <Button
            icon={<Plus size={16} />}
            onClick={() => setModalState({ mode: "create" })}
          >
            {modelExtra.addCustom}
          </Button>
        }
      />

      {store.loadError ? (
        <ErrorNotice
          error={store.loadError}
          action={messages.errors.retry}
          onAction={() => void store.refresh()}
        />
      ) : null}

      {store.mutationError ? (
        <ErrorNotice
          error={store.mutationError}
          action={messages.errors.dismiss}
          onAction={() => store.clearMutationError()}
        />
      ) : null}

      {seeded.length > 0 ? (
        <Panel
          label={m.sections.preset.title}
          labelHelp={m.sections.preset.sub}
        >
          <ItemList>
            {seeded.map((profile) => (
              <ItemRow
                key={profile.id}
                name={profile.display_name}
                meta={`${profile.provider_format} · ${profile.model_id}`}
                onEdit={() => edit(profile.id)}
              />
            ))}
          </ItemList>
        </Panel>
      ) : null}

      {configured.length === 0 ? (
        <div className={styles.empty}>{m.sections.configured.empty}</div>
      ) : (
        rows(configured, (profile) => `${profile.provider_format} · ${profile.model_id}`)
      )}

      {store.imageModels.length > 0 ? (
        <Panel label={m.imageModels}>{rows(store.imageModels, (profile) => profile.model_id)}</Panel>
      ) : null}

      {modalState ? (
        <ModelProfileModal
          mode={modalState.mode}
          profile={editingProfile ?? undefined}
          onSaved={async () => {
            await store.refresh();
            setModalState(null);
          }}
          onCancel={() => setModalState(null)}
          onDelete={
            modalState.mode === "edit" && editingProfile
              ? async () => {
                  const ok = await store.deleteProfile(editingProfile.id);
                  if (ok) setModalState(null);
                }
              : undefined
          }
        />
      ) : null}
    </>
  );
}
