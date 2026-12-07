import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { BridgeError, proofreadingBridge, type ReviewSuggestion, type TaskHeader } from "@/bridge";
import { IconButton } from "@/components/IconButton";
import { PlusIcon, TrashIcon } from "@/components/Icon";
import { Panel } from "@/components/Panel";
import { QuickSwitchModal } from "@/components/QuickSwitchModal";
import { format, useMessages } from "@/locales";
import { useModelProfiles, useModelProfilesStore } from "@/store/useModelProfilesStore";
import { useModuleSettings, useSettingsStore } from "@/store/useSettingsStore";
import { useTaskStore } from "@/store/useTaskStore";
import { AgentChat } from "./AgentChat";
import { AgentComposer } from "./AgentComposer";
import { AgentNotesModal } from "./AgentNotesModal";
import { AgentProposals } from "./AgentProposals";
import { useAgentSession } from "./useAgentSession";
import styles from "./AgentPage.module.css";

function compact(value: number): string {
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(1)}M`;
  if (value >= 10_000) return `${Math.round(value / 1000)}k`;
  if (value >= 1000) return `${(value / 1000).toFixed(1)}k`;
  return String(value);
}

function saveTranslationField<K extends "agent_quick_prompts" | "agent_notes">(
  key: K,
  value: K extends "agent_notes" ? string : { text: string }[],
) {
  const store = useSettingsStore.getState();
  store.updateField("translation", key, value as never);
  void store.saveNow("translation");
}

function errorText(error: unknown): string {
  return BridgeError.isBridgeError(error) ? error.message : String(error);
}

export function AgentPage() {
  const messages = useMessages();
  const m = messages.translation.agentPage;
  const navigate = useTaskStore((state) => state.navigate);
  const openProofreadingTask = useTaskStore((state) => state.openProofreadingTask);
  const profiles = useModelProfiles();
  const app = useModuleSettings("app").draft;
  const translation = useModuleSettings("translation").draft;
  const savedPrompts = translation?.agent_quick_prompts ?? [];
  const notes = translation?.agent_notes ?? "";
  const [notesOpen, setNotesOpen] = useState(false);
  const [tasks, setTasks] = useState<TaskHeader[] | null>(null);
  const [taskId, setTaskId] = useState<string | null>(null);
  const [sources, setSources] = useState<Map<string, string>>(new Map());
  const [suggestions, setSuggestions] = useState<ReviewSuggestion[]>([]);
  const [resolving, setResolving] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [picker, setPicker] = useState(false);
  const scrollRef = useRef<HTMLDivElement>(null);

  const loadSuggestions = useCallback(async () => {
    if (!taskId) return;
    try {
      setSuggestions((await proofreadingBridge.reviewSuggestions(taskId)).suggestions);
    } catch (err) {
      setNotice(errorText(err));
    }
  }, [taskId]);

  const agent = useAgentSession(taskId, loadSuggestions);

  useEffect(() => {
    proofreadingBridge
      .listTasks()
      .then((result) => {
        setTasks(result.tasks);
        setTaskId(result.tasks[0]?.id ?? null);
      })
      .catch((err) => {
        setTasks([]);
        setNotice(errorText(err));
      });
  }, []);

  useEffect(() => {
    setSources(new Map());
    setSuggestions([]);
    if (!taskId) return;
    let cancelled = false;
    proofreadingBridge
      .loadSnapshot(taskId)
      .then((snapshot) => {
        if (!cancelled) setSources(new Map(snapshot.items.map((item) => [item.segment_id, item.src])));
      })
      .catch((err) => !cancelled && setNotice(errorText(err)));
    void loadSuggestions();
    return () => {
      cancelled = true;
    };
  }, [taskId, loadSuggestions]);

  useEffect(() => {
    const node = scrollRef.current;
    if (node) node.scrollTop = node.scrollHeight;
  }, [agent.events.length, agent.running]);

  const sessionSuggestions = useMemo(
    () => suggestions.filter((item) => item.source === "agent" && item.session_id === agent.sessionId),
    [suggestions, agent.sessionId],
  );

  const resolve = async (action: "accept" | "reject" | "undo", ids: string[], editedDst?: string) => {
    if (!taskId) return;
    setResolving(true);
    setNotice(null);
    try {
      const result = await proofreadingBridge.resolveReviewSuggestions(taskId, action, ids, editedDst);
      setSuggestions(result.suggestions);
      if (result.skipped.length > 0) setNotice(m.stale);
    } catch (err) {
      setNotice(errorText(err));
    } finally {
      setResolving(false);
    }
  };

  const modelId = app?.active_translation_agent_model_id ?? null;
  const model = modelId ? profiles.profiles.find((item) => item.id === modelId) : undefined;

  const send = async (text: string) => {
    if (!text.trim() || agent.running || !model) return false;
    return agent.send(text.trim());
  };

  if (tasks !== null && tasks.length === 0) {
    return (
      <Panel title={m.title} className={styles.page}>
        <p className={styles.empty}>{m.noTasks}</p>
      </Panel>
    );
  }

  const empty = agent.events.length === 0 && !agent.running;
  const error = agent.error ?? notice;

  return (
    <Panel title={m.title} className={styles.page}>
      <div className={styles.toolbar}>
        <select
          className={styles.taskSelect}
          value={taskId ?? ""}
          onChange={(event) => setTaskId(event.target.value || null)}
          aria-label={m.task}
        >
          {(tasks ?? []).map((task) => (
            <option key={task.id} value={task.id}>
              {task.id}
            </option>
          ))}
        </select>
        <select
          className={styles.sessionSelect}
          value={agent.sessionId ?? ""}
          onChange={(event) => agent.selectSession(event.target.value || null)}
          aria-label={m.session}
        >
          {agent.sessionId === null ? <option value="">{m.newSession}</option> : null}
          {agent.sessions.map((session) => (
            <option key={session.session_id} value={session.session_id}>
              {session.title}
            </option>
          ))}
        </select>
        <IconButton label={m.newSession} onClick={agent.newSession} disabled={agent.sessionId === null}>
          <PlusIcon />
        </IconButton>
        <IconButton
          label={m.deleteSession}
          onClick={() => void agent.remove()}
          disabled={agent.sessionId === null || agent.running}
        >
          <TrashIcon />
        </IconButton>
        <span className={styles.usage} title={format(m.usageCached, { n: agent.usage.cached_input_tokens })}>
          {format(m.usage, {
            input: compact(agent.usage.input_tokens),
            output: compact(agent.usage.output_tokens),
          })}
        </span>
      </div>
      <div className={styles.layout}>
        <section className={styles.chat}>
          <div className={styles.scroll} ref={scrollRef}>
            {empty ? (
              <div className={styles.starters}>
                {m.quickPrompts.map((prompt) => (
                  <button
                    key={prompt.label}
                    type="button"
                    className={styles.starter}
                    onClick={() => setDraft(prompt.text)}
                  >
                    <span className={styles.starterLabel}>{prompt.label}</span>
                    <span className={styles.starterText}>{prompt.text}</span>
                  </button>
                ))}
              </div>
            ) : (
              <AgentChat
                events={agent.events}
                running={agent.running}
                doing={agent.doing}
                canAnswer={!!model}
                onAnswer={(text) => void send(text)}
                noteAdded={(text) => notes.split("\n").some((line) => line.trim() === text.trim())}
                onAddNote={(text) =>
                  saveTranslationField("agent_notes", notes.trim() ? `${notes.trimEnd()}\n${text}` : text)
                }
              />
            )}
          </div>
          <div className={styles.composerWrap}>
            {error ? <p className={styles.error}>{error}</p> : null}
            <AgentComposer
              draft={draft}
              onDraft={setDraft}
              onSubmit={() => void send(draft).then((sent) => sent && setDraft(""))}
              onStop={() => void agent.stop()}
              running={agent.running}
              canSend={!!model && !!taskId}
              modelName={model?.display_name ?? null}
              onPickModel={() => setPicker(true)}
              notesActive={!!notes.trim()}
              onOpenNotes={() => setNotesOpen(true)}
              savedPrompts={savedPrompts}
              onSavePrompt={(text) => saveTranslationField("agent_quick_prompts", [...savedPrompts, { text }])}
              onRemovePrompt={(index) =>
                saveTranslationField(
                  "agent_quick_prompts",
                  savedPrompts.filter((_, position) => position !== index),
                )
              }
            />
          </div>
        </section>
        <AgentProposals
          suggestions={sessionSuggestions}
          sourceOf={(id) => sources.get(id) ?? ""}
          busy={resolving}
          onResolve={(action, ids, editedDst) => void resolve(action, ids, editedDst)}
          onLocate={(id) => taskId && openProofreadingTask(taskId, [], id)}
        />
      </div>
      {notesOpen ? (
        <AgentNotesModal
          initial={notes}
          onCancel={() => setNotesOpen(false)}
          onSave={(value) => {
            saveTranslationField("agent_notes", value);
            setNotesOpen(false);
          }}
        />
      ) : null}
      {picker ? (
        <QuickSwitchModal
          title={messages.quickSwitch.titleModel}
          items={profiles.profiles
            .filter((profile) => profile.api_key_status !== "missing")
            .map((profile) => ({ id: profile.id, name: profile.display_name, description: profile.model_id }))}
          activeId={modelId}
          emptyMessage={messages.quickSwitch.emptyModel}
          onSelect={async (id) => {
            await useModelProfilesStore.getState().selectActive("translation_agent", id);
          }}
          onClose={() => setPicker(false)}
          onManage={() => navigate({ module: "model", page: "general" })}
        />
      ) : null}
    </Panel>
  );
}
