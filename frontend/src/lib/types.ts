export type EngineType = "langgraph" | "react";

export interface StepEvent {
  kind: "status" | "specialist_status" | "tool_call" | "tool_result";
  name?: string;
  content: unknown;
  duration_ms?: number | null;
}

export interface CitationItem {
  chunk_id: string;
  title: string;
  section?: string;
  url: string;
  university?: string;
  lang?: string;
  crawled_at?: string;
  score: number;
  text: string;
}

export interface NodeSpanItem {
  name: string;
  kind: "router" | "supervisor" | "specialist" | "gate" | "synthesizer" | "verifier" | string;
  start_ms: number;
  duration_ms: number;
  status: "ok" | "degraded" | "error" | "skipped" | string;
  tokens?: number;
  detail?: string;
}

export interface ToolSpanItem {
  name: string;
  args: Record<string, unknown>;
  duration_ms: number;
  is_error?: boolean;
  result_preview?: string;
  specialist?: string;
}

export interface GroundingStatusInfo {
  status: "verified" | "partial" | "abstained" | "direct" | string;
  cited_indices?: number[];
  invalid_citations?: number[];
  citations_available?: number;
  note?: string;
}

export interface TurnTrace {
  trace_id?: string;
  timestamp?: string;
  question: string;
  answer?: string;
  model: string;
  latency_ms: number;
  ttft_ms?: number | null;
  num_llm_calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  grounding_status?: string;
  engine: string;
  tool_names?: string[];
  node_spans?: NodeSpanItem[];
  tool_spans?: ToolSpanItem[];
  meta?: {
    route?: string;
    specialists?: string[];
    degraded_specialists?: string[];
    crag_rewrites?: number;
    crag_top_score?: number;
    low_confidence?: boolean;
    grounding_note?: string;
  };
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  thinking?: string;
  steps?: StepEvent[];
  citations?: CitationItem[];
  grounding_status?: string;
  grounding_note?: string;
  trace_id?: string;
  trace?: TurnTrace | null;
  isError?: boolean;
}

export type ApplicationStage =
  | "interested"
  | "preparing"
  | "docs_ready"
  | "ready_for_submit"
  | "submitted"
  | "under_review"
  | "action_required"
  | "admitted"
  | "rejected";

export interface ShortlistBoardItem {
  program_id: string;
  university?: string;
  name?: string;
  label?: string;
  tier: "reach" | "match" | "safe" | "undecided";
  status: ApplicationStage;
  notes?: string;
  url?: string;
}

export interface ThreadSummaryItem {
  thread_id: string;
  title: string;
  rolling_summary?: string;
  message_count?: number;
  created_at: string;
  updated_at: string;
}

export interface UserProfile {
  given_name?: string;
  family_name?: string;
  citizenship?: string;
  bachelor_background?: string;
  major?: string;
  gpa_score?: string;
  gpa_scale?: string;
  language_score?: string;
  gre_status?: string;
  aps_status?: string;
  target_intake?: string;
  budget_note?: string;
  core_courses_ects?: string;
  research_experience?: string;
  [key: string]: unknown;
}

export interface BYOKConfig {
  preset_id?: string;
  llm_api_key?: string;
  llm_base_url?: string;
  llm_model?: string;
  fast_llm_model?: string;
  rag_provider?: "auto" | "api" | "local" | "bm25";
  rag_api_key?: string;
  rag_base_url?: string;
  embed_model?: string;
  rerank_model?: string;
}

export interface ProviderPreset {
  id: string;
  name: string;
  llm_base_url: string;
  llm_model: string;
  fast_llm_model?: string;
  rag_base_url: string;
  embed_model: string;
  rerank_model: string;
  supports_rag_api: boolean;
}

export interface ProgramItem {
  id: string;
  university: string;
  name: string;
  city: string;
  state: string;
  field: string;
  degree: string;
  ects: number | null;
  duration_semesters: number | null;
  teaching_language: string[];
  intakes: string[];
  deadline_ws: string | null;
  deadline_ss: string | null;
  deadlines: Record<string, string>;
  deadline_note: string;
  portal: string;
  tuition_non_eu_eur: number | null;
  semester_fee_note: string;
  ielts_min: number | null;
  toefl_min: number | null;
  language_requirement: string;
  gre_policy: string;
  gre_requirement: string;
  aps_required: boolean;
  notes: string;
  url: string;
  source_type: "curated_official" | "llm_extracted" | "daad_catalog";
  verified_at: string;
}

export interface ProgramStats {
  total_programs: number;
  distinct_universities: number;
  tuition_free_programs: number;
  cs_ai_ds_programs: number;
  by_source: Record<string, number>;
}

export interface HealthInfo {
  status: string;
  version?: string;
  server_has_default_key: boolean;
  default_llm_model: string;
  rag_active_mode: string;
  chunks_count: number;
  vectors_ready: boolean;
  total_programs: number;
  distinct_universities: number;
}

export interface CorePillarOption {
  id: string;
  label: string;
  critical: boolean;
}

export interface SubjectCategory {
  id: string;
  key: string;
  label: string;
  query: string;
  core_pillars?: CorePillarOption[];
}

export interface UpcomingIntakeOption {
  id: string;
  label: string;
  semester_start: string;
  typical_deadline: string;
  weeks_to_deadline: number;
  recommended: boolean;
}

export interface IntakeFeasibilityInfo {
  intake: string;
  typical_deadline: string;
  weeks_left: number;
  needed_weeks: number;
  is_inverted: boolean;
  reasons: string[];
  suggested_intake: string;
}

export type GradeScaleMode =
  | "percentage"
  | "uk_honours"
  | "gpa4"
  | "gpa43"
  | "gpa5"
  | "german_native"
  | "custom";

export type LangTestType =
  | "ielts"
  | "toefl"
  | "waived_native_degree"
  | "preparing"
  | "german_c1";

export interface WizardAnswers {
  citizenship: "non_eu" | "eu_de";
  bachelor_region: "cn_mainland" | "joint_program" | "hk_mo_tw" | "overseas" | "germany" | "skipped";
  joint_mode: "" | "cdhaw_group" | "2plus2_overseas" | "3plus1_cn" | "skipped";
  aps_status: "" | "passed" | "in_progress" | "not_started" | "skipped";
  subject_ids: string[];
  custom_subject: string;
  degree_fit: "same" | "related" | "cross";
  completed_pillars: string[];
  grade_scale_mode: GradeScaleMode;
  grade_score: number | null;
  grade_max: number;
  grade_min_pass: number;
  teaching_lang: "English" | "German" | "any" | "skipped";
  lang_test_type: LangTestType;
  ielts_score: number | null;
  toefl_score: number | null;
  strict_lang_filter: boolean;
  lang_status: "" | "ready" | "preparing" | "waived" | "skipped";
  gre_willing: "yes" | "no" | "skipped";
  intake: string;
  max_tuition_eur: number | null;
  target_extra: string;
}

export interface MatchedProgramCard extends ProgramItem {
  tier_key: "reach" | "match" | "safe";
  tier_label: string;
  fit_score: number;
  match_warnings: string[];
}

export interface RiskItem {
  level: "high" | "medium" | "info";
  title: string;
  detail: string;
  url?: string;
}

export interface WizardDiagnosis {
  total_matched: number;
  relaxed_used: boolean;
  german_grade: {
    german_grade: number;
    label: string;
    formula: string;
    note: string;
  } | null;
  intake_feasibility?: IntakeFeasibilityInfo;
  blocked_account: {
    months: number;
    monthly_eur: number;
    total_eur: number;
    as_of: string;
  };
  matched_programs: MatchedProgramCard[];
  risks: RiskItem[];
  timeline: {
    intake: string;
    semester_start: string;
    milestones: { date: string; task: string; why: string; status: string }[];
    disclaimer: string;
  };
  synced_profile: UserProfile;
}

// ---------------------------------------------------------------- DeStudy v3 Milestone 1 Types
export type PortalType = "uni-assist" | "hisinone" | "university_portal" | "imap_email";
export type AdapterId = "uni-assist" | "hisinone" | "generic_llm";

export interface DocumentTypeOption {
  id: string;
  label: string;
  default_scope: "common" | "program_specific";
}

export interface DocumentItem {
  doc_id: string;
  workspace_id: string;
  doc_type: string;
  label: string;
  version_tag: string;
  target_program_id: string;
  original_filename: string;
  stored_relpath: string;
  mime_type: string;
  size_bytes: number;
  sha256: string;
  created_at: string;
  updated_at: string;
}

export interface DetectedPortalInfo {
  adapter_id: AdapterId;
  portal_type: PortalType;
  portal_key: string;
  display_name: string;
  portal_url: string;
  portal_label: string;
  fallback_notice?: string;
}

export interface ChecklistBoundDocSummary {
  doc_id: string;
  label: string;
  doc_type: string;
  version_tag: string;
  original_filename: string;
  size_bytes: number;
  sha256: string;
}

export type ChecklistVerifyStatus =
  | "missing"
  | "bound_valid"
  | "invalid_format"
  | "oversize"
  | "waived";

export interface ChecklistItem {
  item_id: string;
  workspace_id: string;
  program_id: string;
  req_key: string;
  doc_type: string;
  scope: "common" | "program_specific";
  category: string;
  title: string;
  requirement_note: string;
  required: boolean;
  allowed_formats: string;
  max_size_mb: number;
  bound_doc_id: string | null;
  bound_doc: ChecklistBoundDocSummary | null;
  verify_status: ChecklistVerifyStatus;
  verify_note: string;
  sort_order: number;
  updated_at: string;
}

export interface ChecklistReadiness {
  ready: boolean;
  required_total: number;
  verified_required: number;
  missing_required: { item_id: string; req_key: string; title: string }[];
  invalid_or_oversize: {
    item_id: string;
    req_key: string;
    title: string;
    verify_status: string;
    verify_note: string;
  }[];
  blocking_reason: string;
}

export interface ProgramChecklistResponse {
  workspace_id: string;
  program_id: string;
  program_title: string;
  detected_portal: DetectedPortalInfo;
  items: ChecklistItem[];
  readiness: ChecklistReadiness;
}

export interface VaultStatusInfo {
  active_backend: "keyring" | "aes256gcm_file";
  mode: string;
  keyring_available: boolean;
  encryption: string;
}

export interface CredentialMetaItem {
  credential_id: string;
  workspace_id: string;
  portal_type: PortalType;
  portal_key: string;
  display_name: string;
  portal_url: string;
  login_account: string;
  vault_backend: "keyring" | "aes256gcm_file";
  created_at: string;
  updated_at: string;
}

export interface CredentialPromptContext {
  portal_type: PortalType;
  portal_key: string;
  display_name: string;
  portal_url?: string;
  default_account?: string;
  resume_run_id?: string;
  auto_launch_resumed?: boolean;
  program_title?: string;
}

export interface AutomationPreflightResponse {
  workspace_id: string;
  program_id: string;
  program_title: string;
  detected_portal: DetectedPortalInfo;
  checklist_readiness: ChecklistReadiness;
  credential_ready: boolean;
  credential_id: string | null;
  credential_account: string | null;
  adapter_enabled?: boolean;
  milestone_note?: string;
  portal_busy_run_id?: string | null;
  requires_byok_for_fallback?: boolean;
  profile_legal_name_ready?: boolean;
  ready_to_start: boolean;
  safety_gate: string;
}

export interface PreSubmitReviewReportData {
  run_id?: string;
  program_id?: string;
  adapter_id?: AdapterId;
  portal_url?: string;
  filled_fields?: Record<string, unknown>;
  uploaded_files?: {
    req_key: string;
    doc_id: string;
    filename: string;
    sha256?: string;
    size_bytes?: number;
  }[];
  screenshot_path?: string;
  warnings?: string[];
  agent_metrics?: {
    mode?: string;
    steps_used?: number;
    max_steps?: number;
    prompt_tokens?: number;
    completion_tokens?: number;
    total_tokens?: number;
    max_tokens?: number;
    intercepted_submit_attempts?: number;
  };
  safety_notice?: string;
}

export interface AutomationRunItem {
  run_id: string;
  workspace_id: string;
  program_id: string;
  run_kind: "apply" | "status_check";
  adapter_id: AdapterId;
  status:
    | "queued"
    | "running"
    | "paused"
    | "ready_for_user_submit"
    | "user_submitted"
    | "completed"
    | "failed"
    | "cancelled";
  suspend_reason:
    | ""
    | "need_credential"
    | "need_profile_name"
    | "need_captcha"
    | "need_payment"
    | "ready_for_user_submit";
  current_step: string;
  credential_id: string;
  filled_fields: Record<string, unknown>;
  uploaded_files: { req_key: string; doc_id: string; filename: string; sha256?: string }[];
  screenshot_path: string;
  review_report: PreSubmitReviewReportData;
  error_message: string;
  created_at: string;
  updated_at: string;
}

export interface StatusEventItem {
  event_id: string;
  workspace_id: string;
  program_id: string;
  stage: ApplicationStage;
  source_channel: "manual" | "automation_gate" | "portal_poll" | "imap_email";
  summary: string;
  raw_excerpt: string;
  dedup_hash: string;
  detected_at: string;
}

export interface StatusTrackerAlertItem {
  program_id: string;
  program_title: string;
  stage: ApplicationStage;
  summary: string;
  source_channel: StatusEventItem["source_channel"];
  detected_at: string;
}

export interface StatusTrackerStateInfo {
  workspace_id: string;
  enabled: boolean;
  interval_hours: number;
  portal_polling_enabled: boolean;
  imap_polling_enabled: boolean;
  imap_last_uid: number;
  last_poll_at: string;
  next_due_at: string;
  is_overdue: boolean;
  last_poll_result: Record<string, unknown>;
  updated_at: string;
}

export interface StatusTrackerOverviewResponse {
  workspace_id: string;
  state: StatusTrackerStateInfo;
  imap_configured: boolean;
  imap_account: string;
  imap_server: string;
  tracked_programs_count: number;
  alerts: StatusTrackerAlertItem[];
  latest_events_by_program: Record<string, StatusEventItem>;
}

export interface StatusPollResultResponse {
  ok: boolean;
  workspace_id: string;
  polled_at: string;
  trigger: string;
  checked_programs: string[];
  new_events: StatusEventItem[];
  skipped_busy_portals: string[];
  captcha_skipped_portals: string[];
  imap: {
    configured: boolean;
    account?: string;
    scanned_messages: number;
  };
  errors: string[];
  board: ShortlistBoardItem[];
  overview: StatusTrackerOverviewResponse;
}
