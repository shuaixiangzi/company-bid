import type {
  ArchiveExportRequest,
  ArchiveExportTemplate,
  ArchiveEntityListResponse,
  ArchiveEntityPagesResponse,
  ArchiveContractSubItem,
  ContractSubItemInput,
  PersonnelComplianceAlertsResponse,
  ArchiveIntakeAnalysis,
  ArchiveIntakeGroupInput,
  ArchiveIntakeReceipt,
  ArchiveIntakeSession,
  ArchiveSearchResult,
  AuthUser,
  BatchMaterialStatusResponse,
  CompanyArchiveSummary,
  CompanyProfile,
  DeliverableFile,
  FinalBidAuditDetail,
  FinalBidAuditSummary,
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

async function parseError(response: Response): Promise<ApiError> {
  let code = 'service_error';
  let message = '';
  try {
    const body = (await response.json()) as {
      detail?: string;
      error?: { code?: string; message?: string };
    };
    if (body?.error?.code) {
      code = body.error.code;
    } else if (typeof body?.detail === 'string') {
      code = body.detail;
    }
    if (body?.error?.message) {
      message = body.error.message;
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

function downloadName(response: Response): string {
  const disposition = response.headers.get('content-disposition') || '';
  const encoded = /filename\*=UTF-8''([^;]+)/i.exec(disposition)?.[1];
  let filename = /filename="([^"]+)"/i.exec(disposition)?.[1] || '公司档案汇总.docx';
  if (encoded) {
    try {
      filename = decodeURIComponent(encoded);
    } catch {
      // The plain filename remains usable if its encoded counterpart is malformed.
    }
  }
  return filename.replace(/[\\/]/g, '_');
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
    missing_flag?: string;
    year_from?: number;
    year_to?: number;
    amount_min?: number;
    amount_max?: number;
    keyword?: string;
    discipline_tag?: string;
    employment_status?: string;
    dispatch_status?: string;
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
    revisionMode: 'fast' | 'ai_revise' = 'fast',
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
    kind: 'source_docx' | 'refreshed_docx' | 'refreshed_pdf',
  ): string {
    return `/projects/${projectId}/final-audits/${auditId}/files/${kind}`;
  },
};
