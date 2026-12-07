import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
} from "react";
import {
  BridgeError,
  proofreadingBridge,
  type AgentEvent,
  type ReviewSuggestion,
  type TaskHeader,
} from "@/bridge";
import { Button } from "@/components/Button";
import { IconButton } from "@/components/IconButton";
import {
  CloseIcon,
  NoteIcon,
  PlusIcon,
  SendIcon,
  StopIcon,
  TrashIcon,
} from "@/components/Icon";
import { Panel } from "@/components/Panel";
import { QuickSwitchModal } from "@/components/QuickSwitchModal";
import { format, useMessages } from "@/locales";
import {
  useModelProfiles,
  useModelProfilesStore,
} from "@/store/useModelProfilesStore";
import { useModuleSettings, useSettingsStore } from "@/store/useSettingsStore";
import { useTaskStore } from "@/store/useTaskStore";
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

const PROMPT_LABEL_CHARS = 12;

function promptLabel(text: string): string {
  const line = text.split("\n", 1)[0].trim();
  return line.length > PROMPT_LABEL_CHARS
    ? `${line.slice(0, PROMPT_LABEL_CHARS)}…`
    : line;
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
  const openProofreadingTask = useTaskStore(
    (state) => state.openProofreadingTask,
  );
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
  const timelineRef = useRef<HTMLDivElement>(null);

  const loadSuggestions = useCallback(async () => {
    if (!taskId) return;
    try {
      setSuggestions(
        (await proofreadingBridge.reviewSuggestions(taskId)).suggestions,
      );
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
        if (!cancelled)
          setSources(
            new Map(snapshot.items.map((item) => [item.segment_id, item.src])),
          );
      })
      .catch((err) => !cancelled && setNotice(errorText(err)));
    void loadSuggestions();
    return () => {
      cancelled = true;
    };
  }, [taskId, loadSuggestions]);

  useEffect(() => {
    const node = timelineRef.current;
    if (node) node.scrollTop = node.scrollHeight;
  }, [agent.events.length, agent.running]);

  const lastUserPosition = agent.events.map((event) => event.kind).lastIndexOf("user");

  const sessionSuggestions = useMemo(
    () =>
      suggestions.filter(
        (item) =>
          item.source === "agent" && item.session_id === agent.sessionId,
      ),
    [suggestions, agent.sessionId],
  );

  const resolve = async (
    action: "accept" | "reject" | "undo",
    ids: string[],
    editedDst?: string,
  ) => {
    if (!taskId) return;
    setResolving(true);
    setNotice(null);
    try {
      const result = await proofreadingBridge.resolveReviewSuggestions(
        taskId,
        action,
        ids,
        editedDst,
      );
      setSuggestions(result.suggestions);
      if (result.skipped.length > 0) setNotice(m.stale);
    } catch (err) {
      setNotice(errorText(err));
    } finally {
      setResolving(false);
    }
  };

  const modelId = app?.active_translation_agent_model_id ?? null;
  const model = modelId
    ? profiles.profiles.find((item) => item.id === modelId)
    : undefined;

  const submit = async () => {
    const text = draft.trim();
    if (!text || agent.running || !model) return;
    if (await agent.send(text)) setDraft("");
  };

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (
      event.key === "Enter" &&
      !event.shiftKey &&
      !event.nativeEvent.isComposing
    ) {
      event.preventDefault();
      void submit();
    }
  };

  if (tasks !== null && tasks.length === 0) {
    return (
      <Panel title={m.title} className={styles.page}>
        <p className={styles.empty}>{m.noTasks}</p>
      </Panel>
    );
  }

  const usageText = format(m.usage, {
    input: compact(agent.usage.input_tokens),
    output: compact(agent.usage.output_tokens),
  });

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
          {agent.sessionId === null ? (
            <option value="">{m.newSession}</option>
          ) : null}
          {agent.sessions.map((session) => (
            <option key={session.session_id} value={session.session_id}>
              {session.title}
            </option>
          ))}
        </select>
        <IconButton
          label={m.newSession}
          onClick={agent.newSession}
          disabled={agent.sessionId === null}
        >
          <PlusIcon />
        </IconButton>
        <IconButton
          label={m.deleteSession}
          onClick={() => void agent.remove()}
          disabled={agent.sessionId === null || agent.running}
        >
          <TrashIcon />
        </IconButton>
        <IconButton
          label={m.notes}
          className={notes ? styles.notesActive : undefined}
          onClick={() => setNotesOpen(true)}
        >
          <NoteIcon />
        </IconButton>
        <button
          type="button"
          className={styles.modelButton}
          onClick={() => setPicker(true)}
          title={m.model}
        >
          <span className={styles.modelLabel}>{m.model}</span>
          <span className={model ? styles.modelName : styles.modelMissing}>
            {model?.display_name ?? m.noModel}
          </span>
        </button>
        <span
          className={styles.usage}
          title={format(m.usageCached, { n: agent.usage.cached_input_tokens })}
        >
          {usageText}
        </span>
      </div>
      <div className={styles.layout}>
        <section className={styles.chat}>
          <div className={styles.timeline} ref={timelineRef}>
            {agent.events.map((event, position) => (
              <TimelineEvent
                key={event.seq}
                event={event}
                answerable={
                  !agent.running &&
                  position > lastUserPosition &&
                  !!model
                }
                onAnswer={(text) => void agent.send(text)}
                noteAdded={(text) =>
                  notes.split("\n").some((line) => line.trim() === text.trim())
                }
                onAddNote={(text) =>
                  saveTranslationField(
                    "agent_notes",
                    notes.trim() ? `${notes.trimEnd()}\n${text}` : text,
                  )
                }
              />
            ))}
            {agent.running ? (
              <div className={styles.doing}>
                <span className={styles.pulse} aria-hidden="true" />
                {agent.doing.what === "tool" && agent.doing.tool
                  ? m.tools[agent.doing.tool]
                  : m.thinking}
                {agent.doing.total ? (
                  <span className={styles.progress}>
                    {agent.doing.done ?? 0} / {agent.doing.total}
                  </span>
                ) : null}
              </div>
            ) : null}
          </div>
          <div className={styles.composer}>
            <div className={styles.quickPrompts}>
              {m.quickPrompts.map((prompt) => (
                <button
                  key={prompt.label}
                  type="button"
                  className={styles.quickPrompt}
                  title={prompt.text}
                  onClick={() => setDraft(prompt.text)}
                >
                  {prompt.label}
                </button>
              ))}
              {savedPrompts.map((prompt, index) => (
                <span
                  key={`${index}-${prompt.text}`}
                  className={styles.savedPrompt}
                >
                  <button
                    type="button"
                    className={styles.quickPrompt}
                    title={prompt.text}
                    onClick={() => setDraft(prompt.text)}
                  >
                    {promptLabel(prompt.text)}
                  </button>
                  <button
                    type="button"
                    className={styles.removePrompt}
                    aria-label={m.removePrompt}
                    title={m.removePrompt}
                    onClick={() =>
                      saveTranslationField(
                        "agent_quick_prompts",
                        savedPrompts.filter(
                          (_, position) => position !== index,
                        ),
                      )
                    }
                  >
                    <CloseIcon size={10} />
                  </button>
                </span>
              ))}
              <button
                type="button"
                className={styles.quickPrompt}
                aria-label={m.savePrompt}
                title={m.savePrompt}
                disabled={
                  !draft.trim() ||
                  savedPrompts.some((prompt) => prompt.text === draft.trim())
                }
                onClick={() =>
                  saveTranslationField("agent_quick_prompts", [
                    ...savedPrompts,
                    { text: draft.trim() },
                  ])
                }
              >
                <PlusIcon size={12} />
              </button>
            </div>
            <div className={styles.inputRow}>
              <textarea
                className={styles.input}
                value={draft}
                rows={3}
                aria-label={m.message}
                onChange={(event) => setDraft(event.target.value)}
                onKeyDown={onKeyDown}
              />
              {agent.running ? (
                <IconButton
                  label={m.stop}
                  className={styles.stopButton}
                  onClick={() => void agent.stop()}
                >
                  <StopIcon />
                </IconButton>
              ) : (
                <IconButton
                  label={m.send}
                  className={styles.sendButton}
                  onClick={() => void submit()}
                  disabled={!draft.trim() || !model || !taskId}
                >
                  <SendIcon />
                </IconButton>
              )}
            </div>
            {agent.error || notice ? (
              <p className={styles.error}>{agent.error ?? notice}</p>
            ) : null}
          </div>
        </section>
        <AgentProposals
          suggestions={sessionSuggestions}
          sourceOf={(id) => sources.get(id) ?? ""}
          busy={resolving}
          onResolve={(action, ids, editedDst) =>
            void resolve(action, ids, editedDst)
          }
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
            .map((profile) => ({
              id: profile.id,
              name: profile.display_name,
              description: profile.model_id,
            }))}
          activeId={modelId}
          emptyMessage={messages.quickSwitch.emptyModel}
          onSelect={async (id) => {
            await useModelProfilesStore
              .getState()
              .selectActive("translation_agent", id);
          }}
          onClose={() => setPicker(false)}
          onManage={() => navigate({ module: "model", page: "general" })}
        />
      ) : null}
    </Panel>
  );
}

interface TimelineEventProps {
  event: AgentEvent;
  answerable: boolean;
  onAnswer: (text: string) => void;
  noteAdded: (text: string) => boolean;
  onAddNote: (text: string) => void;
}

function TimelineEvent({
  event,
  answerable,
  onAnswer,
  noteAdded,
  onAddNote,
}: TimelineEventProps) {
  const messages = useMessages();
  const m = messages.translation.agentPage;
  const checks = messages.translation.proofreadingPage.aiReviewChecks;
  const [open, setOpen] = useState(false);

  if (event.kind === "user")
    return <div className={styles.user}>{event.text}</div>;
  if (event.kind === "assistant")
    return <div className={styles.assistant}>{event.text}</div>;
  if (event.kind === "error")
    return <div className={styles.eventError}>{event.message}</div>;
  if (event.kind === "stopped")
    return <div className={styles.note}>{m.stopped}</div>;
  if (event.kind === "step_limit")
    return <div className={styles.note}>{m.stepLimit}</div>;
  if (event.kind === "ask") {
    return (
      <div className={styles.ask}>
        <div className={styles.assistant}>{event.question}</div>
        <div className={styles.options}>
          {event.options.map((option) => (
            <button
              key={option}
              type="button"
              className={styles.option}
              disabled={!answerable}
              onClick={() => onAnswer(option)}
            >
              {option}
            </button>
          ))}
        </div>
      </div>
    );
  }
  if (event.kind === "note") {
    const added = noteAdded(event.text);
    return (
      <div className={styles.noteProposal}>
        <span className={styles.noteText}>{event.text}</span>
        <Button
          size="sm"
          variant={added ? "quiet" : "ghost"}
          disabled={added}
          onClick={() => onAddNote(event.text)}
        >
          {added ? m.noteAdded : m.addNote}
        </Button>
      </div>
    );
  }

  if (event.ok && (event.tool === "ask_user" || event.tool === "propose_note"))
    return null;

  const isEdit =
    event.tool === "propose_edits" ||
    (event.tool === "replace_text" &&
      event.proposed.length + event.rejected.length > 0);
  const detail = isEdit
    ? [
        format(m.proposed, { n: event.proposed.length }),
        event.rejected.length > 0
          ? format(m.rejected, { n: event.rejected.length })
          : "",
      ]
        .filter(Boolean)
        .join(" · ")
    : event.summary;
  const expandable = event.rejected.length > 0;
  return (
    <div className={styles.toolRow}>
      <button
        type="button"
        className={styles.toolLine}
        onClick={() => expandable && setOpen((value) => !value)}
        aria-expanded={expandable ? open : undefined}
        disabled={!expandable}
      >
        <span className={styles.toolName}>
          {m.tools[event.tool] ?? event.tool}
        </span>
        {event.tool !== "propose_edits" && event.arguments ? (
          <span className={styles.toolArgs}>{event.arguments}</span>
        ) : null}
        <span className={event.ok ? styles.toolSummary : styles.toolFailed}>
          {event.ok ? detail : m.toolFailed}
        </span>
      </button>
      {open ? (
        <ul className={styles.rejectedList}>
          {event.rejected.map((item) => (
            <li key={item.segment_id}>
              <span className={styles.rejectedId}>{item.segment_id}</span>
              {item.failed
                .map((check) =>
                  format(checks[check] ?? check, { term: item.dropped_term }),
                )
                .join("、")}
              <div className={styles.rejectedText}>{item.suggested_dst}</div>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}
