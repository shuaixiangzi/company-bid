import type {
  ArchiveExportField, ArchiveExportRequest, ArchiveExportTemplate, ArchiveIntakeAnalysis, ArchiveIntakeGroup,
  ArchiveIntakeGroupInput, ArchiveIntakeReceipt, ArchiveIntakeSession, ArchiveSearchMatch, ArchiveSearchPlan,
} from './types';

export type AssistantThreadStatus = 'idle' | 'running' | 'waiting_question' | 'error';
export type AssistantTurnStatus = 'running' | 'waiting_question' | 'completed' | 'stopped' | 'error';

export interface AssistantThread {
  thread_id: string;
  title: string;
  status: AssistantThreadStatus;
  selected_count: number;
  allow_protected_pricing_detail?: boolean;
  pending_ocr?: boolean;
  created_at: string;
  updated_at: string;
}

export interface AssistantAttachment {
  attachment_id: string;
  filename: string;
  kind: 'intake_source' | 'reference_docx';
  size_bytes: number;
  format: string;
  download_url: string;
}

export interface AssistantToolStep {
  tool_call_id?: string;
  tool: string;
  label: string;
  status: string;
  elapsed_ms?: number | null;
  summary?: string;
}

export interface AssistantQuestion {
  id: string;
  header: string;
  question: string;
  detail?: string | null;
  options: Array<{ label: string; description?: string }>;
  multi_select: boolean;
  allow_custom: boolean;
}

export interface AssistantAnswer { id: string; selected: string[]; custom?: string }
export type AssistantQuestionReply = { answers: AssistantAnswer[] } | { cancelled: true };
export interface QuestionPayload {
  request_id: string;
  questions: AssistantQuestion[];
  answers?: AssistantAnswer[];
  cancelled?: boolean;
}

export type OcrQuotePayload = ArchiveIntakeSession & { duplicates?: Array<{ page_id: string; basis: 'sha256' | 'title' }> };
export type AssistantDraftGroup = ArchiveIntakeGroup & { deactivate_material_ids?: string[] };
export type IntakeDraftPayload = Omit<ArchiveIntakeAnalysis, 'groups'> & {
  draft_revision: string;
  groups: AssistantDraftGroup[];
  mark_human_verified?: boolean;
};
export interface SearchResultsPayload {
  plan: ArchiveSearchPlan & { min_amount_wan?: number | null };
  active_filters?: Array<{ key: string; label: string }>;
  retrieval_mode?: string;
  low_confidence?: boolean;
  low_confidence_hint?: string | null;
  relevant_total?: number | null;
  scope_total?: number | null;
  items: ArchiveSearchMatch[];
  total: number;
}
export interface TemplateSettings {
  table_index: number;
  fields: ArchiveExportField[];
  title: string;
  attachment_mode: ArchiveExportRequest['attachment_mode'];
  include_gap_note: boolean;
}
export type TemplateMappingPayload = ArchiveExportTemplate & TemplateSettings & { field_labels?: Partial<Record<ArchiveExportField, string>> };
export interface WordDownloadPayload {
  export_id: string;
  filename: string;
  mode: ArchiveExportRequest['mode'] | 'zip';
  group_count: number;
  file_count?: number;
  size_bytes?: number;
  include_gap_note: boolean;
  download_url: string;
}

export interface MutationDiffItem {
  target?: string;
  field: string;
  before: string;
  after: string;
}

export interface MutationProposalPayload {
  proposal_id: string;
  kind: 'personnel_status' | 'group_action' | 'material_edit' | 'profile_update';
  title: string;
  summary: string;
  severity: 'info' | 'warning' | 'high';
  target_count: number;
  diffs: MutationDiffItem[];
  source_note?: string | null;
  status: 'pending' | 'applied' | 'cancelled';
  receipt?: string;
  notified_team?: boolean;
}

interface CardPayloads {
  question: QuestionPayload;
  ocr_quote: OcrQuotePayload;
  intake_draft: IntakeDraftPayload;
  search_results: SearchResultsPayload;
  template_mapping: TemplateMappingPayload;
  word_download: WordDownloadPayload;
  intake_receipt: ArchiveIntakeReceipt;
  mutation_proposal: MutationProposalPayload;
}
export type AssistantCardOf<K extends keyof CardPayloads> = { card_id: string; kind: K; payload: CardPayloads[K]; resolved: boolean };
export type AssistantCard = { [K in keyof CardPayloads]: AssistantCardOf<K> }[keyof CardPayloads];

export interface AssistantMessage {
  message_id: string;
  seq: number;
  role: 'user' | 'assistant';
  content: string;
  attachments: AssistantAttachment[];
  tool_steps: AssistantToolStep[];
  cards: AssistantCard[];
  turn_status: AssistantTurnStatus;
  created_at: string;
}
export interface AssistantState {
  selected_group_keys: string[];
  active_intake_session_id?: string | null;
  last_search?: { group_keys: string[]; plan: SearchResultsPayload['plan'] } | null;
  active_template?: TemplateMappingPayload | null;
  draft_groups?: AssistantDraftGroup[];
  pending_question?: QuestionPayload | null;
  allow_protected_pricing_detail?: boolean;
}
export interface AssistantDetail {
  thread: AssistantThread;
  messages: AssistantMessage[];
  state: AssistantState;
  event_cursor: number;
}

interface ActionPayloads {
  prepare_draft: { session_id: string };
  confirm_ocr: { session_id: string };
  reject_ocr: { session_id: string };
  patch_draft: { session_id: string; draft_revision: string; groups: ArchiveIntakeGroupInput[] };
  commit_draft: { session_id: string; draft_revision: string; groups: ArchiveIntakeGroupInput[]; mark_human_verified: boolean };
  toggle_selection: { group_key: string };
  select_all_search: { group_keys: string[] };
  clear_selection: Record<string, never>;
  reorder_selection: { group_keys: string[] };
  rerun_search: { plan: Record<string, unknown> };
  patch_template_mapping: TemplateSettings & { template_id: string };
  export_word: { mode: ArchiveExportRequest['mode']; title?: string; attachment_mode?: ArchiveExportRequest['attachment_mode']; include_gap_note?: boolean };
  export_zip: { title?: string };
  confirm_mutation: { proposal_id: string };
  cancel_mutation: { proposal_id: string };
}
export type AssistantAction = { [K in keyof ActionPayloads]: { action: K; card_id?: string; payload: ActionPayloads[K] } }[keyof ActionPayloads];

export interface AssistantStreamUpdate {
  thread_id: string;
  message_id?: string;
  content?: string;
  tool_step?: AssistantToolStep;
  card?: AssistantCard;
  state?: AssistantState;
  status?: AssistantThreadStatus;
  turn_status?: AssistantTurnStatus;
  message?: string;
}
