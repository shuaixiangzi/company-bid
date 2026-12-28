import type {
  AdminAuditCategory,
  AdminAuditLogsResponse,
  AdminRequestLogsResponse,
  AdminUserItem,
  AdminUsersResponse,
  ArchiveExportRequest,
  ArchiveExportTemplate,
  ArchiveEntityFacetsResponse,
  ArchiveEntityListResponse,
  ArchiveEntityPagesResponse,
  ArchiveEntitySummary,
  ArchiveContractSubItem,
  BatchEnrichEstimateResponse,
  BatchEnrichJobStatus,
  ContractPersonnelRoleInput,
  ContractSubItemInput,
  DriveSyncPreviewResponse,
  DriveSyncRootsResponse,
  EntityPersonnelRolesResponse,
  MonthlySocialSecurityResponse,
  PackageCardUpdatePayload,
  PdfPageRoleUpdateResponse,
  PersonnelComplianceAlertsResponse,
  PersonnelResumeExtractResponse,
  ArchiveIntakeAnalysis,
  ArchiveIntakeGroupInput,
  ArchiveIntakeReceipt,
  ArchiveIntakeSession,
  ArchiveSearchResult,
  AuthUser,
  BatchMaterialStatusResponse,
  CompanyArchiveSummary,
  CompanyProfile,
  WritingHabitCreatePayload,
  WritingHabitExtractResponse,
  WritingHabitItem,
  WritingHabitPatchPayload,
  WritingHabitSamplePayload,
  WritingHabitsResponse,
  LetterTemplateCreatePayload,
  LetterTemplateExtractResponse,
  LetterTemplateItem,
  LetterTemplatePatchPayload,
  LetterTemplateSamplePayload,
  LetterTemplatesResponse,
  DeliverableFile,
  FinalBidAuditDetail,
  FinalBidAuditSummary,
  AuditHarvestBatchPreviewResponse,
  AuditHarvestCommitResponse,
  AuditHarvestPreviewResponse,
  AuditHandoffPreview,
  CompressBidResponse,
  DeliveryHandoffPreview,
  DeliveryToolActiveTask,
  DeliveryToolRecordDetail,
  DeliveryToolRecordSummary,
  DeliveryToolType,
  DualCompareResponse,
  StandaloneAuditAsyncAccepted,
  StandaloneAuditCapabilities,
  StandaloneAuditCaseDetail,
  StandaloneAuditCaseSummary,
  StandaloneAuditProgress,
  StandaloneAuditVersionDetail,
  TenderUnpackDetail,
  TenderUnpackProgress,
  TenderUnpackSummary,
  WpsDeliverResponse,
  InputPurpose,
  LibraryHealth,
  MaterialCategory,
  MaterialDetail,
  MaterialStatus,
  MaterialSummary,
  NodeKey,
  PreWritingQuestionsResponse,
  ProjectConfirmationPayload,
  ProjectConfirmationResponse,
  ProjectInputItem,
  ProjectSummary,
  RunDetail,
  RunDiagnostics,
  RunPipeline,
  RunSummary,
  SemiFinishedBackend,
  TeamNotificationsResponse,
  TenderEmbeddedFile,
  TenderEmbeddedSelection,
  TenderPageComposition,
  WriteScope,
} from './types';
import type { AssistantAction, AssistantDetail, AssistantMessage, AssistantQuestionReply, AssistantThread } from './assistantTypes';

export class ApiError extends Error {
  status: number;
  code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
  }
}

export const OCR_RECOVERY_REQUIRED_MESSAGE = '这些招标原件有历史扫描识别记录，本项目未能核实全部来源，已暂停自动识别。请联系管理员核对原件版本与历史记录。';

const ERROR_MESSAGES: Record<string, string> = {
  SEMI_FINISHED_TENDER_OCR_RECOVERY_REQUIRED: OCR_RECOVERY_REQUIRED_MESSAGE,
  invalid_credentials: '用户名或密码错误，请核对后重试。',
  authentication_required: '登录状态已失效，请重新登录。',
  login_rate_limited: '登录尝试过于频繁，请 1 分钟后再试。',
  origin_rejected: '请求来源校验未通过，请通过工作台同源地址访问。',
  not_found: '目标资源不存在，或当前账号无权访问。',
  conflict: '数据已被更新或当前状态不允许此操作，请刷新后重试。',
  checkpoint_invalid: '检查点完整性校验未通过，请使用修复子运行重新执行。',
  fork_prefix_unavailable: '所选节点之前的前置检查点不完整，无法从该节点派生重跑。',
  model_response_source_unavailable: '请选择使用同一招标主件的历史真实模型运行。',
  repair_unavailable: '当前运行状态不支持检查点修复操作。',
  request_too_large: '请求内容超过大小限制。',
  invalid_request: '提交的参数格式不符合要求，请检查输入项。',
  service_error: '服务端处理异常，请稍后重试或联系超级管理员排查。',
  PROJECT_PAYMENT_UPLOAD_UNBOUND: '社保凭证文件尚未绑定到表单项，请重新选择上传。',
  PROJECT_PAYMENT_IMAGE_INVALID: '社保凭证仅支持 PNG 或 JPG 图片格式。',
};

let onUnauthorized: (() => void) | null = null;

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  onUnauthorized = handler;
}

export function generateIdempotencyKey(prefix = 'cmd'): string {
  const bytes = new Uint8Array(12);
  if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
    crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  return `${prefix}_${hex}`;
}

/**
 * Keeps one stable Idempotency-Key across rapid double-clicks or retries of the same payload,
 * resetting automatically once the payload changes or the operation succeeds.
 */
export class IdempotentKeyTracker {
  private signature = '';
  private key = '';

  forPayload(prefix: string, payload: unknown): string {
    const nextSig = `${prefix}:${JSON.stringify(payload)}`;
    if (nextSig !== this.signature || !this.key) {
      this.signature = nextSig;
      this.key = generateIdempotencyKey(prefix);
    }
    return this.key;
  }

  reset(): void {
    this.signature = '';
    this.key = '';
  }
}

function humanizeFastApiValidationMessage(raw: string): string {
  const msg = raw.trim();
  if (!msg) return '';
  if (/^field required$/i.test(msg)) return '必填项缺失（Field required）';
  if (/^value is not a valid /i.test(msg)) return `取值格式不正确（${msg}）`;
  if (/^input should be /i.test(msg)) return `输入不符合要求（${msg}）`;
  if (/^string should /i.test(msg)) return `文本格式不符合要求（${msg}）`;
  return msg;
}

function formatFastApiValidationDetail(detail: unknown[]): string {
  const parts: string[] = [];
  for (const item of detail) {
    if (!item || typeof item !== 'object') continue;
    const record = item as { loc?: unknown[]; msg?: string };
    const locParts = Array.isArray(record.loc)
      ? record.loc.filter((seg) => typeof seg === 'string' || typeof seg === 'number').map(String)
      : [];
    const prefix = locParts.length > 1 && ['body', 'query', 'path', 'header', 'cookie'].includes(locParts[0])
      ? locParts.slice(1)
      : locParts;
    const locPath = prefix
      .map((seg, idx) => (/^\d+$/.test(seg) && idx > 0 ? `[${seg}]` : seg))
      .join('.');
    const msg = humanizeFastApiValidationMessage(typeof record.msg === 'string' ? record.msg : '');
    const line = locPath && msg ? `${locPath}：${msg}` : msg || locPath;
    if (line) parts.push(line);
  }
  return parts.join('；');
}

async function parseError(response: Response): Promise<ApiError> {
  let code = 'service_error';
  let message = '';
  try {
    const body = (await response.json()) as {
      detail?: unknown;
      error?: { code?: string; message?: string };
    };
    if (body?.error?.code) {
      code = body.error.code;
    } else if (typeof body?.detail === 'string') {
      code = body.detail;
    } else if (Array.isArray(body?.detail) && code === 'service_error') {
      code = 'invalid_request';
    }
    if (body?.error?.message) {
      message = body.error.message;
    }
    if (!message && Array.isArray(body?.detail)) {
      const summary = formatFastApiValidationDetail(body.detail.slice(0, 3));
      message = summary
        ? `提交的参数未通过校验：${summary}${body.detail.length > 3 ? `；等共 ${body.detail.length} 项` : ''}`
        : '提交的参数未通过校验，请检查输入项后重试。';
    }
  } catch {
    // Fallback to HTTP status code mapping below.
  }
  if (!message) {
    message = ERROR_MESSAGES[code] || `操作失败（HTTP ${response.status}）`;
  }
  return new ApiError(response.status, code, message);
}

async function requestResponse(
  path: string,
  options: RequestInit = {},
  { suppressAuthRedirect = false } = {},
): Promise<Response> {
  const headers = new Headers(options.headers);
  if (options.body && !(options.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  const response = await fetch(path, {
    credentials: 'same-origin',
    ...options,
    headers,
  });
  if (!response.ok) {
    const error = await parseError(response);
    if (response.status === 401 && !suppressAuthRedirect && onUnauthorized) {
      onUnauthorized();
    }
    throw error;
  }
  return response;
}

async function request<T>(path: string, options: RequestInit = {}, config = {}): Promise<T> {
  const response = await requestResponse(path, options, config);
  if (response.status === 204) {
    return undefined as T;
  }
  const contentType = response.headers.get('content-type') || '';
  if (contentType.includes('application/json')) {
    return (await response.json()) as T;
  }
  return (await response.text()) as unknown as T;
}

function downloadName(response: Response, fallback = '公司档案汇总.docx'): string {
  const disposition = response.headers.get('content-disposition') || '';
  const encoded = /filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)/i.exec(disposition)?.[1]?.trim().replace(/^"|"$/g, '');
  const quoted = /filename\s*=\s*"([^"]+)"/i.exec(disposition)?.[1];
  const bare = /filename\s*=\s*([^;]+)/i.exec(disposition)?.[1]?.trim().replace(/^"|"$/g, '');
  let filename = quoted || bare || fallback;
  if (encoded) {
    try {
      filename = decodeURIComponent(encoded);
    } catch {
      // The plain filename remains usable if its encoded counterpart is malformed.
    }
  }
  return (filename || fallback).replace(/[\\/]/g, '_');
}

export async function downloadAuthenticatedFile(url: string, fallbackName?: string): Promise<void> {
  const response = await fetch(url, { credentials: 'include' });
  if (!response.ok) {
    throw await parseError(response);
  }
  const blob = await response.blob();
  const filename = downloadName(response, fallbackName?.trim() || '下载文件');
  const objectUrl = URL.createObjectURL(blob);
  try {
    const link = document.createElement('a');
    link.href = objectUrl;
    link.download = filename;
    link.rel = 'noopener';
    link.style.display = 'none';
    document.body.appendChild(link);
    link.click();
    link.remove();
  } finally {
    URL.revokeObjectURL(objectUrl);
  }
}

export interface StandaloneAuditCaseCreatePayload {
  bidFile?: File | null;
  tenderFile?: File | null;
  tenderFiles?: File[];
  title?: string;
  companyNameHint?: string;
  ceilingWan?: string;
  bidDeadline?: string;
  runWps?: boolean;
  runProofOcr?: boolean;
  notes?: string;
  progressId?: string;
  fromUnpackId?: string;
  fromProjectId?: string;
  fromRunId?: string;
  fromDeliveryRecordId?: string;
  fromDeliveryOutputId?: string;
  handoffFilename?: string;
  handoffSizeBytes?: number;
  asyncMode?: boolean;
}

export interface StandaloneAuditRevisionPayload {
  bidFile: File;
  tenderFile?: File | null;
  tenderFiles?: File[];
  companyNameHint?: string;
  ceilingWan?: string;
  bidDeadline?: string;
  runWps?: boolean;
  runProofOcr?: boolean;
  notes?: string;
  progressId?: string;
  asyncMode?: boolean;
}

function buildStandaloneAuditCaseForm(payload: StandaloneAuditCaseCreatePayload): FormData {
  const form = new FormData();
  if (payload.bidFile) form.append('bid_file', payload.bidFile);
  if (payload.tenderFiles && payload.tenderFiles.length > 0) {
    for (const tf of payload.tenderFiles) {
      form.append('tender_files', tf, tf.name);
    }
  } else if (payload.tenderFile) {
    form.append('tender_file', payload.tenderFile);
  }
  if (payload.title?.trim()) form.append('title', payload.title.trim());
  if (payload.companyNameHint?.trim()) form.append('company_name_hint', payload.companyNameHint.trim());
  if (payload.ceilingWan?.trim()) form.append('ceiling_wan', payload.ceilingWan.trim());
  if (payload.bidDeadline?.trim()) form.append('bid_deadline', payload.bidDeadline.trim());
  form.append('run_wps', payload.runWps === false ? 'false' : 'true');
  form.append('run_proof_ocr', payload.runProofOcr === false ? 'false' : 'true');
  if (payload.notes?.trim()) form.append('notes', payload.notes.trim());
  if (payload.progressId?.trim()) form.append('progress_id', payload.progressId.trim());
  if (payload.fromUnpackId?.trim()) form.append('from_unpack_id', payload.fromUnpackId.trim());
  if (payload.fromProjectId?.trim()) form.append('from_project_id', payload.fromProjectId.trim());
  if (payload.fromRunId?.trim()) form.append('from_run_id', payload.fromRunId.trim());
  if (payload.fromDeliveryRecordId?.trim()) form.append('from_delivery_record_id', payload.fromDeliveryRecordId.trim());
  if (payload.fromDeliveryOutputId?.trim()) form.append('from_delivery_output_id', payload.fromDeliveryOutputId.trim());
  if (payload.asyncMode) form.append('async_mode', 'true');
  return form;
}

function buildStandaloneAuditRevisionForm(payload: StandaloneAuditRevisionPayload): FormData {
  const form = new FormData();
  form.append('bid_file', payload.bidFile);
  if (payload.tenderFiles && payload.tenderFiles.length > 0) {
    for (const tf of payload.tenderFiles) {
      form.append('tender_files', tf, tf.name);
    }
  } else if (payload.tenderFile) {
    form.append('tender_file', payload.tenderFile);
  }
  if (payload.companyNameHint?.trim()) form.append('company_name_hint', payload.companyNameHint.trim());
  if (payload.ceilingWan?.trim()) form.append('ceiling_wan', payload.ceilingWan.trim());
  if (payload.bidDeadline?.trim()) form.append('bid_deadline', payload.bidDeadline.trim());
  form.append('run_wps', payload.runWps === false ? 'false' : 'true');
  form.append('run_proof_ocr', payload.runProofOcr === false ? 'false' : 'true');
  if (payload.notes?.trim()) form.append('notes', payload.notes.trim());
  if (payload.progressId?.trim()) form.append('progress_id', payload.progressId.trim());
  if (payload.asyncMode) form.append('async_mode', 'true');
  return form;
}

const assistantPath = '/company/assistant';
const assistantThreads = `${assistantPath}/chat/threads`;
const assistantThread = (id: string) => `${assistantThreads}/${encodeURIComponent(id)}`;

export const api = {
  // Auth
  me(): Promise<AuthUser> {
    return request<AuthUser>('/auth/me', { method: 'GET' }, { suppressAuthRedirect: true });
  },
  login(username: string, password: string): Promise<AuthUser> {
    return request<AuthUser>(
      '/auth/login',
      { method: 'POST', body: JSON.stringify({ username, password }) },
      { suppressAuthRedirect: true },
    );
  },
  logout(): Promise<void> {
    return request<void>('/auth/logout', { method: 'POST' }, { suppressAuthRedirect: true });
  },

  // Company profile & library
  getCompanyProfile(): Promise<CompanyProfile> {
    return request<CompanyProfile>('/company/profile');
  },
  getCompanyArchiveSummary(): Promise<CompanyArchiveSummary> {
    return request<CompanyArchiveSummary>('/company/archive-summary');
  },
  updateCompanyProfile(payload: {
    expected_revision: number;
    fields: Record<string, string>;
    sources?: Record<string, string>;
    source_note?: string;
  }): Promise<CompanyProfile> {
    return request<CompanyProfile>('/company/profile', {
      method: 'PUT',
      body: JSON.stringify(payload),
    });
  },
  listWritingHabits(enabledOnly = false): Promise<WritingHabitsResponse> {
    const q = enabledOnly ? '?enabled_only=true' : '';
    return request<WritingHabitsResponse>(`/company/writing-habits${q}`);
  },
  createWritingHabit(payload: WritingHabitCreatePayload): Promise<WritingHabitItem> {
    return request<WritingHabitItem>('/company/writing-habits', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },
  updateWritingHabit(habitId: string, payload: WritingHabitPatchPayload): Promise<WritingHabitItem> {
    return request<WritingHabitItem>(`/company/writing-habits/${encodeURIComponent(habitId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    });
  },
  deleteWritingHabit(habitId: string): Promise<void> {
    return request<void>(`/company/writing-habits/${encodeURIComponent(habitId)}`, {
      method: 'DELETE',
    });
  },
  resetWritingHabits(): Promise<WritingHabitsResponse> {
    return request<WritingHabitsResponse>('/company/writing-habits/reset-defaults', {
      method: 'POST',
    });
  },
  async downloadWritingHabitSampleDocx(payload: WritingHabitSamplePayload): Promise<{ blob: Blob; filename: string }> {
    const response = await requestResponse('/company/writing-habits/sample-docx', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
    const blob = await response.blob();
    const disp = response.headers.get('Content-Disposition') || '';
    const m = disp.match(/filename\*=UTF-8''([^;]+)/i);
    const filename = m ? decodeURIComponent(m[1]) : `写标样例-${payload.title || '习惯'}.docx`;
    return { blob, filename };
  },
  extractWritingHabitFromDocx(file: File, userHint?: string): Promise<WritingHabitExtractResponse> {
    const form = new FormData();
    if (userHint && userHint.trim()) {
      form.append('user_hint', userHint.trim());
    }
    form.append('file', file, file.name);
    return request<WritingHabitExtractResponse>('/company/writing-habits/extract-from-docx', {
      method: 'POST',
      body: form,
    });
  },
  listLetterTemplates(enabledOnly = false): Promise<LetterTemplatesResponse> {
    const q = enabledOnly ? '?enabled_only=true' : '';
    return request<LetterTemplatesResponse>(`/company/letter-templates${q}`);
  },
  createLetterTemplate(payload: LetterTemplateCreatePayload): Promise<LetterTemplateItem> {
    return request<LetterTemplateItem>('/company/letter-templates', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },
  updateLetterTemplate(templateId: string, payload: LetterTemplatePatchPayload): Promise<LetterTemplateItem> {
    return request<LetterTemplateItem>(`/company/letter-templates/${encodeURIComponent(templateId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    });
  },
  deleteLetterTemplate(templateId: string): Promise<void> {
    return request<void>(`/company/letter-templates/${encodeURIComponent(templateId)}`, {
      method: 'DELETE',
    });
  },
  resetLetterTemplates(): Promise<LetterTemplatesResponse> {
    return request<LetterTemplatesResponse>('/company/letter-templates/reset-defaults', {
      method: 'POST',
    });
  },
  async downloadLetterTemplateSampleDocx(payload: LetterTemplateSamplePayload): Promise<{ blob: Blob; filename: string }> {
    const response = await requestResponse('/company/letter-templates/sample-docx', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
    const blob = await response.blob();
    const disp = response.headers.get('Content-Disposition') || '';
    const m = disp.match(/filename\*=UTF-8''([^;]+)/i);
    const filename = m ? decodeURIComponent(m[1]) : `${payload.title || '函件模板'}-样稿预览.docx`;
    return { blob, filename };
  },
  extractLetterTemplateFromDocx(file: File, userHint?: string): Promise<LetterTemplateExtractResponse> {
    const form = new FormData();
    if (userHint && userHint.trim()) {
      form.append('user_hint', userHint.trim());
    }
    form.append('file', file, file.name);
    return request<LetterTemplateExtractResponse>('/company/letter-templates/extract-from-docx', {
      method: 'POST',
      body: form,
    });
  },
  extractPersonnelResume(
    file: File,
    opts?: { person_name_hint?: string; user_hint?: string },
  ): Promise<PersonnelResumeExtractResponse> {
    const form = new FormData();
    if (opts?.person_name_hint?.trim()) {
      form.append('person_name_hint', opts.person_name_hint.trim());
    }
    if (opts?.user_hint?.trim()) {
      form.append('user_hint', opts.user_hint.trim());
    }
    form.append('file', file, file.name);
    return request<PersonnelResumeExtractResponse>('/company/personnel-resume/extract', {
      method: 'POST',
      body: form,
    });
  },
  getLibraryHealth(): Promise<LibraryHealth> {
    return request<LibraryHealth>('/company/library/health');
  },
  listMaterials(opts?: { limit?: number; offset?: number }): Promise<MaterialSummary[]> {
    const params = new URLSearchParams();
    if (opts?.limit) params.set('limit', String(opts.limit));
    if (opts?.offset) params.set('offset', String(opts.offset));
    const q = params.toString();
    return request<MaterialSummary[]>(`/company/materials${q ? `?${q}` : ''}`);
  },
  listArchiveEntities(params?: {
    category?: string;
    sub_type?: string;
    status?: string;
    verification_status?: string;
    missing_flag?: string;
    has_missing?: boolean;
    expiring_only?: boolean;
    year_from?: number;
    year_to?: number;
    amount_min?: number;
    amount_max?: number;
    keyword?: string;
    discipline_tag?: string;
    employment_status?: string;
    dispatch_status?: string;
    personnel_binding?: 'pending' | 'bound' | 'unassigned';
    person_name?: string;
    person_role?: string;
    include_resigned?: boolean;
    sort_by?: string;
    page?: number;
    page_size?: number;
  }): Promise<ArchiveEntityListResponse> {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(params || {})) {
      if (v !== undefined && v !== null && v !== '') qs.set(k, String(v));
    }
    const q = qs.toString();
    return request<ArchiveEntityListResponse>(`/company/entities${q ? `?${q}` : ''}`);
  },
  getArchiveEntityFacets(hotSinceYear = 2023): Promise<ArchiveEntityFacetsResponse> {
    return request<ArchiveEntityFacetsResponse>(`/company/entities/facets?hot_since_year=${hotSinceYear}`);
  },
  getArchiveEntityPersonnelRoles(entityId: string): Promise<EntityPersonnelRolesResponse> {
    return request<EntityPersonnelRolesResponse>(
      `/company/entities/${encodeURIComponent(entityId)}/personnel-roles`,
    );
  },
  replaceArchiveEntityPersonnelRoles(
    entityId: string,
    roles: ContractPersonnelRoleInput[],
  ): Promise<EntityPersonnelRolesResponse> {
    return request<EntityPersonnelRolesResponse>(
      `/company/entities/${encodeURIComponent(entityId)}/personnel-roles`,
      { method: 'PUT', body: JSON.stringify({ roles }) },
    );
  },
  updateArchiveEntityCard(
    entityId: string,
    payload: PackageCardUpdatePayload,
  ): Promise<{ entity: ArchiveEntitySummary | null; updated_materials: number }> {
    return request(`/company/entities/${encodeURIComponent(entityId)}/card`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    });
  },
  batchVerifyArchiveEntities(payload: {
    entity_ids: string[];
    verification_status?: 'human_verified' | 'ai_extracted';
    review_note?: string | null;
  }): Promise<{
    updated_entities: number;
    updated_materials: number;
    skipped_entities: string[];
    verification_status: 'human_verified' | 'ai_extracted';
    entity_ids: string[];
  }> {
    return request('/company/entities/batch-verify', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },
  updateArchiveEntityPageRoles(
    entityId: string,
    payload: { document_id: string; pages: Array<{ page_no: number; page_role: string }> },
  ): Promise<PdfPageRoleUpdateResponse> {
    return request<PdfPageRoleUpdateResponse>(`/company/entities/${encodeURIComponent(entityId)}/pages/roles`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    });
  },
  uploadPersonnelSocialSecurity(
    groupKey: string,
    file: File,
    metadata: { social_security_period: string; deactivate_previous: boolean; source_note?: string },
  ): Promise<MonthlySocialSecurityResponse> {
    const form = new FormData();
    form.append('metadata', JSON.stringify(metadata));
    form.append('file', file, file.name);
    return request<MonthlySocialSecurityResponse>(
      `/company/personnel-groups/${encodeURIComponent(groupKey)}/social-security`,
      { method: 'POST', body: form },
    );
  },
  getDriveSyncRoots(): Promise<DriveSyncRootsResponse> {
    return request<DriveSyncRootsResponse>('/company/archive/drive-sync/roots');
  },
  previewDriveSync(payload: {
    source_path: string;
    ledger_path?: string | null;
    hot_since_year?: number;
    hot_only?: boolean;
    include_unclassified?: boolean;
  }): Promise<DriveSyncPreviewResponse> {
    return request<DriveSyncPreviewResponse>('/company/archive/drive-sync/preview', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },
  applyDriveSync(payload: {
    source_path: string;
    ledger_path?: string | null;
    hot_since_year?: number;
    hot_only?: boolean;
    include_unclassified?: boolean;
  }): Promise<DriveSyncPreviewResponse> {
    return request<DriveSyncPreviewResponse>('/company/archive/drive-sync/apply', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },
  estimateBatchEnrichment(payload: {
    entity_ids?: string[] | null;
    category?: string;
    hot_since_year?: number;
    only_unverified?: boolean;
    include_ai_extracted?: boolean;
    limit?: number;
    full_ocr_limit?: number;
    ocr_engine?: 'auto' | 'intranet_paddle' | 'dashscope' | 'deepseek' | 'offline';
    redact_sensitive?: boolean;
  }): Promise<BatchEnrichEstimateResponse> {
    return request<BatchEnrichEstimateResponse>('/company/archive/batch-enrich/estimate', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },
  startBatchEnrichment(payload: {
    entity_ids?: string[] | null;
    category?: string;
    hot_since_year?: number;
    only_unverified?: boolean;
    include_ai_extracted?: boolean;
    limit?: number;
    full_ocr_limit?: number;
    ocr_engine?: 'auto' | 'intranet_paddle' | 'dashscope' | 'deepseek' | 'offline';
    redact_sensitive?: boolean;
  }): Promise<BatchEnrichJobStatus> {
    return request<BatchEnrichJobStatus>('/company/archive/batch-enrich/start', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },
  listBatchEnrichmentJobs(limit = 10): Promise<{ items: BatchEnrichJobStatus[] }> {
    return request<{ items: BatchEnrichJobStatus[] }>(`/company/archive/batch-enrich/jobs?limit=${limit}`);
  },
  getBatchEnrichmentJob(jobId: string): Promise<BatchEnrichJobStatus> {
    return request<BatchEnrichJobStatus>(`/company/archive/batch-enrich/jobs/${encodeURIComponent(jobId)}`);
  },
  stopBatchEnrichmentJob(jobId: string): Promise<{ job_id: string; stop_requested: boolean }> {
    return request(`/company/archive/batch-enrich/jobs/${encodeURIComponent(jobId)}/stop`, {
      method: 'POST',
    });
  },
  getArchiveEntityPages(
    entityId: string,
    opts?: { page?: number; page_size?: number; include_text?: boolean },
  ): Promise<ArchiveEntityPagesResponse> {
    const qs = new URLSearchParams();
    if (opts?.page) qs.set('page', String(opts.page));
    if (opts?.page_size) qs.set('page_size', String(opts.page_size));
    if (opts?.include_text) qs.set('include_text', '1');
    const q = qs.toString();
    return request<ArchiveEntityPagesResponse>(
      `/company/entities/${encodeURIComponent(entityId)}/pages${q ? `?${q}` : ''}`,
    );
  },
  entityDocumentPagePreviewUrl(entityId: string, documentId: string, pageNo: number, maxEdge = 1200): string {
    return `/company/entities/${encodeURIComponent(entityId)}/documents/${encodeURIComponent(documentId)}/pages/${pageNo}/preview?max_edge=${maxEdge}`;
  },
  replaceArchiveEntitySubItems(
    entityId: string,
    subItems: ContractSubItemInput[],
  ): Promise<{ entity_id: string; revision: number; count: number; sub_items: ArchiveContractSubItem[] }> {
    return request(`/company/entities/${encodeURIComponent(entityId)}/sub-items`, {
      method: 'PUT',
      body: JSON.stringify({ sub_items: subItems }),
    });
  },
  getPersonnelComplianceAlerts(opts?: {
    window_days?: number;
    ss_stale_days?: number;
    include_resigned?: boolean;
  }): Promise<PersonnelComplianceAlertsResponse> {
    const qs = new URLSearchParams();
    if (opts?.window_days) qs.set('window_days', String(opts.window_days));
    if (opts?.ss_stale_days) qs.set('ss_stale_days', String(opts.ss_stale_days));
    if (opts?.include_resigned) qs.set('include_resigned', '1');
    const q = qs.toString();
    return request<PersonnelComplianceAlertsResponse>(`/company/personnel/compliance-alerts${q ? `?${q}` : ''}`);
  },
  getMaterial(materialId: string): Promise<MaterialDetail> {
    return request<MaterialDetail>(`/company/materials/${materialId}`);
  },
  materialFileUrl(materialId: string, opts?: { version?: number; download?: boolean; thumb?: boolean }): string {
    const params = new URLSearchParams();
    if (opts?.version) params.set('version', String(opts.version));
    if (opts?.download) params.set('download', '1');
    if (opts?.thumb && !opts?.download) params.set('thumb', '1');
    const query = params.toString();
    return `/company/materials/${materialId}/file${query ? `?${query}` : ''}`;
  },
  batchUpdateMaterialStatus(payload: {
    items: Array<{ material_id: string; expected_version: number }>;
    status: MaterialStatus;
    source_note?: string;
  }): Promise<BatchMaterialStatusResponse> {
    return request<BatchMaterialStatusResponse>('/company/materials/batch-status', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },
  uploadMaterial(file: File, metadata: Record<string, unknown>): Promise<MaterialSummary> {
    const form = new FormData();
    form.append('metadata', JSON.stringify(metadata));
    form.append('file', file, file.name);
    return request<MaterialSummary>('/company/materials', { method: 'POST', body: form });
  },
  uploadMaterialVersion(
    materialId: string,
    file: File,
    metadata: Record<string, unknown>,
  ): Promise<MaterialSummary> {
    const form = new FormData();
    form.append('metadata', JSON.stringify(metadata));
    form.append('file', file, file.name);
    return request<MaterialSummary>(`/company/materials/${materialId}/versions`, {
      method: 'POST',
      body: form,
    });
  },
  patchMaterial(materialId: string, payload: Record<string, unknown>): Promise<MaterialSummary> {
    return request<MaterialSummary>(`/company/materials/${materialId}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    });
  },
  updatePersonnelGroupStatus(
    groupKey: string,
    payload: {
      employment_status: string;
      dispatch_status: string;
      current_project?: string | null;
      available_after?: string | null;
      source_note?: string | null;
    },
  ): Promise<{ group_key: string; total_count: number; updated_count: number; personnel_status: Record<string, string> }> {
    return request(`/company/personnel-groups/${encodeURIComponent(groupKey)}/status`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    });
  },
  renameMaterialGroup(
    groupKey: string,
    payload: {
      group_title: string;
      category?: MaterialCategory | null;
      source_note?: string | null;
    },
  ): Promise<{ group_key: string; group_title: string; total_count: number; updated_count: number }> {
    return request(`/company/material-groups/${encodeURIComponent(groupKey)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    });
  },
  queueMaterialIngest(materialId: string, version?: number): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>(`/company/materials/${materialId}/ingest`, {
      method: 'POST',
      body: JSON.stringify(version ? { version } : {}),
    });
  },

  createArchiveIntake(files: File[], instruction: string): Promise<ArchiveIntakeSession> {
    const form = new FormData();
    for (const file of files) form.append('files', file, file.name);
    if (instruction) form.append('instruction', instruction);
    return request<ArchiveIntakeSession>(`${assistantPath}/intake/sessions`, { method: 'POST', body: form });
  },
  analyzeArchiveIntake(
    sessionId: string,
    payload: { confirm_ocr: boolean; instruction: string | null },
  ): Promise<ArchiveIntakeAnalysis> {
    return request<ArchiveIntakeAnalysis>(`${assistantPath}/intake/sessions/${encodeURIComponent(sessionId)}/analyze`, {
      method: 'POST', body: JSON.stringify(payload),
    });
  },
  commitArchiveIntake(
    sessionId: string,
    payload: { mark_human_verified: boolean; groups: ArchiveIntakeGroupInput[] },
  ): Promise<ArchiveIntakeReceipt> {
    return request<ArchiveIntakeReceipt>(`${assistantPath}/intake/sessions/${encodeURIComponent(sessionId)}/commit`, {
      method: 'POST', body: JSON.stringify(payload),
    });
  },
  searchArchive(query: string): Promise<ArchiveSearchResult> {
    return request<ArchiveSearchResult>(`${assistantPath}/search`, {
      method: 'POST', body: JSON.stringify({ query }),
    });
  },
  inspectArchiveTemplate(file: File, groupKeys: string[]): Promise<ArchiveExportTemplate> {
    const form = new FormData();
    form.append('file', file, file.name);
    form.append('group_keys', JSON.stringify(groupKeys));
    return request<ArchiveExportTemplate>(`${assistantPath}/export/inspect-template`, { method: 'POST', body: form });
  },
  async exportArchiveWord(payload: ArchiveExportRequest): Promise<{ blob: Blob; filename: string }> {
    const response = await requestResponse(`${assistantPath}/export/docx`, {
      method: 'POST', body: JSON.stringify(payload),
    });
    return { blob: await response.blob(), filename: downloadName(response) };
  },

  assistantList(): Promise<{ threads: AssistantThread[] }> {
    return request(assistantThreads);
  },
  assistantCreate(): Promise<{ thread: AssistantThread }> {
    return request(assistantThreads, { method: 'POST', body: '{}' });
  },
  assistantDetail(id: string): Promise<AssistantDetail> {
    return request(assistantThread(id));
  },
  assistantRename(id: string, title: string): Promise<{ thread: AssistantThread }> {
    return request(assistantThread(id), { method: 'PATCH', body: JSON.stringify({ title }) });
  },
  assistantSetPricingAccess(
    id: string,
    allowProtectedPricingDetail: boolean,
  ): Promise<{ thread_id: string; state: AssistantDetail['state'] }> {
    return request(`${assistantThread(id)}/pricing-access`, {
      method: 'PATCH',
      body: JSON.stringify({ allow_protected_pricing_detail: allowProtectedPricingDetail }),
    });
  },
  assistantDelete(id: string): Promise<void> {
    return request(assistantThread(id), { method: 'DELETE' });
  },
  assistantSend(id: string, content: string, files: File[]): Promise<{
    user_message: AssistantMessage; assistant_message: AssistantMessage; stream_url: string;
  }> {
    const body = new FormData();
    body.append('content', content);
    for (const file of files) body.append('files', file, file.name);
    return request(`${assistantThread(id)}/messages`, { method: 'POST', body });
  },
  assistantAnswer(id: string, questionId: string, reply: AssistantQuestionReply): Promise<AssistantDetail> {
    return request(`${assistantThread(id)}/questions/${encodeURIComponent(questionId)}/answer`, {
      method: 'POST', body: JSON.stringify(reply),
    });
  },
  assistantAction(id: string, action: AssistantAction): Promise<AssistantDetail> {
    return request(`${assistantThread(id)}/actions`, { method: 'POST', body: JSON.stringify(action) });
  },

  listNotifications(params?: { limit?: number; unread_only?: boolean }): Promise<TeamNotificationsResponse> {
    const query = new URLSearchParams();
    if (params?.limit) query.set('limit', String(params.limit));
    if (params?.unread_only) query.set('unread_only', 'true');
    const suffix = query.toString() ? `?${query.toString()}` : '';
    return request<TeamNotificationsResponse>(`/notifications${suffix}`);
  },
  markNotificationsRead(payload: { notification_ids?: string[]; all?: boolean }): Promise<{ unread_count: number }> {
    return request<{ unread_count: number }>('/notifications/read', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },
  assistantCancel(id: string): Promise<AssistantDetail> {
    return request(`${assistantThread(id)}/cancel`, { method: 'POST' });
  },
  assistantEvents(id: string, after: number): string {
    return `${assistantThread(id)}/events?after=${encodeURIComponent(after)}`;
  },

  // Projects & inputs
  listProjects(): Promise<ProjectSummary[]> {
    return request<ProjectSummary[]>('/projects');
  },
  createProject(name: string): Promise<ProjectSummary> {
    return request<ProjectSummary>('/projects', {
      method: 'POST',
      body: JSON.stringify({ name }),
    });
  },
  getProject(projectId: string): Promise<ProjectSummary> {
    return request<ProjectSummary>(`/projects/${projectId}`);
  },
  updateProject(projectId: string, name: string, expectedRevision: number): Promise<ProjectSummary> {
    return request<ProjectSummary>(`/projects/${projectId}`, {
      method: 'PATCH',
      body: JSON.stringify({ name, expected_revision: expectedRevision }),
    });
  },
  deleteProject(projectId: string, expectedRevision: number): Promise<void> {
    return request<void>(`/projects/${projectId}?expected_revision=${expectedRevision}`, {
      method: 'DELETE',
    });
  },
  listProjectInputs(projectId: string): Promise<ProjectInputItem[]> {
    return request<ProjectInputItem[]>(`/projects/${projectId}/inputs`);
  },
  getTenderPageComposition(projectId: string, inputId: string, signal: AbortSignal): Promise<TenderPageComposition> {
    return request<TenderPageComposition>(`/projects/${projectId}/inputs/${inputId}/page-composition`, { signal });
  },
  listTenderEmbeddedFiles(
    projectId: string,
    inputId: string,
    signal: AbortSignal,
  ): Promise<{ items: TenderEmbeddedFile[] }> {
    return request<{ items: TenderEmbeddedFile[] }>(
      `/projects/${projectId}/inputs/${inputId}/embedded`,
      { signal },
    );
  },
  tenderEmbeddedDownloadUrl(projectId: string, inputId: string, sha256: string): string {
    return `/projects/${projectId}/inputs/${inputId}/embedded/${encodeURIComponent(sha256)}/download`;
  },
  uploadProjectInput(
    projectId: string,
    file: File,
    purpose: InputPurpose,
  ): Promise<ProjectInputItem> {
    const form = new FormData();
    form.append('purpose', purpose);
    form.append('file', file, file.name);
    return request<ProjectInputItem>(`/projects/${projectId}/inputs`, {
      method: 'POST',
      body: form,
    });
  },
  deleteProjectInput(projectId: string, inputId: string): Promise<void> {
    return request<void>(`/projects/${projectId}/inputs/${inputId}`, { method: 'DELETE' });
  },

  // Runs & commands
  listRuns(projectId: string): Promise<RunSummary[]> {
    return request<RunSummary[]>(`/projects/${projectId}/runs`);
  },
  startRun(
    projectId: string,
    payload: {
      tender_input_id: string;
      tender_attachment_input_ids?: string[];
      tender_embedded_files?: TenderEmbeddedSelection[];
      supplement_input_ids: string[];
      pipeline?: RunPipeline;
      backend?: SemiFinishedBackend;
      write_scope?: WriteScope;
      allow_protected_pricing_detail?: boolean;
      source_unpack_id?: string;
      reuse_model_responses_from_run_id?: string;
      pause_before_writing?: boolean;
      stop_after_node?: NodeKey;
    },
    idempotencyKey: string,
  ): Promise<RunSummary> {
    return request<RunSummary>(`/projects/${projectId}/runs`, {
      method: 'POST',
      headers: { 'Idempotency-Key': idempotencyKey },
      body: JSON.stringify(payload),
    });
  },
  getRun(projectId: string, runId: string): Promise<RunDetail> {
    return request<RunDetail>(`/projects/${projectId}/runs/${runId}`);
  },
  cancelRun(
    projectId: string,
    runId: string,
    expectedRevision: number,
    idempotencyKey: string,
  ): Promise<RunSummary> {
    return request<RunSummary>(`/projects/${projectId}/runs/${runId}/cancel`, {
      method: 'POST',
      headers: { 'Idempotency-Key': idempotencyKey },
      body: JSON.stringify({ expected_revision: expectedRevision }),
    });
  },
  resumeRun(
    projectId: string,
    runId: string,
    expectedRevision: number,
    idempotencyKey: string,
  ): Promise<RunSummary> {
    return request<RunSummary>(`/projects/${projectId}/runs/${runId}/resume`, {
      method: 'POST',
      headers: { 'Idempotency-Key': idempotencyKey },
      body: JSON.stringify({ expected_revision: expectedRevision }),
    });
  },
  stepRun(
    projectId: string,
    runId: string,
    expectedRevision: number,
    stopAfterNode: NodeKey,
    idempotencyKey: string,
  ): Promise<RunSummary> {
    return request<RunSummary>(`/projects/${projectId}/runs/${runId}/step`, {
      method: 'POST',
      headers: { 'Idempotency-Key': idempotencyKey },
      body: JSON.stringify({
        expected_revision: expectedRevision,
        stop_after_node: stopAfterNode,
      }),
    });
  },
  rerunFrom(
    projectId: string,
    runId: string,
    expectedRevision: number,
    fromNode: NodeKey,
    idempotencyKey: string,
  ): Promise<RunSummary> {
    return request<RunSummary>(`/projects/${projectId}/runs/${runId}/rerun`, {
      method: 'POST',
      headers: { 'Idempotency-Key': idempotencyKey },
      body: JSON.stringify({
        expected_revision: expectedRevision,
        from_node: fromNode,
      }),
    });
  },
  repairRun(
    projectId: string,
    runId: string,
    expectedRevision: number,
    idempotencyKey: string,
  ): Promise<RunSummary> {
    return request<RunSummary>(`/projects/${projectId}/runs/${runId}/repair`, {
      method: 'POST',
      headers: { 'Idempotency-Key': idempotencyKey },
      body: JSON.stringify({ expected_revision: expectedRevision }),
    });
  },
  republishRun(
    projectId: string,
    runId: string,
    expectedRevision: number,
    idempotencyKey: string,
    allowDegraded = true,
    applyConfirmation = false,
    revisionMode: 'fast' | 'ai_revise' | 'ai_continue' = 'fast',
  ): Promise<RunSummary> {
    return request<RunSummary>(`/projects/${projectId}/runs/${runId}/republish`, {
      method: 'POST',
      headers: { 'Idempotency-Key': idempotencyKey },
      body: JSON.stringify({
        expected_revision: expectedRevision,
        allow_degraded: allowDegraded,
        ...(applyConfirmation ? { apply_confirmation: true } : {}),
        ...(applyConfirmation && revisionMode === 'ai_revise' ? { revision_mode: 'ai_revise' } : {}),
      }),
    });
  },
  getProjectConfirmation(projectId: string): Promise<ProjectConfirmationResponse> {
    return request<ProjectConfirmationResponse>(`/projects/${projectId}/confirmation`);
  },
  saveProjectConfirmation(
    projectId: string,
    payload: ProjectConfirmationPayload & { expected_revision?: number },
  ): Promise<ProjectConfirmationResponse> {
    return request<ProjectConfirmationResponse>(`/projects/${projectId}/confirmation`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    });
  },
  getPreWritingQuestions(projectId: string, runId: string): Promise<PreWritingQuestionsResponse> {
    return request<PreWritingQuestionsResponse>(
      `/projects/${projectId}/runs/${runId}/pre-writing-questions`,
    );
  },
  submitPreWritingAnswers(
    projectId: string,
    runId: string,
    payload: {
      expected_revision?: number;
      questions_sha256?: string;
      skip: boolean;
      answers?: Record<string, unknown>;
      payment_proof_input_id?: string | null;
    },
    idempotencyKey: string,
  ): Promise<RunSummary> {
    return request<RunSummary>(`/projects/${projectId}/runs/${runId}/pre-writing-answers`, {
      method: 'POST',
      headers: { 'Idempotency-Key': idempotencyKey },
      body: JSON.stringify(payload),
    });
  },
  listRunArtifacts(projectId: string, runId: string): Promise<DeliverableFile[]> {
    return request<DeliverableFile[]>(`/projects/${projectId}/runs/${runId}/artifacts`);
  },
  getRunDiagnostics(projectId: string, runId: string): Promise<RunDiagnostics> {
    return request<RunDiagnostics>(`/projects/${projectId}/runs/${runId}/diagnostics`);
  },
  async fetchDiagnosticText(projectId: string, runId: string, artifactId: string): Promise<string> {
    const response = await fetch(
      `/projects/${projectId}/runs/${runId}/diagnostics/artifacts/${artifactId}`,
      { credentials: 'same-origin' },
    );
    if (!response.ok) {
      throw await parseError(response);
    }
    return response.text();
  },
  listFinalBidAudits(projectId: string): Promise<{ items: FinalBidAuditSummary[] }> {
    return request<{ items: FinalBidAuditSummary[] }>(`/projects/${projectId}/final-audits`);
  },
  getFinalBidAudit(projectId: string, auditId: string): Promise<FinalBidAuditDetail> {
    return request<FinalBidAuditDetail>(`/projects/${projectId}/final-audits/${auditId}`);
  },
  createFinalBidAudit(
    projectId: string,
    file: File,
    options?: {
      sourceRunId?: string | null;
      ceilingWan?: string | null;
      bidDeadline?: string | null;
      runWps?: boolean;
      notes?: string | null;
    },
  ): Promise<FinalBidAuditDetail> {
    const form = new FormData();
    if (options?.sourceRunId) form.append('source_run_id', options.sourceRunId);
    if (options?.ceilingWan && options.ceilingWan.trim()) form.append('ceiling_wan', options.ceilingWan.trim());
    if (options?.bidDeadline && options.bidDeadline.trim()) form.append('bid_deadline', options.bidDeadline.trim());
    form.append('run_wps', options?.runWps === false ? 'false' : 'true');
    if (options?.notes && options.notes.trim()) form.append('notes', options.notes.trim());
    form.append('file', file, file.name);
    return request<FinalBidAuditDetail>(`/projects/${projectId}/final-audits`, {
      method: 'POST',
      body: form,
    });
  },
  finalBidAuditFileUrl(
    projectId: string,
    auditId: string,
    kind: 'source_file' | 'source_docx' | 'source_pdf' | 'refreshed_docx' | 'refreshed_pdf',
  ): string {
    return `/projects/${projectId}/final-audits/${auditId}/files/${kind}`;
  },
  runFinalBidAiReview(
    projectId: string,
    auditId: string,
    options?: { force?: boolean },
  ): Promise<FinalBidAuditDetail> {
    return request<FinalBidAuditDetail>(`/projects/${projectId}/final-audits/${auditId}/ai-review`, {
      method: 'POST',
      body: JSON.stringify({ force: Boolean(options?.force) }),
    });
  },

  // Standalone Final Bid Audit Center (zero-library + intranet OCR proof/performance audit)
  getStandaloneAuditCapabilities(): Promise<StandaloneAuditCapabilities> {
    return request<StandaloneAuditCapabilities>('/standalone-audits/capabilities');
  },
  getStandaloneAuditHandoffPreview(params: {
    fromProjectId?: string;
    fromRunId?: string;
    fromDeliveryRecordId?: string;
    fromDeliveryOutputId?: string;
  }): Promise<AuditHandoffPreview> {
    const qs = new URLSearchParams();
    if (params.fromProjectId?.trim()) qs.set('from_project_id', params.fromProjectId.trim());
    if (params.fromRunId?.trim()) qs.set('from_run_id', params.fromRunId.trim());
    if (params.fromDeliveryRecordId?.trim()) qs.set('from_delivery_record_id', params.fromDeliveryRecordId.trim());
    if (params.fromDeliveryOutputId?.trim()) qs.set('from_delivery_output_id', params.fromDeliveryOutputId.trim());
    return request<AuditHandoffPreview>(`/standalone-audits/handoff-preview?${qs}`);
  },
  listStandaloneAuditCases(): Promise<{ items: StandaloneAuditCaseSummary[] }> {
    return request<{ items: StandaloneAuditCaseSummary[] }>('/standalone-audits/cases');
  },
  getStandaloneAuditCase(caseId: string, auditId?: string): Promise<StandaloneAuditCaseDetail> {
    const query = auditId ? `?audit_id=${encodeURIComponent(auditId)}` : '';
    return request<StandaloneAuditCaseDetail>(`/standalone-audits/cases/${encodeURIComponent(caseId)}${query}`);
  },
  createStandaloneAuditCase(payload: StandaloneAuditCaseCreatePayload): Promise<StandaloneAuditCaseDetail> {
    return request<StandaloneAuditCaseDetail>('/standalone-audits/cases', {
      method: 'POST',
      body: buildStandaloneAuditCaseForm(payload),
    });
  },
  createStandaloneAuditCaseAsync(
    payload: Omit<StandaloneAuditCaseCreatePayload, 'asyncMode'>,
  ): Promise<StandaloneAuditAsyncAccepted> {
    return request<StandaloneAuditAsyncAccepted>('/standalone-audits/cases', {
      method: 'POST',
      body: buildStandaloneAuditCaseForm({ ...payload, asyncMode: true }),
    });
  },
  listActiveStandaloneAuditProgress(): Promise<{ items: StandaloneAuditProgress[] }> {
    return request<{ items: StandaloneAuditProgress[] }>('/standalone-audits/progress/active');
  },
  getStandaloneAuditProgress(progressId: string): Promise<StandaloneAuditProgress> {
    return request<StandaloneAuditProgress>(`/standalone-audits/progress/${encodeURIComponent(progressId)}`);
  },
  dismissStandaloneAuditProgress(
    progressId: string,
  ): Promise<{ ok: boolean; progress_id: string; dismissed: boolean }> {
    return request<{ ok: boolean; progress_id: string; dismissed: boolean }>(
      `/standalone-audits/progress/${encodeURIComponent(progressId)}`,
      { method: 'DELETE' },
    );
  },
  uploadStandaloneAuditRevision(
    caseId: string,
    payload: StandaloneAuditRevisionPayload,
  ): Promise<StandaloneAuditVersionDetail> {
    return request<StandaloneAuditVersionDetail>(`/standalone-audits/cases/${encodeURIComponent(caseId)}/versions`, {
      method: 'POST',
      body: buildStandaloneAuditRevisionForm(payload),
    });
  },
  uploadStandaloneAuditRevisionAsync(
    caseId: string,
    payload: Omit<StandaloneAuditRevisionPayload, 'asyncMode'>,
  ): Promise<StandaloneAuditAsyncAccepted> {
    return request<StandaloneAuditAsyncAccepted>(`/standalone-audits/cases/${encodeURIComponent(caseId)}/versions`, {
      method: 'POST',
      body: buildStandaloneAuditRevisionForm({ ...payload, asyncMode: true }),
    });
  },
  deleteStandaloneAuditCase(caseId: string): Promise<void> {
    return request<void>(`/standalone-audits/cases/${encodeURIComponent(caseId)}`, {
      method: 'DELETE',
    });
  },
  runStandaloneAuditAiReview(
    caseId: string,
    auditId: string,
    options?: { force?: boolean },
  ): Promise<StandaloneAuditVersionDetail> {
    return request<StandaloneAuditVersionDetail>(
      `/standalone-audits/cases/${encodeURIComponent(caseId)}/versions/${encodeURIComponent(auditId)}/ai-review`,
      {
        method: 'POST',
        body: JSON.stringify({ force: Boolean(options?.force) }),
      },
    );
  },
  standaloneAuditFileUrl(
    caseId: string,
    auditId: string,
    kind: 'tender_file' | 'source_file' | 'source_docx' | 'source_pdf' | 'refreshed_docx' | 'refreshed_pdf',
    fileId?: string,
  ): string {
    const base = `/standalone-audits/cases/${encodeURIComponent(caseId)}/versions/${encodeURIComponent(auditId)}/files/${kind}`;
    return fileId ? `${base}?file_id=${encodeURIComponent(fileId)}` : base;
  },
  standaloneAuditExportUrl(
    caseId: string,
    auditId: string,
    format: 'docx' | 'xlsx',
  ): string {
    return `/standalone-audits/cases/${encodeURIComponent(caseId)}/versions/${encodeURIComponent(auditId)}/export?format=${format}`;
  },
  getAuditHarvestPreview(caseId: string, auditId: string): Promise<AuditHarvestPreviewResponse> {
    return request<AuditHarvestPreviewResponse>(
      `/standalone-audits/cases/${encodeURIComponent(caseId)}/versions/${encodeURIComponent(auditId)}/harvest-preview`,
    );
  },
  commitAuditHarvest(
    caseId: string,
    auditId: string,
    harvestIds?: string[],
  ): Promise<AuditHarvestCommitResponse> {
    return request<AuditHarvestCommitResponse>(
      `/standalone-audits/cases/${encodeURIComponent(caseId)}/versions/${encodeURIComponent(auditId)}/harvest`,
      {
        method: 'POST',
        body: JSON.stringify({ harvest_ids: harvestIds ?? null }),
      },
    );
  },
  getAuditHarvestBatchPreview(
    targets: Array<{ case_id: string; audit_id: string }>,
  ): Promise<AuditHarvestBatchPreviewResponse> {
    return request<AuditHarvestBatchPreviewResponse>('/standalone-audits/harvest-batch-preview', {
      method: 'POST',
      body: JSON.stringify({ targets }),
    });
  },

  // Tender Rapid Unpack & Division-of-Labor Workbench
  listTenderUnpacks(): Promise<{ items: TenderUnpackSummary[] }> {
    return request<{ items: TenderUnpackSummary[] }>('/tender-unpack');
  },
  getTenderUnpack(unpackId: string): Promise<TenderUnpackDetail> {
    return request<TenderUnpackDetail>(`/tender-unpack/${encodeURIComponent(unpackId)}`);
  },
  getTenderUnpackProgress(progressId: string): Promise<TenderUnpackProgress> {
    return request<TenderUnpackProgress>(`/tender-unpack/progress/${encodeURIComponent(progressId)}`);
  },
  createTenderUnpack(payload: {
    tenderFiles: File[];
    title?: string;
    runOcr?: boolean;
    progressId?: string;
  }): Promise<TenderUnpackDetail> {
    const form = new FormData();
    for (const f of payload.tenderFiles) {
      form.append('tender_files', f, f.name);
    }
    if (payload.title?.trim()) form.append('title', payload.title.trim());
    form.append('run_ocr', payload.runOcr === false ? 'false' : 'true');
    if (payload.progressId?.trim()) form.append('progress_id', payload.progressId.trim());
    return request<TenderUnpackDetail>('/tender-unpack', {
      method: 'POST',
      body: form,
    });
  },
  deleteTenderUnpack(unpackId: string): Promise<{ ok: boolean; unpack_id: string }> {
    return request<{ ok: boolean; unpack_id: string }>(`/tender-unpack/${encodeURIComponent(unpackId)}`, {
      method: 'DELETE',
    });
  },
  tenderUnpackExportXlsxUrl(unpackId: string): string {
    return `/tender-unpack/${encodeURIComponent(unpackId)}/export-xlsx`;
  },
  createProjectFromTenderUnpack(unpackId: string): Promise<{
    project_id: string;
    project_name: string;
    unpack_id: string;
    imported_files: { input_id: string; filename: string; format: string }[];
    skipped_files: { filename: string; reason: string }[];
  }> {
    return request(`/tender-unpack/${encodeURIComponent(unpackId)}/create-project`, {
      method: 'POST',
    });
  },

  // Last-Mile Delivery Toolbox (/delivery-tools)
  getDeliveryToolsHandoffPreview(params: {
    fromProjectId: string;
    fromRunId: string;
  }): Promise<DeliveryHandoffPreview> {
    const qs = new URLSearchParams();
    qs.set('from_project_id', params.fromProjectId);
    qs.set('from_run_id', params.fromRunId);
    return request<DeliveryHandoffPreview>(`/delivery-tools/handoff-preview?${qs}`);
  },
  runDualCompare(wordFile: File, pdfFile: File): Promise<DualCompareResponse> {
    const form = new FormData();
    form.append('word_file', wordFile, wordFile.name);
    form.append('pdf_file', pdfFile, pdfFile.name);
    return request<DualCompareResponse>('/delivery-tools/dual-compare', { method: 'POST', body: form });
  },
  runWpsDeliver(
    docxFile: File | null,
    handoff?: { fromProjectId: string; fromRunId: string },
  ): Promise<WpsDeliverResponse> {
    const form = new FormData();
    if (docxFile) form.append('docx_file', docxFile, docxFile.name);
    if (handoff) {
      form.append('from_project_id', handoff.fromProjectId);
      form.append('from_run_id', handoff.fromRunId);
    }
    return request<WpsDeliverResponse>('/delivery-tools/wps-deliver', { method: 'POST', body: form });
  },
  runBidCompress(
    bidFile: File | null,
    options?: { maxEdge?: number; jpegQuality?: number; fromProjectId?: string; fromRunId?: string },
  ): Promise<CompressBidResponse> {
    const form = new FormData();
    if (bidFile) form.append('bid_file', bidFile, bidFile.name);
    if (options?.maxEdge) form.append('max_edge', String(options.maxEdge));
    if (options?.jpegQuality) form.append('jpeg_quality', String(options.jpegQuality));
    if (options?.fromProjectId && options?.fromRunId) {
      form.append('from_project_id', options.fromProjectId);
      form.append('from_run_id', options.fromRunId);
    }
    return request<CompressBidResponse>('/delivery-tools/compress', { method: 'POST', body: form });
  },
  deliveryToolDownloadUrl(token: string): string {
    return `/delivery-tools/downloads/${encodeURIComponent(token)}`;
  },
  listDeliveryToolRecords(toolType?: DeliveryToolType): Promise<{ items: DeliveryToolRecordSummary[] }> {
    const q = toolType ? `?tool_type=${encodeURIComponent(toolType)}` : '';
    return request<{ items: DeliveryToolRecordSummary[] }>(`/delivery-tools/records${q}`);
  },
  listActiveDeliveryToolTasks(): Promise<{ items: DeliveryToolActiveTask[] }> {
    return request<{ items: DeliveryToolActiveTask[] }>('/delivery-tools/active');
  },
  getDeliveryToolRecord(recordId: string): Promise<DeliveryToolRecordDetail> {
    return request<DeliveryToolRecordDetail>(`/delivery-tools/records/${encodeURIComponent(recordId)}`);
  },
  deleteDeliveryToolRecord(recordId: string): Promise<{ ok: boolean; record_id: string }> {
    return request<{ ok: boolean; record_id: string }>(`/delivery-tools/records/${encodeURIComponent(recordId)}`, {
      method: 'DELETE',
    });
  },
  deliveryToolRecordOutputUrl(recordId: string, outputId: string): string {
    return `/delivery-tools/records/${encodeURIComponent(recordId)}/outputs/${encodeURIComponent(outputId)}`;
  },

  // Superadmin: User Management & System Logs
  listAdminUsers(): Promise<AdminUsersResponse> {
    return request<AdminUsersResponse>('/admin/users');
  },
  createAdminUser(payload: {
    username: string;
    password: string;
    role: 'member' | 'superadmin';
    display_name?: string;
  }): Promise<AdminUserItem> {
    return request<AdminUserItem>('/admin/users', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },
  updateAdminUser(
    userId: string,
    payload: { display_name?: string; role?: 'member' | 'superadmin'; active?: boolean },
  ): Promise<AdminUserItem> {
    return request<AdminUserItem>(`/admin/users/${encodeURIComponent(userId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    });
  },
  resetAdminUserPassword(userId: string, newPassword: string): Promise<{ user_id: string; username: string; password_changed_at: string | null }> {
    return request<{ user_id: string; username: string; password_changed_at: string | null }>(
      `/admin/users/${encodeURIComponent(userId)}/reset-password`,
      {
        method: 'POST',
        body: JSON.stringify({ new_password: newPassword }),
      },
    );
  },
  listAdminAuditLogs(params?: {
    category?: AdminAuditCategory;
    action?: string;
    actor_id?: string;
    keyword?: string;
    date_from?: string;
    date_to?: string;
    limit?: number;
    offset?: number;
  }): Promise<AdminAuditLogsResponse> {
    const qs = new URLSearchParams();
    if (params?.category && params.category !== 'all') qs.set('category', params.category);
    if (params?.action) qs.set('action', params.action);
    if (params?.actor_id) qs.set('actor_id', params.actor_id);
    if (params?.keyword && params.keyword.trim()) qs.set('keyword', params.keyword.trim());
    if (params?.date_from) qs.set('date_from', params.date_from);
    if (params?.date_to) qs.set('date_to', params.date_to);
    if (params?.limit) qs.set('limit', String(params.limit));
    if (params?.offset) qs.set('offset', String(params.offset));
    const q = qs.toString();
    return request<AdminAuditLogsResponse>(`/admin/logs/audit${q ? `?${q}` : ''}`);
  },
  listAdminRequestLogs(params?: {
    status_group?: 'all' | '2xx' | '4xx' | '5xx';
    route?: string;
    limit?: number;
  }): Promise<AdminRequestLogsResponse> {
    const qs = new URLSearchParams();
    if (params?.status_group && params.status_group !== 'all') qs.set('status_group', params.status_group);
    if (params?.route && params.route.trim()) qs.set('route', params.route.trim());
    if (params?.limit) qs.set('limit', String(params.limit));
    const q = qs.toString();
    return request<AdminRequestLogsResponse>(`/admin/logs/requests${q ? `?${q}` : ''}`);
  },
};
