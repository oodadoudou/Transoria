import { useEscapeKey } from "@/hooks/useEscapeKey";
import { useMediaQuery } from "@/hooks/useMediaQuery";
import { askConfirm } from "@/components/confirm";
import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type DragEvent } from "react";
import {
  assistantBridge,
  settingsBridge,
  type AssistantSettings,
  type AssistantProposal,
  type AssistantResolveResult,
  type AssistantTermUsage,
  type AssistantUncertainty,
  type TextProposal,
} from "@/bridge";
import {
  BookOpen,
  Check,
  ClipboardList,
  Gauge,
  History,
  MessageCircleQuestion,
  PanelRight,
  PencilLine,
  Plus,
  SlidersHorizontal,
  UserRound,
  CircleHelp,
} from "lucide-react";
import { Button } from "@/components/Button";
import { HelpTip } from "@/components/HelpTip";
import { IconButton } from "@/components/IconButton";
import { ToggleSwitch } from "@/components/ToggleSwitch";
import { QuickSwitchModal } from "@/components/QuickSwitchModal";
import { format, useMessages } from "@/locales";
import { useModelProfiles, useModelProfilesStore } from "@/store/useModelProfilesStore";
import { useModuleSettings, useSettingsStore } from "@/store/useSettingsStore";
import { useTaskStore } from "@/store/useTaskStore";
import { Discussion } from "./Discussion";
import { AskButton, DiscussionContext } from "./DiscussionContext";
import { discussionTopic } from "./discussionTopic";
import { Chat } from "./Chat";
import { castStatus, LiveActivity } from "./LiveActivity";
import { RelationsDialog } from "./RelationsDialog";
import { RequestHistory } from "./RequestHistory";
import { ProgressPlan } from "./ProgressPlan";
import { Composer } from "./Composer";
import { JobStatus } from "./JobStatus";
import { OptionControl, OptionGroup, OptionRow } from "@/components/Options";
import { BackupDialog, CheckpointDialog, ChangesDialog, RefusalsDialog, ContextDialog, compactNumber } from "./Dialogs";
import { localId } from "./ProposalCard";
import { Proposals, type ReviewOutline } from "./Proposals";
import { Sessions } from "./Sessions";
import { Sources, parsePathsInput } from "./Sources";
import { TextModal } from "./TextModal";
import { errorText, useAssistantSession } from "./useAssistantSession";
import { mergePrompts, reviewMode } from "./reviewMode";
import { proposalCounts, reviewLabel, readReviewView, saveReviewView, type ReviewTab } from "./reviewView";
import styles from "./AssistantPage.module.css";

type Dialog = "requests" | "refusals" | "changes" | "context" | "instructions" | "identity" | null;
type Pending =
  | { sessionId: string; action: "questions"; rows: AssistantUncertainty[] }
  | { sessionId: string; action: "accept"; ids: string[]; dst?: string; expectedDst?: string }
  | { sessionId: string; action: "edit"; uid: string; dst: string };

const OPTIONS_KEY = "transoria.assistant.options";
const OPTIONS_MIN_WIDTH = 1120;

function saveAssistant<K extends keyof AssistantSettings>(key: K, value: AssistantSettings[K]) {
  const store = useSettingsStore.getState();
  store.updateField("assistant", key, value);
  void store.saveNow("assistant");
}

async function reloadTranslationSettings() {
  const all = await settingsBridge.loadAll();
  useSettingsStore.getState().applyModuleFromBridge("translation", all.translation);
}

function storedOptionsOpen(): boolean {
  try {
    const saved = localStorage.getItem(OPTIONS_KEY);
    if (saved) return saved === "open";
  } catch {
    // Without storage the window width decides.
  }
  return typeof window === "undefined" || window.innerWidth >= OPTIONS_MIN_WIDTH;
}

export function TermPrompt({ item, busy, onConfirm, onLater }: {
  item: AssistantUncertainty;
  busy: boolean;
  onConfirm: (value: string) => void;
  onLater: () => void;
}) {
  const m = useMessages().assistant;
  const [value, setValue] = useState(item.candidates[0] ?? "");
  const options: Partial<AssistantTermUsage>[] = item.candidates.map(text =>
    item.usages?.find(usage => usage.text === text)
    ?? { text, ...(item.dst.includes(text) ? { src: item.src, dst: item.dst } : {}) });
  return (
    <form className={styles.termPrompt} aria-label={m.decideTerm} onSubmit={event => {
      event.preventDefault();
      if (!busy && value.trim()) onConfirm(value.trim());
    }}>
      <div className={styles.termEvidence}>
        <header>
          <strong aria-live="polite">{item.question}</strong>
          <span title={item.work || item.source_label}>{item.work || item.source_label}</span>
          <AskButton threadKey={"question:" + item.id + ":" + item.segment_id} />
        </header>
        {item.reason && <p>{item.reason}</p>}
        <div className={styles.termOptions}>
          {options.map(({ text = "", count, src, dst, before, after }) => (
            <button type="button" key={text} aria-pressed={text === value} onClick={() => setValue(text)}>
              <strong>{text}{!!count && <span>{format(m.opCount, { n: count })}</span>}</strong>
              {src && <span>{src}</span>}
              {dst && <span>
                {text === value && before && <small>{before}</small>}
                {dst.split(text).map((part, index) => <Fragment key={index}>{index > 0 && <mark>{text}</mark>}{part}</Fragment>)}
                {text === value && after && <small>{after}</small>}
              </span>}
            </button>
          ))}
        </div>
      </div>
      <div className={styles.termActions}>
          <input aria-label={m.termDst} value={value} onChange={event => setValue(event.target.value)} />
          <Button variant="ghost" disabled={busy} onClick={onLater}>{m.termLater}</Button>
          <Button type="submit" icon={<Check size={16} />} disabled={busy || !value.trim()}>{m.decideTerm}</Button>
      </div>
    </form>
  );
}

export function AssistantPage() {
  const messages = useMessages();
  const m = messages.assistant;
  const navigate = useTaskStore((state) => state.navigate);
  const openProofreadingTask = useTaskStore((state) => state.openProofreadingTask);
  const profiles = useModelProfiles();
  const app = useModuleSettings("app").draft;
  const { draft: settings, lastError, lastRejectedFields, saveState } = useModuleSettings("assistant");
  const savedPrompts = useMemo(() => mergePrompts(m.templates, settings?.quick_prompts ?? []),
    [m.templates, settings?.quick_prompts]);
  const [fallback, setFallback] = useState("");
  const instructions = settings?.instructions || fallback;
  const [proposals, setProposals] = useState<AssistantProposal[]>([]);
  const [rejected, setRejected] = useState<AssistantProposal[]>([]);
  const proposalRequest = useRef(0);
  const uncertaintyRequest = useRef(0);
  const [uncertainties, setUncertainties] = useState<AssistantUncertainty[]>([]);
  const [deferredTerms, setDeferredTerms] = useState<string[]>([]);
  const [reviewTab, setReviewTab] = useState<"proposals" | "uncertainties">("proposals");
  const [dragging, setDragging] = useState(false);
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<{ text: string; success: boolean } | null>(null);
  const notice = feedback?.text ?? null;
  const setNotice = useCallback((text: string | null, success = false) => {
    setFeedback(text ? { text, success } : null);
  }, []);
  const [wholeBook, setWholeBook] = useState(false);
  const [taskBudget, setTaskBudget] = useState("");
  const [discussion, setDiscussion] = useState<{ owner: string; key: string; initial: string } | null>(null);
  const discussionDrafts = useRef(new Map<string, string>());
  const [draft, setDraft] = useState("");
  const [dialog, setDialog] = useState<Dialog>(null);
  const [reviewOpen, setReviewOpen] = useState(false);
  const [outline, setOutline] = useState<ReviewOutline>([]);
  const narrow = useMediaQuery("(max-width: 1080px)");
  const [pinned, setPinned] = useState(storedOptionsOpen);
  const [flyout, setFlyout] = useState(false);
  const optionsOpen = narrow ? flyout : pinned;
  useEscapeKey(() => setFlyout(false), narrow && flyout);
  const [picker, setPicker] = useState(false);
  const [pending, setPending] = useState<Pending | null>(null);
  const [version, setVersion] = useState(0);
  const scrollRef = useRef<HTMLDivElement>(null);
  const sessionRef = useRef<string | null>(null);

  const loadProposals = useCallback(async () => {
    const id = sessionRef.current;
    if (!id) return;
    const request = ++proposalRequest.current;
    try {
      const result = await assistantBridge.proposals(id);
      if (sessionRef.current === id && request === proposalRequest.current) {
        setProposals(result.proposals);
        setRejected(result.rejected);
      }
    } catch (err) {
      if (sessionRef.current === id && request === proposalRequest.current) setNotice(errorText(err));
    }
  }, []);

  const loadUncertainties = useCallback(async () => {
    const id = sessionRef.current;
    if (!id) return;
    const request = ++uncertaintyRequest.current;
    try {
      const result = await assistantBridge.uncertainties(id);
      if (sessionRef.current === id && request === uncertaintyRequest.current) setUncertainties(result.uncertainties);
    } catch (err) {
      if (sessionRef.current === id && request === uncertaintyRequest.current) setNotice(errorText(err));
    }
  }, []);

  const session = useAssistantSession(loadProposals, loadUncertainties);
  sessionRef.current = session.sessionId;
  const [identity, setIdentity] = useState<string | null>(null);
  const [identityReady, setIdentityReady] = useState(false);
  const [identityError, setIdentityError] = useState<string | null>(null);

  useEffect(() => {
    assistantBridge
      .defaults()
      .then((result) => {
        setFallback(result.instructions);
        setIdentity(result.identity ?? "");
        setIdentityReady(result.identity_scope === "global");
      })
      .catch((err) => setNotice(errorText(err)));
  }, []);

  useEffect(() => {
    setDiscussion(null);
    setProposals([]);
    setRejected([]);
    setPending(null);
    setBusy(false);
    setUncertainties([]);
    setDeferredTerms([]);
    setNotice(null);
    const view = session.sessionId ? readReviewView(session.sessionId) : null;
    setReviewTab(view?.tab ?? "proposals");
    setReviewOpen(view?.open ?? false);
    setDialog((current) => current === "identity" ? current : null);
    void loadProposals();
    void loadUncertainties();
  }, [session.sessionId, loadProposals, loadUncertainties]);

  useEffect(() => {
    const node = scrollRef.current;
    if (node) node.scrollTop = node.scrollHeight;
  }, [session.events.length, session.running]);

  const settle = async (result: AssistantResolveResult, acceptedIds?: string[]) => {
    ++proposalRequest.current;
    setProposals(result.proposals);
    setRejected(result.rejected);
    setVersion((value) => value + 1);
    const skipped = new Set(result.skipped);
    const conflicts = result.proposals.filter(item => skipped.has(item.id) && item.kind === "text" && (item.conflict_dst !== undefined || item.core_conflict)).length;
    // Versions left for the user to choose between already have their own warning.
    const choices = result.proposals.filter(item => skipped.has(item.id) && item.kind === "text" && item.alternative && item.conflict_dst === undefined).length;
    const lines = [...result.warnings];
    if (conflicts) lines.push(format(m.reviewConflicts, { n: conflicts }));
    if (skipped.size > conflicts + choices) lines.push(format(m.stale, { n: skipped.size - conflicts - choices }));
    if (acceptedIds) {
      const requested = new Set(acceptedIds);
      const accepted = result.proposals.filter(item => requested.has(item.id) && item.status === "accepted");
      const matched = accepted.filter(item => item.kind === "text" && item.already_current).length;
      if (matched) lines.unshift(`${m.alreadyCurrent} (${matched})`);
      if (accepted.length > matched) lines.unshift(format(m.reviewApplied, { n: accepted.length - matched }));
    }
    setNotice(lines.join("\n"), !!acceptedIds && !result.warnings.length && !result.skipped.length);
    if (result.glossary_changed) await reloadTranslationSettings();
  };

  const act = async (work: () => Promise<AssistantResolveResult>, acceptedIds?: string[]) => {
    setBusy(true);
    setNotice(null);
    const id = sessionRef.current;
    try {
      const result = await work();
      if (sessionRef.current === id) {
        await settle(result, acceptedIds);
        void loadProposals();
        void loadUncertainties();
      }
    } catch (err) {
      if (sessionRef.current === id) setNotice(errorText(err));
    } finally {
      if (sessionRef.current === id) setBusy(false);
    }
  };

  const touchesFiles = (ids: string[]) => {
    const kinds = new Map(session.sources.map((item) => [item.id, item.kind]));
    return proposals.some((item) => ids.includes(item.id) && kinds.get(item.source) !== "glossary" && !(item.kind === "op" && item.options?.output));
  };

  const resolve = (action: "accept" | "reject" | "undo", ids: string[], dst?: string, expectedDst?: string) => {
    const id = session.sessionId;
    if (!id) return;
    if (action === "accept" && session.backup === null && touchesFiles(ids)) {
      setPending({ sessionId: id, action, ids, dst, expectedDst });
      return;
    }
    void act(() => assistantBridge.resolve(id, action, ids, dst, expectedDst), action === "accept" ? ids : undefined);
  };

  const acceptQuestions = async (rows: AssistantUncertainty[], chosen = false) => {
    const id = session.sessionId;
    if (!id || busy || !rows.length) return;
    if (!chosen && session.backup === null) {
      setPending({ sessionId: id, action: "questions", rows });
      return;
    }
    setBusy(true);
    setNotice(null);
    try {
      const result = await assistantBridge.acceptQuestions(id, rows);
      if (sessionRef.current !== id) return;
      const lines = [format(m.reviewApplied, { n: result.applied }), ...result.warnings];
      if (result.skipped.length) lines.push(format(m.askRemain, { n: result.skipped.length }));
      setNotice(lines.join("\n"), lines.length === 1);
      setVersion(v => v + 1);
      await Promise.all([loadProposals(), loadUncertainties(), session.catchUp()]);
    } catch (err) {
      if (sessionRef.current === id) setNotice(errorText(err));
    } finally {
      if (sessionRef.current === id) setBusy(false);
    }
  };

  const chooseBackup = async (backup: boolean) => {
    const id = session.sessionId;
    const next = pending;
    setPending(null);
    if (!next || next.sessionId !== id) return;
    try {
      await assistantBridge.setBackup(id, backup);
      if (sessionRef.current !== id) return;
      session.setBackup(backup);
    } catch (err) {
      if (sessionRef.current === id) setNotice(errorText(err));
      return;
    }
    if (next.action === "questions") {
      await acceptQuestions(next.rows, true);
    } else if (next.action === "edit") {
      await resolveUncertainty(next.uid, "edit", { dst: next.dst }, true);
    } else {
      void act(() => assistantBridge.resolve(id, next.action, next.ids, next.dst, next.expectedDst), next.ids);
    }
  };

  const undoChanges = (changeIds: string[]) => {
    const id = session.sessionId;
    if (id) void act(() => assistantBridge.undo(id, { change_ids: changeIds })).then(session.catchUp);
  };

  const rewind = async (seq: number) => {
    const id = session.sessionId;
    if (!id || !(await askConfirm(m.confirmRewind))) return;
    void act(() => assistantBridge.undo(id, { after_seq: seq })).then(session.catchUp);
  };

  const locateFor = (item: TextProposal) => {
    const source = session.sources.find((entry) => entry.id === item.source);
    const taskId = source?.kind === "task" ? source.task_id : null;
    if (taskId) return () => openProofreadingTask(taskId, [], localId(item.segment_id));
  };

  const modelId = app?.active_assistant_model_id ?? null;
  const model = modelId ? profiles.profiles.find((item) => item.id === modelId) : undefined;
  const openDiscussion = (key: string, initial = "") => {
    if (session.sessionId) setDiscussion({ owner: session.sessionId, key, initial });
    else setNotice(m.askEmpty);
  };
  const send = async (text: string) => {
    const view = session.sessionId && text.trimStart().startsWith("/") ? readReviewView(session.sessionId) : null;
    const aside = discussionTopic(text, view, proposals, rejected);
    if (aside) {
      openDiscussion(aside.key, aside.initial);
      return !!session.sessionId;
    }
    if (!text.trim() || session.stopping || session.activity?.kind === "compact" || !model) return false;
    const limit = Number(taskBudget);
    if (!Number.isSafeInteger(limit) || limit < 0) return false;
    const sent = await session.send(text.trim(), limit, wholeBook, reviewMode(text, savedPrompts));
    if (sent) setWholeBook(false);
    return sent;
  };

  const resolveUncertainty = async (
    uid: string,
    action: "keep" | "edit" | "decide_term" | "confirm_relation",
    extra?: {
    relation?: string;
    dst?: string; term_src?: string; term_dst?: string; note?: string; work?: string; scope?: "work" | "global";
    same_person?: boolean;
  },
    backupChosen = false,
  ) => {
    const id = session.sessionId;
    if (!id) return;
    if (action === "edit" && extra?.dst && session.backup === null && !backupChosen) {
      setPending({ sessionId: id, action, uid, dst: extra.dst });
      return;
    }
    setBusy(true);
    setNotice(null);
    try {
      const result = await assistantBridge.resolveUncertainty(id, uid, action, extra);
      if (sessionRef.current !== id) return;
      ++uncertaintyRequest.current;
      setUncertainties(result.uncertainties);
      // Confirming a name can release held renames, and keeping or editing can decline them.
      void loadProposals();
      void loadUncertainties();
      const warnings = [...result.warnings];
      if (result.skipped.length) warnings.push(format(m.stale, { n: result.skipped.length }));
      if (warnings.length) setNotice(warnings.join("\n"));
      await session.catchUp();
    } catch (err) {
      if (sessionRef.current === id) setNotice(errorText(err));
    } finally {
      if (sessionRef.current === id) setBusy(false);
    }
  };

  const openReview = (tab?: ReviewTab) => {
    if (!session.sessionId) return;
    const defaultTab = pendingCount === 0 && openUncertainties > 0 ? "uncertainties" : "proposals";
    const saved = readReviewView(session.sessionId);
    const next = tab ?? (pendingCount && openUncertainties ? saved.tab : defaultTab);
    let filter = saved.filter;
    if (pendingCount || (!counts.accepted && !counts.rejected)) filter = "pending";
    else if (!counts.rejected) filter = "accepted";
    else if (!counts.accepted) filter = "rejected";
    saveReviewView(session.sessionId, { open: true, tab: next, ...(next === "proposals" && { filter }) });
    setReviewTab(next);
    setFlyout(false);
    setReviewOpen(true);
  };

  const addDroppedPaths = useCallback(
    async (paths: string[]) => {
      if (session.running || paths.length === 0) return;
      try {
        const result = await assistantBridge.resolveSources({ paths, existing: session.sources });
        if (result.errors.length > 0) setNotice(result.errors.join("\n"));
        if (result.sources.length > 0) {
          await session.changeSources(result.sources);
          if (!session.sessionId && result.ambiguous_works) {
            session.setAmbiguousWorks(result.ambiguous_works);
          }
        }
      } catch (err) {
        setNotice(errorText(err));
      }
    },
    [session],
  );

  useEffect(() => {
    const onNativeDrop = (event: Event) => {
      const detail = (event as CustomEvent<unknown>).detail;
      if (Array.isArray(detail)) {
        const paths = detail.filter((item): item is string => typeof item === "string" && item.length > 0);
        if (paths.length > 0) void addDroppedPaths(paths);
      }
    };
    window.addEventListener("transoria-files-dropped", onNativeDrop);
    return () => window.removeEventListener("transoria-files-dropped", onNativeDrop);
  }, [addDroppedPaths]);

  const handleDrop = async (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    setDragging(false);
    if (session.running) return;
    const files = [...event.dataTransfer.files];
    const fromFiles = files
      .map((file) => {
        const extended = file as File & { path?: string; pywebviewFullPath?: string };
        return extended.pywebviewFullPath || extended.path || "";
      })
      .filter((path) => path.length > 0);
    const fromText =
      fromFiles.length > 0
        ? []
        : parsePathsInput(event.dataTransfer.getData("text/uri-list") || event.dataTransfer.getData("text/plain") || "");
    const paths = fromFiles.length > 0 ? fromFiles : fromText;
    if (paths.length > 0) await addDroppedPaths(paths);
  };

  const hasNote = (text: string) => instructions.split("\n").some((line) => line.trim() === text.trim());
  const counts = proposalCounts(proposals, rejected);
  const pendingCount = counts.pending;
  const termQuestions = uncertainties.filter(item => item.consistency && item.term && item.status === "open");
  const termPrompt = termQuestions.find(item => !deferredTerms.includes(item.id));
  const openUncertainties = uncertainties.filter((item) => item.status === "open").length;
  const reviewTitle = reviewLabel(m, counts);
  const reviewTotal = pendingCount + openUncertainties;
  const share = session.context.window ? Math.min(1, session.context.tokens / session.context.window) : 0;
  const title = session.sessions.find((item) => item.session_id === session.sessionId)?.title ?? m.newSession;
  const message = session.error ?? notice;
  const success = !session.error && feedback?.success;
  const job = session.job;
  const [relationKey, setRelationKey] = useState<string>();
  useEffect(() => setRelationKey(undefined), [session.sessionId]);
  const relationTarget = session.sources.find(source => relationKey && source.role === "target" &&
    (source.path ?? source.task_id ?? source.id) === relationKey);
  const survey = session.running && session.doing.what === "cast" ? session.doing : undefined;
  const draftCount = survey && session.sources.find(source => source.id === survey.book)?.relation_drafts?.length;
  const deepReview = savedPrompts.find(t => t.proofread === true);
  const refusals = job?.refusals;
  const ownsJob = !!job && session.activity?.kind === "job" && session.activity.job_id === job.id;
  const chatStart = session.activity?.kind === "chat" ? session.activity.from_seq : undefined;
  // A floating panel must not cover an incoming decision or change the wide layout.
  useEffect(() => setFlyout(false), [narrow, termPrompt?.id, session.sessionId]);
  const toggleOptions = () => {
    if (narrow) {
      setFlyout(open => !open);
      return;
    }
    setPinned(!optionsOpen);
    try {
      localStorage.setItem(OPTIONS_KEY, optionsOpen ? "closed" : "open");
    } catch {
      // Only the remembered position is lost.
    }
  };
  const closeReview = () => {
    if (session.sessionId) saveReviewView(session.sessionId, { open: false });
    setReviewOpen(false);
  };
  const showSection = (key: string) => {
    setFlyout(false);
    document.querySelector(`[data-review-list] [data-section="${CSS.escape(key)}"]`)?.scrollIntoView({ block: "start" });
  };
  const reviewing = reviewOpen && !!session.sessionId;
  const planned = chatStart !== undefined || (!!job && (!session.running || ownsJob) && job.units.length > 0);
  const headerActions = (
    <div className={styles.headerActions}>
      {session.sessionId ? (
        <IconButton label={m.askAgain} onClick={() => openDiscussion("")}>
          <MessageCircleQuestion size={16} />
        </IconButton>
      ) : null}
      <Sessions
        sessions={session.sessions}
        activeId={session.sessionId}
        activeRunning={session.running}
        onSelect={session.selectSession}
        onRename={(id, value) => void session.rename(id, value)}
        onDelete={(ids) => void session.remove(ids)}
      />
      <IconButton label={m.newSession} disabled={!session.sessionId} onClick={session.newSession}>
        <Plus size={16} />
      </IconButton>
      <IconButton
        label={optionsOpen ? m.options.hide : m.options.show}
        data-options-toggle
        aria-expanded={optionsOpen}
        className={!optionsOpen && reviewTotal > 0 ? styles.waiting : undefined}
        onClick={toggleOptions}
      >
        <PanelRight size={16} />
      </IconButton>
    </div>
  );

  const jobStatus = (onExpand?: () => void) => job ? (
    <JobStatus
      key={job.id}
      job={job}
      owned={ownsJob}
      running={session.running}
      stopping={session.stopping}
      doing={session.doing}
      waitingForTerms={termQuestions.length > 0}
      onAction={(action, extra) => void session.runJobAction(action, extra)}
      onRefusals={() => setDialog("refusals")}
      onContinueDeep={deepReview && model && !busy ? () => void send(deepReview.text) : undefined}
      onExpand={onExpand}
    />
  ) : null;

  return (
    <div
      className={`${styles.page} ${dragging ? styles.pageDragging : ""}`.trim()}
      onDragOver={(event) => {
        event.preventDefault();
        if (!session.running) setDragging(true);
      }}
      onDragLeave={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false);
      }}
      onDrop={(event) => void handleDrop(event)}
    >
      <DiscussionContext.Provider value={openDiscussion}>
      <div className={styles.main} onPointerDown={event => {
        if (flyout && !(event.target as Element).closest("[data-options-toggle]")) setFlyout(false);
      }}>
      <section
        className={styles.chat}
        data-confirming={termQuestions.length > 0 || undefined}
        {...(reviewing ? { inert: "" } : {})}
      >
        <header className={styles.header}>
          <h1 className={styles.title} title={title}>
            {title}
          </h1>
          {headerActions}
        </header>
        <div className={styles.scroll} ref={scrollRef}>
          <Chat
            events={session.events}
            running={session.running}
            doing={session.doing}
            stopping={session.stopping}
            chatStart={chatStart}
            canAnswer={!!model}
            busy={busy}
            inlineProposals={proposals}
            reviewTitle={reviewTitle}
            hasEdits={pendingCount + counts.accepted + counts.rejected > 0}
            openUncertainties={openUncertainties}
            currentJob={job}
            onResolve={resolve}
            onConfirmTargets={(targetIds) => void session.runJobAction("confirm_targets", { target_ids: targetIds })}
            onOpenRefusals={() => setDialog("refusals")}
            onRetryFailed={() => void session.runJobAction("retry_failed")}
            onAnswer={(text) => void send(text)}
            noteAdded={hasNote}
            onAddNote={(text) => saveAssistant("instructions", `${instructions.trimEnd()}\n${text}`.trim())}
            onOpenProposals={openReview}
            onRewind={rewind}
          />
        </div>
        <div className={styles.composerWrap}>
          {session.running && !termPrompt && <LiveActivity doing={session.doing} draftCount={draftCount} stopping={session.stopping}
            onOpen={() => setDialog("requests")} />}
          {!optionsOpen && job && (refusals?.open || !["completed", "cancelled"].includes(job.status)) ? jobStatus(toggleOptions) : null}
          {message && <p role={success ? "status" : "alert"} className={success ? styles.successNotice : styles.error}>{message}</p>}
          <Composer
            confirmation={termPrompt ? (
              <TermPrompt key={termPrompt.id} item={termPrompt} busy={busy}
                onConfirm={value => void resolveUncertainty(termPrompt.id, "decide_term", {
                  term_src: termPrompt.term, term_dst: value, work: termPrompt.work, scope: "work",
                })}
                onLater={() => setDeferredTerms(current => [...current, termPrompt.id])} />
            ) : termQuestions.length > 0 && (
              <Button variant="ghost" className={styles.termReopen} onClick={() => setDeferredTerms([])}>
                {m.decideTerm} ({termQuestions.length})
              </Button>
            )}
            draft={draft}
            onDraft={setDraft}
            onSubmit={() => {
              if (!draft.trim()) return;
              const owner = sessionRef.current;
              setDraft("");
              void send(draft).then((sent) => {
                if (!sent && sessionRef.current === owner) setDraft((current) => current ? draft + "\n" + current : draft);
              });
            }}
            onStop={() => void session.stop()}
            running={session.running}
            canSend={!!model && !session.stopping && session.activity?.kind !== "compact" && Number.isSafeInteger(Number(taskBudget)) && Number(taskBudget) >= 0}
            modelName={model?.display_name ?? null}
            onPickModel={() => setPicker(true)}
            instructionsEdited={!!settings?.instructions}
            onOpenInstructions={() => setDialog("instructions")}
            savedPrompts={savedPrompts}
            canEditPrompts={!!settings && saveState !== "saving"}
            promptError={lastError?.message ?? lastRejectedFields.find(item => item.field === "quick_prompts")?.reason}
            onChangePrompts={(prompts) => saveAssistant("quick_prompts", prompts)}
          />
        </div>
      </section>
      {reviewing && session.sessionId ? (
        <Proposals
          key={session.sessionId}
          tab={reviewTab}
          onTab={setReviewTab}
          sessionId={session.sessionId}
          rejected={rejected}
          notice={notice}
          blocked={!!pending || dialog !== null || discussion?.owner === session.sessionId}
          headerActions={headerActions}
          onOutline={setOutline}
          proposals={proposals}
          uncertainties={uncertainties}
          busy={busy}
          onResolve={resolve}
          onAcceptQuestions={rows => void acceptQuestions(rows)}
          onResolveUncertainty={(uid, action, extra) => void resolveUncertainty(uid, action, extra)}
          locateFor={locateFor}
          onClose={closeReview}
        />
      ) : null}
      </div>
      {relationTarget && (
        <RelationsDialog key={relationKey} running={session.running}
          progress={survey && survey.book === relationTarget.id ? castStatus(survey, m) : undefined}
          target={relationTarget} sources={session.sources} onClose={() => setRelationKey(undefined)}
          onConfirm={async (original, next) => {
            if (session.sessionId && original.id && (original.reference_path ?? null) === next.reference_path) {
              await session.changeRelations(original, next);
            } else {
              await session.changeSources(session.sources.map(item => item === relationTarget ? next : item), true);
            }
            setRelationKey(undefined);
            void loadProposals();
            void loadUncertainties();
          }} />
      )}
      {optionsOpen ? (
        <aside className={styles.panel}>
          <OptionRow icon={<UserRound size={16} />} label={m.identity} disabled={identity === null} opens
            onClick={() => {
              setIdentityError(null);
              setDialog("identity");
            }} />
          <OptionGroup title={m.options.books}>
            <Sources
              sources={session.sources}
              ambiguousWorks={session.ambiguousWorks}
              disabled={session.running}
              onRelations={setRelationKey}
              onChange={(next, ambiguous) => {
                void session.changeSources(next).then(loadProposals);
                if (!session.sessionId && ambiguous) session.setAmbiguousWorks(ambiguous);
              }}
              onRelocate={(sourceId, path, confirmVersionChange) =>
                session.relocateSource(sourceId, path, confirmVersionChange)
              }
              onError={setNotice}
            />
          </OptionGroup>
          {job || planned ? (
            <OptionGroup title={m.options.review}>
              {jobStatus()}
              {chatStart !== undefined ? (
                <ProgressPlan key={`chat-${session.sessionId}-${chatStart}`} events={session.events}
                  chatStart={chatStart} doing={session.doing} stopping={session.stopping} />
              ) : job && planned ? (
                <ProgressPlan key={`${job.id}-${ownsJob}`} job={job} active={ownsJob} />
              ) : null}
            </OptionGroup>
          ) : null}
          {session.sessionId ? (
            <OptionGroup title={m.options.audit}>
              <OptionRow icon={<PencilLine size={16} />} label={m.proposals} value={pendingCount || undefined}
                active={reviewing && reviewTab === "proposals"} onClick={() => openReview("proposals")} />
              {reviewing && reviewTab === "proposals" ? outline.map((section) => (
                <OptionRow key={section.key} label={section.title} title={section.title} value={section.count}
                  onClick={() => showSection(section.key)} />
              )) : null}
              <OptionRow icon={<CircleHelp size={16} />} label={m.uncertainties} value={openUncertainties || undefined}
                active={reviewing && reviewTab === "uncertainties"} onClick={() => openReview("uncertainties")} />
              <OptionRow icon={<History size={16} />} label={m.changes} onClick={() => setDialog("changes")} />
            </OptionGroup>
          ) : null}
          <OptionGroup title={m.options.session}>
            {session.sessionId ? (
              <>
                <OptionRow icon={<Gauge size={16} />} label={m.context} value={`${Math.round(share * 100)}%`}
                  title={`${m.contextWindow} ${compactNumber(session.context.tokens)} / ${compactNumber(session.context.window)}`}
                  onClick={() => setDialog("context")} />
                <OptionRow icon={<ClipboardList size={16} />} label={messages.requestLog.title} onClick={() => setDialog("requests")} />
              </>
            ) : null}
            <OptionControl icon={<BookOpen size={16} />} label={m.reviewByChapter} help={<HelpTip>{m.reviewByChapterHelp}</HelpTip>}>
              <ToggleSwitch bare label={m.reviewByChapter} checked={wholeBook} onChange={setWholeBook} />
            </OptionControl>
            <OptionControl icon={<SlidersHorizontal size={16} />} label={m.jobBudget}>
              <input type="number" min="0" step="1" aria-label={m.jobBudget} value={taskBudget}
                onChange={(event) => setTaskBudget(event.target.value)} />
            </OptionControl>
          </OptionGroup>
        </aside>
      ) : null}
      {dialog === "refusals" && job && session.sessionId && (
        <RefusalsDialog key={job.id} sessionId={session.sessionId} jobId={job.id}
          running={session.running || job.status === "running"} backup={session.backup} onBackup={session.setBackup}
          onClose={() => setDialog(null)} onRetry={() => {
            setDialog(null);
            void session.runJobAction("retry_refused");
          }} onChanged={() => {
            setVersion(v => v + 1);
            void loadProposals(); void loadUncertainties(); void session.catchUp();
          }} />
      )}
      {dialog === "requests" && session.sessionId && (
        <RequestHistory key={session.sessionId} sessionId={session.sessionId} running={session.running} live={session.doing.requests} onClose={() => setDialog(null)}
          onRefusals={refusals?.open ? () => setDialog("refusals") : undefined} />
      )}
      {dialog === "changes" && session.sessionId ? (
        <ChangesDialog sessionId={session.sessionId} version={version} busy={busy} onUndo={undoChanges} onClose={() => setDialog(null)} />
      ) : null}
      {dialog === "context" && session.sessionId ? (
        <ContextDialog
          sessionId={session.sessionId}
          running={session.running}
          onCompact={() => {
            setDialog(null);
            void session.compact();
          }}
          onClose={() => setDialog(null)}
        />
      ) : null}
      {dialog === "instructions" ? (
        <TextModal
          title={m.instructions}
          initial={settings?.instructions ?? ""}
          fallback={fallback}
          onCancel={() => setDialog(null)}
          onSave={(value) => {
            saveAssistant("instructions", value);
            setDialog(null);
          }}
        />
      ) : null}
      {dialog === "identity" ? (
        <TextModal
          title={m.identity}
          initial={identity ?? ""}
          saveLabel={m.saveIdentity}
          saveDisabled={!identityReady}
          onCancel={() => setDialog(null)}
          onSave={async (value) => {
            setIdentityError(null);
            try {
              const saved = await assistantBridge.setIdentity(value);
              setIdentity(saved.identity);
              setDialog(null);
            } catch (err) {
              setIdentityError(errorText(err));
            }
          }}
          error={identityReady ? identityError : m.restartForPrompt}
        />
      ) : null}
      {session.checkpoint && <CheckpointDialog {...session.checkpoint} />}
      {pending ? <BackupDialog onChoose={(value) => void chooseBackup(value)} onClose={() => setPending(null)} /> : null}
      {picker ? (
        <QuickSwitchModal
          title={m.model}
          items={profiles.profiles
            .filter((profile) => profile.api_key_status !== "missing")
            .map((profile) => ({ id: profile.id, name: profile.display_name, description: profile.model_id }))}
          activeId={modelId}
          emptyMessage={messages.quickSwitch.emptyModel}
          onSelect={async (id) => {
            await useModelProfilesStore.getState().selectActive("assistant", id);
          }}
          onClose={() => setPicker(false)}
          onManage={() => navigate({ module: "model", page: "general" })}
        />
      ) : null}
      </DiscussionContext.Provider>
      {discussion && discussion.owner === session.sessionId &&
        <Discussion sessionId={discussion.owner} threadKey={discussion.key} initial={discussion.initial}
          proposals={[...proposals, ...rejected]} questions={uncertainties} drafts={discussionDrafts.current}
          job={job && (job.status === "running" || job.status === "paused") ? job : null}
          onSelect={key => openDiscussion(key, discussion.key ? "" : discussion.initial)}
          onClose={() => setDiscussion(null)}
          backup={session.backup} onBackup={session.setBackup}
          onPublished={() => {
            setVersion(v => v + 1);
            void loadProposals(); void loadUncertainties(); void session.catchUp();
          }} onDirected={session.catchUp} />}
    </div>
  );
}
