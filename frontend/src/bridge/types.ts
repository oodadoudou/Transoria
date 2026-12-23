// Types mirror docs/bridge-contract.md.
// Keep wire format snake_case here; component code uses these directly.

export type Language =
  | "kr"
  | "zh"
  | "zh-Hant"
  | "en"
  | "ja"
  | "ru"
  | "ar"
  | "de"
  | "fr"
  | "pl"
  | "es"
  | "it"
  | "pt"
  | "hu"
  | "tr"
  | "th"
  | "id"
  | "vi";

export type TaskStatus =
  | "pending"
  | "running"
  | "stopping"
  | "stopped"
  | "pausing"
  | "paused"
  | "completed"
  | "failed";

export type SubtaskStatus =
  | "pending"
  | "running"
  | "completed"
  | "failed"
  | "skipped";

export type ProviderFormat =
  | "openai"
  | "google"
  | "anthropic"
  | "sakura"
  | "custom";

export type ThinkingLevel = "off" | "low" | "medium" | "high";

export type Platform = "darwin" | "win32" | "linux";

export type ChineseOutputForm = "simplified" | "traditional";

export type SettingsModule =
  | "app"
  | "translation"
  | "glossary"
  | "glossary_review"
  | "replacement"
  | "assistant";

export type ComicPromptKind = "comic_story" | "comic_terms" | "comic_translation";
export type PromptKind =
  | "translation"
  | "glossary"
  | "glossary_review"
  | "translation_review"
  | ComicPromptKind;
export type WorkflowPresetKind = Exclude<PromptKind, "translation_review" | ComicPromptKind>;

export interface EpubContentFile {
  path: string;
  media_type: string;
  editable: boolean;
  size: number;
}

export interface EpubTocEntry {
  label: string;
  href: string;
  depth: number;
}

export interface EpubContentSession {
  session_id: string;
  input_path: string;
  nav_path: string;
  ncx_path: string;
  files: EpubContentFile[];
  spine: string[];
  spine_linear: Record<string, boolean>;
  toc: EpubTocEntry[];
  dirty: boolean;
  can_undo: boolean;
  can_redo: boolean;
  checkpoints: string[];
}

export interface EpubContentMatch {
  ignore_markup?: boolean;
  path: string;
  start: number;
  end: number;
  fingerprint: string;
  excerpt: string;
}

export interface AppMetadata {
  app_version: string;
  platform: Platform;
  build_mode: "dev" | "packaged";
  python_version: string;
  cache_root: string;
}

export interface AppSettings {
  interface_language: "en" | "zh";
  color_theme: "light" | "dark";
  ui_scale: number;
  proxy_url: string;
  task_sound_notifications: boolean;
  active_translation_model_id: string | null;
  active_translation_workflow_preset_id: string | null;
  active_glossary_model_id: string | null;
  active_glossary_review_model_id: string | null;
  active_translation_review_model_id: string | null;
  active_assistant_model_id: string | null;
  active_translation_prompt_id: string | null;
  active_glossary_prompt_id: string | null;
  active_glossary_review_prompt_id: string | null;
  active_translation_review_prompt_id: string | null;
  active_comic_story_prompt_id: string | null;
  active_comic_terms_prompt_id: string | null;
  active_comic_translation_prompt_id: string | null;
  /** Tag of the latest release the user has chosen to ignore. The
   * startup update prompt only appears when ``latest_version`` differs
   * from this value, so a confirmed-or-dismissed release never re-nags. */
  skipped_update_version: string;
  /** Hidden dismissal for the Translation Run "next step" guidance card. */
  workflow_next_step_dismissed: boolean;
  first_run_onboarding_dismissed: boolean;
  /** Comic pages whose first-run tour has been shown. */
  comic_tour_seen: string[];
}

export interface PersistedGlossaryEntry {
  src: string;
  dst: string;
  info: string;
  regex: boolean;
  case_sensitive: boolean;
  enabled: boolean;
  /** Carried over from import (e.g. glossary-extraction xlsx).
   * Optional so existing settings.json from older versions still
   * load — missing field treated as 0. */
  frequency?: number;
}

export interface PersistedTextPreserveRule {
  pattern: string;
  note: string;
  enabled: boolean;
}

export interface PersistedTranslationReplacementRule {
  src: string;
  dst: string;
  regex: boolean;
  case_sensitive: boolean;
  note: string;
  enabled: boolean;
}

export interface TranslationSettings {
  input_folder: string;
  output_folder: string;
  source_language: Language;
  target_language: Language;
  chinese_output_form: ChineseOutputForm;
  bilingual_enabled: boolean;
  bilingual_dedupe_identical: boolean;
  bilingual_subfolder_name: string;
  context_lines: number;
  low_confidence_max_retries: number;
  request_retry_attempts: number;
  auto_open_output_folder: boolean;
  timeout_seconds: number;
  translation_glossary: PersistedGlossaryEntry[];
  text_preserve_rules: PersistedTextPreserveRule[];
  pre_replacements: PersistedTranslationReplacementRule[];
  post_replacements: PersistedTranslationReplacementRule[];
}

export interface GlossarySettings {
  input_folder: string;
  output_folder: string;
  source_language: Language;
  target_language: Language;
  chinese_output_form: ChineseOutputForm;
  reference_examples_per_term: number;
  max_term_display_length: number;
  minimum_frequency: number;
  chunk_token_limit: number;
  merge_folder_glossary: boolean;
  keep_identical_src_dst: boolean;
  normalize_widths: boolean;
  auto_open_output_folder: boolean;
  novel_background: string;
  timeout_seconds: number;
  request_retry_attempts: number;
  review_after_extraction: boolean;
}

export interface GlossaryReviewSettings {
  input_folder: string;
  selected_xlsx_path: string;
  selected_reference_paths: string[];
  source_language: Language;
  target_language: Language;
  output_filename: string;
  novel_background: string;
  review_rounds: number;
  batch_size: number;
  retry_attempts: number;
  auto_open_output_folder: boolean;
  timeout_seconds: number;
}

export interface ReplacementSettings {
  input_folder: string;
  output_folder: string;
  allow_same_folder: boolean;
  output_naming_suffix: string;
  overwrite_existing: boolean;
  apply_to_epub_titles: boolean;
  stop_on_first_error: boolean;
}

export interface QuickPrompt {
  template_id?: string;
  use_default?: boolean;
  label?: string;
  text: string;
}

export interface AssistantSettings {
  quick_prompts: QuickPrompt[];
  default_identity: string | null;
  instructions: string;
}

export interface AllSettings {
  app: AppSettings;
  translation: TranslationSettings;
  glossary: GlossarySettings;
  glossary_review: GlossaryReviewSettings;
  replacement: ReplacementSettings;
  assistant: AssistantSettings;
}

export type ModuleSettings =
  | AppSettings
  | TranslationSettings
  | GlossarySettings
  | GlossaryReviewSettings
  | ReplacementSettings
  | AssistantSettings;

export interface DialogPathResult {
  path: string | null;
}

export interface TranslationStartResult {
  task_id: string;
  started_at: string;
}

export interface GlossaryFileResult extends DialogPathResult {
  format: "xlsx" | "json" | null;
}

export type ApiKeyStatus = "missing" | "present" | "from_env";

/** What a model is for: reading and writing, or painting pictures. */
export type ModelPurpose = "text" | "image";

export interface ModelProfile {
  id: string;
  display_name: string;
  provider_format: ProviderFormat;
  base_url: string;
  model_id: string;
  api_key_status: ApiKeyStatus;
  api_key_masked: string;
  thinking_level: ThinkingLevel;
  timeout_seconds: number;
  concurrency_limit: number;
  rpm_limit: number;
  tpm_limit: number;
  rotate_keys: boolean;
  max_output_tokens: number;
  thinking_budget_tokens: number;
  input_token_limit: number;
  context_window: number;
  top_p: number | null;
  temperature: number | null;
  presence_penalty: number | null;
  frequency_penalty: number | null;
  custom_headers: Array<[string, string]>;
  /** Opt-in: when true and ``thinking_level === "off"``, the runner
   * injects built-in thinking guidance without sending a wire-level
   * thinking field. */
  force_thinking_enable: boolean;
  purpose: ModelPurpose;
}

export type ModelProfileDraft = Omit<
  ModelProfile,
  "id" | "api_key_status" | "api_key_masked"
> & { api_keys?: string[] };

export interface ModelTestResult {
  request_id: string;
  ok: boolean;
  latency_ms: number;
  provider_response: {
    error_code?: string;
    model: string | null;
    status_code: number | null;
    detail: string;
    unsupported_parameters?: string[];
  };
}

export interface ModelListEntry {
  id: string;
  display_name?: string;
}

export interface ModelListResult {
  request_id: string;
  models: ModelListEntry[];
}

export interface PromptPresetSummary {
  id: string;
  name: string;
  kind: PromptKind;
  description: string;
  enabled: boolean;
  is_default: boolean;
  /** Seeded read-only preset shipped with the app. UI must show
   *  view-only and forbid edit / delete. */
  is_system: boolean;
  /** Full system prompt; the list row renders a truncated preview
   *  so users see what they will actually send to the model. */
  system_prompt: string;
}

export interface PromptPresetBody extends PromptPresetSummary {
  system_prompt: string;
}

export interface PromptPreviewContext {
  source_language: string;
  target_language: string;
  glossary?: string;
  context?: string;
  input?: string;
}

export interface PromptPreviewResult {
  prompt: string;
  /** Whether the rendered prompt actually included the reasoning addendum.
   * Differs from the requested ``thinking`` flag when the active model
   * profile has ``thinking_level=off`` and the bridge clamped it. */
  thinking: boolean;
  /** True when the requested ``thinking=true`` was overridden because
   * the active model has ``thinking_level=off``. UI should warn. */
  clamped: boolean;
  /** The active model profile's thinking_level for the preset's kind,
   * or null when no model is selected / the saved profile is gone. */
  active_thinking_level: "off" | "low" | "medium" | "high" | null;
}

export interface WorkflowPreset {
  id: string;
  name: string;
  kind: WorkflowPresetKind;
  model_profile_id: string;
  prompt_preset_id: string;
  source_language: Language;
  target_language: Language;
  enabled: boolean;
  advanced: boolean;
  routes: PresetRoute[];
  fallback_route: PresetRoute | null;
  group_concurrency: number;
  retry_failed: boolean;
  review: PresetReview | null;
}

export interface PresetReview {
  enabled: boolean;
  model_profile_id: string;
  prompt_preset_id: string;
}

export interface PresetRoute {
  model_profile_id: string;
  prompt_preset_id: string;
  rpm_limit: number | null;
}

export type WorkflowPresetDraft = Omit<WorkflowPreset, "id" | "kind"> & {
  id?: string;
};

export interface WorkflowPresetListResult {
  presets: WorkflowPreset[];
  matched_id: string | null;
}

export type TaskKind =
  | "translation"
  | "glossary"
  | "glossary_review"
  | "replacement"
  | "epub_compress"
  | "epub_merge"
  | "epub_convert"
  | "txt_to_epub";

/** Inline-credential payload used by the Add API Profile modal to
 *  test_connection / fetch_model_list before persisting the profile.
 *  Architecture § 3.4 G.2 — keys travel localhost only and are not
 *  written to disk. */
export interface InlineProbeCredentials {
  provider_format: ProviderFormat;
  base_url: string;
  api_key: string;
  /** Required for testConnectionInline (LLM call needs a model id);
   *  optional for fetchModelListInline (only base_url + key matter). */
  model_id?: string;
  custom_headers?: Array<[string, string]>;
  thinking_level?: ThinkingLevel;
  thinking_budget_tokens?: number;
  max_output_tokens?: number;
  temperature?: number | null;
  top_p?: number | null;
  presence_penalty?: number | null;
  frequency_penalty?: number | null;
  timeout_seconds?: number;
}

export interface ProviderTemplateFieldHint {
  description_key: string;
  recommended_value: string;
  source_url: string | null;
}

export interface ProviderTemplateRecommendedDefaults {
  timeout_seconds: number;
  concurrency_limit: number;
  rpm_limit: number;
  tpm_limit: number;
  max_output_tokens: number;
  temperature: number;
  top_p: number;
  thinking_level: "off" | "low" | "medium" | "high";
}

export interface ProviderTemplate {
  id: string;
  display_name: string;
  provider_format: ProviderFormat;
  default_base_url: string;
  hint_models: string[];
  purpose: ModelPurpose;
  supports_fetch_model_list: boolean;
  recommended_defaults: ProviderTemplateRecommendedDefaults;
  field_hints: Record<string, ProviderTemplateFieldHint>;
}

export interface ProbeContinuable {
  continuable: boolean;
  task_id: string | null;
  status: TaskStatus | null;
  pending: number;
  failed: number;
}

export interface TaskHeader {
  id: string;
  kind: TaskKind;
  status: TaskStatus;
  created_at: string;
  updated_at: string;
}

export interface TaskProgress {
  total: number;
  pending: number;
  running: number;
  completed: number;
  failed: number;
  skipped: number;
  elapsed_seconds: number;
  rate_per_second: number;
  longest_running_seconds: number;
}

export interface TaskUsage {
  input_tokens: number;
  output_tokens: number;
  cached_input_tokens: number;
  total_tokens: number;
}

export type SubtaskStatusValue =
  | "pending"
  | "running"
  | "completed"
  | "failed"
  | "skipped";

export interface SubtaskMini {
  id: string;
  status: SubtaskStatusValue;
  attempts?: number;
  started_at?: string;
  /** Populated only for ``failed`` subtasks; the chunk-grid tooltip
   * surfaces this so users can hover a red square and see the LLM /
   * decoder error instead of guessing why it failed. */
  last_error?: string;
  route_profile_id?: string;
}

export interface TaskLowConfidenceSummary {
  total: number;
  source_residue: number;
}

export interface GlossaryReviewRoundProgress {
  total_rounds: number;
  current_round: number;
  completed_rounds: number;
  current_total_batches: number;
  current_completed_batches: number;
}

export interface ReplacementRuleProgress {
  file_index: number;
  file_total: number;
  rule_position: number;
  rule_total: number;
  src: string;
  dst: string;
}

export interface TaskSnapshot {
  header: TaskHeader;
  progress: TaskProgress;
  usage: TaskUsage;
  low_confidence?: TaskLowConfidenceSummary;
  round_progress?: GlossaryReviewRoundProgress | null;
  rule_progress?: ReplacementRuleProgress | null;
  subtasks: SubtaskMini[];
  active_model_id: string | null;
  active_prompt_id: string | null;
  metadata: Record<string, unknown>;
}

export interface TaskFailure {
  subtask_id: string;
  source_file: string;
  message: string;
  message_key?: string;
  attempts: number;
  last_error_code: string;
  last_error_at: string;
}

export interface TaskLogLine {
  timestamp: string;
  level: "info" | "warn" | "error";
  message: string;
  context?: Record<string, unknown>;
}

export type RequestLogStatus = "running" | "completed" | "failed" | "cancelled";

export type RequestLogPhase =
  | "sent"
  | "headers_received"
  | "first_token"
  | "streaming"
  | "validation"
  | "completed"
  | "failed"
  | "cancelled";

export type RequestLogStatusFilter = RequestLogStatus | "all";

export interface RequestLogQuery {
  limit?: number;
  offset?: number;
  status?: RequestLogStatusFilter;
}

export interface RequestLogResult {
  events: RequestLogEvent[];
  total: number;
  truncated?: boolean;
}

export type RequestLogSegmentCacheStatus = "matched" | "different" | "missing";

export interface RequestLogSegmentRef {
  request_index: string;
  segment_id: string;
  cache_status: RequestLogSegmentCacheStatus;
}

export interface RequestLogEvent {
  schema_version: number;
  request_id: string;
  timestamp: string;
  task_id: string;
  subtask_id: string;
  subtask_attempt: number;
  status: RequestLogStatus;
  label?: string;
  model_profile_id?: string;
  model_id?: string;
  provider_format?: ProviderFormat;
  provider_attempt?: number;
  prompt_chars?: number;
  timeout_seconds?: number;
  phase?: RequestLogPhase;
  last_activity_at?: string;
  http_status?: number;
  duration_seconds?: number;
  response_chars?: number;
  input_tokens?: number;
  output_tokens?: number;
  cached_input_tokens?: number;
  total_tokens?: number;
  usage_estimated?: boolean;
  partial_response_text?: string;
  response_text?: string;
  error?: string;
  segment_refs?: RequestLogSegmentRef[];
}

export interface TaskOutcome {
  status: "completed" | "stopped" | "failed";
  artifacts_path: string;
  statistics_path: string | null;
}

export interface TranslationArtifacts {
  kind: "translation";
  output_folder: string;
  bilingual_folder: string | null;
  translated_files: string[];
  bilingual_files: string[];
  statistics_json_path: string | null;
  statistics_text_path: string | null;
  glossary_report_path?: string | null;
  glossary_report_json_path?: string | null;
  processed_files?: string[];
  completed_segments?: number;
  total_segments?: number;
}

export interface GlossaryArtifacts {
  kind: "glossary";
  output_folder: string;
  per_novel_artifacts: Array<{
    novel_name: string;
    xlsx_path: string;
    json_path: string;
    references_path: string;
  }>;
  combined_artifact: {
    novel_name: string;
    xlsx_path: string;
    json_path: string;
    references_path: string;
  } | null;
  statistics_json_path: string | null;
  decode_issue_path: string | null;
}

export interface GlossaryReviewArtifacts {
  kind: "glossary_review";
  output_folder: string;
  output_path: string | null;
  report_path: string | null;
  changed_count: number;
}

export interface GlossaryReviewInputCandidates {
  input_folder: string;
  xlsx_candidates: Array<{ path: string; name: string }>;
  reference_candidates: Array<{ path: string; name: string }>;
}

export interface GlossaryReviewReportRow {
  round: number;
  action:
    | "modify"
    | "delete"
    | "category"
    | "modify_category"
    | "name_consistency";
  row_index: number;
  src: string;
  original_dst: string;
  suggested_dst: string;
  original_info: string;
  suggested_info: string;
  reason: string;
  context_excerpt: string;
}

export interface GlossaryReviewReport {
  task_id: string;
  generated_at: string;
  input_xlsx: string;
  output_path: string;
  changed_count: number;
  rows: GlossaryReviewReportRow[];
}

export interface GlossaryReviewFinalRow {
  row_index: number;
  src: string;
  dst: string;
  info: string;
  frequency: number;
}

export interface GlossaryReviewFinalSheet {
  task_id: string;
  path: string;
  rows: GlossaryReviewFinalRow[];
}

export interface ReplacementArtifacts {
  kind: "replacement";
  output_folder: string;
  output_files: string[];
  statistics_json_path: string | null;
  /** Path to the per-rule occurrence report JSON, when the task
   * generated one. Read via ``replacementBridge.readReplacementReport``. */
  replacement_report_path?: string | null;
  total_replacements: number;
}

export interface EpubCompressOptions {
  suffix: string;
  replace_original: boolean;
  preserve_first_cover: boolean;
  font_mode: "deduplicate" | "remove" | string;
  quality: number;
  max_size: number;
  recursive: boolean;
}

export interface EpubCompressAction {
  id: string;
  source_path: string;
  output_path: string;
  selected: boolean;
  structure_check?: EpubStructureCheck | null;
}

export interface EpubCompressPlan {
  input_path: string;
  mode: "file" | "folder" | string;
  actions: EpubCompressAction[];
  totals: { epub_files: number };
}

export interface EpubCompressArtifacts {
  kind: "epub_compress";
  output_folder: string;
  report_path: string | null;
  output_files: string[];
  compressed_count: number;
  failed_count: number;
}

export interface EpubCompressReportResult {
  action_id: string;
  source_path: string;
  output_path: string;
  status: "compressed" | "failed" | string;
  original_size_bytes: number;
  output_size_bytes: number;
  saved_bytes: number;
  saved_percent: number;
  fonts_removed: number;
  images_compressed: number;
  images_skipped: number;
  entries_written: number;
  error: string;
  outcome: "success" | "success_with_warnings" | "failed" | string;
  structure_check?: EpubStructureCheck | null;
  structure_comparison?: EpubStructureComparison | null;
}

export interface EpubCompressReport {
  task_id: string;
  generated_at: string;
  input_path: string;
  mode: string;
  outcome: "success" | "success_with_warnings" | "failed" | string;
  totals: {
    actions: number;
    compressed: number;
    failed: number;
    warnings: number;
    original_size_bytes: number;
    output_size_bytes: number;
    fonts_removed: number;
    images_compressed: number;
    images_skipped: number;
  };
  results: EpubCompressReportResult[];
}

export interface EpubMergeOptions {
  output_path: string;
  output_format: "epub" | "txt";
  quality: number;
  max_size: number;
  keep_original_images: boolean;
  smart_cover: boolean;
  recursive: boolean;
}

export interface EpubMergeAction {
  id: string;
  source_path: string;
  order: number;
  title_hint: string;
  size_bytes: number;
  selected: boolean;
  structure_check?: EpubStructureCheck | null;
}

export interface EpubMergePlan {
  input_dir: string;
  output_path: string;
  title: string;
  actions: EpubMergeAction[];
  totals: { epub_files: number; txt_files?: number };
}

export interface EpubMergeArtifacts {
  kind: "epub_merge";
  output_folder: string;
  report_path: string | null;
  output_files: string[];
  merged_count: number;
  failed_count: number;
}

export interface EpubMergeReportResult {
  action_id: string;
  input_dir: string;
  output_path: string;
  status: "merged" | "failed" | string;
  merged_files: number;
  skipped_files: number;
  chapters_written: number;
  resources_written: number;
  fonts_removed: number;
  images_written: number;
  images_deduplicated: number;
  images_compressed: number;
  output_size_bytes: number;
  processed_files: Array<{
    source_path: string;
    title: string;
    status: string;
    chapters: number;
    resources: number;
    fonts_removed: number;
    warnings: string[];
  }>;
  error: string;
  structure_check?: EpubStructureCheck | null;
  outcome: "success" | "success_with_warnings" | "failed" | string;
}

export interface EpubMergeReport {
  task_id: string;
  generated_at: string;
  input_dir: string;
  outcome: "success" | "success_with_warnings" | "failed" | string;
  totals: {
    actions: number;
    merged: number;
    failed: number;
    merged_files: number;
    skipped_files: number;
    chapters_written: number;
    resources_written: number;
    fonts_removed: number;
    images_written: number;
    images_deduplicated: number;
    images_compressed: number;
  };
  result: EpubMergeReportResult;
  results: EpubMergeReportResult[];
}

export interface EpubConvertOptions {
  output_dir: string;
  recursive: boolean;
}

export interface EpubConvertAction {
  id: string;
  source_path: string;
  output_path: string;
  selected: boolean;
}

export interface EpubConvertPlan {
  input_path: string;
  mode: "file" | "folder" | string;
  output_dir: string;
  actions: EpubConvertAction[];
  totals: { epub_files: number };
}

export interface EpubConvertArtifacts {
  kind: "epub_convert";
  output_folder: string;
  report_path: string | null;
  output_files: string[];
  converted_count: number;
  failed_count: number;
}

export interface EpubConvertReportResult {
  action_id: string;
  source_path: string;
  output_path: string;
  status: "converted" | "failed" | string;
  segments_written: number;
  characters_written: number;
  spine_documents: number;
  error: string;
}

export interface EpubConvertReport {
  task_id: string;
  generated_at: string;
  input_path: string;
  mode: string;
  totals: {
    actions: number;
    converted: number;
    failed: number;
    segments_written: number;
    characters_written: number;
    spine_documents: number;
  };
  results: EpubConvertReportResult[];
}

export interface TxtToEpubRule {
  level: number;
  pattern: string;
  useFullLine?: boolean;
}

export interface TxtToEpubPreset {
  id: string;
  label: string;
  description: string;
  rules: TxtToEpubRule[];
}

export interface TxtToEpubStyle {
  id: string;
  group: "basic" | "enhanced" | string;
  groupLabel: string;
  label: string;
  description: string;
  css: string;
  compatibility: "broad" | "enhanced" | string;
}

export interface EpubStructureCheck {
  status: "ok" | "warning" | "failed" | string;
  warnings: string[];
  missing_entries: string[];
  counts: Record<string, number>;
  opf_path?: string;
  error?: string;
}

export interface EpubStructureComparison {
  status: "ok" | "warning" | "failed" | string;
  warnings: string[];
  before_counts: Record<string, number>;
  after_counts: Record<string, number>;
}

export interface TxtToEpubTocEntry {
  id: string;
  level: number;
  title: string;
  startLine: number;
  endLine: number;
  enabled: boolean;
  sourcePreview: string;
  confidence?: number;
}

export interface TxtToEpubScanResult {
  input_path: string;
  title: string;
  line_count: number;
  character_count: number;
  entries: TxtToEpubTocEntry[];
}

export interface TxtToEpubOptions {
  source_path: string;
  output_dir: string;
  title: string;
  output_filename: string;
  author: string;
  language: string;
  cover_path: string;
  style_id: string;
  custom_css: string;
  overwrite: boolean;
  toc_entries: TxtToEpubTocEntry[];
}

export interface TxtToEpubAction {
  id: string;
  source_path: string;
  output_path: string;
  options: TxtToEpubOptions;
  selected: boolean;
}

export interface TxtToEpubPlan {
  input_path: string;
  output_path: string;
  output_exists: boolean;
  actions: TxtToEpubAction[];
  totals: { txt_files: number };
}

export interface TxtToEpubArtifacts {
  kind: "txt_to_epub";
  output_folder: string;
  report_path: string | null;
  output_files: string[];
  converted_count: number;
  failed_count: number;
}

export interface TxtToEpubReportResult {
  action_id: string;
  source_path: string;
  output_path: string;
  status: "converted" | "failed" | string;
  chapters_written: number;
  toc_entries: number;
  characters_written: number;
  error: string;
}

export interface TxtToEpubReport {
  task_id: string;
  generated_at: string;
  input_path: string;
  totals: {
    actions: number;
    converted: number;
    failed: number;
    chapters_written: number;
    toc_entries: number;
    characters_written: number;
  };
  results: TxtToEpubReportResult[];
}

export interface EpubMetadataInfo {
  input_path: string;
  package_path: string;
  title: string;
  authors: string[];
  description: string;
  cover_href: string;
  cover_archive_path: string;
  has_cover: boolean;
  cover_preview_data_url: string;
  structure_check: EpubStructureCheck;
}

export interface EpubMetadataApplyResult {
  input_path: string;
  output_path: string;
  title: string;
  authors: string[];
  description: string;
  cover_updated: boolean;
  metadata_updated: boolean;
  compressed: boolean;
  outcome: "success" | "success_with_warnings" | "failed" | string;
  structure_check: EpubStructureCheck;
  structure_comparison: EpubStructureComparison;
}

export interface EpubRepairPreview {
  input_path: string;
  output_path: string;
  documents_scanned: number;
  documents_to_repair: number;
  html_files_scanned: number;
  html_files_to_repair: number;
  xml_files_scanned: number;
  xml_files_to_repair: number;
  void_containers_to_repair: number;
  document_wrappers_to_add: number;
  would_change: boolean;
  structure_check: EpubStructureCheck;
}

export interface EpubRepairResult {
  input_path: string;
  output_path: string;
  documents_scanned: number;
  documents_repaired: number;
  html_files_scanned: number;
  html_files_repaired: number;
  xml_files_scanned: number;
  xml_files_repaired: number;
  void_containers_repaired: number;
  document_wrappers_added: number;
  outcome: "success" | "success_with_warnings" | "failed" | string;
  structure_check?: EpubStructureCheck | null;
  structure_comparison?: EpubStructureComparison | null;
}

export interface ReplacementReportOccurrence {
  file_path: string;
  char_offset: number;
  before_context: string;
  match_text: string;
  after_context: string;
  replacement_text: string;
}

export interface ReplacementReportRule {
  rule_index: number;
  src: string;
  dst: string;
  regex: boolean;
  case_sensitive: boolean;
  enabled: boolean;
  total_count: number;
  occurrences: ReplacementReportOccurrence[];
  occurrences_truncated: boolean;
}

export interface ReplacementReportFile {
  source_path: string;
  output_path: string;
  replacement_count: number;
}

export interface ReplacementReport {
  task_id: string;
  generated_at: string;
  totals: {
    rules_active: number;
    rules_with_matches: number;
    total_replacements: number;
    files_processed: number;
  };
  files: ReplacementReportFile[];
  rules: ReplacementReportRule[];
}

export interface ReplacementRule {
  src: string;
  dst: string;
  regex: boolean;
  case_sensitive: boolean;
  enabled: boolean;
}

export interface ReplacementRuleParseResult {
  rules: ReplacementRule[];
  parse_warnings: Array<{ line_number: number; message: string }>;
}

export interface ReplacementValidationIssue {
  rule_index: number;
  code: "regex_error" | "duplicate_src" | "empty_src" | "empty_dst";
  message: string;
}

export interface UpdateCheckResult {
  current_version: string;
  latest_version: string;
  is_newer_available: boolean;
  release_notes_markdown: string;
  release_url: string;
  published_at: string;
  asset: {
    name: string;
    download_url: string;
    size_bytes: number;
    platform: Platform;
  } | null;
}

export type TaskEvent =
  | { kind: "snapshot"; task_id: string; snapshot: TaskSnapshot }
  | { kind: "log"; task_id: string; line: TaskLogLine }
  | { kind: "completed"; task_id: string; outcome: TaskOutcome }
  | { kind: "failed"; task_id: string; error: BridgeErrorPayload };

export interface BridgeErrorPayload {
  code: string;
  message: string;
  message_key?: string;
  details?: Record<string, unknown>;
  retryable: boolean;
}
