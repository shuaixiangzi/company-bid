export type UserRole = 'member' | 'superadmin';

export interface AuthUser {
  user_id: string;
  username: string;
  display_name?: string;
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

export interface WritingHabitLayoutBlock {
  type: string;
  title: string;
  summary: string;
}

export type WritingHabitVisualKind =
  | 'proof_card'
  | 'image_grid'
  | 'ordered_sections'
  | 'paired_layout'
  | 'index_links'
  | 'custom_rule';

export interface WritingHabitVisualConfig {
  kind?: WritingHabitVisualKind;
  // proof_card
  columns?: Array<{ label: string; sample?: string; field_hint?: string }> | number;
  repeat_header?: boolean;
  role_order?: string[];
  missing_placeholder?: string;
  // image_grid
  min_row_height_cm?: number;
  cells?: Array<{ label?: string; placeholder?: string }>;
  // ordered_sections
  lead_section?: string;
  one_heading_per_item?: boolean;
  items?: Array<{ title: string; note?: string }>;
  // paired_layout
  variant?: 'resume_and_card' | 'performance_showcase';
  summary_columns?: string[];
  item_prefix?: string;
  pair_detail_and_proof?: boolean;
  prefill_known_facts?: boolean;
  separate_buckets?: boolean;
  // index_links
  link_granularity?: 'subsection' | 'chapter';
  keep_deviation_todo?: boolean;
  // shared human note
  extra_notes?: string;
}

export interface WritingHabitItem {
  habit_id: string;
  title: string;
  chapter_scope: string;
  bid_types: string[];
  enabled: boolean;
  is_builtin: boolean;
  sort_order: number;
  trigger_hint: string;
  when_to_skip: string;
  guidance: string;
  block_types: string[];
  example_json: string;
  visual_config: WritingHabitVisualConfig;
  updated_at?: string | null;
}

export interface WritingHabitsResponse {
  precedence_rule: string;
  layout_blocks: WritingHabitLayoutBlock[];
  items: WritingHabitItem[];
}

export interface WritingHabitCreatePayload {
  habit_id?: string;
  title: string;
  chapter_scope: string;
  bid_types: string[];
  enabled?: boolean;
  sort_order?: number;
  trigger_hint: string;
  when_to_skip: string;
  guidance?: string;
  block_types?: string[];
  example_json?: string;
  visual_config?: WritingHabitVisualConfig;
}

export interface WritingHabitPatchPayload {
  title?: string;
  chapter_scope?: string;
  bid_types?: string[];
  enabled?: boolean;
  sort_order?: number;
  trigger_hint?: string;
  when_to_skip?: string;
  guidance?: string;
  block_types?: string[];
  example_json?: string;
  visual_config?: WritingHabitVisualConfig;
}

export interface WritingHabitSamplePayload {
  title: string;
  chapter_scope?: string;
  trigger_hint?: string;
  when_to_skip?: string;
  guidance?: string;
  visual_config?: WritingHabitVisualConfig;
}

export interface WritingHabitExtractResponse {
  source_filename: string;
  extraction_summary: string;
  document_stats: {
    paragraphs: number;
    tables: number;
    images: number;
    repeat_header_tables: number;
    truncated_blocks?: number;
  };
  draft: WritingHabitCreatePayload & {
    visual_config: WritingHabitVisualConfig;
  };
}

export interface LetterPlaceholderItem {
  token: string;
  label: string;
}

export interface LetterTemplateItem {
  template_id: string;
  title: string;
  category: string;
  bid_types: string[];
  enabled: boolean;
  is_builtin: boolean;
  sort_order: number;
  trigger_hint: string;
  when_to_skip: string;
  salutation: string;
  body_text: string;
  signoff_lines: string[];
  adapt_notes: string;
  updated_at?: string | null;
}

export interface LetterTemplatesResponse {
  precedence_rule: string;
  categories: string[];
  placeholders: LetterPlaceholderItem[];
  items: LetterTemplateItem[];
}

export interface LetterTemplateCreatePayload {
  template_id?: string;
  title: string;
  category: string;
  bid_types: string[];
  enabled?: boolean;
  sort_order?: number;
  trigger_hint: string;
  when_to_skip?: string;
  salutation?: string;
  body_text: string;
  signoff_lines?: string[];
  adapt_notes?: string;
}

export interface LetterTemplatePatchPayload {
  title?: string;
  category?: string;
  bid_types?: string[];
  enabled?: boolean;
  sort_order?: number;
  trigger_hint?: string;
  when_to_skip?: string;
  salutation?: string;
  body_text?: string;
  signoff_lines?: string[];
  adapt_notes?: string;
}

export interface LetterTemplateSamplePayload {
  title: string;
  salutation?: string;
  body_text: string;
  signoff_lines?: string[];
  company_name?: string;
}

export interface LetterTemplateExtractResponse {
  source_filename: string;
  extraction_summary: string;
  document_stats: {
    paragraphs: number;
    tables: number;
    truncated_paragraphs?: number;
  };
  draft: LetterTemplateCreatePayload;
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

export type ContractPersonnelRoleCategory = 'project_manager' | 'technical_lead' | 'specialist' | 'participant';
export type PersonnelBindingStatus = 'confirmed' | 'ambiguous' | 'unlinked' | 'external_ignored';
export type PersonnelEvidenceSource = 'document_attested' | 'manual_claimed';

export interface AvailablePersonnelChoice {
  entity_id: string;
  person_name: string;
  title: string;
  status: MaterialStatus;
  employment_status: string;
  dispatch_status: string;
  highest_title: string;
  cp_level: string;
  major: string;
}

export interface ContractPersonnelRoleItem {
  role_id: string;
  contract_entity_id?: string;
  person_entity_id: string | null;
  person_name: string;
  role_category: ContractPersonnelRoleCategory;
  role_name: string;
  binding_status: PersonnelBindingStatus;
  evidence_source: PersonnelEvidenceSource;
  candidate_person_ids?: string[];
  candidate_people?: AvailablePersonnelChoice[];
  bound_person?: AvailablePersonnelChoice | null;
  source_pages: number[];
  source_quote?: string | null;
  updated_at?: string | null;
}

export interface PersonRelatedContractItem {
  role_id: string;
  contract_entity_id: string;
  contract_title: string;
  contract_code: string | null;
  client_name: string | null;
  client_contact_name?: string | null;
  client_contact_phone?: string | null;
  project_overview?: string | null;
  sign_year: number | null;
  amount_wan: number | null;
  contract_status: MaterialStatus;
  verification_status: string;
  role_category: ContractPersonnelRoleCategory;
  role_name: string;
  binding_status: PersonnelBindingStatus;
  evidence_source: PersonnelEvidenceSource;
  source_pages: number[];
  source_quote?: string | null;
}

export interface ExtractedResumeProjectHint {
  project_name: string;
  period: string;
  role_name: string;
  project_overview: string;
  client_contact: string;
}

export interface PersonnelResumeExtractResponse {
  source_filename: string;
  file_type: string;
  extraction_summary: string;
  document_stats: Record<string, number | string | null>;
  facts: Record<string, StructuredFactValue>;
  field_count: number;
  project_hints: ExtractedResumeProjectHint[];
}

export interface EntityPersonnelRolesResponse {
  entity: {
    entity_id: string;
    category: MaterialCategory;
    title: string;
    person_name: string | null;
    status: MaterialStatus;
  } | null;
  roles: ContractPersonnelRoleItem[];
  related_contracts: PersonRelatedContractItem[];
  available_people: AvailablePersonnelChoice[];
}

export interface ContractPersonnelRoleInput {
  person_entity_id?: string | null;
  person_name: string;
  role_category?: ContractPersonnelRoleCategory;
  role_name: string;
  binding_status?: PersonnelBindingStatus;
  evidence_source?: PersonnelEvidenceSource;
  source_pages?: number[];
  source_quote?: string | null;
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
  personnel_roles?: ContractPersonnelRoleItem[];
  pending_personnel_binding_count?: number;
  related_contracts_count?: number;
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

export interface ArchiveEntityFacetsResponse {
  totals: { total: number; active: number; pending_review: number; inactive: number };
  by_category: Record<string, { total: number; active: number; pending_review: number; inactive: number }>;
  by_verification_status: Record<string, number>;
  performance_tiers: { hot_since_year: number; hot: number; cold: number; unknown_year: number };
  missing_counts: Record<string, number>;
  discipline_counts: Array<{ tag: string; count: number }>;
  pending_personnel_binding_contracts?: number;
  catalog_revision: number;
}

export interface PackageCardUpdatePayload {
  title?: string;
  status?: MaterialStatus;
  verification_status?: 'scanned_raw' | 'auto_indexed' | 'ai_extracted' | 'human_verified' | 'pending_review';
  review_note?: string;
  valid_from?: string | null;
  valid_through?: string | null;
  structured_facts?: Record<string, StructuredFactValue | null>;
  tags?: string[];
  source_note?: string;
}

export interface PdfPageRoleUpdateResponse {
  entity: ArchiveEntitySummary | null;
  updated_pages: number;
  key_pages: number[];
  revision: number;
  pages: ArchiveEntityPageItem[];
}

export interface MonthlySocialSecurityResponse {
  material: MaterialSummary;
  normalized_period: string;
  deactivated_count: number;
  deactivated_material_ids: string[];
}

export interface DriveSyncRootInfo {
  root: string;
  name: string;
  subfolders: string[];
  ledgers: string[];
}

export interface DriveSyncRootsResponse {
  configured: boolean;
  roots: DriveSyncRootInfo[];
}

export interface DriveSyncSampleContract {
  group_key: string;
  contract_code: string | null;
  title: string;
  rel_folder: string;
  sign_year: number | null;
  tier: 'hot' | 'cold';
  client_name: string | null;
  amount_wan: number | null;
  amount_source: string;
  ledger_matched: boolean;
  selected_files: Array<{ role: string; rel_path: string; size_kb: number }>;
  skipped_clutter_count: number;
  skipped_dup_pages_count: number;
  skipped_twin_images_count: number;
  unclassified_count: number;
  has_invoice: boolean;
  has_acceptance: boolean;
  has_award_notice: boolean;
}

export interface DriveSyncPreviewResponse {
  schema_version: string;
  mode: 'dry_run' | 'apply';
  source_root: string;
  hot_since_year: number;
  hot_only: boolean;
  ledger: {
    loaded: boolean;
    path?: string;
    rows_read?: number;
    amount_unit?: string;
  };
  counts: {
    discovered_contracts: number;
    hot_contracts: number;
    cold_contracts: number;
    matched_with_ledger: number;
    folder_only_no_ledger: number;
    ledger_only_no_folder: number;
    core_files_selected: number;
    new_files_to_import: number;
    already_in_archive_files: number;
    skipped_clutter_files: number;
    skipped_duplicate_page_exports: number;
    skipped_twin_images: number;
    unclassified_files: number;
    with_contract_pdf: number;
    with_invoice: number;
    with_acceptance: number;
    with_award_notice: number;
    core_total_mb: number;
    elapsed_seconds: number;
  };
  apply_counts?: {
    created_files: number;
    reused_files: number;
    touched_contracts: number;
    preserved_verified_contracts: number;
    failures: number;
    elapsed_seconds: number;
  };
  by_year: Record<string, number>;
  by_role: Record<string, number>;
  samples: DriveSyncSampleContract[];
  folder_only_samples: Array<{ rel_folder: string; contract_code: string | null; title: string; sign_year: number | null }>;
  ledger_only_samples: Array<{ contract_code: string; title: string; client_name: string; sign_year: number | null }>;
  unclassified_samples: Array<{ contract_code: string | null; rel_folder: string; file: string }>;
}

export interface BatchEnrichEstimateEntity {
  entity_id: string;
  group_key: string | null;
  contract_code: string | null;
  title: string;
  sign_year: number | null;
  verification_status: string;
  doc_count: number;
  selected_pages: number;
  native_pages: number;
  cached_pages: number;
  pending_ocr_pages: number;
}

export type BatchEnrichOcrEngine = 'auto' | 'intranet_paddle' | 'dashscope' | 'deepseek' | 'offline';

export interface DashScopeOcrStatus {
  configured: boolean;
  ok: boolean;
  model: string;
  endpoint: string;
  estimated_cny_per_page: number;
  error: string;
}

export interface IntranetOcrHealth {
  configured: boolean;
  ok: boolean;
  url: string;
  device: string;
  engine?: string;
  model?: string;
  error: string;
}

export interface BatchEnrichEstimateResponse {
  schema_version: string;
  backend: 'offline' | 'deepseek';
  ocr_engine: 'intranet_paddle' | 'dashscope' | 'deepseek' | 'offline';
  redact_sensitive: boolean;
  intranet_ocr: IntranetOcrHealth;
  dashscope_ocr?: DashScopeOcrStatus;
  hot_since_year: number;
  full_ocr_page_limit: number;
  counts: {
    target_entities: number;
    total_pages_selected: number;
    native_text_pages: number;
    cached_ocr_pages: number;
    pending_ocr_pages: number;
    estimated_ocr_cny: number;
    estimated_llm_cny: number;
    estimated_total_cny: number;
    estimated_minutes: number;
    elapsed_seconds: number;
  };
  entities: BatchEnrichEstimateEntity[];
}

export interface BatchEnrichReviewPage {
  document_id: string;
  filename: string;
  page_no: number;
  avg_score: number | null;
  min_score: number | null;
  reasons: string[];
}

export interface BatchEnrichEntityResult {
  entity_id: string;
  contract_code?: string | null;
  title: string;
  status: string;
  ocr_engine?: string;
  ocr_native?: number;
  ocr_cached?: number;
  ocr_called?: number;
  ocr_failed?: Array<{ document_id: string; filename: string; page_no: number; error_code: string }>;
  llm_called?: number;
  needs_human_review?: boolean;
  quality_summary?: {
    ocr_engine: string;
    avg_page_score: number | null;
    min_page_score: number | null;
    flagged_pages_count: number;
    ocr_failed_count: number;
  };
  review_pages?: BatchEnrichReviewPage[];
  redacted_counts?: { id_cards: number; bank_accounts: number; phones: number };
  verified_fields?: string[];
  pages_classified?: number;
  key_pages_tagged?: number;
  page_role_summary?: Record<string, number>;
  sub_items_extracted?: number;
  rejected_fields?: Record<string, string>;
  conflicts?: Array<{ field: string; ledger: unknown; original_ocr: unknown }>;
  missing_core_fields?: string[];
  error_code?: string;
  error_message?: string;
  elapsed_seconds?: number;
}

export interface BatchEnrichJobStatus {
  job_id: string;
  schema_version: string;
  backend: 'offline' | 'deepseek';
  ocr_engine?: string;
  redact_sensitive?: boolean;
  status: 'running' | 'completed' | 'paused' | 'stopped' | 'failed';
  created_at: string;
  finished_at: string | null;
  total_entities: number;
  processed_entities: number;
  enriched_entities: number;
  failed_entities: number;
  conflicts_entities: number;
  review_entities?: number;
  redacted_total?: number;
  redacted_pricing_total?: number;
  protected_pricing_items_total?: number;
  total_pages_planned?: number;
  processed_pages?: number;
  ocr_native_pages: number;
  ocr_cached_pages: number;
  ocr_called_pages: number;
  llm_called: number;
  estimated_spent_cny: number;
  current_title: string;
  current_stage?: string;
  current_page_index?: number;
  current_page_total?: number;
  current_page_filename?: string;
  current_page_no?: number;
  stop_reason: string | null;
  elapsed_seconds?: number;
  results: BatchEnrichEntityResult[];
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
export type WriteScope = 'business_only' | 'business_plus_tech_l1';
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

export interface BidDeliverySummary {
  status: 'refreshed' | 'wps_offline_degraded' | 'offline_original' | string;
  refresh_error_reason?: string | null;
  toc_refresh_pending?: boolean;
  toc_entry_count?: number;
}

export interface SemiFinishedSummary {
  guardrail_status: 'passed' | 'passed_with_warnings' | 'passed_with_high_risk_warnings' | 'blocked' | 'pending';
  guardrail_warnings?: GuardrailWarningsSummary | null;
  bid_delivery?: BidDeliverySummary | null;
  published_via?: 'strict' | 'degraded_fallback' | 'zero_cost_republish' | 'ai_confirmation_revise' | 'ai_draft_continue' | string;
  republished_from_run_id?: string | null;
  write_scope?: WriteScope;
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
  write_scope?: WriteScope;
}

export interface RunDetail extends RunSummary {
  write_scope?: WriteScope;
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
  source?: 'ocr_failure' | 'module_failure' | string;
  dimension?: string;
  basis?:
    | 'bid'
    | 'evidence'
    | 'template_note'
    | 'tender_conflict'
    | 'unresolved_choice'
    | 'layout'
    | 'ocr_only'
    | 'editorial'
    | 'signature_pending'
    | 'unread_scan'
    | 'merged_cell'
    | string;
  tender_citations?: Array<{ source_id: string; quote: string }>;
  tender_reference_unverified?: boolean;
  chapter_label?: string;
  section_label?: string;
  page_no?: number | null;
  page_end?: number | null;
  page_estimated?: boolean;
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
  totals_found?: Array<{ source: string; location: string; yuan: number; wan: number; tax_basis?: string }>;
  canonical_total_yuan?: number | null;
  canonical_total_wan?: number | null;
  ceiling_yuan?: number | null;
  ceiling_wan?: number | null;
  ceiling_source?: string;
  ceiling_basis?: string;
  ceiling_comparison?: string;
  within_ceiling?: boolean | null;
  uppercase_checked?: number;
  uppercase_mismatches?: number;
  cross_table_ok?: boolean;
  arithmetic_tables_checked?: number;
  arithmetic_errors?: number;
  tax_checks_done?: number;
  tax_amount_checks?: number;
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
    source_format?: 'docx' | 'pdf';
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
  pdf_metrics?: {
    page_count: number;
    text_pages: number;
    scanned_pages: number;
    blank_pages: number[];
    toc_entry_count: number;
    bookmark_count: number;
    yellow_highlight_pages: number[];
    field_errors: Array<{ page: number; snippet: string }>;
    front_scanned_ratio: number;
    is_mostly_scanned: boolean;
  } | null;
  checks: FinalBidAuditCheckItem[];
  findings: FinalBidAuditFinding[];
  diff_summary: FinalBidAuditDiffSummary;
}

export type FinalBidAiReviewDimension =
  | 'cross_project_contamination'
  | 'commercial_contradictions'
  | 'technical_scoring_coverage'
  | 'risky_overcommitments'
  | 'performance_and_proof_suitability';

export interface FinalBidAiReviewDimensionSummary {
  dimension: FinalBidAiReviewDimension;
  label: string;
  short_label: string;
  status: 'pass' | 'warning' | 'high_risk';
  summary: string;
  finding_count: number;
  high_count: number;
  medium_count: number;
  low_count: number;
}

export interface FinalBidAiReviewFinding {
  finding_id: string;
  dimension: FinalBidAiReviewDimension;
  dimension_label: string;
  severity: 'high' | 'medium' | 'low';
  title: string;
  location: string;
  evidence_quote: string;
  tender_reference?: string;
  analysis: string;
  suggestion: string;
}

export interface FinalBidAiReviewBillingCny {
  currency: string;
  provider: string;
  model: string;
  pricing_source?: string;
  pricing_tier?: 'peak' | 'off_peak';
  actual_cost_cny: string;
  peak_cost_cny?: string;
  off_peak_saved_cny?: string;
  cache_saved_cny?: string;
  prompt_tokens?: number;
  cache_hit_tokens?: number;
  cache_miss_tokens?: number;
  completion_tokens?: number;
}

export interface FinalBidAiReview {
  schema_version: string;
  review_id: string;
  status: string;
  disclaimer: string;
  reviewed_at: string;
  reviewed_by: string;
  reviewed_by_username?: string;
  model: string;
  provider: string;
  thinking_mode?: string;
  reasoning_effort?: string;
  duration_ms?: number;
  billing_cny?: FinalBidAiReviewBillingCny | null;
  overall_assessment: string;
  risk_level: 'low' | 'medium' | 'high';
  counts: {
    total: number;
    high: number;
    medium: number;
    low: number;
  };
  dimensions: FinalBidAiReviewDimensionSummary[];
  findings: FinalBidAiReviewFinding[];
  coverage?: {
    total_chars: number;
    sent_chars: number;
    coverage_ratio: number;
    truncated: boolean;
    chapters_total: number;
    tables_total: number;
    tables_sent: number;
    pricing_masked_items?: number;
    pricing_masked_tables?: number;
    tender_available: boolean;
    tender_sent_chars: number;
    scanned_pages: number;
    note: string;
  };
  pricing_redaction?: {
    enabled: boolean;
    preflight_verified: boolean;
    masked_items_count: number;
    masked_pricing_tables: number;
    note: string;
  };
}

export interface FinalBidAuditSummary {
  audit_id: string;
  project_id: string;
  source_run_id: string | null;
  version_no: number;
  uploaded_by: string;
  original_filename: string;
  source_format?: 'docx' | 'pdf';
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
  has_ai_review?: boolean;
  ai_review_risk_level?: 'low' | 'medium' | 'high' | null;
  ai_review_finding_count?: number | null;
  ai_review_cost_cny?: string | null;
  ai_reviewed_at?: string | null;
  created_at: string | null;
}

export interface FinalBidAuditDetail extends FinalBidAuditSummary {
  report: FinalBidAuditReport;
  ai_review?: FinalBidAiReview | null;
}

export interface AdminUserItem {
  user_id: string;
  username: string;
  display_name: string;
  role: UserRole;
  active: boolean;
  created_at: string | null;
  updated_at: string | null;
  last_login_at: string | null;
  last_login_ip: string | null;
  password_changed_at: string | null;
  project_count: number;
  run_count: number;
  last_activity_at: string | null;
}

export interface AdminUsersResponse {
  items: AdminUserItem[];
  summary: {
    total: number;
    active_count: number;
    disabled_count: number;
    superadmin_count: number;
    member_count: number;
  };
}

export type AdminAuditCategory =
  | 'all'
  | 'auth'
  | 'admin'
  | 'project'
  | 'run'
  | 'audit_check'
  | 'library'
  | 'assistant';

export interface AdminAuditEventItem {
  event_id: number;
  action: string;
  action_label: string;
  category: string;
  category_label: string;
  tone: 'success' | 'danger' | 'warning' | 'info' | 'muted';
  actor_id: string | null;
  actor_username: string;
  actor_display_name: string;
  actor_role: UserRole | null;
  project_id: string | null;
  project_name: string | null;
  run_id: string | null;
  detail_summary: string;
  provenance: Record<string, unknown> | null;
  created_at: string | null;
}

export interface AdminAuditLogsResponse {
  items: AdminAuditEventItem[];
  total: number;
  limit: number;
  offset: number;
  stats: {
    total_all: number;
    today_total: number;
    today_logins: number;
    today_login_failures: number;
    last_24h_total: number;
  };
  actors: Array<{
    user_id: string;
    username: string;
    display_name: string;
    role: UserRole;
    active: boolean;
  }>;
}

export interface AdminRequestLogItem {
  time: string | null;
  event: string;
  request_id: string | null;
  trace_id: string | null;
  span_id: string | null;
  route: string;
  http_status: number;
  elapsed_ms: number;
  project_id: string | null;
  run_id: string | null;
  artifact_role: string | null;
}

export interface AdminRequestLogsResponse {
  items: AdminRequestLogItem[];
  total_scanned: number;
  summary: {
    count: number;
    errors_5xx: number;
    errors_4xx: number;
    avg_elapsed_ms: number;
  };
  observability: {
    events: string;
    spans: string;
    otel_export?: string;
  };
}

// Standalone Final Bid Audit Center (zero-library + intranet OCR proof & performance audit)
export interface StandaloneAuditCapabilities {
  wps_configured: boolean;
  wps_reason: string | null;
  active_ocr_engine?: 'deepseek' | 'dashscope' | 'intranet_paddle' | string;
  ocr_ready?: boolean;
  ocr_label?: string;
  intranet_ocr_configured: boolean;
  intranet_ocr_ok: boolean;
  intranet_ocr_engine: string;
  intranet_ocr_device: string;
}

export type StandaloneLlmAuditStatus =
  | 'ok'
  | 'done'
  | 'completed'
  | 'success'
  | 'passed'
  | 'partial'
  | 'failed'
  | 'offline'
  | 'unreachable'
  | 'skipped'
  | 'disabled'
  | 'pending'
  | 'not_run'
  | 'transport_error'
  | 'response_invalid'
  | (string & {});

export interface StandaloneLlmAuditModuleMeta {
  status?: StandaloneLlmAuditStatus;
  cost_cny?: number;
  duration_ms?: number;
  pages_sent?: number;
  error?: string;
  error_code?: string | null;
  call_id?: string;
  unverified_citation_findings?: number;
  main_sources_sent?: number;
  main_sources_truncated?: boolean;
  technical_spec_pages_sent?: number;
  checked_summary?: string;
  finding_count?: number;
}

export interface StandaloneLlmAuditMeta {
  schema_version?: string;
  enabled: boolean;
  status: StandaloneLlmAuditStatus;
  model?: string | null;
  modules_ok?: number;
  modules_total?: number;
  modules_failed?: number;
  modules_skipped?: number;
  modules_total_all?: number;
  total_cost_cny?: number;
  duration_ms?: number;
  error_code?: string | null;
  modules?: Record<string, StandaloneLlmAuditModuleMeta>;
}

export interface StandaloneTenderCriteria {
  schema_version?: string;
  filename?: string;
  read_meta?: Record<string, unknown> & {
    format?: string;
    pages?: number;
    ocr_pages?: number;
    ocr_status?: string;
  };
  llm_extraction?: {
    enabled?: boolean;
    status?: string;
    model?: string | null;
    error?: string | null;
    error_code?: string | null;
    cached?: boolean;
    duration_ms?: number | null;
  };
  lot_ceilings?: Array<{ lot: string; ceiling_yuan: number; ceiling_wan: number }>;
  is_multi_lot?: boolean;
  project_name?: string;
  tender_code?: string | null;
  ceiling_yuan?: number | null;
  ceiling_wan?: number | null;
  price_terms?: {
    ceiling_yuan?: number;
    basis?: string;
    comparison?: string;
    quote?: string;
    separate_tax_amount_quote?: string;
  };
  bid_deadline?: string | null;
  bid_deadline_time?: string | null;
  announcement_date?: string | null;
  performance_requirements?: {
    has_requirement?: boolean;
    since_date?: string | null;
    since_expr?: string;
    min_amount_wan?: number | null;
    min_count?: number | null;
    required_proofs?: string[];
    required_proof_labels?: string[];
    proof_match_mode?: 'any' | 'all';
    scope_keywords?: string[];
    scope_summary?: string;
    requires_pm_match?: boolean;
    excerpts?: string[];
  };
  credit_requirements?: {
    required_sites?: string[];
    excerpts?: string[];
  };
  personnel_requirements?: {
    required_roles?: string[];
    cert_keywords?: string[];
    social_security_months?: number | null;
    social_security_mode?: 'any_in_window' | 'consecutive' | 'unspecified' | string;
    requires_id_card?: boolean;
    excerpts?: string[];
  };
  qualification_requirements?: {
    keywords?: string[];
    excerpts?: string[];
  };
  technical_spec_requirements?: {
    has_product_param_requirements: boolean;
    key_params: string[];
  };
  disqualification_excerpts?: string[];
  scoring_excerpts?: string[];
}

export interface StandaloneProofPerformanceItem {
  item_id: string;
  title: string;
  client: string;
  source_mode: 'table_and_ocr' | 'table_only' | 'ocr_only' | string;
  claimed_amount_wan: number | null;
  ocr_amount_wan: number | null;
  effective_amount_wan: number | null;
  claimed_date: string | null;
  ocr_date: string | null;
  effective_date: string | null;
  proof_types: string[];
  proof_labels: string[];
  missing_proofs: string[];
  missing_proof_labels: string[];
  date_status: 'pass' | 'fail' | 'unknown';
  amount_status: 'pass' | 'fail' | 'unknown';
  table_match_status: 'pass' | 'fail' | 'warning' | 'unknown';
  proof_bundle_status: 'pass' | 'warning' | 'unknown';
  keyword_relevance: 'high' | 'medium' | 'low' | 'unknown';
  matched_keywords: string[];
  verdict: 'preliminary_pass' | 'needs_review' | 'likely_unqualified';
  fail_reasons: string[];
  warn_reasons: string[];
  locations: string[];
  redacted_excerpts: string[];
  amount_evidence?: 'normal' | 'ocr_conflict' | 'basis_difference' | string;
  scope_support?: string;
  scope_evidence_gap?: string;
  scope_review?: boolean;
}

export interface StandaloneProofAudit {
  schema_version?: string;
  reference_date?: string;
  reference_date_note?: string;
  ocr?: {
    enabled: boolean;
    engine: string;
    model?: string;
    endpoint_configured: boolean;
    status: string;
    candidates_total: number;
    candidates_selected: number;
    technical_param_ocr_enabled?: boolean;
    skipped_technical_diagrams?: number;
    failed_locations?: string[];
    recognized_count: number;
    cached_count: number;
    failed_count: number;
    estimated_cny?: number;
    unreachable: boolean;
    message: string;
  };
  llm_audit?: StandaloneLlmAuditMeta;
  performance?: {
    counts: {
      total: number;
      preliminary_pass: number;
      needs_review: number;
      likely_unqualified: number;
    };
    items: StandaloneProofPerformanceItem[];
  };
  qualifications?: Array<{
    doc_label: string;
    doc_category?: 'expiring_cert' | 'license_no_expiry' | 'financial_audit' | 'other';
    audit_year?: number | null;
    has_three_statements?: boolean | null;
    has_cpa_seal_or_sign?: boolean | null;
    is_insolvent?: boolean | null;
    net_assets_summary?: string;
    location: string;
    valid_through: string | null;
    status: 'pass' | 'expired' | 'expiring_soon' | 'unknown' | 'warning' | 'fail';
    note: string;
    redacted_excerpt: string;
  }>;
  credit_screenshots?: Array<{
    site: string;
    location: string;
    query_date: string | null;
    status: 'pass' | 'stale' | 'abnormal' | 'unknown';
    note: string;
    redacted_excerpt: string;
  }>;
  personnel?: Array<{
    role: string;
    name: string;
    location: string;
    matched_cert_count: number;
    matched_ss_count: number;
    ss_months: string[];
    status: 'pass' | 'warning' | 'fail' | 'unknown';
    notes: string[];
  }>;
  findings?: FinalBidAuditFinding[];
}

export interface StandaloneAuditVersionSummary {
  audit_id: string;
  case_id: string;
  version_no: number;
  uploaded_by: string;
  original_filename: string;
  source_format: 'docx' | 'pdf';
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
  ceiling_yuan?: number | null;
  ceiling_source?: string;
  bid_deadline_date: string | null;
  bid_deadline_source?: string;
  ceiling_is_manual?: boolean;
  bid_deadline_is_manual?: boolean;
  notes: string;
  ocr_status: string;
  ocr_recognized_count: number;
  perf_total: number;
  perf_pass: number;
  perf_review: number;
  perf_unqualified: number;
  has_ai_review: boolean;
  ai_review_risk_level: 'low' | 'medium' | 'high' | null;
  ai_review_finding_count: number | null;
  ai_review_cost_cny: string | null;
  ai_reviewed_at: string | null;
  created_at: string | null;
}

export interface StandaloneAuditVersionDetail extends StandaloneAuditVersionSummary {
  report: FinalBidAuditReport;
  proof_audit: StandaloneProofAudit;
  ai_review?: FinalBidAiReview | null;
}

export interface StandaloneTenderFileMeta {
  file_id: string;
  filename: string;
  role: 'main' | 'attachment';
  format: string;
  size_bytes: number;
  pages?: number;
  ocr_pages?: number;
}

export interface StandaloneAuditCaseSummary {
  case_id: string;
  owner_user_id: string;
  owner_username: string;
  title: string;
  tender_filename: string | null;
  has_tender: boolean;
  tender_file_count?: number;
  tender_files?: StandaloneTenderFileMeta[];
  company_name_hint: string;
  ceiling_wan: number | null;
  ceiling_yuan?: number | null;
  ceiling_source?: string;
  bid_deadline_date: string | null;
  bid_deadline_source?: string;
  ceiling_is_manual?: boolean;
  bid_deadline_is_manual?: boolean;
  tender_code: string | null;
  has_performance_req: boolean;
  created_at: string | null;
  updated_at: string | null;
  version_count: number;
  latest_audit: StandaloneAuditVersionSummary | null;
  harvest_status?: 'none' | 'partial' | 'full' | 'empty';
  harvested_material_count?: number;
  harvestable_total_count?: number;
  harvestable_recommended_count?: number;
  harvested_via_same_source?: boolean;
}

export interface StandaloneAuditProgressStep {
  key: string;
  label: string;
  status: 'pending' | 'running' | 'done' | 'skipped' | 'warning' | 'failed';
  detail: string;
}

export interface StandaloneAuditProgress {
  found: boolean;
  progress_id: string;
  status?: 'running' | 'completed' | 'failed';
  mode?: 'create' | 'revision' | string;
  title?: string;
  bid_filename?: string;
  case_id?: string | null;
  audit_id?: string | null;
  version_no?: number | null;
  overall_status?: FinalBidAuditStatus | null;
  blocker_count?: number | null;
  warning_count?: number | null;
  info_count?: number | null;
  phase?: string;
  percent?: number;
  label?: string;
  detail?: string;
  ocr_done?: number;
  ocr_total?: number;
  ocr_cached?: number;
  ocr_estimated_cny?: number;
  llm_modules?: Record<string, string>;
  llm_module_details?: Record<string, string>;
  steps?: StandaloneAuditProgressStep[];
  elapsed_ms?: number;
  error?: string | null;
}

export interface StandaloneAuditAsyncAccepted {
  accepted: true;
  progress_id: string;
  status: 'running';
  mode: 'create' | 'revision';
  title: string;
  bid_filename: string;
  case_id: string | null;
}

export interface StandaloneAuditCaseDetail {
  case: StandaloneAuditCaseSummary & {
    tender_criteria: StandaloneTenderCriteria;
  };
  versions: StandaloneAuditVersionSummary[];
  active_audit: StandaloneAuditVersionDetail | null;
}

// ---------------------------------------------------------------------------
// Tender Rapid Unpack & Division-of-Labor Workbench (/app/tender-unpack)
// ---------------------------------------------------------------------------

export interface TenderUnpackDisqualItem {
  category: string;
  clause: string;
  owner_role: string;
  source_location: string;
  source_quote?: string;
}

export interface TenderUnpackHardGateItem {
  dimension: '资质准入' | '人员社保' | '业绩财务' | '限制前提' | string;
  title: string;
  impact: string;
  source_location?: string;
  source_quote?: string;
}

export interface TenderUnpackPrepItem {
  prep_id: string;
  material_name: string;
  detail: string;
  owner_role: string;
  mandatory: boolean;
  source_tags: string[];
  source_hints: string[];
}

export interface TenderUnpackScoreCheck {
  total_score: number | null;
  expected_total: number;
  status: 'ok' | 'mismatch' | 'unknown' | string;
  group_totals: Array<{ section: string; score: number; count: number }>;
  message: string;
}

export interface TenderUnpackConsistencyCheck {
  severity: 'high' | 'warning' | string;
  kind: 'unit_conflict' | 'qty_conflict' | string;
  title: string;
  detail: string;
}

export interface TenderUnpackScoringItem {
  section: string;
  item_name: string;
  max_score: number | null;
  criteria_summary: string;
  evidence_needed: string;
  owner_role: string;
  source_location?: string;
  source_quote?: string;
}

export interface TenderUnpackQualificationItem {
  item_name: string;
  requirement: string;
  mandatory: boolean;
  owner_role: string;
}

export interface TenderUnpackFormatItem {
  form_name: string;
  must_stamp: boolean;
  must_sign_legal_rep: boolean;
  note: string;
}

export interface TenderUnpackKeyFacts {
  project_name: string;
  tender_code: string | null;
  purchaser: string;
  agency: string;
  project_location: string;
  ceiling_wan: number | null;
  ceiling_note: string;
  bid_bond_wan: number | null;
  bid_bond_note: string;
  announcement_date: string | null;
  bid_deadline: string | null;
  bid_deadline_time?: string | null;
  bid_validity_days: string;
  service_period: string;
  warranty_period: string;
  subcontract_policy: string;
  consortium_policy: string;
  payment_terms: string;
  delivery_requirement: string;
}

export interface TenderUnpackResult {
  schema_version: string;
  key_facts: TenderUnpackKeyFacts;
  hard_gates?: TenderUnpackHardGateItem[];
  prep_items?: TenderUnpackPrepItem[];
  score_check?: TenderUnpackScoreCheck;
  consistency_checks?: TenderUnpackConsistencyCheck[];
  disqualification_items: TenderUnpackDisqualItem[];
  scoring_items: TenderUnpackScoringItem[];
  qualification_checklist: TenderUnpackQualificationItem[];
  performance_summary: Record<string, any>;
  personnel_summary: Record<string, any>;
  credit_summary: Record<string, any>;
  required_formats: TenderUnpackFormatItem[];
  risk_alerts: string[];
  coverage_notices?: string[];
  tender_criteria?: StandaloneTenderCriteria;
  llm_meta?: {
    enabled?: boolean;
    status?: string;
    model?: string;
    cost_cny?: number;
    duration_ms?: number;
    input_chars?: number;
    full_verbatim?: boolean;
    error?: string;
  };
}

export interface TenderUnpackSummary {
  unpack_id: string;
  owner_user_id: string;
  owner_username: string | null;
  status?: 'running' | 'completed' | 'failed';
  progress_id?: string | null;
  error_message?: string | null;
  title: string;
  project_name: string;
  tender_code: string | null;
  ceiling_wan: number | null;
  bid_deadline_date: string | null;
  announcement_date: string | null;
  primary_filename: string;
  tender_files: StandaloneTenderFileMeta[];
  hard_gate_count?: number;
  prep_count?: number;
  disqualification_count: number;
  scoring_count: number;
  qualification_count: number;
  format_count: number;
  risk_alert_count: number;
  llm_status: string;
  llm_cost_cny: number;
  created_at: string | null;
  updated_at: string | null;
}

export interface TenderUnpackDetail extends TenderUnpackSummary {
  result: TenderUnpackResult | null;
}

export interface TenderUnpackProgress {
  found: boolean;
  progress_id: string;
  status?: 'running' | 'completed' | 'failed';
  phase?: string;
  percent?: number;
  label?: string;
  detail?: string;
  elapsed_ms?: number;
  steps?: StandaloneAuditProgressStep[];
  error?: string | null;
}

// ---------------------------------------------------------------------------
// Audit-to-Library Reverse Harvesting ("审标即建库")
// ---------------------------------------------------------------------------

export interface AuditHarvestCandidate {
  harvest_id: string;
  kind: 'qualification' | 'performance' | 'personnel';
  category: string;
  title: string;
  group_key: string;
  group_title: string;
  audit_status: string;
  audit_status_label?: string;
  recommended: boolean;
  already_in_library: boolean;
  existing_material_id: string | null;
  duplicate_in_batch?: boolean;
  duplicate_of_harvest_id?: string | null;
  same_logical_in_library?: boolean;
  same_logical_in_batch?: boolean;
  same_logical_note?: string;
  valid_through: string | null;
  pages: number[];
  page_count?: number;
  truncated?: boolean;
  location: string;
  summary: string;
  filename: string;
  format: string;
  size_bytes: number;
  sha256: string;
  tags: string[];
}

export interface AuditHarvestSkippedItem {
  kind: 'qualification' | 'performance' | 'personnel';
  title: string;
  location: string;
  reason: string;
}

export interface AuditHarvestPreviewResponse {
  case_id: string;
  audit_id: string;
  source_filename: string;
  actor_role: string;
  target_status: 'active' | 'pending_review';
  total_count: number;
  new_count: number;
  recommended_count?: number;
  already_in_library_count: number;
  duplicate_in_batch_count?: number;
  skipped_count?: number;
  skipped_items?: AuditHarvestSkippedItem[];
  items: AuditHarvestCandidate[];
}

export interface AuditHarvestCommitResponse {
  case_id: string;
  audit_id: string;
  created_count: number;
  dedup_skipped_count: number;
  error_count: number;
  target_status: 'active' | 'pending_review';
  created: Array<{ harvest_id: string; title: string; category: string; material_id: string; status: string }>;
  dedup_skipped: Array<{ harvest_id: string; title: string; material_id: string | null; reason: string }>;
  errors: Array<{ harvest_id: string; title: string; error: string }>;
}

export interface AuditHarvestBatchItem extends AuditHarvestCandidate {
  batch_item_id: string;
  case_id: string;
  audit_id: string;
  case_title: string;
  source_filename: string;
}

export interface AuditHarvestBatchCaseSummary {
  case_id: string;
  audit_id: string;
  case_title: string;
  source_filename: string;
  total_count: number;
  recommended_count: number;
  skipped_count: number;
  error?: string | null;
}

export interface AuditHarvestBatchSkippedItem extends AuditHarvestSkippedItem {
  case_id: string;
  case_title: string;
}

export interface AuditHarvestBatchPreviewResponse {
  target_status: 'active' | 'pending_review';
  case_count: number;
  total_count: number;
  new_count: number;
  recommended_count: number;
  already_in_library_count: number;
  duplicate_in_batch_count: number;
  logical_duplicate_count: number;
  skipped_count: number;
  cases: AuditHarvestBatchCaseSummary[];
  items: AuditHarvestBatchItem[];
  skipped_items: AuditHarvestBatchSkippedItem[];
  case_errors: Array<{ case_id: string; audit_id: string; case_title: string; error: string }>;
}

// ---------------------------------------------------------------------------
// Last-Mile Delivery Toolbox (/app/tools)
// ---------------------------------------------------------------------------

export interface DualCompareFinding {
  severity: 'blocker' | 'warning' | 'info';
  category: string;
  title: string;
  location: string;
  detail: string;
  suggestion: string;
}

export interface DualComparePageItem {
  page: number;
  has_text: boolean;
  has_red_seal: boolean;
  has_riding_seal: boolean;
  is_blank: boolean;
  missing_seal: boolean;
  cue: string;
  excerpt: string;
}

export interface DualCompareResponse {
  record_id?: string | null;
  overall_status: 'pass' | 'warning' | 'fail';
  word_filename: string;
  pdf_filename: string;
  summary: {
    word_chapters: number;
    word_tables: number;
    pdf_pages: number;
    pdf_text_pages: number;
    pdf_is_pure_scan: boolean;
    stamped_pages_count: number;
    riding_seal_pages_count: number;
    blank_pages_count: number;
    missing_seal_count: number;
    missing_headings_count: number;
    amount_diff_count: number;
    blocker_count: number;
    warning_count: number;
  };
  stamped_pages: number[];
  riding_seal_pages: number[];
  blank_pages: number[];
  missing_seal_pages: Array<{ page: number; cue: string; excerpt: string }>;
  findings: DualCompareFinding[];
  pages: DualComparePageItem[];
}

export interface DeliveryToolOutput {
  output_id: string;
  label: string;
  filename: string;
  media_type: string;
  size_bytes: number;
  available: boolean;
}

export interface WpsTocChangeItem {
  status: 'page_changed' | 'added' | 'removed' | 'unchanged';
  title: string;
  old_page: string | null;
  new_page: string | null;
  level: number | null;
}

export interface WpsFieldTypeSummary {
  field_type: string;
  label: string;
  total: number;
  changed: number;
}

export interface WpsFieldChangeSample {
  location: '正文' | '页眉' | '页脚';
  field_type: string;
  label: string;
  instruction: string;
  before: string;
  after: string;
}

export interface WpsBodyDiffSample {
  index: number;
  before: string;
  after: string;
}

export interface WpsSkippedRiskyField {
  field_type: string;
  label: string;
  count: number;
}

export interface WpsChangeReport {
  schema_version: 1;
  original_docx_bytes: number;
  refreshed_docx_bytes: number;
  refreshed_pdf_bytes: number;
  original_page_count: number | null;
  refreshed_page_count: number | null;
  page_delta: number | null;
  toc: {
    has_toc: boolean;
    original_count: number;
    refreshed_count: number;
    page_changed_count: number;
    added_count: number;
    removed_count: number;
    unchanged_count: number;
    truncated: boolean;
    items: WpsTocChangeItem[];
  };
  fields: {
    total_count: number;
    changed_count: number;
    by_type: WpsFieldTypeSummary[];
    changed_samples: WpsFieldChangeSample[];
    changed_samples_truncated: boolean;
    skipped_risky_types: WpsSkippedRiskyField[];
  };
  body_text: {
    unchanged: boolean;
    original_paragraph_count: number;
    refreshed_paragraph_count: number;
    changed_paragraph_count: number;
    changed_samples: WpsBodyDiffSample[];
  };
  operations: string[];
  parse_warning: string | null;
}

export interface WpsDeliverResponse {
  record_id?: string | null;
  outputs?: DeliveryToolOutput[];
  status: string;
  error_reason: string | null;
  page_count: number | null;
  toc_entry_count: number | null;
  field_errors: Array<{ page: number; snippet: string }>;
  refreshed_docx_bytes?: number | null;
  refreshed_pdf_bytes?: number | null;
  original_docx_bytes?: number | null;
  change_report?: WpsChangeReport | null;
  docx_download_id?: string | null;
  pdf_download_id?: string | null;
}

export interface CompressBidResponse {
  record_id?: string | null;
  outputs?: DeliveryToolOutput[];
  filename: string;
  output_filename: string;
  format: 'docx' | 'pdf';
  original_bytes: number;
  compressed_bytes: number;
  saved_bytes: number;
  saved_pct: number;
  images_seen: number;
  images_compressed: number;
  download_id: string;
}

export type DeliveryToolType = 'dual_compare' | 'wps_deliver' | 'compress';

export interface DeliveryToolActiveTask {
  task_id: string;
  tool_type: DeliveryToolType;
  title: string;
  status: 'running' | 'completed' | 'warning' | 'failed';
  started_at: string;
  elapsed_ms: number;
  record_id?: string | null;
  error?: string | null;
}

export interface DeliveryToolRecordSummary {
  record_id: string;
  owner_user_id: string;
  owner_username?: string | null;
  tool_type: DeliveryToolType;
  title: string;
  status: 'completed' | 'warning' | 'failed';
  summary: Record<string, any>;
  outputs: DeliveryToolOutput[];
  created_at: string;
}

export interface DeliveryToolRecordDetail extends DeliveryToolRecordSummary {
  result: Record<string, any>;
}

export interface HandoffFileSummary {
  filename: string;
  size_bytes: number;
}

export interface AuditHandoffPreview {
  source_kind: 'project_run' | 'delivery_tool';
  source_label: string;
  title: string;
  bid_file: HandoffFileSummary;
  tender_files: HandoffFileSummary[];
  from_project_id?: string;
  from_run_id?: string;
  from_delivery_record_id?: string;
  from_delivery_output_id?: string;
}

export interface DeliveryHandoffPreview {
  source_kind: 'project_run';
  source_label: string;
  project_id: string;
  project_name: string;
  run_id: string;
  bid_file: HandoffFileSummary;
}
