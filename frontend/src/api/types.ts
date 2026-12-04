export type UserRole = 'member' | 'superadmin';

export interface AuthUser {
  user_id: string;
  username: string;
  role: UserRole;
}

export type MaterialCategory =
  | 'business_license'
  | 'qualification_certificate'
  | 'personnel_social_security'
  | 'performance_contract'
  | 'financial_audit'
  | 'technical_reference'
  | 'other';

export type MaterialStatus = 'active' | 'inactive' | 'pending_review';

export interface CompanyProfile {
  revision: number;
  fields: Record<string, string>;
  sources?: Record<string, string>;
}

export interface MaterialSelection {
  pages: number[];
  package_parts: string[];
  crop_box_normalized: [number, number, number, number] | null;
  rotate_clockwise: 0 | 90 | 180 | 270;
}

export type StructuredFactValue = string | number | boolean | string[];

export interface MaterialSummary {
  material_id: string;
  version: number;
  name: string;
  category: MaterialCategory;
  tags: string[];
  status: MaterialStatus;
  valid_from: string | null;
  valid_through: string | null;
  group_key: string | null;
  group_title: string | null;
  structured_facts: Record<string, StructuredFactValue>;
  filename: string;
  format: string;
  selection: MaterialSelection | null;
  created_at: string;
  sha256: string;
  size_bytes: number;
  media_type: string;
  ingest_status: string | null;
  ingest_id: string | null;
  ingest_error_code: string | null;
  verification_status: string;
}

export interface LibraryExpiringItem {
  material_id: string;
  name: string;
  category: MaterialCategory;
  group_title: string | null;
  valid_through: string;
  days_remaining: number;
}

export interface LibraryReadinessCheck {
  key: string;
  label: string;
  status: 'ok' | 'warn' | 'missing' | 'info';
  summary: string;
}

export interface LibraryHealth {
  profile: {
    revision: number;
    filled_count: number;
    total_count: number;
    missing_core_keys: string[];
  };
  counts: {
    total: number;
    active: number;
    pending_review: number;
    inactive: number;
    groups: number;
    expired_active: number;
    expiring_30d_active: number;
  };
  category_counts: Record<
    string,
    { active: number; pending_review: number; inactive: number; groups: number }
  >;
  expiring_items: LibraryExpiringItem[];
  readiness_checks: LibraryReadinessCheck[];
}

export interface CompanyArchiveSummary {
  schema_version: string;
  total_groups: number;
  by_category: Record<string, number>;
  by_verification_status: Record<string, number>;
  performances: {
    total: number;
    with_contract_stamp: number;
    with_invoice: number;
  };
  personnel: {
    total: number;
    // Existing API key counts material presence from evidence roles. Dates have no verification here.
    with_recent_social_security: number;
  };
  archive_scope_note: string;
}

export interface BatchMaterialStatusResponse {
  updated_count: number;
  materials: MaterialSummary[];
}

export interface MaterialIngestHistoryItem {
  ingest_id: string;
  material_version: number;
  reader_version: string;
  status: string;
  trace_id: string | null;
  reused_from_ingest_id: string | null;
  started_at: string | null;
  finished_at: string | null;
  error_code: string | null;
}

export interface MaterialDetail extends MaterialSummary {
  versions: MaterialSummary[];
  source_provenance?: Record<string, unknown>;
  ingest_trace_id?: string | null;
  ingest_history?: MaterialIngestHistoryItem[];
  candidate_fields?: Array<Record<string, unknown>>;
}

export interface ProjectSummary {
  project_id: string;
  owner_user_id: string;
  name: string;
  status: string;
  revision: number;
  created_at: string;
  updated_at: string;
  latest_run_id: string | null;
  latest_run_status: RunStatus | null;
  latest_run_pipeline: RunPipeline | null;
  latest_published_run_id: string | null;
  has_published_release: boolean;
}

export type InputPurpose = 'tender' | 'supplement';

export interface ProjectInputItem {
  project_id: string;
  input_id: string;
  version: number;
  purpose: InputPurpose;
  filename: string;
  format: string;
  created_at: string;
  sha256: string;
  size_bytes: number;
  media_type: string;
}

export interface TenderPageComposition {
  total_pages: number;
  native_text_pages: number;
  image_only_pages_count: number;
  cached_ocr_pages_count: number;
}

export interface TenderEmbeddedFile {
  sha256: string;
  filename: string;
  aliases: string[];
  size_bytes: number;
  format: string;
  selectable: boolean;
  downloadable: boolean;
  error_code?: string | null;
}

export interface TenderEmbeddedSelection {
  parent_input_id: string;
  sha256: string;
}

export type NodeKey = 'N0' | 'N1' | 'N2' | 'N3' | 'N4' | 'N5' | 'N6';
export type RunPipeline = 'automatic' | 'semi_finished_agent';
export type SemiFinishedBackend = 'offline' | 'deepseek';
export type RiskPriority = 'P0' | 'P1' | 'P2' | 'P3';

export type RunStatus =
  | 'queued'
  | 'running'
  | 'retry_wait'
  | 'paused_debug'
  | 'succeeded'
  | 'failed'
  | 'cancelled';

export interface RunNodeState {
  node_key: NodeKey;
  status: string;
  reused: boolean;
}

export interface NodeTimelineItem {
  node_key: NodeKey;
  status: string;
  started_at: string | null;
  ended_at: string | null;
  duration_ms: number | null;
  attempt_count: number;
  error_code: string | null;
  reused: boolean;
}

export interface DeliverableFile {
  artifact_id: string;
  role: 'bid_docx' | 'issues_docx' | 'review_appendix_docx' | string;
  media_type: string;
  sha256: string;
  size_bytes: number;
  filename: string;
  download_url: string;
}

export interface L1SummaryItem {
  title?: string;
  display_id?: string;
  display_ids?: string[];
  action_display_ids?: string[];
  contact?: string;
  next_steps?: string[];
  destinations?: string[];
  action?: string;
  risk_type?: string;
  status?: string;
  section_titles?: string[];
  locations?: string[];
  reason?: string;
}

export interface L1SummarySection {
  key: string;
  title: string;
  items: L1SummaryItem[];
}

export interface L1Summary {
  schema_version: string;
  sections: L1SummarySection[];
  high_risk_count: number;
  audit_scope_status: string;
  issue_ids: string[];
  files: DeliverableFile[];
}

export interface SemiFinishedProgressCounts {
  tender_pages_total: number;
  ocr_total: number;
  ocr_done: number;
  ocr_cache_hits: number;
  tender_pages_read: number;
  company_searches: number;
  bid_chapters: number;
  issues_chapters: number;
  draft_edits: number;
  guardrail_passes: number;
  guardrail_blocks: number;
  model_calls: number;
  tool_calls: number;
}

export interface SemiFinishedProgressEvent {
  time: string;
  stage: number;
  text: string;
}

export interface SemiFinishedProgress {
  stage: number;
  stage_name: string;
  detail: string;
  counts: SemiFinishedProgressCounts;
  recent_events: SemiFinishedProgressEvent[];
  updated_at?: string | null;
}

export interface PriorityDetailField {
  label: string;
  value: string;
}

export interface PriorityDetailItem {
  id: string;
  code: string;
  title: string;
  subgroup: string;
  fields: PriorityDetailField[];
}

export interface PriorityDetailSection {
  title: string;
  notes: string[];
  items: PriorityDetailItem[];
}

export interface PriorityDetails {
  intro: string[];
  counts: Record<RiskPriority, number>;
  sections: Record<RiskPriority, PriorityDetailSection>;
}

export interface SemiFinishedSummary {
  guardrail_status: 'passed' | 'blocked' | 'pending';
  elapsed_seconds: number | null;
  estimated_cost_usd: number | string | null;
  priority_counts: Record<RiskPriority, number> | null;
  priority_details?: PriorityDetails | null;
  files: DeliverableFile[];
}

export interface RunSummary {
  project_id: string;
  run_id: string;
  job_id: string;
  parent_run_id: string | null;
  fork_from_node: NodeKey | null;
  status: RunStatus;
  revision: number;
  cursor: number;
  pause_after: NodeKey | null;
  cancel_requested_at: string | null;
  error_code: string | null;
  created_at: string;
  updated_at: string;
  wait_reason: string | null;
  execution_seconds: number | null;
  platform_budget: Record<string, unknown> | null;
  current_node: NodeKey | null;
  nodes: RunNodeState[];
  pipeline?: RunPipeline;
  backend?: SemiFinishedBackend | null;
}

export interface RunDetail extends RunSummary {
  node_timeline?: NodeTimelineItem[];
  warnings?: string[];
  duration_ms?: number;
  pause_reason?: string | null;
  generation_mode?: string;
  l1_summary?: L1Summary;
  semi_finished_summary?: SemiFinishedSummary;
  semi_finished_progress?: SemiFinishedProgress;
}

export type PreWritingPersonFields = Record<string, string | string[]>;

export interface PreWritingQuestion {
  key: string;
  label?: string;
  status: string;
  value?: unknown;
  required?: boolean;
  prompt?: string;
  reason?: string;
  depends_on?: { key: string; value: string } | null;
  conditions?: Record<string, unknown>;
  requirement_ids?: string[];
  issue_ids?: string[];
  source_refs?: string[];
  evidence_refs?: Array<{ kind: string; source_ref: string; title: string; locator: string }>;
  answer_fields?: { people: PreWritingPersonFields[] };
  conditional_answer_fields?: Array<{
    depends_on: { field: string; value: string };
    fields: PreWritingPersonFields;
  }>;
}

export interface PreWritingQuestionsResponse {
  schema_version: string;
  run_id: string;
  project_id: string;
  revision: number;
  questions_sha256: string;
  plan_sha256: string;
  n3_artifact_id: string;
  questions: PreWritingQuestion[];
  personnel_role_reviews?: Array<Record<string, unknown>>;
  answers: Record<string, unknown>;
}

export interface DiagnosticArtifact {
  artifact_id: string;
  role: string;
  media_type: string;
  sha256: string;
  size_bytes: number;
}

export interface JobAttemptRow {
  run_id: string;
  fencing_token: number;
  worker_id: string;
  executor_attempt_id: string | null;
  status: string;
  started_at: string;
  ended_at: string | null;
  trace_id: string | null;
  span_id: string | null;
  trace_status: string | null;
  error_code: string | null;
}

export interface NodeAttemptRow {
  run_id: string;
  attempt_id: string;
  fencing_token: number;
  node_key: string;
  node_version: string;
  parent_node_attempt_id: string | null;
  unit_id: string | null;
  status: string;
  started_at: string;
  ended_at: string | null;
  duration_ms: number | null;
  input_hash: string;
  output_hash: string | null;
  trace_id: string | null;
  span_id: string | null;
  error_code: string | null;
}

export interface NodeCheckpointRow {
  project_id: string;
  run_id: string;
  node_key: string;
  node_index: number;
  node_version: string;
  input_hash: string;
  output_hash: string;
  artifact_run_id: string;
  artifact_id: string;
  reused_from_run_id: string | null;
  trace_id: string | null;
  span_id: string | null;
}

export interface ProviderCallAttemptRow {
  run_id: string;
  call_id: string;
  call_attempt: number;
  node_attempt_id: string;
  unit_attempt_id: string | null;
  reserved_at: string;
  estimated_upper_usd: number | string;
  settlement_status: string;
  known_usage_cost_estimate_usd: number | string | null;
  input_tokens: number | null;
  output_tokens: number | null;
  total_tokens: number | null;
  response_sha256: string | null;
  call_kind?: string | null;
  simulated?: boolean | null;
  transport_status?: string | null;
  transport_started_at?: string | null;
  ocr_pages?: number | null;
}

export interface RunDiagnostics {
  job_attempts: JobAttemptRow[];
  node_attempts: NodeAttemptRow[];
  node_checkpoints: NodeCheckpointRow[];
  provider_call_attempts: ProviderCallAttemptRow[];
  observability: Record<string, unknown>;
  artifacts: DiagnosticArtifact[];
}
