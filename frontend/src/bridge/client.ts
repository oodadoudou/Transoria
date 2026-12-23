import { getTransport } from "./transport";
import { nativeDialogs } from "./native";
import type {
  AllSettings,
  AppMetadata,
  AppSettings,
  DialogPathResult,
  EpubCompressAction,
  EpubCompressArtifacts,
  EpubCompressOptions,
  EpubCompressPlan,
  EpubCompressReport,
  EpubConvertAction,
  EpubConvertArtifacts,
  EpubConvertOptions,
  EpubConvertPlan,
  EpubConvertReport,
  EpubMetadataApplyResult,
  EpubMetadataInfo,
  EpubContentSession,
  EpubContentMatch,
  EpubTocEntry,
  EpubMergeAction,
  EpubMergeArtifacts,
  EpubMergeOptions,
  EpubMergePlan,
  EpubMergeReport,
  EpubRepairResult,
  EpubRepairPreview,
  GlossaryArtifacts,
  GlossaryFileResult,
  GlossaryReviewArtifacts,
  GlossaryReviewFinalSheet,
  GlossaryReviewInputCandidates,
  GlossaryReviewReport,
  ModelListResult,
  ModelProfile,
  ModelProfileDraft,
  ModelTestResult,
  InlineProbeCredentials,
  Language,
  ModuleSettings,
  ProviderTemplate,
  ProbeContinuable,
  PromptKind,
  WorkflowPresetKind,
  PersistedGlossaryEntry,
  PromptPresetBody,
  PromptPresetSummary,
  PromptPreviewContext,
  PromptPreviewResult,
  WorkflowPreset,
  WorkflowPresetDraft,
  WorkflowPresetListResult,
  ReplacementArtifacts,
  ReplacementReport,
  ReplacementRule,
  ReplacementRuleParseResult,
  ReplacementValidationIssue,
  RequestLogQuery,
  RequestLogResult,
  SettingsModule,
  TaskFailure,
  TaskHeader,
  TaskSnapshot,
  TxtToEpubArtifacts,
  TxtToEpubOptions,
  TxtToEpubPlan,
  TxtToEpubPreset,
  TxtToEpubReport,
  TxtToEpubRule,
  TxtToEpubScanResult,
  TxtToEpubStyle,
  TxtToEpubTocEntry,
  TranslationArtifacts,
  TranslationStartResult,
  UpdateCheckResult,
} from "./types";

function call<TResponse>(
  method: string,
  payload: unknown = {},
): Promise<TResponse> {
  return getTransport().call<TResponse>(method, payload);
}

type RetranslateStatusResponse = {
  request_id: string;
  task_id: string;
  segment_id: string;
  status:
    | "pending"
    | "running"
    | "completed"
    | "failed"
    | "stale"
    | "skipped"
    | "unresolved"
    | "cancelled";
  result_dst: string;
  error: string;
  attempts: number;
  last_error: string;
  last_translation: string;
  model_id: string;
  segment_count: number;
  created_at: string;
  updated_at: string;
  elapsed_seconds: number;
  results: Array<{
    segment_id: string;
    status: "completed" | "failed" | "stale" | "skipped" | "unresolved";
    result_dst?: string;
    error?: string;
  }>;
};

type RetranslateStatusWaiter = {
  resolve: (status: RetranslateStatusResponse) => void;
  reject: (reason?: unknown) => void;
};

const retranslateStatusWaiters = new Map<string, RetranslateStatusWaiter[]>();
let retranslateStatusFlushTimer: ReturnType<typeof setTimeout> | null = null;

function flushRetranslateStatuses(): void {
  retranslateStatusFlushTimer = null;
  const pending = new Map(retranslateStatusWaiters);
  retranslateStatusWaiters.clear();
  const requestIds = [...pending.keys()];
  if (requestIds.length === 0) return;
  const request =
    requestIds.length === 1
      ? call<RetranslateStatusResponse>("proofreading.retranslate_status", {
          request_id: requestIds[0],
        }).then((status) => ({ statuses: [status] }))
      : call<{ statuses: RetranslateStatusResponse[] }>(
          "proofreading.retranslate_statuses",
          { request_ids: requestIds },
        );
  void request.then(
    ({ statuses }) => {
      const byRequestId = new Map(
        statuses.map((status) => [status.request_id, status]),
      );
      for (const [requestId, waiters] of pending) {
        const status = byRequestId.get(requestId);
        if (status) {
          for (const waiter of waiters) waiter.resolve(status);
          continue;
        }
        const error = new Error(
          `Missing retranslation status for ${requestId}`,
        );
        for (const waiter of waiters) waiter.reject(error);
      }
    },
    () => {
      for (const [requestId, waiters] of pending) {
        void call<RetranslateStatusResponse>(
          "proofreading.retranslate_status",
          { request_id: requestId },
        ).then(
          (status) => {
            for (const waiter of waiters) waiter.resolve(status);
          },
          (error) => {
            for (const waiter of waiters) waiter.reject(error);
          },
        );
      }
    },
  );
}

function readRetranslateStatus(
  requestId: string,
): Promise<RetranslateStatusResponse> {
  return new Promise((resolve, reject) => {
    const waiters = retranslateStatusWaiters.get(requestId) ?? [];
    waiters.push({ resolve, reject });
    retranslateStatusWaiters.set(requestId, waiters);
    if (retranslateStatusFlushTimer === null) {
      retranslateStatusFlushTimer = setTimeout(flushRetranslateStatuses, 10);
    }
  });
}

export const appBridge = {
  getMetadata(): Promise<AppMetadata> {
    return call("app.get_metadata");
  },
};

export const settingsBridge = {
  loadAll(): Promise<AllSettings> {
    return call("settings.load_all");
  },
  savePartial<TModule extends SettingsModule>(
    module: TModule,
    patch: Partial<ModuleSettings>,
  ): Promise<{
    saved_at: string;
    rejected_fields: Array<{ field: string; reason: string }>;
  }> {
    return call("settings.save_partial", { module, patch });
  },
  resetModule(module: SettingsModule): Promise<ModuleSettings> {
    return call("settings.reset_module", { module });
  },
};

export const dialogsBridge = {
  chooseInputDirectory(initialPath?: string): Promise<DialogPathResult> {
    return nativeDialogs.chooseDirectory(initialPath);
  },
  chooseOutputDirectory(initialPath?: string): Promise<DialogPathResult> {
    return nativeDialogs.chooseDirectory(initialPath);
  },
  chooseGlossaryFile(
    opts: {
      initialPath?: string;
      allowXlsx?: boolean;
      allowJson?: boolean;
    } = {},
  ): Promise<GlossaryFileResult> {
    const extensions = [
      opts.allowXlsx === false ? null : "xlsx",
      opts.allowJson === false ? null : "json",
    ].filter((value): value is string => value !== null);
    return nativeDialogs.chooseGlossaryFile(opts.initialPath, extensions);
  },
  chooseReplacementRulesFile(initialPath?: string): Promise<DialogPathResult> {
    return nativeDialogs.chooseFile(initialPath, []);
  },
  chooseAnyFile(initialPath?: string): Promise<DialogPathResult> {
    return nativeDialogs.chooseFile(initialPath, []);
  },
  chooseEpubFile(initialPath?: string): Promise<DialogPathResult> {
    return nativeDialogs.chooseFile(initialPath, ["epub"]);
  },
  chooseTxtFile(initialPath?: string): Promise<DialogPathResult> {
    return nativeDialogs.chooseFile(initialPath, ["txt"]);
  },
  chooseAssistantFile(initialPath?: string): Promise<DialogPathResult> {
    return nativeDialogs.chooseFile(initialPath, ["epub", "txt", "xlsx"]);
  },
  chooseAssistantFiles(initialPath?: string): Promise<{ paths: string[] }> {
    return nativeDialogs.chooseFiles(initialPath, ["epub", "txt", "xlsx"]);
  },
  chooseAssistantFolders(initialPath?: string): Promise<{ paths: string[] }> {
    return nativeDialogs.chooseDirectories(initialPath);
  },
  chooseCssFile(initialPath?: string): Promise<DialogPathResult> {
    return nativeDialogs.chooseFile(initialPath, ["css"]);
  },
  chooseImageFile(initialPath?: string): Promise<DialogPathResult> {
    return nativeDialogs.chooseFile(initialPath, ["jpg", "jpeg", "png", "webp"]);
  },
  chooseSavePath(
    defaultFilename: string,
    extensions: string[],
  ): Promise<DialogPathResult> {
    return nativeDialogs.chooseSavePath(defaultFilename, extensions);
  },
  openDirectory(path: string): Promise<Record<string, never>> {
    return nativeDialogs.openDirectory(path);
  },
  revealFile(path: string): Promise<Record<string, never>> {
    return nativeDialogs.revealFile(path);
  },
};

export const modelProfilesBridge = {
  list(): Promise<{ profiles: ModelProfile[] }> {
    return call("model_profiles.list");
  },
  create(profile: ModelProfileDraft): Promise<{ profile: ModelProfile }> {
    return call("model_profiles.create", { profile });
  },
  update(
    id: string,
    patch: Partial<ModelProfile>,
  ): Promise<{ profile: ModelProfile }> {
    return call("model_profiles.update", { id, patch });
  },
  delete(id: string): Promise<Record<string, never>> {
    return call("model_profiles.delete", { id });
  },
  duplicate(id: string): Promise<{ profile: ModelProfile }> {
    return call("model_profiles.duplicate", { id });
  },
  readFull(id: string): Promise<{ profile: ModelProfile; api_keys: string[] }> {
    return call("model_profiles.read_full", { id });
  },
  setApiKey(id: string, apiKeys: string[]): Promise<{ profile: ModelProfile }> {
    return call("model_profiles.set_api_key", { id, api_keys: apiKeys });
  },
  testConnection(id: string, requestId: string): Promise<ModelTestResult> {
    return call("model_profiles.test_connection", {
      id,
      request_id: requestId,
    });
  },
  /** Inline-credential variant: validate a draft profile before save.
   *  Architecture § 3.4 G.2 — used by the Add API Profile modal. */
  testConnectionInline(
    creds: InlineProbeCredentials,
    requestId: string,
  ): Promise<ModelTestResult> {
    return call("model_profiles.test_connection", {
      ...creds,
      request_id: requestId,
    });
  },
  fetchModelList(id: string, requestId: string): Promise<ModelListResult> {
    return call("model_profiles.fetch_model_list", {
      id,
      request_id: requestId,
    });
  },
  fetchModelListInline(
    creds: InlineProbeCredentials,
    requestId: string,
  ): Promise<ModelListResult> {
    return call("model_profiles.fetch_model_list", {
      ...creds,
      request_id: requestId,
    });
  },
  selectActive(
    module: "translation" | "glossary" | "glossary_review" | "translation_review" | "assistant",
    profileId: string | null,
  ): Promise<{ app: AppSettings }> {
    return call("model_profiles.select_active", {
      module,
      profile_id: profileId,
    });
  },
};

export const modelTemplatesBridge = {
  /** Read-only catalog of provider templates (architecture § 3.4). */
  list(): Promise<{ templates: ProviderTemplate[] }> {
    return call("model_templates.list");
  },
};

export const promptsBridge = {
  list(
    kind: PromptKind,
  ): Promise<{ presets: PromptPresetSummary[]; active_id: string }> {
    return call("prompts.list", { kind });
  },
  read(id: string): Promise<{ preset: PromptPresetBody }> {
    return call("prompts.read", { id });
  },
  create(
    kind: PromptKind,
    preset: Omit<PromptPresetBody, "id" | "is_default">,
  ): Promise<{ preset: PromptPresetBody }> {
    return call("prompts.create", { kind, preset });
  },
  update(
    id: string,
    patch: Partial<PromptPresetBody>,
  ): Promise<{ preset: PromptPresetBody }> {
    return call("prompts.update", { id, patch });
  },
  duplicate(
    id: string,
    newName?: string,
  ): Promise<{ preset: PromptPresetBody }> {
    return call("prompts.duplicate", { id, new_name: newName });
  },
  delete(id: string): Promise<Record<string, never>> {
    return call("prompts.delete", { id });
  },
  selectActive(
    kind: PromptKind,
    presetId: string | null,
  ): Promise<{ app: AppSettings }> {
    return call("prompts.select_active", { kind, preset_id: presetId });
  },
  preview(
    presetId: string,
    context: PromptPreviewContext,
    thinking = false,
  ): Promise<PromptPreviewResult> {
    return call("prompts.preview", { preset_id: presetId, context, thinking });
  },
  resetToDefault(id: string): Promise<{ preset: PromptPresetBody }> {
    return call("prompts.reset_to_default", { id });
  },
};

export const workflowPresetsBridge = {
  list(kind: WorkflowPresetKind): Promise<WorkflowPresetListResult> {
    return call("workflow_presets.list", { kind });
  },
  create(
    kind: WorkflowPresetKind,
    preset: WorkflowPresetDraft,
  ): Promise<{ preset: WorkflowPreset }> {
    return call("workflow_presets.create", { kind, preset });
  },
  update(
    id: string,
    patch: Partial<WorkflowPresetDraft>,
  ): Promise<{ preset: WorkflowPreset }> {
    return call("workflow_presets.update", { id, patch });
  },
  duplicate(id: string, newName?: string): Promise<{ preset: WorkflowPreset }> {
    return call("workflow_presets.duplicate", { id, new_name: newName });
  },
  delete(id: string): Promise<Record<string, never>> {
    return call("workflow_presets.delete", { id });
  },
  apply(
    kind: WorkflowPresetKind,
    id: string,
  ): Promise<{ app: AppSettings; settings: ModuleSettings }> {
    return call("workflow_presets.apply", { kind, id });
  },
};

export const translationBridge = {
  startTask(requestId: string): Promise<TranslationStartResult> {
    return call("translation.start_task", { request_id: requestId });
  },
  pauseTask(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("translation.pause_task", { task_id: taskId });
  },
  stopTask(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("translation.stop_task", { task_id: taskId });
  },
  continueTask(
    taskId: string,
  ): Promise<{ task_id: string; started_at: string }> {
    return call("translation.continue_task", { task_id: taskId });
  },
  probeContinuable(): Promise<ProbeContinuable> {
    return call("translation.probe_continuable", {});
  },
  readSnapshot(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("translation.read_snapshot", { task_id: taskId });
  },
  listRecentTasks(limit?: number): Promise<{ tasks: TaskHeader[] }> {
    return call("translation.list_recent_tasks", { limit });
  },
  readArtifacts(taskId: string): Promise<TranslationArtifacts> {
    return call("translation.read_artifacts", { task_id: taskId });
  },
  listFailedSubtasks(taskId: string): Promise<{ failures: TaskFailure[] }> {
    return call("translation.list_failed_subtasks", { task_id: taskId });
  },
  readRequestEvents(
    taskId: string,
    query: RequestLogQuery = {},
  ): Promise<RequestLogResult> {
    return call("translation.read_request_events", { task_id: taskId, ...query });
  },
};

export interface ProofreadingItem {
  segment_id: string;
  foreign_words?: string[];
  inline_slot_count?: number;
  inline_candidate?: string;
  src: string;
  dst: string;
  low_confidence: boolean;
  reasons?: string[];
  subtask_ids?: string[];
  glossary_terms?: Array<{
    src: string;
    dst: string;
    info: string;
    applied: boolean;
    inconsistent: boolean;
  }>;
  /** Optional per-segment classification tags such as source residue or
   * possible adjacent duplicate translation. */
  tags?: string[];
}

export type ReviewIssue = "name" | "gender" | "pronoun" | "omission" | "mistranslation" | "address" | "style" | "residue" | "other";

export interface ReviewSuggestion {
  segment_id: string;
  original_dst: string;
  suggested_dst: string;
  issue: ReviewIssue;
  reason: string;
  status: "pending" | "accepted";
  group?: string;
}

export type ReviewCheck =
  | "line_count"
  | "source_residue"
  | "line_break_drift"
  | "truncated"
  | "model_chatter"
  | "function_word_residue"
  | "target_language_weak"
  | "glossary_dropped"
  | "duplicate_translation"
  | "fragment_not_found";

export interface ReviewBlocked extends Omit<ReviewSuggestion, "status"> {
  failed: ReviewCheck[];
  dropped_term: string;
}

export interface ReviewBatchResult {
  task_id: string;
  reviewed: string[];
  suggestions: ReviewSuggestion[];
  rejected: ReviewBlocked[];
  usage: { input_tokens: number; output_tokens: number };
}

export interface AssistantUsage {
  input_tokens: number;
  output_tokens: number;
  cached_input_tokens: number;
}

export type AssistantTool =
  | "overview"
  | "search"
  | "read"
  | "list_flags"
  | "glossary"
  | "term_usage"
  | "scan_translation"
  | "glossary_check"
  | "batch_review"
  | "chapters"
  | "review_job"
  | "propose_edits"
  | "replace_text"
  | "table_read"
  | "table_edit"
  | "epub_check"
  | "epub_fix"
  | "update_plan"
  | "ask_user"
  | "propose_note"
  | "record_uncertainty";

export type PlanStep = { text: string; status: "pending" | "doing" | "done" };

export type AssistantSourceRole = "target" | "bilingual_ref" | "source_ref" | "glossary" | "reference";

export interface AmbiguousWork {
  work: string;
  volume: string;
  candidate_ids: string[];
  candidates: Array<{ id: string; label: string; path: string }>;
}

export interface AssistantJobUnit {
  expansion?: boolean;
  id: string;
  book_id: string;
  work: string;
  target_label: string;
  check: string;
  chapter: string;
  chapter_title?: string;
  start_id: string;
  end_id: string;
  segment_count: number;
  status: "pending" | "running" | "done" | "uncertain" | "failed";
  attempts: number;
  relays: number;
  error: string;
  proposals: number;
  uncertainties: number;
  uncovered_ranges?: Array<{ start_id: string; end_id: string; count: number }>;
}

export interface AssistantJobCoverage {
  scanned_books: string[];
  read_total: number;
  read_by_book: Record<string, number>;
  reviewed_total: number;
  reviewed_by_check: Record<string, Record<string, number>>;
  target_totals: Record<string, number>;
}

export interface RefusedPassage {
  segment_id: string;
  book: string;
  src: string;
  dst: string;
  reliable: boolean;
  status: "skipped" | "edited" | "open";
}

interface SamplingReport {
  rate?: number;
  total: number;
  planned: number;
  reviewed: number;
  checked: number;
  flagged: number;
}

export interface AssistantJobSnapshot {
  inherited?: number;
  sampling?: SamplingReport;
  retryable?: boolean;
  refusals?: { open: number; skipped: number; edited: number };
  id: string;
  goal: string;
  focus: string;
  status: "pending_confirm" | "running" | "paused" | "completed" | "partial" | "cancelled";
  pause_reason: string;
  recovery_hint: string;
  rounds: number;
  counts: { done: number; failed: number; running: number; pending: number; total: number };
  current_unit: AssistantJobUnit | null;
  units: AssistantJobUnit[];
  coverage: AssistantJobCoverage;
  budget_tokens: number;
  tokens_used: number;
  created_at: string;
  updated_at: string;
}

export interface AssistantTermUsage {
  text: string;
  count: number;
  src: string;
  dst: string;
  before: string;
  after: string;
}

export interface AssistantUncertainty {
  consistency?: boolean;
  usages?: AssistantTermUsage[];
  bulk_dst?: string;
  origin: "alignment" | "model";
  alignment_end_id?: string;
  context_segment_id?: string;
  context_quote?: string;
  model_reply?: string;
  evidence?: string;
  replacements?: string[];
  id: string;
  status: "open" | "kept" | "edited" | "term_decided" | "relation_confirmed";
  relations?: CoreRelation[];
  at: string;
  source: string;
  source_label: string;
  work?: string;
  segment_id: string;
  ref_segment_id?: string;
  src: string;
  dst: string;
  question: string;
  reason: string;
  missing_evidence?: string;
  candidates: string[];
  term?: string;
  resolution?: string;
  olds?: string[];
}

export interface AssistantTermDecision {
  src: string;
  dst: string;
  note: string;
  work?: string;
  scope?: "work" | "global";
  decided_at: string;
}

export type AssistantEvent = { seq: number; at: string } & (
  | { kind: "user"; text: string; steer_for?: number | string }
  | { kind: "assistant"; text: string }
  | { kind: "thinking"; text: string }
  | {
      kind: "tool";
      call_id?: string;
      evidence?: string;
      batch?: {
        reviewed: number;
        total: number;
        failed: number;
        error: string;
        truncations?: number;
        truncated_output_tokens?: number;
        length_splits?: number;
        single_retries?: number;
        filter_splits?: number;
        format_retries?: number;
        context_requests?: number;
        context_segments?: number;
      };
      samples?: { id: string; src: string; dst: string }[];
      tool: AssistantTool;
      arguments: string;
      summary: string;
      ok: boolean;
      partial?: boolean;
      proposed: number;
      rejected: ReviewBlocked[];
    }
  | { kind: "ask"; question: string; options: string[] }
  | { kind: "note"; text: string }
  | { kind: "plan"; job_id?: string; steps: PlanStep[] }
  | { kind: "proposals"; count: number }
  | { kind: "uncertainties"; count: number }
  | { kind: "job_notice"; job_id: string; open: number }
  | { kind: "job_checkpoint"; reason: string; message: string; done: number; total: number; reviewed?: number; segments?: number }
  | { kind: "job_confirm"; job_id: string; ambiguous_works: AmbiguousWork[] }
  | {
      kind: "job_summary";
      inherited?: number;
      sampling?: SamplingReport;
      job_id: string;
      status: string;
      rounds: number;
      done: number;
      failed: number;
      total: number;
      pending_proposals: number;
      open_uncertainties: number;
      coverage: AssistantJobCoverage;
      failed_ranges: Array<{
        unit_id: string; label: string; start_id: string; end_id: string; error: string;
        remaining_count?: number | null;
        uncovered_ranges?: AssistantJobUnit["uncovered_ranges"];
      }>;
    }
  | { kind: "warning"; messages?: string[]; message?: string }
  | { kind: "compacted"; summary: string; tokens: number }
  | { kind: "error"; code: string; message: string }
  | { kind: "stopped" }
  | { kind: "turn_report"; reason: "stalled" | "limit" | "empty" | "budget" | "stopped" | "error" | "legacy"; calls: number; proposed: number; doubts: number }
  | { kind: "step_limit"; steps: number }
  | ({ kind: "tokens" } & AssistantUsage)
);

export type AssistantSourceKind = "task" | "epub" | "txt" | "xlsx" | "glossary";

export interface CoreRelation {
  kind: "person" | "organization" | "term";
  name: string;
  translation: string;
  relation: string;
  related: string;
  quote: string;
  basis?: "src" | "dst";
  aliases?: string[];
}

export interface AssistantSource {
  id?: string;
  kind: AssistantSourceKind;
  label: string;
  path?: string;
  task_id?: string;
  folder?: string;
  work?: string;
  volume?: string;
  role?: AssistantSourceRole;
  role_confirmed?: boolean;
  pair_with?: string;
  reference_path?: string | null;
  auto_reference_path?: string;
  core_relations?: CoreRelation[];
  relation_drafts?: (CoreRelation & { basis: "src" | "dst" })[];
  content_hash?: string;
  bilingual?: boolean;
  language?: string;
  chapter_count?: number;
}

export interface AssistantCheckpoint {
  sampled?: boolean;
  session_id: string;
  title: string;
  reviewed: number;
  resume: boolean;
}

export interface AssistantSessionSummary {
  session_id: string;
  title: string;
  created_at: string;
  updated_at: string;
  running: boolean;
  sources: number;
  tokens: number;
}

export interface AssistantPoll extends Omit<AssistantSessionSummary, "sources"> {
  activity: { kind: "chat"; from_seq: number } | { kind: "job"; job_id: string } | { kind: "compact" } | null;
  stopping: boolean;
  events: AssistantEvent[];
  cursor: number;
  doing: {
    pending_steering?: number;
    silent_seconds?: number;
    book?: string;
    requests?: {
      sent: number;
      active: number;
      completed: number;
      failed: number;
      cancelled: number;
      oldest_seconds: number;
      stages: string[];
    };
    text?: string;
    what?: "reply" | "thinking" | "tool" | "loading" | "compacting" | "job" | "cast";
    tool?: AssistantTool;
    unit?: string;
    label?: string;
    done?: number;
    total?: number;
  };
  usage: AssistantUsage;
  context_tokens: number;
  context_window: number;
  sources: AssistantSource[];
  backup: boolean | null;
  identity: string;
  job?: AssistantJobSnapshot | null;
  ambiguous_works?: AmbiguousWork[];
  pending_proposals?: number;
  uncertainty_count?: number;
  term_decisions?: AssistantTermDecision[];
}

export type AssistantStatus = "pending" | "accepted" | "rejected";

interface ProposalBase {
  id: string;
  status: AssistantStatus;
  at: string;
  source: string;
  source_label: string;
  work?: string;
  target_hash?: string;
  change?: string;
}

export interface TextProposal extends ProposalBase {
  group_issue?: ReviewIssue;
  term?: string;
  term_to?: string;
  basis?: "core" | "glossary" | "decision";
  reference_kind?: "candidate";
  core_conflict?: string;
  conflict_dst?: string | null;
  conflict_result?: string;
  alternative?: boolean;
  hunks?: [number, number, string][];
  superseded_by?: string;
  already_current?: boolean;
  stale?: boolean;
  kind: "text";
  segment_id: string;
  target_segment_id?: string;
  ref_segment_id?: string;
  ref_source_label?: string;
  src: string;
  original_dst: string;
  suggested_dst: string;
  issue: ReviewIssue;
  reason: string;
  group?: string;
}

export interface RowProposal extends ProposalBase {
  kind: "row";
  headers: string[];
  before: string[] | null;
  after: string[] | null;
  reason: string;
  group: string;
}

export interface OpProposal extends ProposalBase {
  kind: "op";
  operation: string;
  options: Record<string, unknown>;
  count: number;
  files: string[];
  reason: string;
}

export type AssistantProposal = TextProposal | RowProposal | OpProposal;

export interface AssistantChange {
  id: string;
  at: string;
  seq: number;
  source: string;
  source_label: string;
  kind: "text" | "row" | "op";
  label: string;
  items: Array<{ proposal: string; output?: string; undone?: boolean; local_id?: string; headers?: string[]; before?: string | string[] | null; after?: string | string[] | null; detail?: Pick<OpProposal, "operation" | "options" | "count" | "files"> }>;
  undone?: boolean;
}

export interface AssistantResolveResult {
  rejected: AssistantProposal[];
  proposals: AssistantProposal[];
  skipped: string[];
  warnings: string[];
  glossary_changed: boolean;
}

export interface AssistantContext {
  system_prompt: string;
  summary: string;
  messages: number;
  context_tokens: number;
  context_window: number;
  usage: AssistantUsage;
  sources: AssistantSource[];
}

export type DiscussionAction = "get" | "send" | "generate" | "apply" | "publish" | "cancel" | "direct";
export interface DiscussionThread {
  version: string;
  messages: Array<{ role: "user" | "assistant"; text: string; failed?: boolean }>;
  label: string;
  running: boolean;
  usage: { total_tokens: number };
  error?: string;
  results?: DiscussionResult[];
  result?: "applied" | "pending" | "held" | "skipped" | "directed" | "stopped" | "";
  preview?: DiscussionResult | null;
}

export interface DiscussionResult {
  before?: string;
  after?: string;
  reason: string;
  status?: "applied" | "held" | "pending" | "skipped";
  verdict?: "edit" | "keep" | "uncertain" | "missing" | "invalid";
}

export type LogFilter = "all" | "blocked" | "checks" | "failed";
export interface AssistantRequest {
  request_id: string;
  timestamp: string;
  kind: "chat" | "job" | "review" | "discussion" | "compact" | "tool" | "storage";
  status: "running" | "completed" | "failed" | "cancelled" | "unknown";
  model_id?: string;
  http_status?: number;
  duration_seconds?: number;
  input_tokens?: number;
  output_tokens?: number;
  reasoning_tokens?: number;
  targets?: string[];
  context?: string[];
  parent?: string;
  review?: string;
  reason?: string;
  code?: string;
  format?: string;
  winerror?: number;
  errno?: number;
  rejected?: number;
  block?: "single" | "batch" | "context" | "request";
  cast_evidence?: string[];
  note_evidence?: string[];
  investigations?: {
    key: string;
    term: string;
    old: string;
    purpose: string;
    action: "investigate" | "resolve" | "ask_user" | "defer";
    requested: string;
    reason: string;
    candidates: number;
    selected: number;
    recovered: number;
    selected_ids: string[];
    evidence_ids: string[];
    exclusions: Record<string, { id: string; reason: string }>;
  }[];
  details?: { segment_id: string; src: string; dst: string; suggested?: string; reason?: string;
    term?: string; failed?: string[] }[];
}
export interface AssistantRequestPage {
  rows: AssistantRequest[];
  counts: Record<LogFilter, number>;
  size: number;
}

export const assistantBridge = {
  requests(sessionId: string, filter: LogFilter, offset: number): Promise<AssistantRequestPage> {
    return call("assistant.request_log", { session_id: sessionId, filter, offset });
  },
  exportDiagnostics(sessionId: string, directory: string): Promise<{ path: string }> {
    return call("assistant.request_log", { session_id: sessionId, directory });
  },
  listDiscussions(sessionId: string): Promise<{ threads: Array<{ key: string; label: string; running: boolean }> }> {
    return call("assistant.discuss", { session_id: sessionId, action: "list" });
  },
  discuss(sessionId: string, key: string, action: DiscussionAction, extra: {
    message?: string; version?: string; job_id?: string; number?: number;
  } = {}): Promise<DiscussionThread> {
    return call("assistant.discuss", { session_id: sessionId, key, action, ...extra });
  },
  setRelations(sessionId: string, sourceId: string, rows: CoreRelation[], expected: CoreRelation[]): Promise<{ source: AssistantSource }> {
    return call("assistant.set_relations", { session_id: sessionId, source_id: sourceId, rows, expected });
  },
  draftRelations(source: AssistantSource): Promise<{ rows: CoreRelation[]; usage: AssistantUsage }> {
    return call("assistant.draft_relations", { source });
  },
  listTools(): Promise<{ tools: Array<{ name: string; description: string; parameters: Record<string, unknown> }> }> {
    return call("assistant.list_tools", {});
  },
  createWorkspace(payload: { title?: string; identity?: string; paths?: string[]; glossary?: boolean; tasks?: Array<{ task_id: string; label?: string }> }): Promise<{ session_id: string; sources: AssistantSource[]; warnings: string[] }> {
    return call("assistant.create_workspace", payload);
  },
  callTool(sessionId: string, name: string, args: Record<string, unknown>): Promise<{ ok: boolean; text: string; proposed: number; uncertainties: number; warnings: string[] }> {
    return call("assistant.call_tool", { session_id: sessionId, name, arguments: args });
  },
  send(message: string, sessionId: string | null, sources: AssistantSource[] = [], identity?: string, budget = 0, wholeBook = false, proofread: boolean | "sample" = false): Promise<AssistantSessionSummary> {
    const request_id = Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, "0")).join("");
    return call("assistant.send", { message, request_id, budget_tokens: budget, ...(proofread ? { mode: proofread === "sample" ? "sample" : "proofread" } : wholeBook ? { mode: "job" } : {}), ...(sessionId ? { session_id: sessionId } : { sources, identity }) });
  },
  poll(sessionId: string, cursor: number): Promise<AssistantPoll> {
    return call("assistant.poll", { session_id: sessionId, cursor });
  },
  stop(sessionId: string, activity?: AssistantPoll["activity"]): Promise<AssistantSessionSummary> {
    return call("assistant.stop", { session_id: sessionId, activity });
  },
  findCheckpoint(sources: AssistantSource[], message: string, deep = false): Promise<{ checkpoint: AssistantCheckpoint | null }> {
    return call("assistant.sessions", { sources, message, ...(deep ? { mode: "proofread" } : {}) });
  },
  sessions(): Promise<{ sessions: AssistantSessionSummary[] }> {
    return call("assistant.sessions", {});
  },
  rename(sessionId: string, title: string): Promise<AssistantSessionSummary> {
    return call("assistant.rename", { session_id: sessionId, title });
  },
  remove(sessionIds: string[]): Promise<{ deleted: string[] }> {
    return call("assistant.delete", { session_ids: sessionIds });
  },
  resolveSources(request: {
    paths?: string[];
    existing?: AssistantSource[];
    tasks?: { task_id: string; label: string }[];
    glossary?: boolean;
    glossary_label?: string;
  }): Promise<{ sources: AssistantSource[]; errors: string[]; ambiguous_works?: AmbiguousWork[] }> {
    return call("assistant.resolve_sources", request);
  },
  setSources(
    sessionId: string,
    sources: AssistantSource[],
  ): Promise<{ sources: AssistantSource[]; skipped_duplicates?: number; ambiguous_works?: AmbiguousWork[] }> {
    return call("assistant.set_sources", { session_id: sessionId, sources });
  },
  relocateSource(
    sessionId: string,
    sourceId: string,
    path: string,
    confirmVersionChange = false,
  ): Promise<{
    source: AssistantSource;
    relocated: boolean;
    hash_changed: boolean;
    needs_confirm: boolean;
    candidate_path?: string;
    stale_proposals?: number;
  }> {
    return call("assistant.relocate_source", {
      session_id: sessionId,
      source_id: sourceId,
      path,
      ...(confirmVersionChange ? { confirm_version_change: true } : {}),
    });
  },
  setBackup(sessionId: string, backup: boolean): Promise<{ backup: boolean }> {
    return call("assistant.set_backup", { session_id: sessionId, backup });
  },
  setIdentity(identity: string): Promise<{ identity: string }> {
    return call("assistant.set_identity", { identity });
  },
  proposals(sessionId: string): Promise<{ proposals: AssistantProposal[]; rejected: AssistantProposal[] }> {
    return call("assistant.proposals", { session_id: sessionId });
  },
  uncertainties(
    sessionId: string,
  ): Promise<{ uncertainties: AssistantUncertainty[]; term_decisions: AssistantTermDecision[] }> {
    return call("assistant.uncertainties", { session_id: sessionId });
  },
  acceptQuestions(sessionId: string, rows: AssistantUncertainty[]): Promise<{
    applied: number; skipped: string[]; warnings: string[];
  }> {
    const items = rows.map(({ id, segment_id, dst, bulk_dst }) => ({ id, segment_id, dst, bulk_dst }));
    return call("assistant.resolve_uncertainty", { session_id: sessionId, action: "accept_many", items });
  },
  resolveUncertainty(
    sessionId: string,
    id: string,
    action: "keep" | "edit" | "decide_term" | "confirm_relation",
    extra?: {
      relation?: string;
      dst?: string; term_src?: string; term_dst?: string; note?: string; work?: string; scope?: "work" | "global";
      same_person?: boolean;
    },
  ): Promise<{
    uncertainties: AssistantUncertainty[];
    term_decisions: AssistantTermDecision[];
    skipped: string[];
    warnings: string[];
  }> {
    return call("assistant.resolve_uncertainty", { session_id: sessionId, id, action, ...(extra ?? {}) });
  },
  refusals(
    sessionId: string, jobId: string,
    action: "refusals" | "skip_refused" | "restore_refused" | "edit_refused" = "refusals",
    extra?: { segment_id: string; expected_dst: string; dst?: string },
  ): Promise<{ job: AssistantJobSnapshot; passages: RefusedPassage[]; warnings: string[] }> {
    return call("assistant.job_action", { session_id: sessionId, job_id: jobId, action, ...extra });
  },
  jobAction(
    sessionId: string,
    action: "resume" | "pause" | "cancel" | "retry_failed" | "retry_refused" | "confirm_targets" | "confirm_version_change",
    extra?: { target_ids?: string[]; budget_tokens?: number; job_id?: string },
  ): Promise<{ job: AssistantJobSnapshot | null; sources?: AssistantSource[] }> {
    return call("assistant.job_action", { session_id: sessionId, action, ...(extra ?? {}) });
  },
  changes(sessionId: string): Promise<{ changes: AssistantChange[] }> {
    return call("assistant.changes", { session_id: sessionId });
  },
  resolve(
    sessionId: string,
    action: "accept" | "reject" | "undo",
    ids: string[],
    dst?: string,
    expectedDst?: string,
  ): Promise<AssistantResolveResult> {
    return call("assistant.resolve", { session_id: sessionId, action, ids, ...(dst === undefined ? {} : { dst }), ...(expectedDst === undefined ? {} : { expected_dst: expectedDst }) });
  },
  undo(
    sessionId: string,
    target: { change_ids: string[] } | { after_seq: number },
  ): Promise<AssistantResolveResult & { changes: AssistantChange[] }> {
    return call("assistant.undo", { session_id: sessionId, ...target });
  },
  compact(sessionId: string): Promise<AssistantSessionSummary> {
    return call("assistant.compact", { session_id: sessionId });
  },
  context(sessionId: string): Promise<AssistantContext> {
    return call("assistant.context", { session_id: sessionId });
  },
  defaults(): Promise<{ instructions: string; identity: string; identity_scope: "global" }> {
    return call("assistant.defaults", {});
  },
};

export interface ProofreadingSnapshot {
  task_id: string;
  task_status: string;
  input_dir: string;
  output_dir: string;
  items: ProofreadingItem[];
}

export const proofreadingBridge = {
  listTasks(): Promise<{ tasks: TaskHeader[] }> {
    return call("proofreading.list_tasks", {});
  },
  loadSnapshot(taskId: string): Promise<ProofreadingSnapshot> {
    return call("proofreading.load_snapshot", { task_id: taskId });
  },
  addGlossaryTerm(
    taskId: string,
    term: { src: string; dst: string; info: string },
  ): Promise<{ segment_ids: string[] }> {
    return call("proofreading.add_glossary_term", { task_id: taskId, ...term });
  },
  updateSegment(
    taskId: string,
    segmentId: string,
    dst: string,
  ): Promise<{
    updated: boolean;
    segment_id: string;
    dst: string;
    low_confidence: boolean;
    foreign_words?: string[];
    tags: string[];
    reasons: string[];
  }> {
    return call("proofreading.update_segment", {
      task_id: taskId,
      segment_id: segmentId,
      dst,
    });
  },
  reviewSegments(taskId: string, segmentIds: string[]): Promise<ReviewBatchResult> {
    return call("proofreading.review_segments", { task_id: taskId, segment_ids: segmentIds });
  },
  reviewSuggestions(taskId: string): Promise<{ task_id: string; suggestions: ReviewSuggestion[] }> {
    return call("proofreading.review_suggestions", { task_id: taskId });
  },
  resolveReviewSuggestions(
    taskId: string,
    action: "accept" | "reject" | "undo",
    segmentIds: string[],
    editedDst?: string,
  ): Promise<{ task_id: string; suggestions: ReviewSuggestion[]; skipped: string[] }> {
    return call("proofreading.resolve_review_suggestions", {
      task_id: taskId,
      action,
      segment_ids: segmentIds,
      ...(editedDst !== undefined ? { dst: editedDst } : {}),
    });
  },
  regenerateOutputs(taskId: string, bilingual = false, inputDir?: string): Promise<{
    task_id: string;
    translated_files: string[];
    bilingual_files: string[];
    failed_files: Array<{
      path: string;
      reason: string;
      code?: string;
      details?: Record<string, unknown>;
    }>;
  }> {
    return call("proofreading.regenerate_outputs", {
      task_id: taskId,
      bilingual,
      ...(inputDir ? { input_dir: inputDir } : {}),
    });
  },
  retranslateSegment(
    taskId: string,
    segmentId: string,
    options?: {
      modelId?: string | null;
      promptPresetId?: string | null;
      advancedPresetId?: string | null;
      segmentIds?: string[];
    },
  ): Promise<{ request_id: string; status: string }> {
    return call("proofreading.retranslate_segment", {
      task_id: taskId,
      segment_id: segmentId,
      segment_ids: options?.segmentIds ?? null,
      model_id: options?.modelId ?? null,
      prompt_preset_id: options?.promptPresetId ?? null,
      advanced_preset_id: options?.advancedPresetId ?? null,
    });
  },
  retranslateStatus(requestId: string): Promise<RetranslateStatusResponse> {
    return readRetranslateStatus(requestId);
  },
  resumeRetranslate(requestId: string): Promise<RetranslateStatusResponse> {
    return call("proofreading.resume_retranslate", { request_id: requestId });
  },
  cancelRetranslate(taskId: string): Promise<{ cancelled: string[] }> {
    return call("proofreading.cancel_retranslate", { task_id: taskId });
  },
};

export const glossaryBridge = {
  startTask(
    requestId: string,
  ): Promise<{ task_id: string; started_at: string }> {
    return call("glossary.start_task", { request_id: requestId });
  },
  pauseTask(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("glossary.pause_task", { task_id: taskId });
  },
  stopTask(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("glossary.stop_task", { task_id: taskId });
  },
  continueTask(
    taskId: string,
  ): Promise<{ task_id: string; started_at: string }> {
    return call("glossary.continue_task", { task_id: taskId });
  },
  probeContinuable(): Promise<ProbeContinuable> {
    return call("glossary.probe_continuable", {});
  },
  readSnapshot(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("glossary.read_snapshot", { task_id: taskId });
  },
  listRecentTasks(limit?: number): Promise<{ tasks: TaskHeader[] }> {
    return call("glossary.list_recent_tasks", { limit });
  },
  readArtifacts(taskId: string): Promise<GlossaryArtifacts> {
    return call("glossary.read_artifacts", { task_id: taskId });
  },
  listFailedSubtasks(taskId: string): Promise<{ failures: TaskFailure[] }> {
    return call("glossary.list_failed_subtasks", { task_id: taskId });
  },
  readRequestEvents(
    taskId: string,
    query: RequestLogQuery = {},
  ): Promise<RequestLogResult> {
    return call("glossary.read_request_events", { task_id: taskId, ...query });
  },
  importRules(path: string): Promise<{
    entries: Array<{
      src: string;
      dst: string;
      info: string;
      regex: boolean;
      case_sensitive: boolean;
      enabled: boolean;
      frequency: number;
    }>;
  }> {
    return call("glossary.import_rules", { path });
  },
  exportRules(
    path: string,
    entries: Array<{
      src: string;
      dst: string;
      info: string;
      regex: boolean;
      case_sensitive: boolean;
      enabled: boolean;
      frequency?: number;
    }>,
  ): Promise<{ path: string; count: number }> {
    return call("glossary.export_rules", { path, entries });
  },
  listPresets(): Promise<{
    directory: string;
    presets: Array<{
      id: string;
      name: string;
      entry_count: number;
      entries: Array<{
        src: string;
        dst: string;
        info: string;
        regex: boolean;
        case_sensitive: boolean;
        enabled: boolean;
      }>;
    }>;
  }> {
    return call("glossary.list_presets", {});
  },
  readFolderBackground(folder: string): Promise<{ text: string; files: string[] }> {
    return call("glossary.read_folder_background", { folder });
  },
};

export const glossaryReviewBridge = {
  startTask(
    requestId: string,
    sourceTaskId?: string,
  ): Promise<{ task_id: string; started_at: string }> {
    return call("glossary_review.start_task", {
      request_id: requestId,
      ...(sourceTaskId ? { source_task_id: sourceTaskId } : {}),
    });
  },
  pauseTask(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("glossary_review.pause_task", { task_id: taskId });
  },
  stopTask(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("glossary_review.stop_task", { task_id: taskId });
  },
  continueTask(
    taskId: string,
  ): Promise<{ task_id: string; started_at: string }> {
    return call("glossary_review.continue_task", { task_id: taskId });
  },
  probeContinuable(): Promise<ProbeContinuable> {
    return call("glossary_review.probe_continuable", {});
  },
  readSnapshot(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("glossary_review.read_snapshot", { task_id: taskId });
  },
  listRecentTasks(limit?: number): Promise<{ tasks: TaskHeader[] }> {
    return call("glossary_review.list_recent_tasks", { limit });
  },
  discoverInputs(
    inputFolder: string,
    outputFilename: string,
  ): Promise<GlossaryReviewInputCandidates> {
    return call("glossary_review.discover_inputs", {
      input_folder: inputFolder,
      output_filename: outputFilename,
    });
  },
  readArtifacts(taskId: string): Promise<GlossaryReviewArtifacts> {
    return call("glossary_review.read_artifacts", { task_id: taskId });
  },
  readReport(taskId: string): Promise<GlossaryReviewReport> {
    return call("glossary_review.read_report", { task_id: taskId });
  },
  readFinal(taskId: string): Promise<GlossaryReviewFinalSheet> {
    return call("glossary_review.read_final", { task_id: taskId });
  },
  updateFinalRow(
    taskId: string,
    row: {
      row_index: number;
      src: string;
      dst: string;
      info: string;
      delete?: boolean;
    },
  ): Promise<GlossaryReviewFinalSheet> {
    return call("glossary_review.update_final_row", {
      task_id: taskId,
      ...row,
    });
  },
  deleteFinalRows(
    taskId: string,
    rowIndices: number[],
  ): Promise<GlossaryReviewFinalSheet> {
    return call("glossary_review.delete_final_rows", {
      task_id: taskId,
      row_indices: rowIndices,
    });
  },
  restoreDeletedReportRow(
    taskId: string,
    row: {
      src: string;
      dst: string;
      info: string;
      frequency?: number;
    },
  ): Promise<GlossaryReviewFinalSheet> {
    return call("glossary_review.restore_deleted_report_row", {
      task_id: taskId,
      ...row,
    });
  },
  listFailedSubtasks(taskId: string): Promise<{ failures: TaskFailure[] }> {
    return call("glossary_review.list_failed_subtasks", { task_id: taskId });
  },
  readRequestEvents(
    taskId: string,
    query: RequestLogQuery = {},
  ): Promise<RequestLogResult> {
    return call("glossary_review.read_request_events", {
      task_id: taskId,
      ...query,
    });
  },
};

export function importedGlossaryToPersisted(
  entries: Awaited<ReturnType<typeof glossaryBridge.importRules>>["entries"],
): PersistedGlossaryEntry[] {
  return entries.map((entry) => ({
    src: entry.src,
    dst: entry.dst,
    info: entry.info,
    regex: entry.regex,
    case_sensitive: entry.case_sensitive,
    enabled: entry.enabled,
    frequency: entry.frequency ?? 0,
  }));
}

export const tasksBridge = {
  summarizeCaches(): Promise<{
    task_count: number;
    total_bytes: number;
    cache_root: string;
  }> {
    return call("tasks.summarize_caches", {});
  },
  purgeCaches(
    scope: "all" | "older_than_days" | "completed",
    days?: number,
  ): Promise<{
    scope: string;
    days: number | null;
    removed_count: number;
    removed_ids: string[];
    skipped_active_count: number;
  }> {
    return call("tasks.purge_caches", { scope, days: days ?? null });
  },
};

export type TranslationRuleKind =
  | "text_preserve"
  | "pre_replacement"
  | "post_replacement";

export interface TextPreserveRulePayload {
  pattern: string;
  note: string;
  enabled: boolean;
}

export interface ReplacementRulePayload {
  src: string;
  dst: string;
  regex: boolean;
  case_sensitive: boolean;
  note: string;
  enabled: boolean;
}

export type TranslationRulePayload =
  | TextPreserveRulePayload
  | ReplacementRulePayload;

export const rulesBridge = {
  importRules(
    kind: TranslationRuleKind,
    path: string,
  ): Promise<{ kind: TranslationRuleKind; rules: TranslationRulePayload[] }> {
    return call("rules.import_rules", { kind, path });
  },
  exportRules(
    kind: TranslationRuleKind,
    path: string,
    rules: TranslationRulePayload[],
  ): Promise<{ kind: TranslationRuleKind; path: string; count: number }> {
    return call("rules.export_rules", { kind, path, rules });
  },
};

export const replacementBridge = {
  importRules(path: string): Promise<ReplacementRuleParseResult> {
    return call("replacement.import_rules", { path });
  },
  validateRules(rules: ReplacementRule[]): Promise<{
    ok: boolean;
    issues: ReplacementValidationIssue[];
  }> {
    return call("replacement.validate_rules", { rules });
  },
  findRuleFiles(folder: string): Promise<{ paths: string[] }> {
    return call("replacement.find_rule_files", { folder });
  },
  startTask(
    requestId: string,
    rules: ReplacementRule[],
    inputFolder?: string,
    outputFolder?: string,
    replaceOriginals = false,
    ruleFile?: string,
  ): Promise<{
    task_id: string;
    started_at: string;
  }> {
    return call("replacement.start_task", {
      request_id: requestId,
      rules,
      input_folder: inputFolder,
      output_folder: outputFolder,
      replace_originals: replaceOriginals,
      rule_file: ruleFile,
    });
  },
  stopTask(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("replacement.stop_task", { task_id: taskId });
  },
  pauseTask(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("replacement.pause_task", { task_id: taskId });
  },
  continueTask(
    taskId: string,
  ): Promise<{ task_id: string; started_at: string }> {
    return call("replacement.continue_task", { task_id: taskId });
  },
  probeContinuable(): Promise<ProbeContinuable> {
    return call("replacement.probe_continuable", {});
  },
  readSnapshot(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("replacement.read_snapshot", { task_id: taskId });
  },
  listRecentTasks(limit?: number): Promise<{ tasks: TaskHeader[] }> {
    return call("replacement.list_recent_tasks", { limit });
  },
  readArtifacts(taskId: string): Promise<ReplacementArtifacts> {
    return call("replacement.read_artifacts", { task_id: taskId });
  },
  readReplacementReport(taskId: string): Promise<ReplacementReport> {
    return call("replacement.read_replacement_report", {
      task_id: taskId,
    });
  },
  listFailedSubtasks(taskId: string): Promise<{ failures: TaskFailure[] }> {
    return call("replacement.list_failed_subtasks", { task_id: taskId });
  },
};

export const epubCompressBridge = {
  preview(
    inputPath: string,
    mode: "file" | "folder",
    options: EpubCompressOptions,
  ): Promise<EpubCompressPlan> {
    return call("epub_compress.preview", {
      input_path: inputPath,
      mode,
      options,
    });
  },
  startTask(
    requestId: string,
    inputPath: string,
    mode: "file" | "folder",
    options: EpubCompressOptions,
    actions: EpubCompressAction[],
  ): Promise<{ task_id: string; started_at: string }> {
    return call("epub_compress.start_task", {
      request_id: requestId,
      input_path: inputPath,
      mode,
      options,
      actions,
    });
  },
  stopTask(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("epub_compress.stop_task", { task_id: taskId });
  },
  pauseTask(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("epub_compress.pause_task", { task_id: taskId });
  },
  continueTask(
    taskId: string,
  ): Promise<{ task_id: string; started_at: string }> {
    return call("epub_compress.continue_task", { task_id: taskId });
  },
  probeContinuable(): Promise<ProbeContinuable> {
    return call("epub_compress.probe_continuable", {});
  },
  readSnapshot(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("epub_compress.read_snapshot", { task_id: taskId });
  },
  listRecentTasks(limit?: number): Promise<{ tasks: TaskHeader[] }> {
    return call("epub_compress.list_recent_tasks", { limit });
  },
  readArtifacts(taskId: string): Promise<EpubCompressArtifacts> {
    return call("epub_compress.read_artifacts", { task_id: taskId });
  },
  readReport(taskId: string): Promise<EpubCompressReport> {
    return call("epub_compress.read_report", { task_id: taskId });
  },
  listFailedSubtasks(taskId: string): Promise<{ failures: TaskFailure[] }> {
    return call("epub_compress.list_failed_subtasks", { task_id: taskId });
  },
};

export const epubMergeBridge = {
  preview(
    inputDir: string,
    options: EpubMergeOptions,
  ): Promise<EpubMergePlan> {
    return call("epub_merge.preview", {
      input_dir: inputDir,
      options,
    });
  },
  startTask(
    requestId: string,
    inputDir: string,
    outputPath: string,
    options: EpubMergeOptions,
    actions: EpubMergeAction[],
  ): Promise<{ task_id: string; started_at: string }> {
    return call("epub_merge.start_task", {
      request_id: requestId,
      input_dir: inputDir,
      output_path: outputPath,
      options,
      actions,
    });
  },
  stopTask(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("epub_merge.stop_task", { task_id: taskId });
  },
  pauseTask(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("epub_merge.pause_task", { task_id: taskId });
  },
  continueTask(
    taskId: string,
  ): Promise<{ task_id: string; started_at: string }> {
    return call("epub_merge.continue_task", { task_id: taskId });
  },
  probeContinuable(): Promise<ProbeContinuable> {
    return call("epub_merge.probe_continuable", {});
  },
  readSnapshot(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("epub_merge.read_snapshot", { task_id: taskId });
  },
  listRecentTasks(limit?: number): Promise<{ tasks: TaskHeader[] }> {
    return call("epub_merge.list_recent_tasks", { limit });
  },
  readArtifacts(taskId: string): Promise<EpubMergeArtifacts> {
    return call("epub_merge.read_artifacts", { task_id: taskId });
  },
  readReport(taskId: string): Promise<EpubMergeReport> {
    return call("epub_merge.read_report", { task_id: taskId });
  },
  listFailedSubtasks(taskId: string): Promise<{ failures: TaskFailure[] }> {
    return call("epub_merge.list_failed_subtasks", { task_id: taskId });
  },
};

export const epubConvertBridge = {
  preview(
    inputPath: string,
    mode: "file" | "folder",
    options: EpubConvertOptions,
  ): Promise<EpubConvertPlan> {
    return call("epub_convert.preview", {
      input_path: inputPath,
      mode,
      options,
    });
  },
  startTask(
    requestId: string,
    inputPath: string,
    mode: "file" | "folder",
    options: EpubConvertOptions,
    actions: EpubConvertAction[],
  ): Promise<{ task_id: string; started_at: string }> {
    return call("epub_convert.start_task", {
      request_id: requestId,
      input_path: inputPath,
      mode,
      options,
      actions,
    });
  },
  stopTask(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("epub_convert.stop_task", { task_id: taskId });
  },
  pauseTask(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("epub_convert.pause_task", { task_id: taskId });
  },
  continueTask(
    taskId: string,
  ): Promise<{ task_id: string; started_at: string }> {
    return call("epub_convert.continue_task", { task_id: taskId });
  },
  probeContinuable(): Promise<ProbeContinuable> {
    return call("epub_convert.probe_continuable", {});
  },
  readSnapshot(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("epub_convert.read_snapshot", { task_id: taskId });
  },
  listRecentTasks(limit?: number): Promise<{ tasks: TaskHeader[] }> {
    return call("epub_convert.list_recent_tasks", { limit });
  },
  readArtifacts(taskId: string): Promise<EpubConvertArtifacts> {
    return call("epub_convert.read_artifacts", { task_id: taskId });
  },
  readReport(taskId: string): Promise<EpubConvertReport> {
    return call("epub_convert.read_report", { task_id: taskId });
  },
  listFailedSubtasks(taskId: string): Promise<{ failures: TaskFailure[] }> {
    return call("epub_convert.list_failed_subtasks", { task_id: taskId });
  },
};

export const txtToEpubBridge = {
  listStyles(): Promise<{ styles: TxtToEpubStyle[]; template: string }> {
    return call("txt_to_epub.list_styles");
  },
  listPresets(): Promise<{ presets: TxtToEpubPreset[] }> {
    return call("txt_to_epub.list_presets");
  },
  scanToc(
    sourcePath: string,
    presetId: string,
    customRules: TxtToEpubRule[],
    advancedPattern: string,
  ): Promise<TxtToEpubScanResult> {
    return call("txt_to_epub.scan_toc", {
      source_path: sourcePath,
      preset_id: presetId,
      custom_rules: customRules,
      advanced_pattern: advancedPattern,
    });
  },
  locateTocEntry(
    sourcePath: string,
    query: string,
    level: number,
    usedStartLines: number[],
  ): Promise<TxtToEpubTocEntry> {
    return call("txt_to_epub.locate_toc_entry", {
      source_path: sourcePath,
      query,
      level,
      used_start_lines: usedStartLines,
    });
  },
  preview(options: TxtToEpubOptions): Promise<TxtToEpubPlan> {
    return call("txt_to_epub.preview", { options });
  },
  startTask(
    requestId: string,
    options: TxtToEpubOptions,
  ): Promise<{ task_id: string; started_at: string }> {
    return call("txt_to_epub.start_task", { request_id: requestId, options });
  },
  stopTask(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("txt_to_epub.stop_task", { task_id: taskId });
  },
  probeContinuable(): Promise<ProbeContinuable> {
    return call("txt_to_epub.probe_continuable", {});
  },
  readSnapshot(taskId: string): Promise<{ snapshot: TaskSnapshot }> {
    return call("txt_to_epub.read_snapshot", { task_id: taskId });
  },
  listRecentTasks(limit?: number): Promise<{ tasks: TaskHeader[] }> {
    return call("txt_to_epub.list_recent_tasks", { limit });
  },
  readArtifacts(taskId: string): Promise<TxtToEpubArtifacts> {
    return call("txt_to_epub.read_artifacts", { task_id: taskId });
  },
  readReport(taskId: string): Promise<TxtToEpubReport> {
    return call("txt_to_epub.read_report", { task_id: taskId });
  },
  listFailedSubtasks(taskId: string): Promise<{ failures: TaskFailure[] }> {
    return call("txt_to_epub.list_failed_subtasks", { task_id: taskId });
  },
};

export const epubMetadataBridge = {
  read(inputPath: string): Promise<EpubMetadataInfo> {
    return call("epub_metadata.read", { input_path: inputPath });
  },
  coverPreview(coverPath: string): Promise<{ data_url: string }> {
    return call("epub_metadata.cover_preview", { cover_path: coverPath });
  },
  apply(
    inputPath: string,
    outputPath: string,
    title: string,
    author: string,
    coverPath: string,
    overwrite = false,
    compress = false,
    description?: string,
  ): Promise<EpubMetadataApplyResult> {
    return call("epub_metadata.apply", {
      input_path: inputPath,
      output_path: outputPath,
      title,
      author,
      cover_path: coverPath,
      overwrite,
      compress,
      ...(description === undefined ? {} : { description }),
    });
  },
};

export const epubContentBridge = {
  loadSearches(): Promise<{ entries: unknown[] }> {
    return call("epub_content.load_searches", {});
  },
  saveSearches(entries: unknown[]): Promise<{ entries: unknown[] }> {
    return call("epub_content.save_searches", { entries });
  },
  importBook(inputPath: string, executable: string): Promise<EpubContentSession> {
    return call("epub_content.import_book", { input_path: inputPath, executable });
  },
  open(inputPath: string): Promise<EpubContentSession> {
    return call("epub_content.open", { input_path: inputPath });
  },
  info(sessionId: string): Promise<EpubContentSession> {
    return call("epub_content.info", { session_id: sessionId });
  },
  checkpoint(sessionId: string): Promise<EpubContentSession> {
    return call("epub_content.checkpoint", { session_id: sessionId });
  },
  tool(sessionId: string, name: string, options: Record<string, unknown> = {}): Promise<{ session: EpubContentSession; result: Record<string, unknown> }> {
    return call("epub_content.tool", { session_id: sessionId, name, options });
  },
  namedCheckpoint(sessionId: string, name: string): Promise<EpubContentSession> {
    return call("epub_content.named_checkpoint", { session_id: sessionId, name });
  },
  restoreCheckpoint(sessionId: string, name: string): Promise<EpubContentSession> {
    return call("epub_content.restore_checkpoint", { session_id: sessionId, name });
  },
  close(sessionId: string): Promise<{ closed: boolean }> {
    return call("epub_content.close", { session_id: sessionId });
  },
  read(sessionId: string, path: string): Promise<{ path: string; content: string; encoding: string }> {
    return call("epub_content.read", { session_id: sessionId, path });
  },
  anchors(sessionId: string, path: string): Promise<{ anchors: Array<{ id: string; label: string }> }> {
    return call("epub_content.anchors", { session_id: sessionId, path });
  },
  references(sessionId: string, path: string): Promise<{ inbound: string[] }> {
    return call("epub_content.references", { session_id: sessionId, path });
  },
  addResource(sessionId: string, inputPath: string, path: string, inSpine: boolean): Promise<EpubContentSession> {
    return call("epub_content.add_resource", { session_id: sessionId, input_path: inputPath, path, in_spine: inSpine });
  },
  createChapter(sessionId: string, path: string, title: string, bodyText: string, afterPath: string): Promise<EpubContentSession> {
    return call("epub_content.create_chapter", { session_id: sessionId, path, title, body_text: bodyText, after_path: afterPath });
  },
  splitPoints(sessionId: string, path: string): Promise<{ points: Array<{ index: number; label: string }> }> {
    return call("epub_content.split_points", { session_id: sessionId, path });
  },
  splitChapter(sessionId: string, path: string, target: string, index: number): Promise<EpubContentSession> {
    return call("epub_content.split_chapter", { session_id: sessionId, path, target, index });
  },
  replaceResource(sessionId: string, path: string, inputPath: string): Promise<EpubContentSession> {
    return call("epub_content.replace_resource", { session_id: sessionId, path, input_path: inputPath });
  },
  renameResource(sessionId: string, path: string, target: string): Promise<EpubContentSession & { files_changed: number }> {
    return call("epub_content.rename_resource", { session_id: sessionId, path, target });
  },
  deleteResource(sessionId: string, path: string): Promise<EpubContentSession> {
    return call("epub_content.delete_resource", { session_id: sessionId, path });
  },
  copyResources(sessionId: string, paths: string[]): Promise<EpubContentSession & { copies: Record<string, string> }> {
    return call("epub_content.copy_resources", { session_id: sessionId, paths });
  },
  deleteResources(sessionId: string, paths: string[]): Promise<EpubContentSession> {
    return call("epub_content.delete_resources", { session_id: sessionId, paths });
  },
  renameResources(sessionId: string, targets: Record<string, string>): Promise<EpubContentSession> {
    return call("epub_content.rename_resources", { session_id: sessionId, targets });
  },
  exportResources(sessionId: string, paths: string[], outputPath: string): Promise<{ output_path: string }> {
    return call("epub_content.export_resources", { session_id: sessionId, paths, output_path: outputPath });
  },
  exportResource(sessionId: string, path: string, outputPath: string, overwrite: boolean): Promise<{ output_path: string }> {
    return call("epub_content.export_resource", { session_id: sessionId, path, output_path: outputPath, overwrite });
  },
  write(sessionId: string, path: string, content: string): Promise<EpubContentSession> {
    return call("epub_content.write", { session_id: sessionId, path, content });
  },
  writeMany(sessionId: string, buffers: Record<string, string>): Promise<EpubContentSession> {
    return call("epub_content.write_many", { session_id: sessionId, buffers });
  },
  mergeResources(sessionId: string, paths: string[]): Promise<EpubContentSession & { merged_path: string }> {
    return call("epub_content.merge_resources", { session_id: sessionId, paths });
  },
  styleSplitPoints(sessionId: string, path: string): Promise<{ points: Array<{ index: number; label: string }> }> {
    return call("epub_content.style_split_points", { session_id: sessionId, path });
  },
  splitStyle(sessionId: string, path: string, target: string, index: number): Promise<EpubContentSession> {
    return call("epub_content.split_style", { session_id: sessionId, path, target, index });
  },
  preview(sessionId: string, path: string): Promise<{ html: string }> {
    return call("epub_content.preview", { session_id: sessionId, path });
  },
  previewDraft(sessionId: string, path: string, draftPath: string, draftContent: string): Promise<{ html: string }> {
    return call("epub_content.preview_draft", { session_id: sessionId, path, draft_path: draftPath, draft_content: draftContent });
  },
  validate(sessionId: string): Promise<{ structure_check: { status: string; warnings?: string[]; missing_entries?: string[] } }> {
    return call("epub_content.validate", { session_id: sessionId });
  },
  search(sessionId: string, query: string, paths: string[], caseSensitive: boolean, regularExpression = false, selection?: { path: string; start: number; end: number }, ignoreMarkup = false): Promise<{ matches: EpubContentMatch[] }> {
    return call("epub_content.search", { session_id: sessionId, query, paths, case_sensitive: caseSensitive, regular_expression: regularExpression, selection, ignore_markup: ignoreMarkup });
  },
  previewReplace(sessionId: string, query: string, replacement: string, paths: string[], caseSensitive: boolean, regularExpression = false, selection?: { path: string; start: number; end: number }, ignoreMarkup = false): Promise<{ replacements: number; files_changed: number; fingerprints: Record<string, string>; samples: Array<{ path: string; start: number; before: string; after: string }> }> {
    return call("epub_content.preview_replace", { session_id: sessionId, query, replacement, paths, case_sensitive: caseSensitive, regular_expression: regularExpression, selection, ignore_markup: ignoreMarkup });
  },
  replace(sessionId: string, query: string, replacement: string, paths: string[], caseSensitive: boolean, expectedCount: number, regularExpression = false, selection?: { path: string; start: number; end: number }, expectedFingerprints?: Record<string, string>, ignoreMarkup = false): Promise<EpubContentSession & { replacements: number; files_changed: number }> {
    return call("epub_content.replace", { session_id: sessionId, query, replacement, paths, case_sensitive: caseSensitive, expected_count: expectedCount, regular_expression: regularExpression, selection, expected_fingerprints: expectedFingerprints, ignore_markup: ignoreMarkup });
  },
  replaceMatch(sessionId: string, query: string, replacement: string, match: EpubContentMatch, caseSensitive: boolean, regularExpression = false): Promise<EpubContentSession & { replaced_end: number }> {
    return call("epub_content.replace_match", { session_id: sessionId, query, replacement, ...match, case_sensitive: caseSensitive, regular_expression: regularExpression });
  },
  setToc(sessionId: string, entries: EpubTocEntry[]): Promise<EpubContentSession> {
    return call("epub_content.set_toc", { session_id: sessionId, entries });
  },
  generateToc(sessionId: string, patterns?: string[], source: "headings" | "files" | "xpath" = "headings"): Promise<EpubContentSession & { generated_entries: number; approximate_targets: number }> {
    return call("epub_content.generate_toc", { session_id: sessionId, patterns, source });
  },
  previewToc(sessionId: string, patterns?: string[], source: "headings" | "files" | "xpath" = "headings"): Promise<{ generated_entries: number; approximate_targets: number; entries: EpubTocEntry[] }> {
    return call("epub_content.preview_toc", { session_id: sessionId, patterns, source });
  },
  generateTocPage(sessionId: string, title: string): Promise<EpubContentSession & { generated_path: string }> {
    return call("epub_content.generate_toc_page", { session_id: sessionId, title });
  },
  history(sessionId: string, direction: "undo" | "redo"): Promise<EpubContentSession> {
    return direction === "undo"
      ? call("epub_content.undo", { session_id: sessionId })
      : call("epub_content.redo", { session_id: sessionId });
  },
  save(sessionId: string, outputPath: string, overwrite: boolean): Promise<EpubContentSession & { output_path: string; structure_check: Record<string, unknown>; cache_warning?: string }> {
    return call("epub_content.save", { session_id: sessionId, output_path: outputPath, overwrite });
  },
};

export const epubRepairBridge = {
  preview(inputPath: string, outputPath: string): Promise<EpubRepairPreview> {
    return call("epub_repair.preview", {
      input_path: inputPath,
      output_path: outputPath,
    });
  },
  apply(
    inputPath: string,
    outputPath: string,
    overwrite = false,
  ): Promise<EpubRepairResult> {
    return call("epub_repair.apply", {
      input_path: inputPath,
      output_path: outputPath,
      overwrite,
    });
  },
};

export const updatesBridge = {
  checkLatest(
    requestId: string,
    channel: "stable" | "prerelease" = "stable",
  ): Promise<UpdateCheckResult> {
    return call("updates.check_latest", { request_id: requestId, channel });
  },
  openReleasePage(url: string): Promise<Record<string, never>> {
    return call("updates.open_release_page", { url });
  },
  downloadAsset(
    requestId: string,
    assetUrl: string,
    suggestedFilename: string,
  ): Promise<{ saved_path: string }> {
    return call("updates.download_asset", {
      request_id: requestId,
      asset_url: assetUrl,
      suggested_filename: suggestedFilename,
    });
  },
  applyUpdateWindows(
    assetUrl: string,
    suggestedFilename: string,
    targetVersion: string,
  ): Promise<{
    staging_root: string;
    install_root: string;
    shutdown_in_seconds: number;
  }> {
    return call("updates.apply_update_windows", {
      asset_url: assetUrl,
      suggested_filename: suggestedFilename,
      target_version: targetVersion,
    });
  },
};

export type ComicLayout = "paged" | "strip";
export type ComicStatus = "pending" | "running" | "stopping" | "stopped" | "completed" | "failed";
export type ComicStep = "open" | "find" | "read" | "story" | "terms" | "translate" | "check" | "shorten" | "erase" | "paint";
/** The steps a person can choose a model for and stop after. */
export type ComicStage = "read" | "story" | "terms" | "translate";
export type ComicBox = [number, number, number, number];

/** An empty model means the translation model, an empty prompt the usual one. */
export interface ComicStagePlan {
  profile_id: string;
  prompt_id: string;
  pause: boolean;
}

export interface ComicPlan {
  profile_id: string;
  paint: boolean;
  /** The image model; empty means none. */
  painter: string;
  /** Read the translation again in its context. */
  check: boolean;
  /** Empty means the translation model. */
  check_model: string;
  /** The translation prompt as rewritten for this comic; empty means the chosen preset as it is. */
  prompt: string;
  stages: Record<ComicStage, ComicStagePlan>;
}

export interface ComicSettings {
  source_language: Language;
  target_language: Language;
  layout: ComicLayout;
  right_to_left: boolean;
}

export type ComicLanguages = Pick<ComicSettings, "source_language" | "target_language">;

export type ComicShape = "" | "ltr" | "rtl" | "strip";

/** Everything a comic is translated with, under one name. */
export interface ComicPreset extends ComicLanguages {
  /** Empty for a new one. */
  id: string;
  name: string;
  /** Empty for the one each comic seems to have. */
  shape: ComicShape;
  plan: ComicPlan;
}

export interface ComicPresets {
  presets: ComicPreset[];
  /** The one new comics start with; empty when there is none. */
  used: string;
}

/** Whether a page is translated, stays as it is, or stays as it is and is not even listed. */
export type ComicPageState = "on" | "off" | "removed";

export interface ComicPage {
  path: string;
  chapter: string;
  /** The book it belongs to. */
  book: string;
  width: number;
  height: number;
  editable: boolean;
  issues: number;
  state: ComicPageState;
}

/** One of several comics in a job, named by where it is inside the opened folder. */
export interface ComicBook {
  id: string;
  title: string;
  kind: "folder" | "epub" | "pdf" | "pictures";
  pages: number;
  /** To be translated. */
  chosen: boolean;
  /** Why it could not be opened or exported. */
  error: string;
  exported: string;
  kept_pages: number[];
  texts: number;
  todo: number;
  issues: number;
  not_erased: number;
  /** Translated to the end. */
  ready: boolean;
}

/** Where a person was in a comic. */
export interface ComicPosition {
  screen: "confirm" | "texts" | "terms" | "translation" | "export";
  book: string;
  /** The page shown last in each book; a comic that is no collection has only "". */
  pages: Record<string, string>;
}

export interface ComicSnapshot {
  task_id: string;
  title: string;
  source: string;
  source_kind: "folder" | "epub" | "pdf" | "pictures" | "library";
  /** Pages of a PDF with something that cannot be translated. */
  kept_pages: number[];
  status: ComicStatus;
  progress: { step: ComicStep; done: number; total: number; book: string } | null;
  /** What the run was asked for; empty while nothing runs. */
  run: "all" | "trial" | "part" | "";
  /** Another run would do something. */
  waiting: boolean;
  error: string;
  exported: string;
  export_folder: string;
  /** An export runs beside the job. */
  exporting: { done: number; total: number } | null;
  export_error: string;
  /** Empty when there is nothing to switch between. */
  books: ComicBook[];
  plan: ComicPlan;
  /** The preset the plan was taken from as it was; empty after any change. */
  preset: string;
  /** After a trial it waits for the person to like it. */
  paused_at: ComicStage | "trial" | "";
  /** The first scenes can be translated alone, for the first time or again. */
  can_try: boolean;
  /** Seconds. */
  spent: Partial<Record<ComicStep, number>>;
  counts: Partial<Record<"texts" | "unsure" | "terms" | "translated" | "made" | "unread" | "unchecked", number>>;
  revision: string;
  layout: ComicLayout;
  settings: ComicSettings | null;
  place: ComicPosition | null;
  pages: ComicPage[];
  people: { id: string; name: string; about: string }[];
}

export interface ComicRegion {
  canvas_id: string;
  region_id: string;
  kind: string;
  source_text: string;
  translation: string;
  speaker: string;
  /** False until the story was read this far; an empty speaker then says nothing yet. */
  speaker_looked_for: boolean;
  /** The model did not read this scene, so nobody knows who speaks. */
  speaker_unread: boolean;
  keep_original: boolean;
  translated: boolean;
  /** Already in the target language: `translation` is what the picture says, and nothing is done to it. */
  as_it_is: boolean;
  /** Typed by a person. */
  typed: boolean;
  wish: string;
  face: string;
  direction: "" | "vertical" | "horizontal";
  /** Percent of the usual size. */
  size: number;
  /** Why the translation was changed after it was made. */
  note: "" | "corrected" | "too_long";
  history: string[];
  terms: { src: string; dst: string }[];
  /** Its picture is being made right now. */
  painting: boolean;
  /** Asked for, and waiting for its turn. */
  queued: boolean;
  /** Names a painting that was made but not taken; a person can still take it. */
  refused: string;
  issues: string[];
}

/** `box` is where the original text is, `area` where the translation goes. */
export type ComicPageRegion = ComicRegion & { box: ComicBox; area: ComicBox };
export type ComicText = ComicRegion & { page: string };
export type ComicChanges = Partial<
  Pick<ComicRegion, "kind" | "source_text" | "translation" | "speaker" | "keep_original" | "face" | "size" | "direction" | "wish">
>;
export type ComicPlace = Pick<ComicRegion, "canvas_id" | "region_id">;

export interface ComicTerm {
  src: string;
  dst: string;
  kind: string;
  note: string;
  /** Kind and note as one text, the way glossaries keep them. */
  info: string;
  /** Written or confirmed by a person. */
  decided: boolean;
  places: ComicPlace[];
}

export type ComicTermEntry = Pick<ComicTerm, "src" | "dst" | "kind" | "note">;

export interface ComicJob {
  task_id: string;
  title: string;
  status: ComicStatus;
  updated_at: string;
  /** How many books are to be translated, and how many are; 0 for a single comic. */
  books: number;
  ready: number;
}

export interface ComicEnvironment {
  component: {
    state: "unavailable" | "missing" | "downloading" | "installing" | "stopping" | "ready";
    size: number;
    done: number;
    error: "" | "download_failed" | "damaged" | "disk_full" | "cannot_install" | "bad_proxy" | "other_app" | "wrong_file";
    /** The same file in several places, for a browser. */
    links: string[];
  };
  faces: string[];
}

const places = (regions: ComicPlace[]) => regions.map(({ canvas_id, region_id }) => ({ canvas_id, region_id }));

export const comicBridge = {
  environment(): Promise<ComicEnvironment> {
    return call("comic.environment");
  },
  /** With a path it installs that downloaded file instead of downloading one. */
  installComponent(path = ""): Promise<ComicEnvironment> {
    return call("comic.component_install", { path });
  },
  cancelComponent(): Promise<ComicEnvironment> {
    return call("comic.component_cancel");
  },
  open(paths: string[]): Promise<ComicSnapshot> {
    return call("comic.open", { paths });
  },
  /** The job these files were exported by. */
  madeFrom(paths: string[]): Promise<{ job: { task_id: string; title: string } | null }> {
    return call("comic.made_from", { paths });
  },
  chooseBooks(taskId: string, books: string[]): Promise<ComicSnapshot> {
    return call("comic.choose_books", { task_id: taskId, books });
  },
  list(): Promise<{ jobs: ComicJob[] }> {
    return call("comic.list");
  },
  /** After the start too: what was made for other languages is kept until they are chosen again. */
  configure(taskId: string, settings: ComicSettings): Promise<ComicSnapshot> {
    return call("comic.configure", { task_id: taskId, settings });
  },
  remember(taskId: string, place: ComicPosition): Promise<Record<string, never>> {
    return call("comic.remember", { task_id: taskId, place });
  },
  /** Leaves pages as they are, or takes them back with all that was done for them. */
  skipPages(taskId: string, paths: string[], state: ComicPageState): Promise<ComicSnapshot> {
    return call("comic.skip_pages", { task_id: taskId, paths, state });
  },
  bookPages(taskId: string, book: string): Promise<{ pages: ComicPage[] }> {
    return call("comic.book_pages", { task_id: taskId, book });
  },
  presets(): Promise<ComicPresets> {
    return call("comic.presets");
  },
  savePreset({ id, ...preset }: ComicPreset): Promise<ComicPresets & { saved: string }> {
    return call("comic.save_preset", { id, preset });
  },
  deletePreset(id: string): Promise<ComicPresets> {
    return call("comic.delete_preset", { id });
  },
  plan(taskId: string, plan: ComicPlan, presetId = ""): Promise<ComicSnapshot> {
    return call("comic.plan", { task_id: taskId, plan, preset_id: presetId });
  },
  start(taskId: string, trial = false): Promise<ComicSnapshot> {
    return call("comic.start", { task_id: taskId, trial });
  },
  stop(taskId: string): Promise<ComicSnapshot> {
    return call("comic.stop", { task_id: taskId });
  },
  remove(taskId: string): Promise<{ task_id: string }> {
    return call("comic.delete", { task_id: taskId });
  },
  export(taskId: string, folder: string, books?: string[]): Promise<ComicSnapshot> {
    return call("comic.export", { task_id: taskId, folder, books });
  },
  snapshot(taskId: string): Promise<ComicSnapshot> {
    return call("comic.snapshot", { task_id: taskId });
  },
  texts(taskId: string, book?: string): Promise<{ items: ComicText[] }> {
    return call("comic.texts", { task_id: taskId, book });
  },
  exportTexts(taskId: string, path: string): Promise<{ path: string; count: number }> {
    return call("comic.export_texts", { task_id: taskId, path });
  },
  importTexts(taskId: string, path: string): Promise<ComicSnapshot & { changed: number }> {
    return call("comic.import_texts", { task_id: taskId, path });
  },
  terms(taskId: string): Promise<{ items: ComicTerm[] }> {
    return call("comic.terms", { task_id: taskId });
  },
  extractTerms(taskId: string): Promise<ComicSnapshot> {
    return call("comic.extract_terms", { task_id: taskId });
  },
  /** Without `decided`, a later search may still change what kind of term it is. */
  setTerms(taskId: string, entries: ComicTermEntry[], decided = true): Promise<ComicSnapshot> {
    return call("comic.set_terms", { task_id: taskId, entries, decided });
  },
  /** Takes over the entries whose original this comic mentions. */
  adoptTerms(
    taskId: string,
    entries: { src: string; dst: string; info: string; regex: boolean; enabled: boolean }[],
  ): Promise<ComicSnapshot & { used: number }> {
    return call("comic.adopt_terms", { task_id: taskId, entries });
  },
  dropTerms(taskId: string, names: string[]): Promise<ComicSnapshot> {
    return call("comic.drop_terms", { task_id: taskId, names });
  },
  readRequestEvents(taskId: string, query: RequestLogQuery = {}): Promise<RequestLogResult> {
    return call("comic.read_request_events", { task_id: taskId, ...query });
  },
  page(taskId: string, path: string): Promise<{ path: string; error: string; regions: ComicPageRegion[] }> {
    return call("comic.page", { task_id: taskId, path });
  },
  picture(taskId: string, path: string, result: boolean, width: number): Promise<{ data_url: string }> {
    return call("comic.picture", { task_id: taskId, path, result, width });
  },
  refusedPicture(taskId: string, region: ComicPlace, width: number): Promise<{ data_url: string }> {
    return call("comic.refused_picture", { task_id: taskId, region: places([region])[0], width });
  },
  takeRefused(taskId: string, region: ComicPlace): Promise<ComicSnapshot> {
    return call("comic.use_refused", { task_id: taskId, region: places([region])[0] });
  },
  edit(taskId: string, regions: ComicPlace[], changes: ComicChanges): Promise<ComicSnapshot> {
    return call("comic.edit", { task_id: taskId, regions: places(regions), changes });
  },
  /** Makes one result of these texts again at once. Without a wish the earlier one stays. */
  /** One wording for another; `withTerms` also changes how the terms are written. */
  replaceTexts(
    taskId: string,
    regions: ComicPlace[],
    result: "source_text" | "translation",
    old: string,
    now: string,
    withTerms: boolean,
  ): Promise<ComicSnapshot & { replaced: number; terms: number }> {
    return call("comic.replace_texts", { task_id: taskId, regions: places(regions), result, old, new: now, with_terms: withTerms });
  },
  /** Takes the last replacement back, except where something was written since. */
  undoReplace(taskId: string): Promise<ComicSnapshot> {
    return call("comic.undo_replace", { task_id: taskId });
  },
  redo(
    taskId: string,
    regions: ComicPlace[],
    result: "source_text" | "translation" | "patch",
    wish?: string,
  ): Promise<ComicSnapshot> {
    return call("comic.redo", { task_id: taskId, regions: places(regions), result, wish });
  },
  addBox(taskId: string, path: string, box: ComicBox): Promise<ComicSnapshot & { added: ComicPlace }> {
    return call("comic.add_box", { task_id: taskId, path, box });
  },
  moveBox(
    taskId: string,
    region: ComicPlace,
    path: string,
    to: { box: ComicBox } | { area: ComicBox },
  ): Promise<ComicSnapshot> {
    return call("comic.move_box", { task_id: taskId, region: places([region])[0], path, ...to });
  },
  removeBoxes(taskId: string, regions: ComicPlace[], removed: boolean): Promise<ComicSnapshot> {
    return call("comic.remove_boxes", { task_id: taskId, regions: places(regions), removed });
  },
  addPerson(taskId: string, name: string): Promise<ComicSnapshot & { person: string }> {
    return call("comic.add_person", { task_id: taskId, name });
  },
  keepOriginals(taskId: string, book?: string): Promise<ComicSnapshot> {
    return call("comic.keep_originals", { task_id: taskId, book });
  },
};
