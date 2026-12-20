import { useEffect } from "react";
import { useMessages } from "@/locales";
import { useModuleSettings } from "@/store/useSettingsStore";
import type { Language } from "@/bridge";
import { Panel } from "@/components/Panel";
import { NumberField } from "@/components/NumberField";
import { ToggleSwitch } from "@/components/ToggleSwitch";
import { LanguageSelect } from "@/components/LanguageSelect";
import { SettingsToolbar } from "@/components/SettingsToolbar";
import { FolderPickerRow } from "@/components/FolderPickerRow";
import {
  SettingsField,
  SettingsFieldFrame,
  SettingsFieldStack,
} from "@/components/SettingsField";

export function SettingsPage() {
  const messages = useMessages();
  const { settings } = messages.translation;
  const moduleSettings = useModuleSettings("translation");
  const draft = moduleSettings.draft;

  const localizedSubfolder = messages.bilingual.subfolderDefault;
  useEffect(() => {
    if (!draft) return;
    if (draft.bilingual_subfolder_name !== localizedSubfolder) {
      moduleSettings.update("bilingual_subfolder_name", localizedSubfolder);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [localizedSubfolder, draft?.bilingual_subfolder_name]);

  if (!draft) {
    return (
      <Panel title={settings.title} subtitle={settings.sub} />
    );
  }

  return (
    <>
      <Panel
        title={settings.title}
        subtitle={settings.sub}
        titleExtra={
          <SettingsToolbar
            saveState={moduleSettings.saveState}
            lastError={moduleSettings.lastError}
            onSave={() => {
              void moduleSettings.saveNow({ explicit: true });
            }}
            onReset={() => {
              void moduleSettings.reset();
            }}
          />
        }
      />

      <Panel label={messages.settingsGroups.files}>
        <SettingsFieldStack>
          <FolderPickerRow
            row
            label={settings.inputFolder}
            value={draft.input_folder}
            variant="input"
            onChange={(path) => moduleSettings.update("input_folder", path)}
            historyKey="translation:input_folder"
          />
          <FolderPickerRow
            row
            label={settings.outputFolder}
            value={draft.output_folder}
            variant="output"
            onChange={(path) => moduleSettings.update("output_folder", path)}
            historyKey="translation:output_folder"
          />
          <SettingsField
            label={settings.openOutputOnComplete}
            hint={settings.openOutputOnCompleteHint}
          >
            <ToggleSwitch
              bare
              label={settings.openOutputOnComplete}
              checked={draft.auto_open_output_folder}
              onChange={(on) =>
                moduleSettings.update("auto_open_output_folder", on)
              }
            />
          </SettingsField>
        </SettingsFieldStack>
      </Panel>

      <Panel label={messages.settingsGroups.languages}>
        <SettingsFieldStack>
          <SettingsField label={messages.language.sourceLabel}>
            <LanguageSelect
              ariaLabel={messages.language.sourceLabel}
              value={draft.source_language as Language}
              onChange={(v) => moduleSettings.update("source_language", v)}
            />
          </SettingsField>
          <SettingsField label={messages.language.targetLabel}>
            <LanguageSelect
              ariaLabel={messages.language.targetLabel}
              value={draft.target_language as Language}
              onChange={(v) => {
                moduleSettings.update("target_language", v);
                moduleSettings.update(
                  "chinese_output_form",
                  v === "zh-Hant" ? "traditional" : "simplified",
                );
              }}
            />
          </SettingsField>
          <SettingsField
            label={messages.bilingual.label}
            hint={messages.bilingual.hint}
          >
            <ToggleSwitch
              bare
              label={messages.bilingual.label}
              checked={draft.bilingual_enabled}
              onChange={(on) =>
                moduleSettings.update("bilingual_enabled", on)
              }
            />
          </SettingsField>
          {draft.bilingual_enabled ? (
            <SettingsField
              label={messages.bilingual.dedupeLabel}
              hint={messages.bilingual.dedupeHint}
            >
              <ToggleSwitch
                bare
                label={messages.bilingual.dedupeLabel}
                checked={draft.bilingual_dedupe_identical}
                onChange={(on) =>
                  moduleSettings.update("bilingual_dedupe_identical", on)
                }
              />
            </SettingsField>
          ) : null}
        </SettingsFieldStack>
      </Panel>

      <Panel label={messages.settingsGroups.requests}>
        <SettingsFieldStack>
          <SettingsFieldFrame>
            <NumberField
              label={settings.precedingLines}
              value={draft.context_lines}
              onChange={(v) => moduleSettings.update("context_lines", v)}
              help={settings.precedingLinesHelp}
              min={0}
              max={200}
            />
          </SettingsFieldFrame>
          <SettingsFieldFrame>
            <NumberField
              label={settings.requestRetryAttempts}
              value={draft.request_retry_attempts}
              onChange={(v) => moduleSettings.update("request_retry_attempts", v)}
              help={settings.requestRetryAttemptsHelp}
              min={0}
              max={20}
            />
          </SettingsFieldFrame>
          <SettingsFieldFrame>
            <NumberField
              label={settings.timeoutSeconds}
              value={draft.timeout_seconds}
              onChange={(v) => moduleSettings.update("timeout_seconds", v)}
              help={settings.timeoutSecondsHelp}
              min={5}
            />
          </SettingsFieldFrame>
        </SettingsFieldStack>
      </Panel>

      <Panel label={settings.advancedTitle} labelHelp={settings.advancedSub}>
        <SettingsFieldStack>
          <SettingsFieldFrame>
            <NumberField
              label={settings.lowConfidenceMaxRetries}
              value={draft.low_confidence_max_retries}
              onChange={(v) =>
                moduleSettings.update("low_confidence_max_retries", v)
              }
              help={settings.lowConfidenceMaxRetriesHelp}
              min={0}
              max={10}
            />
          </SettingsFieldFrame>
        </SettingsFieldStack>
      </Panel>
    </>
  );
}
