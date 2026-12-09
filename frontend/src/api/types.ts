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
  personnel_status?: Partial<Record<'employment_status' | 'dispatch_status' | 'current_project' | 'available_after', string>>;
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

export interface ArchiveEntitySummary {
  entity_id: string;
  group_key: string | null;
  category: MaterialCategory;
  sub_type: string | null;
  sub_type_label: string;
  title: string;
  status: MaterialStatus;
  verification_status: string;
  summary_text: string;
  contract_code: string | null;
  client_name: string | null;
  sign_year: number | null;
  amount_wan: number | null;
  person_name: string | null;
  employment_status: string | null;
  dispatch_status: string | null;
  discipline_tags: string[];
  structured_facts: Record<string, StructuredFactValue>;
  evidence_flags_mask: number;
  missing_flags: string[];
  page_count: number;
  valid_from: string | null;
  valid_through: string | null;
  from_rev: number;
  to_rev: number | null;
  updated_at: string | null;
}

export interface ArchiveEntityListResponse {
  items: ArchiveEntitySummary[];
  total: number;
  page: number;
  page_size: number;
  has_more: boolean;
  catalog_revision: number;
}

export interface ArchiveEntityPageItem {
  page_id: string;
  document_id: string;
  material_id: string | null;
  material_version: number | null;
  page_no: number;
  page_role: string;
  image_sha256: string | null;
  status: MaterialStatus;
  original_filename: string;
  file_format: string;
  document_sha256: string;
  size_bytes: number;
  document_page_count: number;
  doc_purpose: string;
  has_native_text?: boolean;
  has_ocr_text?: boolean;
  native_text?: string;
  ocr_text?: string | null;
}

export interface ArchiveContractSubItem {
  sub_item_id: string;
  position: number;
  discipline_tag: string | null;
  title_or_summary: string;
  amount_wan: number | null;
  key_params: Record<string, unknown>;
  source_pages: number[];
  source_quote: string | null;
}

export interface ArchiveEntityPagesResponse {
  entity: {
    entity_id: string;
    group_key: string | null;
    category: MaterialCategory;
    title: string;
    status: MaterialStatus;
    page_count: number;
  };
  items: ArchiveEntityPageItem[];
  sub_items: ArchiveContractSubItem[];
  total: number;
  page: number;
  page_size: number;
  has_more: boolean;
}

export interface ContractSubItemInput {
  sub_item_id?: string | null;
  discipline_tag?: string | null;
  title_or_summary: string;
  amount_wan?: number | null;
  source_pages?: number[];
  source_quote?: string | null;
}

export interface PersonnelCertAlert {
  entity_id: string;
  group_key: string | null;
  person_name: string;
  employment_status: string;
  cert_id: string | null;
  cert_name: string;
  cert_level: string | null;
  cert_no: string | null;
  valid_through: string;
  days_remaining: number;
  severity: 'expired' | 'expiring_30' | 'expiring_60' | 'expiring_90';
  source_material_id: string | null;
}

export interface PersonnelSocialSecurityAlert {
  entity_id: string;
  group_key: string | null;
  person_name: string;
  kind: 'gap' | 'stale' | 'missing' | 'unrecorded';
  severity: 'high' | 'warning' | 'info';
  detail: string;
  gap_from?: string;
  gap_to?: string;
  gap_days?: number;
  days_since_end?: number;
  latest_end: string | null;
  source_material_id: string | null;
}

export interface PersonnelComplianceAlertsResponse {
  as_of: string;
  window_days: number;
  ss_stale_days: number;
  summary: {
    total_personnel: number;
    flagged_personnel: number;
    healthy_personnel: number;
    expired_certs: number;
    expiring_30: number;
    expiring_60: number;
    expiring_90: number;
    ss_gap_count: number;
    ss_stale_count: number;
    ss_missing_count: number;
    ss_unrecorded_count: number;
  };
  cert_alerts: PersonnelCertAlert[];
  social_security_alerts: PersonnelSocialSecurityAlert[];
}

export type ArchiveIntakeOcrStatus = 'native' | 'cached' | 'pending' | 'simulated' | 'recognized' | 'failed';
export type ArchiveIntakeAction = 'append_existing' | 'create_new';

export interface ArchiveIntakePage {
  page_id: string;
  filename: string;
  preview_url: string;
  ocr_status: ArchiveIntakeOcrStatus;
  physical_page: number;
  relative_path: string;
}

export interface ArchiveIntakeSession {
  session_id: string;
  total_files: number;
  total_pages: number;
  native_pages: number;
  cached_ocr_pages: number;
  pending_ocr_pages: number;
  estimated_ocr_cny: string;
  requires_ocr_confirmation: boolean;
  message: string;
  pages: ArchiveIntakePage[];
}

export interface ArchiveIntakeGroupTarget {
  group_key: string;
  group_title: string;
  category: MaterialCategory;
}

export interface ArchiveIntakeItemInput {
  page_id: string;
  include: boolean;
  name: string;
  page_role: string;
  structured_facts: Record<string, StructuredFactValue | null>;
  valid_from: string | null;
  valid_through: string | null;
}

export interface ArchiveIntakeItem extends ArchiveIntakeItemInput {
  filename: string;
  preview_url: string;
  ocr_status: ArchiveIntakeOcrStatus;
  ocr_error_code?: string | null;
}

export interface ArchiveIntakeGroupInput {
  draft_group_id: string;
  action: ArchiveIntakeAction;
  target_group_key: string | null;
  group_title: string;
  category: MaterialCategory;
  deactivate_material_ids: string[];
  items: ArchiveIntakeItemInput[];
}

export interface ArchiveIntakeGroup extends Omit<ArchiveIntakeGroupInput, 'deactivate_material_ids' | 'items'> {
  suggested_deactivate_material_ids: Array<{ material_id: string; name: string }>;
  warnings: string[];
  items: ArchiveIntakeItem[];
}

export interface ArchiveIntakeAnalysis {
  session_id: string;
  existing_groups: ArchiveIntakeGroupTarget[];
  fact_labels: Record<string, string>;
  page_roles: string[];
  ocr_summary: {
    ocr_calls: number;
    ocr_cache_hits: number;
    ocr_failed_pages: number;
    estimated_ocr_cny: string;
  };
  groups: ArchiveIntakeGroup[];
}

export interface ArchiveIntakeReceiptGroup {
  group_key: string;
  category: MaterialCategory;
  group_title: string;
  action: 'append_existing' | 'create_new';
  created_count: number;
  reused_count: number;
}

export interface ArchiveIntakeReceipt {
  created_count: number;
  reused_count: number;
  deactivated_count: number;
  group_keys: string[];
  groups?: ArchiveIntakeReceiptGroup[];
  archive_summary: CompanyArchiveSummary;
}

export type ArchiveSearchFlag = 'has_contract_stamp' | 'has_invoice' | 'has_acceptance' |
  'has_award_notice' | 'has_social_security' | 'has_labor_contract';

export interface ArchiveSearchPlan {
  categories: MaterialCategory[];
  keywords: string[];
  year_from: number | null;
  year_to: number | null;
  require_flags: ArchiveSearchFlag[];
  sort_by: 'relevance' | 'year_desc' | 'amount_desc' | 'title_asc';
  target_count: number | null;
}

export interface ArchiveMatchedSubItem {
  sub_item_id: string;
  snippet: string;
  source_pages: number[];
  discipline_tag?: string | null;
  score?: number;
}

export interface ArchiveSearchMatch {
  group_id: string;
  group_key: string;
  category: MaterialCategory;
  title: string;
  match_reason: string;
  facts: Record<string, StructuredFactValue>;
  page_roles: Record<string, boolean>;
  known_gaps: string[];
  materials: Array<{ material_id: string; name: string; page_role: string; format: string; file_url: string }>;
  matched_sub_item?: ArchiveMatchedSubItem | null;
}

export interface ArchiveSearchResult {
  interpreted_plan: ArchiveSearchPlan;
  total_matched: number;
  matches: ArchiveSearchMatch[];
}

export type ArchiveExportField = 'seq' | 'title' | 'owner' | 'amount' | 'sign_year' | 'sign_date' |
  'service_scope' | 'person_name' | 'certificate' | 'certificate_level' | 'certificate_no' | 'issuing_authority' |
  'social_security' | 'audit_year' | 'audit_firm' | 'valid_through' | 'missing_gaps' | 'blank_pending';

export interface ArchiveExportTable {
  table_index: number;
  headers: string[];
  row_count: number;
  column_count: number;
  sample_rows: string[][];
}

export interface ArchiveExportTemplate {
  template_id: string;
  filename: string;
  tables: ArchiveExportTable[];
  column_mappings: Array<{ table_index: number; fields: ArchiveExportField[] }>;
}

export interface ArchiveExportRequest {
  title: string;
  group_keys: string[];
  mode: 'default' | 'template';
  template_id: string | null;
  table_index: number;
  column_mappings: ArchiveExportField[] | null;
  attachment_mode: 'none' | 'key_pages' | 'all_pages';
  include_gap_note: boolean;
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
  last_active_at: string;
  has_tender_input: boolean;
  has_main_tender_input?: boolean;
  main_tender_format: string | null;
  latest_run_status: RunStatus | null;
  latest_run_pipeline: RunPipeline | null;
  latest_published_run_id: string | null;
  has_published_release: boolean;
  has_active_run?: boolean;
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
  project_ocr_total?: number;
  ocr_total: number;
  ocr_done: number;
  ocr_cache_hits: number;
  tender_pages_read: number;
  tender_docx_blocks_previewed?: number;
  tender_docx_blocks_read?: number;
  tender_docx_blocks_total?: number;
  tender_main_docx_blocks_total?: number;
  tender_xlsx_sheets_read?: number;
  tender_xlsx_sheets_total?: number;
  company_searches: number;
  bid_chapters: number;
  issues_chapters: number;
  draft_edits: number;
  guardrail_passes: number;
  guardrail_blocks: number;
  publish_tool_errors?: number;
  publish_unclassified_errors?: number;
  model_calls: number;
  tool_calls: number;
}

export interface SemiFinishedProgressEvent {
  time: string;
  stage: number;
  text: string;
}

export interface SemiFinishedLiveCost {
  currency?: 'CNY';
  pricing_source?: string;
  pricing_basis?: string;
  known_usage_calls: number;
  estimated_cost_cny: number;
  ocr_billed_pages?: number;
  ocr_estimated_cny?: string;
  total_cost_cny: number;
  peak_list_cost_cny?: number;
  off_peak_saved_cny?: number;
  cache_saved_cny?: number;
  peak_calls?: number;
  off_peak_calls?: number;
  cache_hit_tokens?: number;
  cache_miss_tokens?: number;
  output_tokens?: number;
}

export interface SemiFinishedProgress {
  stage: number;
  stage_name: string;
  detail: string;
  counts: SemiFinishedProgressCounts;
  recent_events: SemiFinishedProgressEvent[];
  live_cost?: SemiFinishedLiveCost | null;
  updated_at?: string | null;
  refresh_error_reason?: string | null;
  publish_failure_reason?: string | null;
  ocr_source_title?: string | null;
  ocr_page?: number | null;
  last_publish_outcome?: {
    kind: 'passed' | 'guardrail_rejected' | 'tool_error';
    review_id?: string;
    hard_count?: number;
    soft_count?: number;
    time?: string;
  } | null;
}

export interface SemiFinishedCosts {
  currency?: 'CNY';
  pricing_source?: string;
  pricing_basis?: string;
  model_settled_usd: string | null;
  model_settled_cny?: string | null;
  model_peak_cny?: string | null;
  off_peak_saved_cny?: string | null;
  cache_saved_cny?: string | null;
  peak_calls?: number;
  off_peak_calls?: number;
  ocr_billed_pages: number;
  ocr_estimated_cny: string;
  ocr_reserved_cny?: string;
  ocr_reserved_usd: string;
  ocr_unconfirmed_calls: number;
  total_settled_cny?: string | null;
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

export interface GuardrailWarningItem {
  tier: 'soft_high_risk' | 'soft_warning' | 'hard';
  rule: string;
  doc: string;
  key: string;
  issue: string;
  action: string;
}

export interface GuardrailWarningsSummary {
  tier_counts: {
    hard?: number;
    soft_high_risk?: number;
    soft_warning?: number;
  };
  items: GuardrailWarningItem[];
}

export interface ConfirmationAppliedSummary {
  mode?: 'fast' | 'ai_revise';
  revision: number;
  personnel_count: number;
  performance_count: number;
  param_count: number;
  swapped_roles?: number;
  added_roles?: number;
  removed_roles?: number;
  new_performances?: number;
  affected_chapters?: string[];
  unfrozen_groups?: string[];
  table_updates?: number;
  group_swaps?: number;
  text_updates?: number;
  slot_fills?: number;
  mounted_groups?: number;
  skipped_unfrozen_groups?: string[];
  warning_count: number;
}

export interface SemiFinishedSummary {
  guardrail_status: 'passed' | 'passed_with_warnings' | 'passed_with_high_risk_warnings' | 'blocked' | 'pending';
  guardrail_warnings?: GuardrailWarningsSummary | null;
  published_via?: 'strict' | 'degraded_fallback' | 'zero_cost_republish' | 'ai_confirmation_revise' | string;
  republished_from_run_id?: string | null;
  confirmation_applied?: ConfirmationAppliedSummary | null;
  elapsed_seconds: number | null;
  estimated_cost_usd: number | string | null;
  currency?: 'CNY';
  pricing_source?: string;
  pricing_basis?: string;
  estimated_cost_cny?: number | string | null;
  known_usage_cost_cny?: number | string | null;
  peak_list_cost_cny?: number | string | null;
  off_peak_saved_cny?: number | string | null;
  cache_saved_cny?: number | string | null;
  peak_calls?: number;
  off_peak_calls?: number;
  cache_hit_tokens?: number;
  cache_miss_tokens?: number;
  output_tokens?: number;
  ocr_page_fee_estimate_cny?: string | number | null;
  total_cost_cny?: number | string | null;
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
  semi_finished_costs?: SemiFinishedCosts;
  semi_finished_republish_available?: boolean;
  semi_finished_republish_draft?: {
    bid_chapters: number;
    issues_chapters: number;
  };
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
  estimated_upper_cny?: number | string;
  settlement_status: string;
  known_usage_cost_estimate_usd: number | string | null;
  known_usage_cost_cny?: number | string | null;
  currency?: 'CNY';
  pricing_tier?: 'peak' | 'off_peak' | 'flat_ocr' | string;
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

export interface DiagnosticsBillingCny {
  currency: 'CNY';
  provider: string;
  model: string;
  pricing_source: string;
  pricing_basis: string;
  known_usage_cost_cny: string;
  peak_list_cost_cny: string;
  off_peak_saved_cny: string;
  cache_saved_cny: string;
  estimated_upper_cny: string;
  peak_calls: number;
  off_peak_calls: number;
  cache_hit_tokens: number;
  cache_miss_tokens: number;
  output_tokens: number;
  ocr_calls: number;
  ocr_estimated_cny: string;
  total_cost_cny: string;
}

export interface RunDiagnostics {
  job_attempts: JobAttemptRow[];
  node_attempts: NodeAttemptRow[];
  node_checkpoints: NodeCheckpointRow[];
  provider_call_attempts: ProviderCallAttemptRow[];
  billing_cny?: DiagnosticsBillingCny;
  observability: Record<string, unknown>;
  artifacts: DiagnosticArtifact[];
}

export type TeamNotificationSeverity = 'info' | 'warning' | 'high';
export type TeamNotificationChannel = 'web' | 'assistant' | 'system';

export interface TeamNotificationChange {
  field: string;
  before: string;
  after: string;
}

export interface TeamNotification {
  notification_id: string;
  event_type: string;
  severity: TeamNotificationSeverity;
  title: string;
  summary: string;
  changes: TeamNotificationChange[];
  target_kind: string;
  target_key: string | null;
  actor_username: string;
  source_channel: TeamNotificationChannel;
  is_read: boolean;
  created_at: string;
}

export interface TeamNotificationsResponse {
  unread_count: number;
  items: TeamNotification[];
}

export interface ProjectPersonnelAssignment {
  role: string;
  group_key: string;
  note?: string | null;
}

export interface ProjectBidParams {
  package_no?: string | null;
  package_name?: string | null;
  authorized_rep?: string | null;
  contact_phone?: string | null;
  contact_email?: string | null;
  postal_code?: string | null;
  service_period_note?: string | null;
  extra_note?: string | null;
}

export interface ProjectConfirmationPayload {
  personnel_assignments: ProjectPersonnelAssignment[];
  selected_performance_keys: string[];
  bid_params: ProjectBidParams;
}

export interface ProjectConfirmationWarning {
  severity: 'high' | 'warning' | 'info';
  scope: 'personnel' | 'performance';
  target_key: string;
  target_label: string;
  code: string;
  message: string;
}

export interface ResolvedConfirmedPersonnel {
  role: string;
  group_key: string;
  group_id: string;
  title: string;
  note?: string | null;
  active_count: number;
  employment_status: string;
  dispatch_status: string;
  employment_label: string;
  dispatch_label: string;
  current_project?: string | null;
  available_after?: string | null;
  certificates: string[];
  registered_majors: string[];
  certificate_levels: string[];
  has_social_security: boolean;
  has_labor_contract: boolean;
  warnings: ProjectConfirmationWarning[];
}

export interface ResolvedConfirmedPerformance {
  group_key: string;
  group_id: string;
  title: string;
  active_count: number;
  client_name?: string | null;
  signed_year?: string | number | null;
  contract_amount_wan?: number | string | null;
  project_manager_name?: string | null;
  has_contract_stamp: boolean;
  has_invoice: boolean;
  has_acceptance: boolean;
  warnings: ProjectConfirmationWarning[];
}

export interface ProjectConfirmationResponse {
  project_id: string;
  revision: number;
  updated_at: string | null;
  can_edit: boolean;
  role_presets: string[];
  payload: ProjectConfirmationPayload;
  resolved: {
    personnel: ResolvedConfirmedPersonnel[];
    performances: ResolvedConfirmedPerformance[];
  };
  warnings: ProjectConfirmationWarning[];
}

export type FinalBidAuditSeverity = 'blocker' | 'warning' | 'info';
export type FinalBidAuditStatus = 'pass' | 'warning' | 'fail';

export interface FinalBidAuditFinding {
  check_id: string;
  category: string;
  severity: FinalBidAuditSeverity;
  title: string;
  location: string;
  detail: string;
  snippet: string;
  suggestion: string;
}

export interface FinalBidAuditCheckItem {
  check_id: string;
  label: string;
  category: string;
  status: FinalBidAuditStatus;
  blocker_count: number;
  warning_count: number;
  info_count: number;
  summary: string;
}

export interface FinalBidAuditPricingSummary {
  totals_found?: Array<{ source: string; location: string; yuan: number; wan: number }>;
  canonical_total_yuan?: number | null;
  canonical_total_wan?: number | null;
  ceiling_yuan?: number | null;
  ceiling_wan?: number | null;
  ceiling_source?: string;
  within_ceiling?: boolean | null;
  uppercase_checked?: number;
  uppercase_mismatches?: number;
  cross_table_ok?: boolean;
  arithmetic_tables_checked?: number;
  arithmetic_errors?: number;
}

export interface FinalBidAuditDiffChapter {
  chapter: string;
  char_delta: number;
  image_delta: number;
  draft_todos: number;
  final_todos: number;
}

export interface FinalBidAuditDiffSummary {
  has_baseline_draft?: boolean;
  final_stats?: {
    chapters: number;
    paragraphs: number;
    tables: number;
    images: number;
    chars: number;
    remaining_todos: number;
  };
  draft_stats?: {
    chapters: number;
    paragraphs: number;
    tables: number;
    images: number;
    chars: number;
    initial_todos: number;
  };
  deltas?: {
    chars: number;
    tables: number;
    images_net: number;
    images_added_unique: number;
    images_removed_unique: number;
    todos_cleared: number;
    todo_clearance_ratio: number;
  };
  chapters_changed?: FinalBidAuditDiffChapter[];
  chapters_added?: string[];
}

export interface FinalBidAuditReport {
  schema_version: string;
  overall_status: FinalBidAuditStatus;
  counts: {
    blocker: number;
    warning: number;
    info: number;
    checks_total: number;
    checks_passed: number;
  };
  context: {
    filename: string;
    project_name: string;
    company_name: string;
    ceiling_wan: number | null;
    ceiling_source: string;
    bid_deadline: string | null;
    bid_deadline_source: string;
    tender_code: string | null;
  };
  pricing: FinalBidAuditPricingSummary;
  wps?: {
    status: string;
    error_reason?: string | null;
    page_count?: number;
    toc_entry_count?: number;
    has_toc_field?: boolean;
    field_errors?: Array<{ page: number; snippet: string }>;
    docx_field_placeholders?: boolean;
    blank_pages?: number[];
  } | null;
  checks: FinalBidAuditCheckItem[];
  findings: FinalBidAuditFinding[];
  diff_summary: FinalBidAuditDiffSummary;
}

export interface FinalBidAuditSummary {
  audit_id: string;
  project_id: string;
  source_run_id: string | null;
  version_no: number;
  uploaded_by: string;
  original_filename: string;
  source_sha256: string;
  source_size_bytes: number;
  has_refreshed_docx: boolean;
  refreshed_docx_bytes: number | null;
  has_refreshed_pdf: boolean;
  refreshed_pdf_bytes: number | null;
  wps_status: 'refreshed' | 'unavailable' | 'failed' | 'skipped';
  wps_error_reason: string | null;
  page_count: number | null;
  toc_entry_count: number | null;
  overall_status: FinalBidAuditStatus;
  blocker_count: number;
  warning_count: number;
  info_count: number;
  ceiling_wan: number | null;
  bid_deadline_date: string | null;
  notes: string;
  diff_summary: FinalBidAuditDiffSummary;
  created_at: string | null;
}

export interface FinalBidAuditDetail extends FinalBidAuditSummary {
  report: FinalBidAuditReport;
}
