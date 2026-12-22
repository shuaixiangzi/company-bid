<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { Modal, Tag } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type {
  DeliveryToolOutput,
  DeliveryToolRecordDetail,
  DeliveryToolRecordSummary,
  DeliveryToolType,
  WpsChangeReport,
  WpsDeliverResponse,
  WpsTocChangeItem,
} from '@/api/types';
import Icon from '@/components/Icon.vue';
import { useDeliveryToolTasks } from '@/stores/deliveryToolTasks';
import { useToast } from '@/stores/toast';
import { formatBytes, formatTime } from '@/utils/format';

const route = useRoute();
const router = useRouter();
const toast = useToast();

const {
  wpsFile,
  slimFile,
  slimPreset,
  linkedHandoff,
  wpsLoading,
  wpsActiveTitle,
  wpsLastTitle,
  wpsLastError,
  wpsResult,
  slimLoading,
  slimActiveTitle,
  slimLastTitle,
  slimLastError,
  slimResult,
  lastFinishedEvent,
  serverActiveTasks,
  historyLoading,
  historyError,
  historyTypeFilter,
  historySearch,
  activeHistoryRecordId,
  runningTasks,
  wpsElapsedText,
  slimElapsedText,
  isWpsServerRunning,
  isSlimServerRunning,
  visibleHistoryRecords,
  filteredHistory,
  setWpsFile,
  clearWpsFile,
  setSlimFile,
  clearSlimFile,
  dismissWpsResult,
  dismissSlimResult,
  setLinkedHandoff,
  clearLinkedHandoff,
  startWpsDeliver,
  startBidCompress,
  loadHistory,
  deleteDeliveryToolRecord,
  resetHistoryFilters,
  syncActiveDeliveryTasks,
} = useDeliveryToolTasks();

const showToolModal = ref(false);
const toolModalMode = ref<'wps_deliver' | 'compress'>('wps_deliver');
const wpsDragOver = ref(false);
const slimDragOver = ref(false);
const wpsInputRef = ref<HTMLInputElement | null>(null);
const slimInputRef = ref<HTMLInputElement | null>(null);

const detailRecord = ref<DeliveryToolRecordDetail | null>(null);
const detailLoading = ref(false);
const detailLoadError = ref('');
let detailReqSeq = 0;

const viewMode = computed<'list' | 'running' | 'detail'>(() => {
  const tk = typeof route.params.taskKey === 'string' ? route.params.taskKey.trim() : '';
  if (tk === 'wps_deliver' || tk === 'compress') return 'running';
  const rid = typeof route.params.recordId === 'string' ? route.params.recordId.trim() : '';
  if (rid) return 'detail';
  return 'list';
});

const runningToolKey = computed<'wps_deliver' | 'compress'>(() =>
  route.params.taskKey === 'compress' ? 'compress' : 'wps_deliver',
);

const runningIsActive = computed(() =>
  runningToolKey.value === 'wps_deliver'
    ? wpsLoading.value || isWpsServerRunning.value
    : slimLoading.value || isSlimServerRunning.value,
);

const runningElapsed = computed(() =>
  runningToolKey.value === 'wps_deliver' ? wpsElapsedText.value : slimElapsedText.value,
);

const runningServerTask = computed(() =>
  serverActiveTasks.value.find((task) => task.tool_type === runningToolKey.value),
);

const runningTitle = computed(() => {
  if (runningToolKey.value === 'wps_deliver') {
    return (
      wpsActiveTitle.value.trim() ||
      runningServerTask.value?.title?.trim() ||
      wpsLastTitle.value.trim() ||
      wpsFile.value?.name ||
      linkedHandoff.value?.bid_file.filename ||
      'WPS 刷目录并导出 PDF'
    );
  }
  return (
    slimActiveTitle.value.trim() ||
    runningServerTask.value?.title?.trim() ||
    slimLastTitle.value.trim() ||
    slimFile.value?.name ||
    linkedHandoff.value?.bid_file.filename ||
    '标书体积瘦身'
  );
});

const runningError = computed(() => {
  if (runningIsActive.value) return '';
  if (runningToolKey.value === 'wps_deliver') {
    return (
      wpsLastError.value ||
      (runningServerTask.value?.status === 'failed' ? runningServerTask.value.error || '' : '')
    );
  }
  return (
    slimLastError.value ||
    (runningServerTask.value?.status === 'failed' ? runningServerTask.value.error || '' : '')
  );
});

const historyCounts = computed(() => {
  let wps = 0;
  let compress = 0;
  for (const rec of visibleHistoryRecords.value) {
    if (rec.tool_type === 'wps_deliver') wps += 1;
    else if (rec.tool_type === 'compress') compress += 1;
  }
  return { wps, compress };
});

function openToolModal(mode: 'wps_deliver' | 'compress') {
  toolModalMode.value = mode;
  showToolModal.value = true;
}

function closeToolModal() {
  showToolModal.value = false;
}

function backToList() {
  detailReqSeq += 1;
  detailRecord.value = null;
  detailLoading.value = false;
  detailLoadError.value = '';
  if (route.params.recordId || route.params.taskKey) {
    void router.push('/tools');
  }
}

function openRecordDetail(recordId: string) {
  const rid = recordId.trim();
  if (!rid) return;
  void router.push(`/tools/${encodeURIComponent(rid)}`);
}

function openRunningDetail(toolType: DeliveryToolType) {
  const key = toolType === 'compress' ? 'compress' : 'wps_deliver';
  void router.push(`/tools/running/${key}`);
}

async function restartToolFromDetail(mode: 'wps_deliver' | 'compress') {
  if (mode === 'wps_deliver') dismissWpsResult();
  else dismissSlimResult();
  await router.push('/tools');
  openToolModal(mode);
}

async function loadRecordDetail(recordId: string) {
  const rid = recordId.trim();
  if (!rid) return;
  const seq = ++detailReqSeq;
  detailLoading.value = true;
  detailLoadError.value = '';
  detailRecord.value = null;
  detailTab.value = 'toc';
  tocOnlyChanged.value = true;
  try {
    const detail = await api.getDeliveryToolRecord(rid);
    if (seq !== detailReqSeq) return;
    detailRecord.value = detail;
  } catch (err) {
    if (seq !== detailReqSeq) return;
    detailLoadError.value = err instanceof ApiError ? err.message : '加载处理详情失败，记录可能不存在或已被删除。';
  } finally {
    if (seq === detailReqSeq) detailLoading.value = false;
  }
}

function onToolModalKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Escape' && showToolModal.value) {
    closeToolModal();
  }
}

function pickSingle(ev: Event, setter: (f: File) => void) {
  const input = ev.target as HTMLInputElement;
  if (input.files && input.files[0]) {
    setter(input.files[0]);
  }
  input.value = '';
}

function handleWpsFilePick(ev: Event) {
  pickSingle(ev, setWpsFile);
}

function handleSlimFilePick(ev: Event) {
  pickSingle(ev, setSlimFile);
}

function onWpsDrop(ev: DragEvent) {
  wpsDragOver.value = false;
  const file = ev.dataTransfer?.files?.[0];
  if (!file) return;
  if (!file.name.toLowerCase().endsWith('.docx')) {
    toast.warning('WPS 刷目录仅支持 .docx 格式的 Word 标书');
    return;
  }
  setWpsFile(file);
}

function onSlimDrop(ev: DragEvent) {
  slimDragOver.value = false;
  const file = ev.dataTransfer?.files?.[0];
  if (!file) return;
  const low = file.name.toLowerCase();
  if (!low.endsWith('.docx') && !low.endsWith('.pdf')) {
    toast.warning('标书体积瘦身仅支持 .docx 或 .pdf 格式');
    return;
  }
  setSlimFile(file);
}

function handleWpsDeliver() {
  if ((!wpsFile.value && !linkedHandoff.value) || wpsLoading.value || isWpsServerRunning.value) return;
  showToolModal.value = false;
  void startWpsDeliver();
  void router.push('/tools/running/wps_deliver');
}

function handleCompress() {
  if ((!slimFile.value && !linkedHandoff.value) || slimLoading.value || isSlimServerRunning.value) return;
  showToolModal.value = false;
  void startBidCompress();
  void router.push('/tools/running/compress');
}

function wpsResultHasErrors(res: WpsDeliverResponse): boolean {
  return res.status === 'warning' || (res.field_errors?.length ?? 0) > 0;
}

const slimNoGain = computed(() => {
  const r = slimResult.value;
  if (!r) return false;
  return Number(r.saved_bytes ?? 0) <= 0 || Number(r.saved_pct ?? 0) <= 0;
});

function toolTypeLabel(t: DeliveryToolType): string {
  if (t === 'dual_compare') return '双稿比对';
  if (t === 'wps_deliver') return 'WPS 刷目录';
  return '体积瘦身';
}

function toolTypeColor(t: DeliveryToolType): string {
  if (t === 'dual_compare') return 'blue';
  if (t === 'wps_deliver') return 'purple';
  return 'orange';
}

function isWpsHistoryWarning(rec: DeliveryToolRecordSummary): boolean {
  if (rec.tool_type !== 'wps_deliver') return false;
  return rec.status === 'warning' || (rec.status === 'completed' && Number(rec.summary?.field_errors_count ?? 0) > 0);
}

function recordSummaryText(rec: DeliveryToolRecordSummary): string {
  const s = rec.summary || {};
  if (rec.tool_type === 'dual_compare') {
    const pages = s.pdf_pages ?? 0;
    const stamped = s.stamped_pages_count ?? 0;
    const miss = s.missing_seal_count ?? 0;
    const blank = s.blank_pages_count ?? 0;
    const amtDiff = s.amount_diff_count ?? 0;
    const headDiff = s.missing_headings_count ?? 0;
    const pureScan = Boolean(s.pdf_is_pure_scan);
    const parts = [`${pages} 页`, `红章 ${stamped} 页`];
    if (miss > 0) parts.push(`漏章 ${miss} 处`);
    if (blank > 0) parts.push(`空白 ${blank} 页`);
    if (amtDiff > 0) parts.push(`金额差异 ${amtDiff} 处`);
    if (headDiff > 0) parts.push(`缺章 ${headDiff} 处`);
    if (pureScan) parts.push('金额未核');
    if (miss === 0 && blank === 0 && amtDiff === 0 && headDiff === 0) {
      parts.push(pureScan ? '仅自动规则辅助筛查，请人工复核' : '自动规则未见异常，请人工复核');
    }
    return parts.join(' · ');
  }
  if (rec.tool_type === 'wps_deliver') {
    if (rec.status === 'failed') return String(s.error_reason || 'WPS 刷域未完成');
    const pages = s.page_count ?? 0;
    const tocChanged = Number(s.toc_changed_count ?? 0);
    const fieldChanged = Number(s.field_changed_count ?? 0);
    const tocBase = s.toc_entry_count != null ? `目录 ${s.toc_entry_count} 条` : '';
    const tocDiff = [
      tocChanged > 0 && `${tocChanged} 处页码更新`,
      s.toc_added_count > 0 && `新增 ${s.toc_added_count} 条`,
      s.toc_removed_count > 0 && `移除 ${s.toc_removed_count} 条`,
    ].filter(Boolean).join('、');
    const toc = tocDiff ? `${tocBase || '目录'}（${tocDiff}）` : tocBase;
    const fieldDiff = fieldChanged > 0 ? `域值更新 ${fieldChanged} 处` : '';
    const errs = s.field_errors_count ?? 0;
    const check = errs > 0 ? `${errs} 处域错待修正` : isWpsHistoryWarning(rec)
      ? String(s.error_reason || '域核验异常，请人工复核') : '未检出域错，请人工复核';
    const body = s.body_text_unchanged === false ? '正文有差异' : s.body_text_unchanged === null ? '差异未核实' : '';
    return [pages ? `${pages} 页` : '', toc, fieldDiff, body, check].filter(Boolean).join(' · ');
  }
  const orig = Number(s.original_bytes || 0);
  const comp = Number(s.compressed_bytes || 0);
  const pctNum = Number(s.saved_pct ?? 0);
  const delta = pctNum > 0 ? ` (-${s.saved_pct}%)` : '（体积未降）';
  const imgs = s.images_seen ? `重压 ${s.images_compressed ?? 0}/${s.images_seen} 图` : '';
  return [`${formatBytes(orig)} → ${formatBytes(comp)}${delta}`, imgs].filter(Boolean).join(' · ');
}

function confirmDeleteRecord(rec: DeliveryToolRecordSummary) {
  Modal.confirm({
    title: '删除此条处理记录？',
    content: `将移除「${rec.title}」的记录，并同步清理服务端暂存的目录更新/瘦身结果文件以释放空间。`,
    okText: '确认删除',
    okButtonProps: { danger: true },
    cancelText: '取消',
    async onOk() {
      await deleteDeliveryToolRecord(rec.record_id);
      if (viewMode.value === 'detail' && detailRecord.value?.record_id === rec.record_id) {
        backToList();
      }
    },
  });
}

function wpsOutputHref(kind: 'docx' | 'pdf', res: WpsDeliverResponse, outputs = res.outputs): string | undefined {
  if (res.record_id && outputs?.some((o) => o.output_id === kind && o.available)) {
    return api.deliveryToolRecordOutputUrl(res.record_id, kind);
  }
  const tok = kind === 'docx' ? res.docx_download_id : res.pdf_download_id;
  return tok ? api.deliveryToolDownloadUrl(tok) : undefined;
}

function slimOutputHref(): string {
  const res = slimResult.value;
  if (!res) return '#';
  if (res.record_id && res.outputs?.some((o) => o.output_id === 'compressed' && o.available)) {
    return api.deliveryToolRecordOutputUrl(res.record_id, 'compressed');
  }
  return api.deliveryToolDownloadUrl(res.download_id);
}

function pickAvailableOutput(
  outputs: DeliveryToolOutput[] | undefined,
  preferredIds: string[],
): DeliveryToolOutput | undefined {
  if (!Array.isArray(outputs)) return undefined;
  for (const outputId of preferredIds) {
    const hit = outputs.find((out) => out.output_id === outputId && out.available);
    if (hit) return hit;
  }
  return undefined;
}

function goAuditWithDeliveryOutput(recordId: string, outputId: string) {
  void router.push({
    path: '/audit',
    query: { fromDeliveryRecord: recordId, fromDeliveryOutput: outputId },
  });
}

function auditOutputForResult(
  res: { record_id?: string | null; outputs?: DeliveryToolOutput[] } | null | undefined,
  preferredIds: string[],
): DeliveryToolOutput | undefined {
  if (!res?.record_id) return undefined;
  return pickAvailableOutput(res.outputs, preferredIds);
}

const wpsCanSendToAudit = computed(() =>
  Boolean(auditOutputForResult(wpsResult.value, ['docx', 'pdf'])),
);

const slimCanSendToAudit = computed(() =>
  Boolean(auditOutputForResult(slimResult.value, ['compressed'])),
);

function sendWpsResultToAudit(): void {
  const res = wpsResult.value;
  const out = auditOutputForResult(res, ['docx', 'pdf']);
  if (!res?.record_id || !out) return;
  goAuditWithDeliveryOutput(res.record_id, out.output_id);
}

function sendSlimResultToAudit(): void {
  const res = slimResult.value;
  const out = auditOutputForResult(res, ['compressed']);
  if (!res?.record_id || !out) return;
  goAuditWithDeliveryOutput(res.record_id, out.output_id);
}

function auditOutputForRecord(rec: DeliveryToolRecordSummary): DeliveryToolOutput | undefined {
  if (rec.tool_type === 'wps_deliver') return pickAvailableOutput(rec.outputs, ['docx', 'pdf']);
  if (rec.tool_type === 'compress') return pickAvailableOutput(rec.outputs, ['compressed']);
  return undefined;
}

function canSendRecordToAudit(rec: DeliveryToolRecordSummary): boolean {
  return Boolean(rec.record_id && auditOutputForRecord(rec));
}

function sendRecordToAudit(rec: DeliveryToolRecordSummary): void {
  const out = auditOutputForRecord(rec);
  if (!rec.record_id || !out) return;
  goAuditWithDeliveryOutput(rec.record_id, out.output_id);
}

// Cross-module handoff from AI Write Bid project run
// (?tab=wps_slim&fromProject=<id>&fromRun=<id>)
let handoffReqSeq = 0;
let lastHandoffKey = '';

function clearToolHandoffQuery(): void {
  if (!route.query.fromProject && !route.query.fromRun) return;
  const query = { ...route.query };
  delete query.fromProject;
  delete query.fromRun;
  void router.replace({ query });
}

async function loadHandoffFromQuery(): Promise<void> {
  const fromProjectId = typeof route.query.fromProject === 'string' ? route.query.fromProject.trim() : '';
  const fromRunId = typeof route.query.fromRun === 'string' ? route.query.fromRun.trim() : '';
  if (!fromProjectId || !fromRunId) {
    if (fromProjectId || fromRunId) clearToolHandoffQuery();
    return;
  }
  const seq = ++handoffReqSeq;
  try {
    const preview = await api.getDeliveryToolsHandoffPreview({ fromProjectId, fromRunId });
    if (seq !== handoffReqSeq) return;
    setLinkedHandoff(preview);
  } catch (err) {
    if (seq !== handoffReqSeq) return;
    clearLinkedHandoff();
    toast.warning(
      '未能带入项目标书',
      err instanceof ApiError ? err.message : '关联的项目版本可能已失效，请改选本地文件或重新从 AI 写标项目带入',
    );
    clearToolHandoffQuery();
  }
}

function cancelLinkedHandoff(): void {
  handoffReqSeq += 1;
  lastHandoffKey = '';
  clearLinkedHandoff();
  clearToolHandoffQuery();
}

function applyRouteQuery(): void {
  const fromProject = typeof route.query.fromProject === 'string' ? route.query.fromProject.trim() : '';
  const fromRun = typeof route.query.fromRun === 'string' ? route.query.fromRun.trim() : '';
  if (fromProject && fromRun) {
    toolModalMode.value = route.query.tool === 'compress' ? 'compress' : 'wps_deliver';
    showToolModal.value = true;
    const key = `${fromProject}::${fromRun}`;
    if (key !== lastHandoffKey) {
      lastHandoffKey = key;
      void loadHandoffFromQuery();
    }
    return;
  }
  lastHandoffKey = '';
  if (route.query.fromProject || route.query.fromRun) {
    clearToolHandoffQuery();
  }
}

const detailTab = ref<'toc' | 'fields' | 'body'>('toc');
const tocOnlyChanged = ref(true);

const activeWpsDetailResult = computed<WpsDeliverResponse | null>(() => {
  if (viewMode.value === 'detail') {
    const rec = detailRecord.value;
    if (!rec || rec.tool_type !== 'wps_deliver') return null;
    const raw = (rec.result || {}) as Partial<WpsDeliverResponse>;
    return {
      ...raw,
      record_id: rec.record_id,
      status: raw.status ?? rec.status,
      error_reason: raw.error_reason ?? (rec.summary?.error_reason || null),
      page_count: raw.page_count ?? rec.summary?.page_count ?? null,
      toc_entry_count: raw.toc_entry_count ?? rec.summary?.toc_entry_count ?? null,
      field_errors: Array.isArray(raw.field_errors) ? raw.field_errors : [],
      refreshed_docx_bytes: raw.refreshed_docx_bytes ?? rec.summary?.refreshed_docx_bytes,
      refreshed_pdf_bytes: raw.refreshed_pdf_bytes ?? rec.summary?.refreshed_pdf_bytes,
      original_docx_bytes: raw.original_docx_bytes ?? rec.summary?.original_docx_bytes,
      change_report: raw.change_report ?? null,
      outputs: rec.outputs,
    };
  }
  if (viewMode.value === 'running' && runningToolKey.value === 'wps_deliver' && !runningIsActive.value) {
    return wpsResult.value;
  }
  return null;
});

const activeWpsDetailOutputs = computed<DeliveryToolOutput[]>(() => {
  if (viewMode.value === 'detail') return detailRecord.value?.outputs || [];
  return activeWpsDetailResult.value?.outputs || [];
});

const activeWpsDetailIsLegacy = computed(() =>
  Boolean(activeWpsDetailResult.value && !activeWpsDetailResult.value.change_report),
);

const wpsDetailReport = computed<WpsChangeReport | null>(() => {
  const report = activeWpsDetailResult.value?.change_report;
  return report && !report.parse_warning ? report : null;
});

const activeCompressDetail = computed(() => {
  if (viewMode.value === 'detail' && detailRecord.value?.tool_type === 'compress') {
    const rec = detailRecord.value;
    const s = rec.summary || {};
    const out = pickAvailableOutput(rec.outputs, ['compressed']);
    return {
      recordId: rec.record_id,
      title: rec.title,
      outputFilename: String(s.output_filename || out?.filename || rec.title),
      originalBytes: Number(s.original_bytes || 0),
      compressedBytes: Number(s.compressed_bytes || 0),
      savedBytes: Number(s.saved_bytes ?? Math.max(0, Number(s.original_bytes || 0) - Number(s.compressed_bytes || 0))),
      savedPct: Number(s.saved_pct ?? 0),
      imagesSeen: Number(s.images_seen || 0),
      imagesCompressed: Number(s.images_compressed || 0),
      maxEdge: s.max_edge != null ? Number(s.max_edge) : null,
      jpegQuality: s.jpeg_quality != null ? Number(s.jpeg_quality) : null,
      href: out ? api.deliveryToolRecordOutputUrl(rec.record_id, out.output_id) : '',
      canAudit: Boolean(out),
      auditOutputId: out?.output_id || '',
    };
  }
  if (viewMode.value === 'running' && runningToolKey.value === 'compress' && !runningIsActive.value && slimResult.value) {
    const r = slimResult.value;
    const out = auditOutputForResult(r, ['compressed']);
    return {
      recordId: r.record_id || '',
      title: slimLastTitle.value || r.filename || r.output_filename,
      outputFilename: r.output_filename,
      originalBytes: Number(r.original_bytes || 0),
      compressedBytes: Number(r.compressed_bytes || 0),
      savedBytes: Number(r.saved_bytes || 0),
      savedPct: Number(r.saved_pct || 0),
      imagesSeen: Number(r.images_seen || 0),
      imagesCompressed: Number(r.images_compressed || 0),
      maxEdge: null,
      jpegQuality: null,
      href: slimOutputHref(),
      canAudit: Boolean(r.record_id && out),
      auditOutputId: out?.output_id || '',
    };
  }
  return null;
});

const activeCompressNoGain = computed(() => {
  const d = activeCompressDetail.value;
  if (!d) return false;
  return d.savedBytes <= 0 || d.savedPct <= 0;
});

const wpsDetailCurrentPages = computed<number | null>(() => {
  const report = wpsDetailReport.value;
  if (report && report.refreshed_page_count != null) return report.refreshed_page_count;
  const pages = activeWpsDetailResult.value?.page_count;
  return typeof pages === 'number' ? pages : null;
});
const wpsDetailTocCount = computed<number | null>(() => {
  const report = wpsDetailReport.value;
  if (report) return report.toc.refreshed_count;
  const count = activeWpsDetailResult.value?.toc_entry_count;
  return typeof count === 'number' ? count : null;
});
const wpsDetailFieldErrorCount = computed(() => activeWpsDetailResult.value?.field_errors?.length ?? 0);

const detailDownloads = computed(() => {
  const res = activeWpsDetailResult.value;
  if (!res) return [];
  return (['docx', 'pdf'] as const)
    .map((kind) => ({
      kind,
      href: wpsOutputHref(kind, res, activeWpsDetailOutputs.value),
      label: kind === 'docx' ? 'Word' : 'PDF',
      bytes: kind === 'docx' ? res.refreshed_docx_bytes : res.refreshed_pdf_bytes,
    }))
    .filter((item) => item.href);
});

const detailCanSendToAudit = computed(() => {
  const rec = detailRecord.value;
  if (rec) return canSendRecordToAudit(rec);
  if (activeWpsDetailResult.value) return Boolean(auditOutputForResult(activeWpsDetailResult.value, ['docx', 'pdf']));
  return Boolean(activeCompressDetail.value?.canAudit);
});

function sendCurrentDetailToAudit() {
  if (detailRecord.value) {
    sendRecordToAudit(detailRecord.value);
    return;
  }
  if (activeWpsDetailResult.value) {
    const out = auditOutputForResult(activeWpsDetailResult.value, ['docx', 'pdf']);
    if (activeWpsDetailResult.value.record_id && out) {
      goAuditWithDeliveryOutput(activeWpsDetailResult.value.record_id, out.output_id);
    }
    return;
  }
  if (activeCompressDetail.value?.recordId && activeCompressDetail.value.auditOutputId) {
    goAuditWithDeliveryOutput(activeCompressDetail.value.recordId, activeCompressDetail.value.auditOutputId);
  }
}

function wpsChangeSummaryText(report: WpsChangeReport): string {
  if (report.parse_warning) return report.parse_warning;
  const toc = report.toc;
  const pageChanged = Number(toc.page_changed_count || 0);
  const added = Number(toc.added_count || 0);
  const removed = Number(toc.removed_count || 0);
  const tocChanged = pageChanged + added + removed;
  const fieldChanged = Number(report.fields.changed_count || 0);
  const parts: string[] = [];
  if (tocChanged === 0 && fieldChanged === 0) {
    parts.push(toc.has_toc ? '目录页码与可对照的域值均无变化' : '未检出目录条目，未发现域值变化');
  } else {
    if (tocChanged > 0) {
      const tocDetail: string[] = [];
      if (pageChanged > 0) tocDetail.push(`${pageChanged} 处页码更新`);
      if (added > 0) tocDetail.push(`${added} 条新增`);
      if (removed > 0) tocDetail.push(`${removed} 条移除`);
      parts.push(`目录 ${tocDetail.join('、')}`);
    }
    if (fieldChanged > 0) parts.push(`域值更新 ${fieldChanged} 处`);
  }
  if (report.body_text.unchanged) {
    parts.push('非域正文未改动');
  } else {
    parts.push(`非域正文检出 ${report.body_text.changed_paragraph_count} 处段落差异`);
  }
  return parts.join(' · ');
}

const tocChangedCount = computed(() => {
  const toc = wpsDetailReport.value?.toc;
  if (!toc) return 0;
  return Number(toc.page_changed_count || 0) + Number(toc.added_count || 0) + Number(toc.removed_count || 0);
});
const tocVisibleItems = computed<WpsTocChangeItem[]>(() => {
  const toc = wpsDetailReport.value?.toc;
  if (!toc) return [];
  if (!tocOnlyChanged.value) return toc.items;
  return toc.items.filter((item) => item.status !== 'unchanged');
});

function tocStatusLabel(status: WpsTocChangeItem['status']): string {
  if (status === 'page_changed') return '页码更新';
  if (status === 'added') return '新增';
  if (status === 'removed') return '移除';
  return '未变';
}

function tocStatusClass(status: WpsTocChangeItem['status']): string {
  if (status === 'page_changed') return 'changed';
  if (status === 'added') return 'added';
  if (status === 'removed') return 'removed';
  return 'unchanged';
}

function tocTitleStyle(item: WpsTocChangeItem): Record<string, string> {
  const level = item.level == null ? 1 : Math.min(9, Math.max(1, item.level));
  return { paddingLeft: `min(25%, ${(level - 1) * 14}px)` };
}

function fieldTypeDisplay(label: string, fieldType: string): string {
  const l = String(label || '').trim();
  const t = String(fieldType || '').trim();
  if (!l) return t || '未知域';
  if (!t || l === t) return l;
  return `${l}（${t}）`;
}

function pageDeltaText(delta: number): string {
  if (delta > 0) return `+${delta} 页`;
  if (delta < 0) return `${delta} 页`;
  return '页数不变';
}

function pageDeltaClass(delta: number): string {
  if (delta > 0) return 'up';
  if (delta < 0) return 'down';
  return 'same';
}

watch(
  () => [route.query.tab, route.query.fromProject, route.query.fromRun],
  () => {
    applyRouteQuery();
  },
);

watch(
  () => [route.params.recordId, route.params.taskKey],
  ([rid, tk]) => {
    if (typeof rid === 'string' && rid.trim()) {
      void loadRecordDetail(rid.trim());
    } else {
      detailReqSeq += 1;
      detailRecord.value = null;
      detailLoading.value = false;
      detailLoadError.value = '';
      if (!tk) {
        void loadHistory();
      }
    }
  },
);

watch(lastFinishedEvent, (ev) => {
  if (!ev || viewMode.value !== 'running') return;
  if (ev.toolType !== runningToolKey.value) return;
  if (ev.recordId) {
    if (ev.toolType === 'wps_deliver') dismissWpsResult();
    else dismissSlimResult();
    void router.replace(`/tools/${encodeURIComponent(ev.recordId)}`);
  }
});

watch(
  () => [viewMode.value, runningIsActive.value, serverActiveTasks.value] as const,
  ([mode, active]) => {
    if (mode !== 'running' || active) return;
    const hit = runningServerTask.value;
    if (hit && hit.status !== 'running' && hit.record_id) {
      if (hit.tool_type === 'wps_deliver') dismissWpsResult();
      else if (hit.tool_type === 'compress') dismissSlimResult();
      void router.replace(`/tools/${encodeURIComponent(hit.record_id)}`);
    }
  },
);

onMounted(() => {
  window.addEventListener('keydown', onToolModalKeydown);
  applyRouteQuery();
  void syncActiveDeliveryTasks();
  void loadHistory();
  if (typeof route.params.recordId === 'string' && route.params.recordId.trim()) {
    void loadRecordDetail(route.params.recordId.trim());
  }
});

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onToolModalKeydown);
});
</script>

<template>
  <div class="stack-md">
    <!-- =====================================================================
         MODE 1: LIST VIEW (/app/tools)
         ===================================================================== -->
    <template v-if="viewMode === 'list'">
      <header class="page-header" style="margin-bottom: 0">
        <div>
          <div class="breadcrumb">标书工作台 / 交标工具</div>
          <h1 class="page-title">WPS 更新目录导 PDF & 体积瘦身</h1>
          <p class="page-subtitle">全部纯本地确定性执行：WPS 更新目录导 PDF、超大标书瘦身。</p>
        </div>
        <div class="header-actions">
          <button type="button" class="btn btn-secondary" :disabled="historyLoading" @click="loadHistory">
            <Icon name="refresh" :size="15" />
            <span>刷新</span>
          </button>
          <button type="button" class="btn btn-soft" @click="openToolModal('compress')">
            <Icon name="plus" :size="15" />
            <span>新建体积瘦身</span>
          </button>
          <button type="button" class="btn btn-primary" @click="openToolModal('wps_deliver')">
            <Icon name="plus" :size="15" />
            <span>新建 WPS 刷目录</span>
          </button>
        </div>
      </header>

      <div v-if="runningTasks.length > 0" class="tl-running-banner" role="status" aria-live="polite">
        <div class="tl-running-head">
          <span class="tl-running-title"><i class="tl-spin" /> 后台正在进行中的任务（{{ runningTasks.length }}）</span>
          <span class="tl-running-hint">后台持续处理中，切换页面或标签页不会中断</span>
        </div>
        <div class="tl-running-list">
          <div v-for="task in runningTasks" :key="task.key" class="tl-running-item">
            <span class="tl-running-type">{{ task.toolLabel }}</span>
            <span class="tl-running-name" :title="task.title">{{ task.title }}</span>
            <span class="tl-running-elapsed">已用 {{ task.elapsedText }}</span>
            <button
              type="button"
              class="tl-running-jump"
              @click="openRunningDetail(task.tool_type)"
            >
              进入详情页
            </button>
          </div>
        </div>
      </div>

      <!-- Dismissible Latest WPS Result Strip (if finished while browsing list) -->
      <div v-if="wpsResult" class="card tl-latest-result">
        <div class="tl-latest-head">
          <div class="tl-res-line">
            <Tag color="purple">WPS 刷目录</Tag>
            <strong v-if="wpsLastTitle" class="tl-latest-file" :title="wpsLastTitle">{{ wpsLastTitle }}</strong>
            <template v-if="wpsResult.status === 'refreshed' || wpsResult.status === 'warning'">
              <Tag :color="wpsResultHasErrors(wpsResult) ? 'orange' : 'blue'">
                {{ wpsResultHasErrors(wpsResult) ? '检出域错，待人工修正' : '已完成刷新，请人工复核' }}
              </Tag>
              <strong>共 {{ wpsResult.page_count }} 页</strong>
              <span v-if="wpsResult.toc_entry_count != null" class="subtle" style="font-size: 12.5px">
                · 目录 {{ wpsResult.toc_entry_count }} 条
              </span>
              <Tag :color="wpsResultHasErrors(wpsResult) ? 'red' : 'green'">
                {{
                  (wpsResult.field_errors?.length ?? 0)
                    ? `${wpsResult.field_errors.length} 处域错`
                    : wpsResultHasErrors(wpsResult)
                      ? '域核验异常'
                      : '未检出域错'
                }}
              </Tag>
            </template>
            <Tag v-else color="red">处理未完成</Tag>
          </div>
          <button
            type="button"
            class="btn btn-ghost btn-sm"
            title="关闭提示"
            aria-label="关闭提示"
            @click="dismissWpsResult"
          >
            <Icon name="x" :size="14" />
          </button>
        </div>

        <template v-if="wpsResult.status === 'refreshed' || wpsResult.status === 'warning'">
          <div v-if="wpsResult.change_report" class="tl-change-summary">
            <span class="tl-change-summary-dot" />
            <span>{{ wpsChangeSummaryText(wpsResult.change_report) }}</span>
          </div>
          <div class="tl-dl-row">
            <button
              v-if="wpsResult.record_id"
              type="button"
              class="btn btn-soft btn-sm"
              @click="openRecordDetail(wpsResult.record_id)"
            >
              <Icon name="diff" :size="13" />
              <span>查看处理详情</span>
            </button>
            <a
              v-if="wpsOutputHref('docx', wpsResult)"
              class="btn btn-secondary btn-sm"
              :href="wpsOutputHref('docx', wpsResult)"
              download
            >
              <Icon name="download" :size="13" />
              <span>{{ wpsResultHasErrors(wpsResult) ? '下载待修正 Word' : '下载已刷域 Word' }} ({{ formatBytes(wpsResult.refreshed_docx_bytes || 0) }})</span>
            </a>
            <a
              v-if="wpsOutputHref('pdf', wpsResult)"
              class="btn btn-primary btn-sm"
              :href="wpsOutputHref('pdf', wpsResult)"
              download
            >
              <Icon name="download" :size="13" />
              <span>{{ wpsResultHasErrors(wpsResult) ? '下载待修正 PDF' : '下载 PDF' }} ({{ formatBytes(wpsResult.refreshed_pdf_bytes || 0) }})</span>
            </a>
            <button
              v-if="wpsCanSendToAudit"
              type="button"
              class="btn btn-soft btn-sm"
              title="将当前 WPS 处理结果带入成品审标中心继续审核（免重复上传）"
              @click="sendWpsResultToAudit"
            >
              <Icon name="shield" :size="13" />
              <span>送去成品审标</span>
            </button>
          </div>
        </template>
        <div v-else class="tl-err-text" style="margin-top: 6px">
          {{ wpsResult.error_reason || 'WPS 刷域节点未连接' }}
        </div>
      </div>

      <!-- Dismissible Latest Slim Result Strip (if finished while browsing list) -->
      <div v-if="slimResult" class="card tl-latest-result">
        <div class="tl-latest-head">
          <div class="tl-res-line">
            <Tag color="orange">体积瘦身</Tag>
            <strong v-if="slimLastTitle" class="tl-latest-file" :title="slimLastTitle">{{ slimLastTitle }}</strong>
            <Tag :color="slimNoGain ? 'orange' : 'green'">
              {{ slimNoGain ? '体积未降（0%）' : `减少 ${slimResult.saved_pct}%` }}
            </Tag>
            <strong>{{ formatBytes(slimResult.original_bytes) }} → {{ formatBytes(slimResult.compressed_bytes) }}</strong>
            <span class="subtle" style="font-size: 12.5px">
              （已重压 {{ slimResult.images_compressed }}/{{ slimResult.images_seen }} 张图）
            </span>
          </div>
          <button
            type="button"
            class="btn btn-ghost btn-sm"
            title="关闭提示"
            aria-label="关闭提示"
            @click="dismissSlimResult"
          >
            <Icon name="x" :size="14" />
          </button>
        </div>
        <div class="tl-dl-row">
          <button
            v-if="slimResult.record_id"
            type="button"
            class="btn btn-soft btn-sm"
            @click="openRecordDetail(slimResult.record_id)"
          >
            <span>查看处理详情</span>
          </button>
          <a class="btn btn-primary btn-sm" :href="slimOutputHref()" download>
            <Icon name="download" :size="13" />
            <span>下载瘦身版文件（{{ slimResult.output_filename }}）</span>
          </a>
          <button
            v-if="slimCanSendToAudit"
            type="button"
            class="btn btn-soft btn-sm"
            title="将瘦身结果带入成品审标中心继续审核（免重复上传）"
            @click="sendSlimResultToAudit"
          >
            <Icon name="shield" :size="13" />
            <span>送去成品审标</span>
          </button>
        </div>
      </div>

      <!-- Main History Table Card (List-First, matching /app/projects) -->
      <div class="card">
        <div class="card-header">
          <div class="chip-row">
            <button
              type="button"
              class="chip"
              :class="{ active: historyTypeFilter === 'all' }"
              @click="historyTypeFilter = 'all'"
            >
              全部记录（{{ visibleHistoryRecords.length }}）
            </button>
            <button
              type="button"
              class="chip"
              :class="{ active: historyTypeFilter === 'wps_deliver' }"
              @click="historyTypeFilter = 'wps_deliver'"
            >
              WPS 刷目录（{{ historyCounts.wps }}）
            </button>
            <button
              type="button"
              class="chip"
              :class="{ active: historyTypeFilter === 'compress' }"
              @click="historyTypeFilter = 'compress'"
            >
              体积瘦身（{{ historyCounts.compress }}）
            </button>
          </div>
          <input
            v-model="historySearch"
            class="input"
            style="width: 260px"
            type="search"
            placeholder="搜索文件名…"
          />
        </div>

        <div v-if="historyLoading" class="empty-state">
          <span class="spinner" /> 正在加载历史处理记录…
        </div>

        <div v-else-if="historyError" class="empty-state">
          <div class="tl-err-text" style="margin-bottom: 10px">{{ historyError }}</div>
          <button type="button" class="btn btn-secondary btn-sm" @click="loadHistory()">重试</button>
        </div>

        <div v-else-if="!filteredHistory.length && visibleHistoryRecords.length > 0" class="empty-state">
          <div style="font-weight: 600; color: var(--ink-primary); margin-bottom: 6px; font-size: 14px">
            当前筛选条件下无匹配记录
          </div>
          <button type="button" class="btn btn-secondary btn-sm" style="margin-top: 8px" @click="resetHistoryFilters">
            重置筛选
          </button>
        </div>

        <div v-else-if="!filteredHistory.length" class="empty-state">
          <div style="font-weight: 700; color: var(--ink-primary); margin-bottom: 6px; font-size: 15px">
            暂无历史处理记录
          </div>
          <div style="margin-bottom: 16px">
            点击“新建 WPS 刷目录”或“新建体积瘦身”开始处理；完成后将自动归档到这里，支持随时查看改动详情或重新下载结果文件。
          </div>
          <div style="display: inline-flex; gap: 10px; flex-wrap: wrap; justify-content: center">
            <button type="button" class="btn btn-primary" @click="openToolModal('wps_deliver')">
              <Icon name="plus" :size="15" />
              <span>新建 WPS 刷目录</span>
            </button>
            <button type="button" class="btn btn-secondary" @click="openToolModal('compress')">
              <Icon name="plus" :size="15" />
              <span>新建体积瘦身</span>
            </button>
          </div>
        </div>

        <div v-else class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th style="width: 112px">工具类型</th>
                <th>处理文件</th>
                <th style="width: 300px">核心结果</th>
                <th style="width: 155px">处理时间</th>
                <th style="text-align: right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="rec in filteredHistory"
                :key="rec.record_id"
                class="clickable"
                :class="{ 'tl-row-active': activeHistoryRecordId === rec.record_id }"
                @click="openRecordDetail(rec.record_id)"
              >
                <td>
                  <Tag :color="toolTypeColor(rec.tool_type)">{{ toolTypeLabel(rec.tool_type) }}</Tag>
                </td>
                <td>
                  <div class="tl-rec-title" :title="rec.title">{{ rec.title }}</div>
                  <div v-if="rec.owner_username" class="subtle" style="font-size: 12px; margin-top: 2px">
                    操作人：{{ rec.owner_username }}
                  </div>
                </td>
                <td>
                  <div class="tl-rec-summary">
                    <Tag
                      v-if="rec.status === 'failed'"
                      color="red"
                      style="margin-right: 4px"
                    >
                      失败
                    </Tag>
                    <Tag
                      v-else-if="isWpsHistoryWarning(rec)"
                      color="orange"
                      style="margin-right: 4px"
                    >
                      域错待修正
                    </Tag>
                    <span>{{ recordSummaryText(rec) }}</span>
                  </div>
                </td>
                <td class="mono subtle" style="font-size: 12.5px; white-space: nowrap">
                  {{ formatTime(rec.created_at) }}
                </td>
                <td style="text-align: right; white-space: nowrap" @click.stop>
                  <div style="display: inline-flex; gap: 6px; align-items: center">
                    <button
                      type="button"
                      class="btn btn-soft btn-sm"
                      @click="openRecordDetail(rec.record_id)"
                    >
                      {{ rec.tool_type === 'wps_deliver' ? '查看详情' : '详情' }}
                    </button>
                    <template v-for="out in rec.outputs" :key="out.output_id">
                      <a
                        v-if="out.available"
                        class="btn btn-secondary btn-sm"
                        :href="api.deliveryToolRecordOutputUrl(rec.record_id, out.output_id)"
                        :title="`${out.filename}（${formatBytes(out.size_bytes)}）`"
                        download
                      >
                        {{ out.output_id === 'docx' ? 'Word' : out.output_id === 'pdf' ? 'PDF' : '下载' }}
                      </a>
                    </template>
                    <button
                      v-if="canSendRecordToAudit(rec)"
                      type="button"
                      class="btn btn-soft btn-sm"
                      title="将输出文件带入成品审标中心继续审核（免重复上传）"
                      @click="sendRecordToAudit(rec)"
                    >
                      <Icon name="shield" :size="12" />
                      <span>送去成品审标</span>
                    </button>
                    <button
                      type="button"
                      class="btn btn-ghost btn-sm"
                      title="删除处理记录"
                      aria-label="删除处理记录"
                      @click="confirmDeleteRecord(rec)"
                    >
                      <Icon name="trash" :size="14" />
                    </button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>

    <!-- =====================================================================
         MODE 2: RUNNING / PENDING TASK DETAIL VIEW (/app/tools/running/:taskKey)
         ===================================================================== -->
    <template v-else-if="viewMode === 'running'">
      <header class="page-header" style="margin-bottom: 0">
        <div style="min-width: 0">
          <div class="breadcrumb">
            <a href="#" @click.prevent="backToList">交标工具</a>
            <span>/</span>
            <span>{{ toolTypeLabel(runningToolKey) }}</span>
          </div>
          <h1 class="page-title" style="word-break: break-word">{{ runningTitle }}</h1>
          <p class="page-subtitle">
            {{
              runningIsActive
                ? '后台纯本地执行中，切页或刷新浏览器不会中断，完成后将自动展示处理详情与下载入口。'
                : '处理已结束，可查看本次结果或返回历史列表。'
            }}
          </p>
        </div>
        <div class="header-actions">
          <button type="button" class="btn btn-secondary btn-sm" @click="backToList">
            <Icon name="chevron-left" :size="14" />
            <span>返回列表</span>
          </button>
          <button
            v-if="!runningIsActive"
            type="button"
            class="btn btn-primary btn-sm"
            @click="restartToolFromDetail(runningToolKey)"
          >
            <Icon name="plus" :size="14" />
            <span>{{ runningToolKey === 'wps_deliver' ? '重新发起刷目录' : '重新发起体积瘦身' }}</span>
          </button>
        </div>
      </header>

      <!-- Active Live Progress Card -->
      <div v-if="runningIsActive" class="card tl-progress-card" role="status" aria-live="polite">
        <div class="tl-progress-head">
          <div class="tl-progress-title">
            <span class="spinner" />
            <span>
              {{
                runningToolKey === 'wps_deliver'
                  ? '正在调用 WPS 刷新目录页码、核验域错误并导出 Word / PDF（大文件约需 20～90 秒）…'
                  : '正在逐张重压内嵌扫描图并重组 OOXML / PDF 打包…'
              }}
            </span>
          </div>
          <span class="tl-busy-time">已用 {{ runningElapsed }}</span>
        </div>

        <div class="tl-busy-bar" style="height: 7px; margin-top: 12px">
          <div class="tl-busy-indet" />
        </div>

        <div class="tl-step-grid">
          <div class="tl-step-item is-done">
            <div class="tl-step-top">
              <span class="tl-step-dot"><Icon name="check" :size="10" /></span>
              <span class="tl-step-name">校验并提交原件</span>
              <span class="tl-step-badge">已完成</span>
            </div>
            <div class="tl-step-detail">{{ runningTitle }}</div>
          </div>
          <div class="tl-step-item is-running">
            <div class="tl-step-top">
              <span class="tl-step-dot"><span class="tl-step-pulse" /></span>
              <span class="tl-step-name">
                {{ runningToolKey === 'wps_deliver' ? 'WPS 刷域并导出 PDF' : '重压图片与文件打包' }}
              </span>
              <span class="tl-step-badge">进行中</span>
            </div>
            <div class="tl-step-detail">
              {{
                runningToolKey === 'wps_deliver'
                  ? '自动刷新目录、页码域并比对前后变化'
                  : '保持文字与红章可读性，压缩大图体积'
              }}
            </div>
          </div>
          <div class="tl-step-item is-pending">
            <div class="tl-step-top">
              <span class="tl-step-dot" />
              <span class="tl-step-name">归档产出与展示详情</span>
              <span class="tl-step-badge">待开始</span>
            </div>
            <div class="tl-step-detail">完成后自动进入详情页提供下载与送审入口</div>
          </div>
        </div>
      </div>

      <!-- Failed without persisted record -->
      <div v-else-if="runningError" class="card">
        <div class="card-body stack-md">
          <div class="banner banner-danger">
            <Icon name="alert" :size="16" style="margin-top: 2px; flex-shrink: 0" />
            <div>
              <div style="font-weight: 700; margin-bottom: 4px">
                本次{{ toolTypeLabel(runningToolKey) }}未能完成
              </div>
              <div>{{ runningError }}</div>
            </div>
          </div>
          <div style="display: flex; gap: 10px; flex-wrap: wrap">
            <button type="button" class="btn btn-primary" @click="restartToolFromDetail(runningToolKey)">
              <Icon name="plus" :size="15" />
              <span>返回重新发起</span>
            </button>
            <button type="button" class="btn btn-secondary" @click="backToList">返回历史列表</button>
          </div>
        </div>
      </div>

      <!-- Completed without persisted record_id fallback (WPS) -->
      <div v-else-if="activeWpsDetailResult" class="card">
        <div class="card-body tl-wps-detail">
          <div class="tl-detail-metrics">
            <div class="tl-detail-metric">
              <span class="tl-detail-metric-label">文档页数</span>
              <strong class="tl-detail-metric-val">共 {{ wpsDetailCurrentPages ?? '-' }} 页</strong>
            </div>
            <div class="tl-detail-metric">
              <span class="tl-detail-metric-label">目录条目</span>
              <strong class="tl-detail-metric-val">{{ wpsDetailTocCount != null ? `共 ${wpsDetailTocCount} 条` : '未记录' }}</strong>
            </div>
          </div>
          <div class="tl-detail-dlbar">
            <div class="tl-detail-dl-note">
              <strong>文件下载</strong>
              <span class="tl-muted">刷新后的文件请人工复核目录与关键页后再使用</span>
            </div>
            <div class="tl-detail-dl-actions">
              <a
                v-for="item in detailDownloads"
                :key="item.kind"
                class="btn btn-sm"
                :class="item.kind === 'pdf' ? 'btn-primary' : 'btn-secondary'"
                :href="item.href"
                download
              >
                <Icon name="download" :size="13" />
                <span>下载 {{ item.label }}<template v-if="item.bytes != null">（{{ formatBytes(item.bytes) }}）</template></span>
              </a>
            </div>
          </div>
        </div>
      </div>

      <!-- Completed without persisted record_id fallback (Compress) -->
      <div v-else-if="activeCompressDetail" class="card">
        <div class="card-body stack-md">
          <div class="tl-detail-metrics">
            <div class="tl-detail-metric">
              <span class="tl-detail-metric-label">原文件大小</span>
              <strong class="tl-detail-metric-val">{{ formatBytes(activeCompressDetail.originalBytes) }}</strong>
            </div>
            <div class="tl-detail-metric">
              <span class="tl-detail-metric-label">瘦身后大小</span>
              <strong class="tl-detail-metric-val">{{ formatBytes(activeCompressDetail.compressedBytes) }}</strong>
            </div>
            <div class="tl-detail-metric">
              <span class="tl-detail-metric-label">体积变化</span>
              <strong class="tl-detail-metric-val" :class="activeCompressNoGain ? 'warn' : 'ok'">
                {{ activeCompressNoGain ? '体积未降（0%）' : `减少 ${activeCompressDetail.savedPct}%` }}
              </strong>
            </div>
            <div class="tl-detail-metric">
              <span class="tl-detail-metric-label">图片重压</span>
              <strong class="tl-detail-metric-val">
                {{ activeCompressDetail.imagesCompressed }} / {{ activeCompressDetail.imagesSeen }} 张
              </strong>
            </div>
          </div>
          <div class="tl-detail-dlbar" style="margin-top: 0">
            <div class="tl-detail-dl-note">
              <strong>文件下载</strong>
              <span class="tl-muted">压缩结果请人工抽查文字与红章清晰度后再使用</span>
            </div>
            <div class="tl-detail-dl-actions">
              <a v-if="activeCompressDetail.href" class="btn btn-primary btn-sm" :href="activeCompressDetail.href" download>
                <Icon name="download" :size="13" />
                <span>下载瘦身版文件（{{ activeCompressDetail.outputFilename }}）</span>
              </a>
            </div>
          </div>
        </div>
      </div>

      <!-- Idle / No active task on this URL -->
      <div v-else class="card">
        <div class="empty-state">
          <div style="font-weight: 700; color: var(--ink-primary); margin-bottom: 6px; font-size: 15px">
            当前没有进行中的{{ toolTypeLabel(runningToolKey) }}任务
          </div>
          <div style="margin-bottom: 16px">
            任务可能已完成并归档至历史处理记录，可返回列表查看或重新发起新任务。
          </div>
          <div style="display: inline-flex; gap: 10px; flex-wrap: wrap; justify-content: center">
            <button type="button" class="btn btn-primary" @click="restartToolFromDetail(runningToolKey)">
              <Icon name="plus" :size="15" />
              <span>新建{{ toolTypeLabel(runningToolKey) }}</span>
            </button>
            <button type="button" class="btn btn-secondary" @click="backToList">返回历史列表</button>
          </div>
        </div>
      </div>
    </template>

    <!-- =====================================================================
         MODE 3: PERSISTED RECORD DETAIL VIEW (/app/tools/:recordId)
         ===================================================================== -->
    <template v-else>
      <div v-if="detailLoading && !detailRecord" class="card">
        <div class="empty-state">
          <span class="spinner" /> 正在加载处理详情…
        </div>
      </div>

      <div v-else-if="detailLoadError" class="card">
        <div class="empty-state">
          <div class="tl-err-text" style="margin-bottom: 12px">{{ detailLoadError }}</div>
          <button type="button" class="btn btn-primary btn-sm" @click="backToList">返回交标工具列表</button>
        </div>
      </div>

      <template v-else-if="detailRecord">
        <header class="page-header" style="margin-bottom: 0">
          <div style="min-width: 0">
            <div class="breadcrumb">
              <a href="#" @click.prevent="backToList">交标工具</a>
              <span>/</span>
              <span>{{ toolTypeLabel(detailRecord.tool_type) }}</span>
            </div>
            <h1 class="page-title" style="word-break: break-word">{{ detailRecord.title || '未命名文件' }}</h1>
            <p class="page-subtitle">
              <span>处理时间 {{ formatTime(detailRecord.created_at) }}</span>
              <span v-if="detailRecord.owner_username"> · 操作人 {{ detailRecord.owner_username }}</span>
            </p>
          </div>
          <div class="header-actions">
            <button type="button" class="btn btn-secondary btn-sm" @click="backToList">
              <Icon name="chevron-left" :size="14" />
              <span>返回列表</span>
            </button>
            <template v-for="out in detailRecord.outputs" :key="out.output_id">
              <a
                v-if="out.available"
                class="btn btn-sm"
                :class="out.output_id === 'pdf' || out.output_id === 'compressed' ? 'btn-primary' : 'btn-secondary'"
                :href="api.deliveryToolRecordOutputUrl(detailRecord.record_id, out.output_id)"
                :title="`${out.filename}（${formatBytes(out.size_bytes)}）`"
                download
              >
                <Icon name="download" :size="13" />
                <span>
                  {{
                    out.output_id === 'docx'
                      ? '下载 Word'
                      : out.output_id === 'pdf'
                        ? '下载 PDF'
                        : '下载瘦身文件'
                  }}
                </span>
              </a>
            </template>
            <button
              v-if="detailCanSendToAudit"
              type="button"
              class="btn btn-soft btn-sm"
              title="将输出文件带入成品审标中心继续审核（免重复上传）"
              @click="sendCurrentDetailToAudit"
            >
              <Icon name="shield" :size="13" />
              <span>送去成品审标</span>
            </button>
            <button
              type="button"
              class="btn btn-ghost btn-sm"
              title="删除处理记录"
              aria-label="删除处理记录"
              @click="confirmDeleteRecord(detailRecord)"
            >
              <Icon name="trash" :size="14" />
            </button>
          </div>
        </header>

        <!-- WPS Detail Body -->
        <div v-if="detailRecord.tool_type === 'wps_deliver'" class="card">
          <div class="card-body tl-wps-detail">
            <template v-if="detailRecord.status === 'failed'">
              <div class="banner banner-danger">
                <Icon name="alert" :size="16" style="margin-top: 2px; flex-shrink: 0" />
                <div>
                  <div style="font-weight: 700; margin-bottom: 4px">WPS 刷目录未能完成</div>
                  <div>{{ activeWpsDetailResult?.error_reason || detailRecord.summary?.error_reason || 'WPS 刷域节点未连接或处理失败' }}</div>
                </div>
              </div>
              <div style="margin-top: 14px">
                <button type="button" class="btn btn-primary btn-sm" @click="restartToolFromDetail('wps_deliver')">
                  <Icon name="plus" :size="14" />
                  <span>重新发起刷目录</span>
                </button>
              </div>
            </template>

            <template v-else-if="activeWpsDetailResult">
              <div class="tl-detail-metrics">
                <div class="tl-detail-metric">
                  <span class="tl-detail-metric-label">文档页数</span>
                  <template v-if="wpsDetailReport && wpsDetailReport.original_page_count != null">
                    <strong class="tl-detail-metric-val">
                      原 {{ wpsDetailReport.original_page_count }} 页 → 现 {{ wpsDetailCurrentPages ?? '-' }} 页
                    </strong>
                    <span
                      v-if="wpsDetailReport.page_delta != null"
                      class="tl-detail-delta"
                      :class="pageDeltaClass(wpsDetailReport.page_delta)"
                    >
                      {{ pageDeltaText(wpsDetailReport.page_delta) }} · 原页数取自文档属性
                    </span>
                  </template>
                  <template v-else>
                    <strong class="tl-detail-metric-val">共 {{ wpsDetailCurrentPages ?? '-' }} 页</strong>
                    <span class="tl-detail-metric-sub">原件页数未知</span>
                  </template>
                </div>

                <div class="tl-detail-metric">
                  <span class="tl-detail-metric-label">目录变动</span>
                  <template v-if="wpsDetailReport">
                    <template v-if="wpsDetailReport.toc.has_toc">
                      <strong class="tl-detail-metric-val">刷新后 {{ wpsDetailReport.toc.refreshed_count }} 条</strong>
                      <span class="tl-detail-metric-sub">
                        更新 {{ wpsDetailReport.toc.page_changed_count }} · 新增 {{ wpsDetailReport.toc.added_count }} · 移除 {{ wpsDetailReport.toc.removed_count }}
                      </span>
                    </template>
                    <strong v-else class="tl-detail-metric-val tl-muted-strong">未检出自动目录</strong>
                  </template>
                  <template v-else>
                    <strong v-if="wpsDetailTocCount != null && wpsDetailTocCount > 0" class="tl-detail-metric-val">共 {{ wpsDetailTocCount }} 条</strong>
                    <strong v-else-if="wpsDetailTocCount === 0" class="tl-detail-metric-val tl-muted-strong">未检出自动目录</strong>
                    <strong v-else class="tl-detail-metric-val tl-muted-strong">未记录目录数</strong>
                    <span class="tl-detail-metric-sub">无逐条对照</span>
                  </template>
                </div>

                <div class="tl-detail-metric">
                  <span class="tl-detail-metric-label">Word 域刷新</span>
                  <template v-if="wpsDetailReport">
                    <strong class="tl-detail-metric-val tl-detail-metric-val-sm">
                      {{ wpsDetailReport.fields.changed_count }} 处值更新
                    </strong>
                    <span class="tl-detail-metric-sub">
                      共 {{ wpsDetailReport.fields.total_count }} 个域<template v-if="wpsDetailReport.fields.skipped_risky_types.length"> · {{ wpsDetailReport.fields.skipped_risky_types.length }} 类高危域</template>
                    </span>
                  </template>
                  <template v-else>
                    <strong class="tl-detail-metric-val tl-muted-strong">无域值对照</strong>
                    <span class="tl-detail-metric-sub">检出 {{ wpsDetailFieldErrorCount }} 处域错</span>
                  </template>
                </div>

                <div class="tl-detail-metric">
                  <span class="tl-detail-metric-label">正文文字核对</span>
                  <template v-if="wpsDetailReport">
                    <strong v-if="wpsDetailReport.body_text.unchanged" class="tl-detail-metric-val ok">非域正文未改动</strong>
                    <strong v-else class="tl-detail-metric-val warn">
                      检出 {{ wpsDetailReport.body_text.changed_paragraph_count }} 处段落差异
                    </strong>
                    <span class="tl-detail-metric-sub">排除目录与动态域结果后比对</span>
                  </template>
                  <template v-else>
                    <strong class="tl-detail-metric-val tl-muted-strong">正文未核实</strong>
                  </template>
                </div>
              </div>

              <div v-if="activeWpsDetailResult.field_errors?.length" class="tl-detail-err-box">
                <div class="tl-detail-err-title">
                  域核验发现 {{ activeWpsDetailResult.field_errors.length }} 处域错，请下载文件后按页号人工核对修正：
                </div>
                <ul class="tl-detail-err-list">
                  <li v-for="(fe, idx) in activeWpsDetailResult.field_errors" :key="idx">
                    第 {{ fe.page }} 页：{{ fe.snippet }}
                  </li>
                </ul>
              </div>
              <div v-else-if="wpsResultHasErrors(activeWpsDetailResult)" class="tl-detail-warn-box">
                {{ activeWpsDetailResult.error_reason || '域核验异常，请人工检查目录和页码。' }}
              </div>
              <div v-else class="tl-detail-calm-box">
                未检出典型域错。结果仅供辅助核对，交标前请人工抽查目录与关键页。
              </div>

              <div v-if="activeWpsDetailIsLegacy" class="tl-detail-legacy">
                这条历史记录未保存逐条差异。如需对照，请使用原 Word 重新刷新目录。
              </div>
              <div v-else-if="activeWpsDetailResult.change_report?.parse_warning" class="tl-detail-warn-box" role="alert">
                <strong>未能完成前后对照</strong>
                <div>{{ activeWpsDetailResult.change_report.parse_warning }}</div>
                <ol v-if="activeWpsDetailResult.change_report.operations.length" class="tl-ops-list">
                  <li v-for="(op, i) in activeWpsDetailResult.change_report.operations" :key="i">{{ op }}</li>
                </ol>
              </div>

              <template v-if="wpsDetailReport">
                <div class="tl-detail-tabs" role="tablist">
                  <button
                    type="button"
                    role="tab"
                    class="tl-detail-tab"
                    :class="{ active: detailTab === 'toc' }"
                    :aria-selected="detailTab === 'toc'"
                    @click="detailTab = 'toc'"
                  >
                    目录变动
                    <span class="tl-detail-tab-badge">
                      {{ wpsDetailReport.toc.has_toc ? `${tocChangedCount} 处变化` : '无条目' }}
                    </span>
                  </button>
                  <button
                    type="button"
                    role="tab"
                    class="tl-detail-tab"
                    :class="{ active: detailTab === 'fields' }"
                    :aria-selected="detailTab === 'fields'"
                    @click="detailTab = 'fields'"
                  >
                    域刷新明细
                    <span v-if="wpsDetailReport.fields.changed_count > 0" class="tl-detail-tab-badge warn">
                      {{ wpsDetailReport.fields.changed_count }} 处更新
                    </span>
                    <span v-else class="tl-detail-tab-badge">{{ wpsDetailReport.fields.total_count }} 域</span>
                  </button>
                  <button
                    type="button"
                    role="tab"
                    class="tl-detail-tab"
                    :class="{ active: detailTab === 'body' }"
                    :aria-selected="detailTab === 'body'"
                    @click="detailTab = 'body'"
                  >
                    正文与执行说明
                    <span class="tl-detail-tab-badge" :class="wpsDetailReport.body_text.unchanged ? 'ok' : 'warn'">
                      {{ wpsDetailReport.body_text.unchanged ? '文字一致' : `${wpsDetailReport.body_text.changed_paragraph_count} 处差异` }}
                    </span>
                  </button>
                </div>

                <div v-if="detailTab === 'toc'" class="tl-detail-pane tl-detail-pane-page">
                  <template v-if="wpsDetailReport.toc.has_toc">
                    <div class="tl-detail-toolbar">
                      <div class="tl-pill-group">
                        <button
                          type="button"
                          class="tl-pill"
                          :class="{ active: tocOnlyChanged }"
                          :aria-pressed="tocOnlyChanged"
                          @click="tocOnlyChanged = true"
                        >
                          仅看有变化 ({{ tocChangedCount }})
                        </button>
                        <button
                          type="button"
                          class="tl-pill"
                          :class="{ active: !tocOnlyChanged }"
                          :aria-pressed="!tocOnlyChanged"
                          @click="tocOnlyChanged = false"
                        >
                          {{ wpsDetailReport.toc.truncated ? '全部已列条目' : '查看全部' }} ({{ wpsDetailReport.toc.items.length }})
                        </button>
                      </div>
                      <span v-if="wpsDetailReport.toc.truncated" class="tl-muted">
                        最多列出 300 条，优先展示有变化的条目。
                      </span>
                    </div>
                    <div v-if="tocChangedCount === 0 && tocOnlyChanged" class="tl-detail-calm-box">
                      自动目录共 {{ wpsDetailReport.toc.refreshed_count }} 条，未发现页码变化。切换筛选可浏览目录条目。
                    </div>
                    <div v-else-if="!tocVisibleItems.length" class="tl-detail-empty-box">
                      当前筛选条件下暂无可展示的目录条目。
                    </div>
                    <div v-else class="tl-detail-table-wrap tl-detail-table-wrap-page">
                      <table class="tl-detail-table tl-toc-table">
                        <thead>
                          <tr>
                            <th>状态</th>
                            <th>目录标题</th>
                            <th>原页码</th>
                            <th>新页码</th>
                          </tr>
                        </thead>
                        <tbody>
                          <tr v-for="(item, idx) in tocVisibleItems" :key="`${item.status}-${idx}`">
                            <td>
                              <span class="tl-status-tag" :class="tocStatusClass(item.status)">
                                {{ tocStatusLabel(item.status) }}
                              </span>
                            </td>
                            <td>
                              <div class="tl-toc-title" :style="tocTitleStyle(item)">{{ item.title || '（无标题）' }}</div>
                            </td>
                            <td class="tl-page-cell">{{ item.old_page ?? '—' }}</td>
                            <td class="tl-page-cell">{{ item.new_page ?? '—' }}</td>
                          </tr>
                        </tbody>
                      </table>
                    </div>
                  </template>
                  <div v-else class="tl-detail-empty-box">
                    未检出可对照的自动目录条目。如使用手工目录，请对照导出的 PDF 检查页码。
                  </div>
                </div>

                <div v-else-if="detailTab === 'fields'" class="tl-detail-pane tl-detail-pane-page">
                  <div v-if="wpsDetailReport.fields.by_type.length" class="tl-field-type-list">
                    <span
                      v-for="ft in wpsDetailReport.fields.by_type"
                      :key="ft.field_type"
                      class="tl-type-pill"
                      :class="{ 'has-change': ft.changed > 0 }"
                    >
                      {{ fieldTypeDisplay(ft.label, ft.field_type) }} {{ ft.total }} 个<template v-if="ft.changed > 0"> · {{ ft.changed }} 个变化</template>
                    </span>
                  </div>
                  <div v-else class="tl-detail-calm-box">未检出可用 Word 域。</div>

                  <div v-if="wpsDetailReport.fields.skipped_risky_types.length" class="tl-detail-warn-box">
                    <div class="tl-detail-warn-title">高危域跳过保护</div>
                    <div>为避免弹窗阻塞，刷新时会尝试锁定以下类型的域。数量按文档检出，实际跳过情况请人工核对。</div>
                    <div class="tl-detail-warn-list">
                      <span
                        v-for="risk in wpsDetailReport.fields.skipped_risky_types"
                        :key="risk.field_type"
                        class="tl-risk-pill"
                      >
                        {{ fieldTypeDisplay(risk.label, risk.field_type) }} × {{ risk.count }}
                      </span>
                    </div>
                  </div>

                  <h4 class="tl-detail-h4">
                    域值对照（{{ wpsDetailReport.fields.changed_samples_truncated ? '仅展示前 ' : '' }}{{ wpsDetailReport.fields.changed_samples.length }} 条）
                  </h4>
                  <p class="tl-muted">只计入能按位置、指令和出现顺序配对的域。整块目录的变化单独列在「目录变动」中。</p>
                  <div v-if="wpsDetailReport.fields.changed_samples.length" class="tl-detail-table-wrap tl-detail-table-wrap-page">
                    <table class="tl-detail-table tl-field-table">
                      <thead>
                        <tr>
                          <th style="width: 58px">位置</th>
                          <th style="width: 116px">域类型</th>
                          <th>原值 → 新值</th>
                          <th style="width: 190px">域指令</th>
                        </tr>
                      </thead>
                      <tbody>
                        <tr v-for="(fs, idx) in wpsDetailReport.fields.changed_samples" :key="idx">
                          <td class="tl-nowrap">{{ fs.location || '正文' }}</td>
                          <td>
                            <div class="tl-field-type-name">{{ fieldTypeDisplay(fs.label, fs.field_type) }}</div>
                          </td>
                          <td>
                            <div class="tl-val-before" :title="fs.before">{{ fs.before || '（空）' }}</div>
                            <div class="tl-val-arrow">→</div>
                            <div class="tl-val-after" :title="fs.after">{{ fs.after || '（空）' }}</div>
                          </td>
                          <td>
                            <code class="tl-field-instr" :title="fs.instruction">{{ fs.instruction || '—' }}</code>
                          </td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                  <div v-else class="tl-detail-calm-box">
                    未发现可对照的域值变化。
                  </div>
                </div>

                <div v-else class="tl-detail-pane tl-detail-pane-page">
                  <h4 class="tl-detail-h4">文件体积对照</h4>
                  <div class="tl-size-flow">
                    <div class="tl-size-item">
                      <span>原 Word</span>
                      <strong>{{ formatBytes(wpsDetailReport.original_docx_bytes) }}</strong>
                    </div>
                    <span class="tl-size-arrow">→</span>
                    <div class="tl-size-item">
                      <span>已刷域 Word</span>
                      <strong>{{ formatBytes(wpsDetailReport.refreshed_docx_bytes) }}</strong>
                    </div>
                    <span class="tl-size-arrow">+</span>
                    <div class="tl-size-item">
                      <span>导出 PDF</span>
                      <strong>{{ formatBytes(wpsDetailReport.refreshed_pdf_bytes) }}</strong>
                    </div>
                  </div>

                  <h4 class="tl-detail-h4">非域正文核对</h4>
                  <div
                    class="tl-detail-body-summary"
                    :class="wpsDetailReport.body_text.unchanged ? 'ok' : 'warn'"
                  >
                    <strong>
                      {{ wpsDetailReport.body_text.unchanged ? '非域正文未改动' : `检出 ${wpsDetailReport.body_text.changed_paragraph_count} 处段落差异` }}
                    </strong>
                    <span>
                      原 {{ wpsDetailReport.body_text.original_paragraph_count }} 段 · 现 {{ wpsDetailReport.body_text.refreshed_paragraph_count }} 段
                    </span>
                  </div>
                  <div class="tl-muted">核对正文与表格文字时合并连续空白，忽略空段、目录和动态域结果。图片、版式及页眉页脚请另行核对。</div>
                  <template v-if="!wpsDetailReport.body_text.unchanged">
                    <div v-if="wpsDetailReport.body_text.changed_paragraph_count > wpsDetailReport.body_text.changed_samples.length" class="tl-muted">
                      下表展示前 {{ wpsDetailReport.body_text.changed_samples.length }} 处差异片段。
                    </div>
                    <div
                      v-if="wpsDetailReport.body_text.changed_samples.length"
                      class="tl-detail-table-wrap tl-detail-table-wrap-page"
                      style="margin-top: 8px"
                    >
                      <table class="tl-detail-table">
                        <thead>
                          <tr>
                            <th style="width: 64px">序号</th>
                            <th>原段落</th>
                            <th>刷新后段落</th>
                          </tr>
                        </thead>
                        <tbody>
                          <tr
                            v-for="(bs, idx) in wpsDetailReport.body_text.changed_samples"
                            :key="`${bs.index}-${idx}`"
                          >
                            <td class="tl-nowrap">#{{ bs.index }}</td>
                            <td class="tl-diff-before">{{ bs.before || '（空）' }}</td>
                            <td class="tl-diff-after">{{ bs.after || '（空）' }}</td>
                          </tr>
                        </tbody>
                      </table>
                    </div>
                    <div v-else class="tl-detail-empty-box" style="margin-top: 8px">
                      未采集到具体差异段落样本，请下载文件后人工核对正文。
                    </div>
                  </template>

                  <h4 class="tl-detail-h4">本次执行步骤（{{ wpsDetailReport.operations.length }}）</h4>
                  <ol v-if="wpsDetailReport.operations.length" class="tl-ops-list">
                    <li v-for="(op, idx) in wpsDetailReport.operations" :key="idx">{{ op }}</li>
                  </ol>
                  <div v-else class="tl-muted">未提供执行步骤记录。</div>
                </div>
              </template>

              <div class="tl-detail-dlbar">
                <div class="tl-detail-dl-note">
                  <strong>文件下载与后续操作</strong>
                  <span class="tl-muted">刷新后的文件请人工复核目录与关键页后再使用</span>
                </div>
                <div class="tl-detail-dl-actions">
                  <a
                    v-for="item in detailDownloads"
                    :key="item.kind"
                    class="btn btn-sm"
                    :class="item.kind === 'pdf' ? 'btn-primary' : 'btn-secondary'"
                    :href="item.href"
                    download
                  >
                    <Icon name="download" :size="13" />
                    <span>下载 {{ item.label }}<template v-if="item.bytes != null">（{{ formatBytes(item.bytes) }}）</template></span>
                  </a>
                  <button
                    v-if="detailCanSendToAudit"
                    type="button"
                    class="btn btn-soft btn-sm"
                    @click="sendCurrentDetailToAudit"
                  >
                    <Icon name="shield" :size="13" />
                    <span>送去成品审标</span>
                  </button>
                  <span v-if="!detailDownloads.length" class="tl-muted">该记录暂无可下载文件或文件已过期。</span>
                </div>
              </div>
            </template>
          </div>
        </div>

        <!-- Compress Detail Body -->
        <div v-else-if="detailRecord.tool_type === 'compress' && activeCompressDetail" class="card">
          <div class="card-body stack-md tl-wps-detail">
            <div class="tl-detail-metrics">
              <div class="tl-detail-metric">
                <span class="tl-detail-metric-label">原文件大小</span>
                <strong class="tl-detail-metric-val">{{ formatBytes(activeCompressDetail.originalBytes) }}</strong>
              </div>
              <div class="tl-detail-metric">
                <span class="tl-detail-metric-label">瘦身后大小</span>
                <strong class="tl-detail-metric-val">{{ formatBytes(activeCompressDetail.compressedBytes) }}</strong>
              </div>
              <div class="tl-detail-metric">
                <span class="tl-detail-metric-label">体积变化</span>
                <strong class="tl-detail-metric-val" :class="activeCompressNoGain ? 'warn' : 'ok'">
                  {{ activeCompressNoGain ? '体积未降（0%）' : `减少 ${activeCompressDetail.savedPct}%` }}
                </strong>
                <span v-if="!activeCompressNoGain" class="tl-detail-metric-sub">
                  节省 {{ formatBytes(activeCompressDetail.savedBytes) }}
                </span>
              </div>
              <div class="tl-detail-metric">
                <span class="tl-detail-metric-label">图片重压</span>
                <strong class="tl-detail-metric-val">
                  {{ activeCompressDetail.imagesCompressed }} / {{ activeCompressDetail.imagesSeen }} 张
                </strong>
                <span v-if="activeCompressDetail.maxEdge" class="tl-detail-metric-sub">
                  长边上限 {{ activeCompressDetail.maxEdge }}px<template v-if="activeCompressDetail.jpegQuality"> · 质量 {{ activeCompressDetail.jpegQuality }}</template>
                </span>
              </div>
            </div>

            <div :class="activeCompressNoGain ? 'tl-detail-warn-box' : 'tl-detail-calm-box'" style="margin: 0">
              {{
                activeCompressNoGain
                  ? '已尝试重压内嵌图片，当前文件暂无可进一步压缩空间。请按需更换更强瘦身档位或核对原件。'
                  : '已完成内嵌图片重压并重新打包。结果仅供人工辅助核对，交标前请人工抽查文字、表格与红章清晰度。'
              }}
            </div>

            <div class="tl-detail-dlbar" style="margin-top: 0">
              <div class="tl-detail-dl-note">
                <strong>产出文件与后续操作</strong>
                <span class="tl-muted">{{ activeCompressDetail.outputFilename }}</span>
              </div>
              <div class="tl-detail-dl-actions">
                <a
                  v-if="activeCompressDetail.href"
                  class="btn btn-primary btn-sm"
                  :href="activeCompressDetail.href"
                  download
                >
                  <Icon name="download" :size="13" />
                  <span>下载瘦身版文件（{{ formatBytes(activeCompressDetail.compressedBytes) }}）</span>
                </a>
                <button
                  v-if="detailCanSendToAudit"
                  type="button"
                  class="btn btn-soft btn-sm"
                  @click="sendCurrentDetailToAudit"
                >
                  <Icon name="shield" :size="13" />
                  <span>送去成品审标</span>
                </button>
                <button
                  type="button"
                  class="btn btn-secondary btn-sm"
                  @click="restartToolFromDetail('compress')"
                >
                  <Icon name="plus" :size="13" />
                  <span>再瘦身一份</span>
                </button>
              </div>
            </div>
          </div>
        </div>
      </template>
    </template>

    <!-- Create Delivery Tool Task Modal -->
    <div v-if="showToolModal" class="modal-backdrop" @click.self="closeToolModal">
      <div class="modal-panel tl-create-modal">
        <div class="modal-header">
          <h3 class="card-title">
            {{ toolModalMode === 'wps_deliver' ? '新建 WPS 刷目录并导出 PDF' : '新建标书体积瘦身' }}
          </h3>
          <button
            type="button"
            class="btn btn-ghost btn-sm"
            aria-label="关闭"
            @click="closeToolModal"
          >
            <Icon name="x" :size="16" />
          </button>
        </div>

        <div class="modal-body stack-md">
          <div style="display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap">
            <div class="view-toggle" role="tablist" aria-label="选择交标工具">
              <button
                type="button"
                role="tab"
                :aria-selected="toolModalMode === 'wps_deliver'"
                :class="{ active: toolModalMode === 'wps_deliver' }"
                @click="toolModalMode = 'wps_deliver'"
              >
                WPS 刷目录导 PDF
              </button>
              <button
                type="button"
                role="tab"
                :aria-selected="toolModalMode === 'compress'"
                :class="{ active: toolModalMode === 'compress' }"
                @click="toolModalMode = 'compress'"
              >
                标书体积瘦身
              </button>
            </div>
            <span class="subtle" style="font-size: 12px">纯本地确定性处理 · 后台执行不惧切页</span>
          </div>

          <div v-if="linkedHandoff" class="tl-handoff-bar" role="status">
            <div class="tl-handoff-main">
              <span class="tl-handoff-badge"><Icon name="package" :size="12" /> 已带入</span>
              <span class="tl-handoff-text">
                已从 AI 写标项目《{{ linkedHandoff.project_name }}》带入《{{ linkedHandoff.bid_file.filename }}》（{{ formatBytes(linkedHandoff.bid_file.size_bytes) }}）
              </span>
            </div>
            <button type="button" class="tl-handoff-cancel" @click="cancelLinkedHandoff">取消关联</button>
          </div>

          <!-- WPS Refresh Form -->
          <template v-if="toolModalMode === 'wps_deliver'">
            <p class="subtle" style="margin: 0; font-size: 13px">
              自动更新 Word 目录、PAGEREF 页码与域引用，核验域错误并导出 Word + PDF；如检出域错将保留下载供人工修正，结果仅供人工辅助核对。
            </p>

            <div v-if="wpsLoading || isWpsServerRunning" class="tl-busy-strip" style="margin-top: 0" role="status">
              <div class="tl-busy-top">
                <span><i class="tl-spin" /> 当前已有 WPS 刷目录任务正在后台执行中（大文件约需 20～90 秒），请稍候完成后再发起新任务。</span>
                <span class="tl-busy-time">已用 {{ wpsElapsedText }}</span>
              </div>
              <div class="tl-busy-bar"><div class="tl-busy-indet" /></div>
            </div>

            <input
              ref="wpsInputRef"
              type="file"
              accept=".docx"
              style="display: none"
              @change="handleWpsFilePick"
            />
            <div
              class="tl-box"
              :class="{ 'is-over': wpsDragOver }"
              role="button"
              tabindex="0"
              @click="wpsInputRef?.click()"
              @keydown.enter.prevent="wpsInputRef?.click()"
              @dragover.prevent="wpsDragOver = true"
              @dragleave.prevent="wpsDragOver = false"
              @drop.prevent="onWpsDrop"
            >
              <div class="tl-box-head">
                <div class="tl-box-k">选择 Word 标书（.docx）</div>
                <button
                  v-if="wpsFile && !wpsLoading && !isWpsServerRunning"
                  type="button"
                  class="btn btn-ghost btn-sm"
                  style="padding: 1px 6px; font-size: 12px"
                  @click.stop="clearWpsFile"
                >
                  清除
                </button>
              </div>
              <div class="tl-box-v">
                {{
                  wpsFile
                    ? `${wpsFile.name} (${formatBytes(wpsFile.size)})`
                    : linkedHandoff
                      ? `默认使用已带入的《${linkedHandoff.bid_file.filename}》，点击或拖入可改选本地文件`
                      : '拖入或点击选择 .docx 文件'
                }}
              </div>
            </div>
          </template>

          <!-- Bid Slimmer Form -->
          <template v-else>
            <p class="subtle" style="margin: 0; font-size: 13px">
              自动重压 Word/PDF 中超大贴图与截图，保持文字和红章清晰可读，压缩超大文件体积以解决 50MB / 100MB 上传超限。
            </p>

            <div v-if="slimLoading || isSlimServerRunning" class="tl-busy-strip" style="margin-top: 0" role="status">
              <div class="tl-busy-top">
                <span><i class="tl-spin" /> 当前已有体积瘦身任务正在后台执行中，请稍候完成后再发起新任务。</span>
                <span class="tl-busy-time">已用 {{ slimElapsedText }}</span>
              </div>
              <div class="tl-busy-bar"><div class="tl-busy-indet" /></div>
            </div>

            <input
              ref="slimInputRef"
              type="file"
              accept=".docx,.pdf"
              style="display: none"
              @change="handleSlimFilePick"
            />
            <div
              class="tl-box"
              :class="{ 'is-over': slimDragOver }"
              role="button"
              tabindex="0"
              @click="slimInputRef?.click()"
              @keydown.enter.prevent="slimInputRef?.click()"
              @dragover.prevent="slimDragOver = true"
              @dragleave.prevent="slimDragOver = false"
              @drop.prevent="onSlimDrop"
            >
              <div class="tl-box-head">
                <div class="tl-box-k">选择超大标书（.docx / .pdf）</div>
                <button
                  v-if="slimFile && !slimLoading && !isSlimServerRunning"
                  type="button"
                  class="btn btn-ghost btn-sm"
                  style="padding: 1px 6px; font-size: 12px"
                  @click.stop="clearSlimFile"
                >
                  清除
                </button>
              </div>
              <div class="tl-box-v">
                {{
                  slimFile
                    ? `${slimFile.name} (${formatBytes(slimFile.size)})`
                    : linkedHandoff
                      ? `默认使用已带入的《${linkedHandoff.bid_file.filename}》，点击或拖入可改选本地文件`
                      : '拖入或点击选择需压缩的文件'
                }}
              </div>
            </div>

            <div class="field">
              <span class="field-label">压缩清晰度档位</span>
              <div class="chip-row">
                <button
                  type="button"
                  class="chip"
                  :class="{ active: slimPreset === 'hq' }"
                  @click="slimPreset = 'hq'"
                >
                  高清（2200px）
                </button>
                <button
                  type="button"
                  class="chip"
                  :class="{ active: slimPreset === 'balanced' }"
                  @click="slimPreset = 'balanced'"
                >
                  平衡推荐（1800px）
                </button>
                <button
                  type="button"
                  class="chip"
                  :class="{ active: slimPreset === 'strong' }"
                  @click="slimPreset = 'strong'"
                >
                  强力瘦身（1400px）
                </button>
              </div>
            </div>
          </template>
        </div>

        <div class="modal-footer">
          <button type="button" class="btn btn-secondary" @click="closeToolModal">取消</button>
          <button
            v-if="toolModalMode === 'wps_deliver'"
            type="button"
            class="btn btn-primary"
            :disabled="(!wpsFile && !linkedHandoff) || wpsLoading || isWpsServerRunning"
            @click="handleWpsDeliver"
          >
            <span v-if="wpsLoading || isWpsServerRunning" class="spinner" />
            <span>刷目录并导出 PDF</span>
          </button>
          <button
            v-else
            type="button"
            class="btn btn-primary"
            :disabled="(!slimFile && !linkedHandoff) || slimLoading || isSlimServerRunning"
            @click="handleCompress"
          >
            <span v-if="slimLoading || isSlimServerRunning" class="spinner" />
            <span>开始压缩瘦身</span>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.tools-page {
  max-width: 1200px;
  margin: 0 auto;
  padding: 20px 20px 44px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.tl-title {
  margin: 0;
  font-size: 21px;
  font-weight: 700;
  color: #241b15;
}
.tl-sub {
  margin: 4px 0 0;
  font-size: 13px;
  color: #6d6157;
}
.tl-tabs {
  display: flex;
  gap: 8px;
  border-bottom: 1px solid #e7dfd6;
  padding-bottom: 8px;
  flex-wrap: wrap;
}
.tl-tab {
  border: 1px solid transparent;
  background: transparent;
  padding: 7px 14px;
  border-radius: 8px;
  font-size: 13.5px;
  font-weight: 600;
  color: #5c5148;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.tl-tab.active {
  background: #ffffff;
  border-color: #dfd3c6;
  color: #9f4a27;
}
.tl-running-banner {
  padding: 12px 14px;
  border-radius: 12px;
  background: #fff8f2;
  border: 1px solid #ebd5c3;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.tl-running-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.tl-running-title {
  display: inline-flex;
  align-items: center;
  font-size: 13px;
  font-weight: 700;
  color: #4b3223;
}
.tl-running-hint {
  font-size: 12px;
  color: #7c6f64;
}
.tl-running-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.tl-running-item {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 12.5px;
  color: #362a22;
}
.tl-running-type {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 8px;
  border-radius: 999px;
  background: #f6e4d5;
  color: #8c4627;
  font-size: 11.5px;
  font-weight: 600;
  flex-shrink: 0;
}
.tl-running-name {
  font-weight: 600;
  color: #241b15;
  word-break: break-all;
  min-width: 0;
}
.tl-running-elapsed {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-weight: 700;
  color: #b4532a;
}
.tl-running-jump {
  margin-left: auto;
  border: 1px solid #dfbaa6;
  background: #ffffff;
  color: #9f4a27;
  padding: 4px 10px;
  border-radius: 7px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}
.tl-running-jump:hover {
  background: #9f4a27;
  border-color: #9f4a27;
  color: #ffffff;
}
.tl-stack {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.tl-card {
  background: #ffffff;
  border: 1px solid #e7dfd6;
  border-radius: 12px;
  padding: 16px 18px;
}
.tl-handoff-bar {
  grid-column: 1 / -1;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding: 10px 14px;
  border-radius: 10px;
  background: #f0fdf4;
  border: 1px solid #bbf7d0;
}
.tl-handoff-main {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  min-width: 0;
  font-size: 13px;
  color: #1f3d2b;
}
.tl-handoff-badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  background: #dcfce7;
  border: 1px solid #86efac;
  color: #166534;
  font-size: 11.5px;
  font-weight: 600;
  flex-shrink: 0;
}
.tl-handoff-text {
  font-weight: 500;
  word-break: break-all;
}
.tl-handoff-cancel {
  border: 1px solid #bbf7d0;
  background: #ffffff;
  color: #166534;
  padding: 4px 10px;
  border-radius: 7px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  flex-shrink: 0;
}
.tl-handoff-cancel:hover {
  background: #dcfce7;
  border-color: #86efac;
}
.tl-grid-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}
@media (max-width: 860px) {
  .tl-grid-2 {
    grid-template-columns: 1fr;
  }
}
.tl-box {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 16px;
  border: 1.5px dashed #d3c4b5;
  border-radius: 10px;
  background: #fcfaf7;
  cursor: pointer;
}
.tl-box:hover,
.tl-box.is-over {
  border-color: #b25432;
  background: #fdf6f1;
}
.tl-box-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.tl-create-modal {
  max-width: 680px;
}
.tl-latest-result {
  padding: 14px 18px;
}
.tl-latest-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
}
.tl-latest-file {
  color: var(--ink-primary);
  word-break: break-all;
}
.tl-row-active td {
  background: #fff8f2;
}
.tl-progress-card {
  padding: 20px 22px;
  background: linear-gradient(180deg, #fffbf7 0%, #fcf6ef 100%);
  border-color: #ebd7c5;
}
.tl-progress-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
.tl-progress-title {
  display: inline-flex;
  align-items: center;
  gap: 9px;
  font-size: 14px;
  font-weight: 700;
  color: #2b1d14;
}
.tl-step-grid {
  margin-top: 16px;
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}
@media (max-width: 820px) {
  .tl-step-grid {
    grid-template-columns: 1fr;
  }
}
.tl-step-item {
  padding: 11px 12px;
  border-radius: 10px;
  background: #ffffff;
  border: 1px solid #eadfd4;
}
.tl-step-item.is-running {
  border-color: #d98d64;
  background: #fff8f2;
}
.tl-step-item.is-done {
  border-color: #bfe3cb;
  background: #f6fdf8;
}
.tl-step-top {
  display: flex;
  align-items: center;
  gap: 6px;
}
.tl-step-dot {
  width: 14px;
  height: 14px;
  border-radius: 50%;
  background: #ece3da;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  color: #166534;
}
.tl-step-item.is-done .tl-step-dot {
  background: #dcfce7;
}
.tl-step-item.is-running .tl-step-dot {
  background: #fde4d4;
}
.tl-step-pulse {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #b4532a;
}
.tl-step-name {
  font-size: 12.5px;
  font-weight: 600;
  color: #2b1d14;
  flex: 1;
}
.tl-step-badge {
  font-size: 11px;
  color: #8a7768;
}
.tl-step-item.is-running .tl-step-badge {
  color: #b4532a;
  font-weight: 600;
}
.tl-step-item.is-done .tl-step-badge {
  color: #15803d;
  font-weight: 600;
}
.tl-step-detail {
  margin-top: 5px;
  font-size: 12px;
  color: #7c6b5d;
  word-break: break-all;
}
.tl-detail-pane-page {
  max-height: none;
  overflow: visible;
}
.tl-detail-table-wrap-page {
  max-height: 460px;
}
.tl-box-k {
  font-size: 12px;
  font-weight: 600;
  color: #8c4627;
}
.tl-box-v {
  font-size: 13.5px;
  color: #2b211b;
  word-break: break-all;
}
.tl-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-top: 12px;
  flex-wrap: wrap;
}
.tl-muted {
  font-size: 12.5px;
  color: #7c6f64;
}
.tl-metrics {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 10px;
}
.tl-metric {
  background: #fff;
  border: 1px solid #e7dfd6;
  border-radius: 10px;
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.tl-metric span {
  font-size: 12px;
  color: #7c6f64;
}
.tl-metric strong {
  font-size: 18px;
  color: #241b15;
}
.tl-metric strong.ok {
  color: #15803d;
}
.tl-metric strong.warn {
  color: #b45309;
}
.tl-metric strong.bad {
  color: #b91c1c;
}
.tl-h3 {
  margin: 0 0 10px;
  font-size: 15px;
  font-weight: 700;
  color: #241b15;
}
.tl-ok-box {
  padding: 12px 14px;
  border-radius: 8px;
  background: #f0fdf4;
  border: 1px solid #bbf7d0;
  color: #166534;
  font-size: 13.5px;
}
.tl-findings {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.tl-finding {
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid #efe7de;
  background: #fffdfb;
}
.tl-finding.blocker {
  border-left: 3px solid #dc2626;
}
.tl-finding.warning {
  border-left: 3px solid #d97706;
}
.tl-f-top {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.tl-f-detail {
  font-size: 13px;
  color: #362a22;
  margin-top: 5px;
}
.tl-f-sug {
  font-size: 12px;
  color: #8c4627;
  margin-top: 4px;
}
.tl-legend {
  display: flex;
  gap: 14px;
  font-size: 12px;
  color: #6d6157;
  margin-bottom: 10px;
  flex-wrap: wrap;
}
.dot {
  display: inline-block;
  width: 10px;
  height: 10px;
  border-radius: 3px;
  margin-right: 4px;
  vertical-align: middle;
}
.dot.sealed {
  background: #dcfce7;
  border: 1px solid #16a34a;
}
.dot.missing {
  background: #fee2e2;
  border: 1px solid #dc2626;
}
.dot.blank {
  background: #fef3c7;
  border: 1px solid #d97706;
}
.dot.plain {
  background: #f5f1ec;
  border: 1px solid #d6ccc2;
}
.tl-page-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}
.tl-pg-cell {
  width: 44px;
  text-align: center;
  padding: 4px 0;
  font-size: 11.5px;
  border-radius: 6px;
  background: #f5f1ec;
  border: 1px solid #e2d9cf;
  color: #52473e;
  cursor: default;
}
.tl-pg-cell.sealed {
  background: #dcfce7;
  border-color: #86efac;
  color: #166534;
  font-weight: 600;
}
.tl-pg-cell.missing {
  background: #fee2e2;
  border-color: #f87171;
  color: #991b1b;
  font-weight: 700;
}
.tl-pg-cell.blank {
  background: #fef3c7;
  border-color: #fbbf24;
  color: #92400e;
}
.tl-preset-row {
  display: flex;
  gap: 6px;
  margin-top: 10px;
  flex-wrap: wrap;
}
.tl-pill {
  border: 1px solid #dfd5ca;
  background: #faf7f3;
  padding: 4px 10px;
  border-radius: 999px;
  font-size: 12px;
  cursor: pointer;
  color: #594e45;
}
.tl-pill.active {
  background: #9f4a27;
  border-color: #9f4a27;
  color: #fff;
}
.tl-result-box {
  margin-top: 14px;
  padding: 12px 14px;
  border-radius: 10px;
  background: #faf7f3;
  border: 1px solid #e7dfd6;
}
.tl-res-line {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.tl-dl-row {
  display: flex;
  gap: 10px;
  margin-top: 10px;
  flex-wrap: wrap;
}
.tl-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 32px;
  padding: 0 13px;
  border-radius: 7px;
  font-size: 13px;
  font-weight: 500;
  color: #362a22;
  background: #ffffff;
  border: 1px solid #d9cdc1;
  text-decoration: none;
  cursor: pointer;
  transition: all 0.15s ease;
}
.tl-btn:hover {
  color: #9f4a27;
  border-color: #c98f73;
  background: #fff9f5;
}
.tl-btn-primary {
  background: #9f4a27;
  border-color: #9f4a27;
  color: #ffffff;
}
.tl-btn-primary:hover {
  background: #873d1e;
  border-color: #873d1e;
  color: #ffffff;
}
.tl-hist-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.tl-hist-title-group {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.tl-hist-title {
  margin: 0;
  font-size: 15px;
  font-weight: 700;
  color: #241b15;
}
.tl-hist-filters {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.tl-search {
  border: 1px solid #dfd4c9;
  border-radius: 7px;
  padding: 5px 10px;
  font-size: 12.5px;
  width: 210px;
  color: #2c221b;
  background: #fffdfb;
}
.tl-empty {
  padding: 26px 12px;
  text-align: center;
  color: #84776c;
  font-size: 13px;
}
.tl-table-wrap {
  overflow-x: auto;
}
.tl-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
.tl-table th,
.tl-table td {
  padding: 10px 10px;
  border-bottom: 1px solid #f0e9e1;
  text-align: left;
  vertical-align: middle;
}
.tl-table th {
  font-size: 12px;
  font-weight: 600;
  color: #71645a;
  background: #faf7f3;
}
.tl-table tbody tr.is-active {
  background: #fff8f2;
}
.tl-rec-title {
  font-weight: 600;
  color: #241b15;
  word-break: break-all;
}
.tl-rec-summary {
  font-size: 12.5px;
  color: #4b4037;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 2px;
}
.tl-row-ops {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-wrap: nowrap;
  white-space: nowrap;
}
.tl-op-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  height: 26px;
  padding: 0 9px;
  border-radius: 6px;
  font-size: 12px;
  font-weight: 500;
  line-height: 1;
  color: #3d3129;
  background: #ffffff;
  border: 1px solid #dfd4c9;
  text-decoration: none;
  cursor: pointer;
  transition: all 0.15s ease;
}
.tl-op-btn:hover {
  color: #9f4a27;
  border-color: #c98f73;
  background: #fff9f5;
}
.tl-op-btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
.tl-btn-accent,
.tl-op-btn-accent {
  color: #9f4a27;
  border-color: #dfbaa6;
  background: #fff8f3;
}
.tl-btn-accent:hover,
.tl-op-btn-accent:hover {
  color: #ffffff;
  border-color: #9f4a27;
  background: #9f4a27;
}
.tl-op-btn-danger {
  color: #b91c1c;
  border-color: transparent;
  background: transparent;
  padding: 0 7px;
}
.tl-op-btn-danger:hover {
  color: #991b1b;
  border-color: #f4c2c2;
  background: #fef2f2;
}
.tl-err-text {
  color: #b91c1c;
  font-size: 13px;
}
.tl-busy-strip {
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: 9px;
  background: #fff8f2;
  border: 1px solid #ebd5c3;
}
.tl-busy-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12.5px;
  color: #4b3223;
  flex-wrap: wrap;
}
.tl-busy-time {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-weight: 700;
  color: #b4532a;
}
.tl-spin {
  width: 12px;
  height: 12px;
  border-radius: 50%;
  border: 2px solid #e7c9b3;
  border-top-color: #b4532a;
  animation: tl-spin 0.8s linear infinite;
  display: inline-block;
  vertical-align: -1px;
  margin-right: 5px;
}
@keyframes tl-spin {
  to {
    transform: rotate(360deg);
  }
}
.tl-busy-bar {
  margin-top: 8px;
  height: 5px;
  border-radius: 999px;
  background: #efe3d6;
  overflow: hidden;
  position: relative;
}
.tl-busy-indet {
  width: 38%;
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, #c66235 0%, #a84722 100%);
  animation: tl-slide 1.5s ease-in-out infinite;
}
@keyframes tl-slide {
  0% {
    transform: translateX(-110%);
  }
  100% {
    transform: translateX(300%);
  }
}
.tl-change-summary {
  display: flex;
  gap: 8px;
  align-items: baseline;
  margin-top: 10px;
  font-size: 13px;
  color: #703619;
  font-weight: 600;
}
.tl-change-summary-dot { flex: none; width: 7px; height: 7px; border-radius: 50%; background: #b25432; }
.tl-wps-modal-title { padding-right: 30px; color: #241b15; }
.tl-wps-modal-title-main, .tl-wps-modal-sub, .tl-detail-tabs, .tl-detail-toolbar, .tl-pill-group,
.tl-field-type-list, .tl-detail-warn-list, .tl-size-flow, .tl-detail-body-summary,
.tl-detail-dlbar, .tl-detail-dl-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.tl-wps-modal-title-main { font-size: 18px; }
.tl-wps-modal-title-main svg { color: #9f4a27; }
.tl-wps-modal-sub { margin: 4px 0 14px; font-size: 13px; color: #594e45; font-weight: 400; gap: 2px 8px; }
.tl-wps-modal-file { max-width: 100%; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.tl-wps-detail {
  --line: #e7dfd6;
  --accent: #9f4a27;
  --paper: #fbf8f4;
  color: #362a22;
  font-size: 13px;
  line-height: 1.55;
  font-variant-numeric: tabular-nums;
  overflow-wrap: anywhere;
}
.tl-wps-detail .tl-muted, .tl-detail-metric-sub { font-size: 12px; color: #706258; }
.tl-detail-loading, .tl-detail-empty-box { padding: 28px 12px; text-align: center; color: #6d6157; }
.tl-detail-metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; }
.tl-detail-metric {
  display: grid;
  gap: 4px;
  align-content: start;
  padding: 11px 12px;
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 9px;
}
.tl-detail-metric-label { color: #6d6157; }
.tl-detail-metric-val { color: #241b15; font-size: 16px; }
.tl-muted-strong { font-size: 14px; color: #66584c; }
.tl-detail-delta { font-size: 12px; color: #6d6157; }
.tl-detail-delta.up, .tl-detail-delta.down { color: var(--accent); font-weight: 600; }
.tl-wps-detail .ok, .tl-val-after, .tl-diff-after { color: #16643b; }
.tl-wps-detail .warn { color: #994a08; }
.tl-detail-calm-box, .tl-detail-warn-box, .tl-detail-err-box, .tl-detail-legacy {
  padding: 9px 12px;
  border-radius: 7px;
  margin: 10px 0;
}
.tl-detail-calm-box { color: #555e61; background: #f3f6f6; }
.tl-detail-warn-box, .tl-detail-legacy { color: #874309; background: #fff5df; }
.tl-detail-err-box { color: #9e2828; background: #fff0ee; }
.tl-detail-warn-title, .tl-detail-err-title { font-weight: 600; }
.tl-detail-err-list, .tl-ops-list { margin: 5px 0 0; padding-left: 20px; }
.tl-detail-err-list { max-height: 108px; overflow: auto; }
.tl-detail-tabs { gap: 18px; border-bottom: 1px solid var(--line); }
.tl-detail-tab {
  display: inline-flex;
  gap: 6px;
  align-items: center;
  border: none;
  border-bottom: 2px solid transparent;
  background: transparent;
  padding: 9px 1px;
  cursor: pointer;
  color: #594e45;
  font-size: 14px;
  font-weight: 600;
}
.tl-detail-tab:hover, .tl-detail-tab.active { color: var(--accent); }
.tl-detail-tab.active { border-bottom-color: currentColor; }
.tl-detail-tab-badge, .tl-status-tag, .tl-type-pill, .tl-risk-pill {
  font-size: 12px;
  font-weight: 500;
  line-height: 1.7;
  padding: 1px 7px;
  background: #f3efeb;
  border-radius: 5px;
}
.tl-detail-pane { padding: 14px 2px 4px; max-height: clamp(210px, 100dvh - 430px, 480px); overflow: auto; }
.tl-detail-toolbar, .tl-detail-body-summary, .tl-detail-dlbar { justify-content: space-between; }
.tl-detail-toolbar { margin-bottom: 10px; }
.tl-detail-table-wrap { border: 1px solid var(--line); border-radius: 8px; overflow: auto; max-height: 34vh; }
.tl-detail-table { width: 100%; min-width: 430px; table-layout: fixed; border-spacing: 0; }
.tl-detail-table th, .tl-detail-table td { padding: 9px 10px; vertical-align: middle; text-align: left; }
.tl-detail-table th { position: sticky; top: 0; background: #f6f1eb; color: #645649; font-size: 12px; }
.tl-detail-table td { border-top: 1px solid #f0e9e1; }
.tl-detail-table tbody tr:hover { background: var(--paper); }
.tl-toc-table th:first-child { width: 90px; }
.tl-toc-table th:nth-child(n+3) { width: 78px; }
.tl-status-tag.changed, .tl-type-pill.has-change, .tl-detail-tab.active .tl-detail-tab-badge { color: #904121; background: #f9e6d7; }
.tl-status-tag.added { color: #16643b; background: #e3f5eb; }
.tl-status-tag.removed { color: #a1332c; background: #ffe8e6; }
.tl-page-cell, .tl-field-instr { font-family: ui-monospace, Consolas, monospace; }
.tl-page-cell:last-child { font-weight: 600; }
.tl-detail-h4 { margin: 14px 0 7px; font-size: 14px; color: #362a22; }
.tl-detail-h4:first-child { margin-top: 0; }
.tl-detail-warn-list { margin-top: 6px; }
.tl-risk-pill { background: #fff; }
.tl-field-table { min-width: 550px; }
.tl-field-instr, .tl-field-type-name { font-size: 12px; color: #594e45; }
.tl-val-before, .tl-val-after, .tl-val-arrow { display: inline; }
.tl-val-before, .tl-diff-before { color: #98402e; }
.tl-val-arrow { margin: 0 6px; color: #7c6f64; }
.tl-size-flow { background: var(--paper); border-radius: 7px; padding: 10px 14px; }
.tl-size-item { flex: 1; display: flex; align-items: baseline; flex-wrap: wrap; justify-content: center; gap: 0 8px; }
.tl-size-arrow, .tl-size-item span { color: #6d6157; }
.tl-ops-list li { margin-bottom: 5px; }
.tl-ops-list li::marker { font-weight: 600; color: var(--accent); }
.tl-detail-dlbar { border-top: 1px solid var(--line); margin-top: 12px; padding-top: 14px; }
.tl-detail-dl-note { display: grid; gap: 2px; }
@media (max-width: 760px) {
  .tl-detail-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .tl-detail-metric { padding: 8px; gap: 2px; }
  .tl-detail-metric-val { font-size: 14px; }
  .tl-detail-tabs { justify-content: space-between; gap: 2px; }
  .tl-detail-tab { font-size: 13px; }
  .tl-detail-tab-badge, .tl-detail-dl-note { display: none; }
  .tl-toc-table { min-width: 0; font-size: 12px; }
  .tl-toc-table th, .tl-toc-table td { padding: 8px 4px; }
  .tl-toc-table th:first-child { width: 66px; }
  .tl-toc-table th:nth-child(n+3) { width: 48px; }
  .tl-status-tag { padding: 1px 4px; }
  .tl-detail-dl-actions { width: 100%; }
  .tl-detail-dl-actions a { flex: auto; }
  .tl-size-item { flex-direction: column; align-items: center; font-size: 12px; }
}
</style>
