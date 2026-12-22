import { computed, ref } from 'vue';
import { api, ApiError } from '@/api/client';
import type {
  CompressBidResponse,
  DeliveryToolActiveTask,
  DeliveryToolOutput,
  DeliveryToolRecordSummary,
  DeliveryToolType,
  DeliveryHandoffPreview,
  DualCompareResponse,
  WpsDeliverResponse,
} from '@/api/types';
import { useToast } from '@/stores/toast';

export type DeliveryToolActiveTab = 'dual' | 'wps_slim';
export type SlimPreset = 'balanced' | 'strong' | 'hq';

export interface DeliveryRunningTaskItem {
  key: string;
  tool_type: DeliveryToolType;
  toolLabel: string;
  title: string;
  tab: DeliveryToolActiveTab;
  elapsedText: string;
}

export interface DeliveryToolFinishedEvent {
  toolType: 'wps_deliver' | 'compress';
  status: 'completed' | 'warning' | 'failed';
  recordId: string | null;
  title: string;
  error: string;
  at: number;
}

// Module-level singleton state: survives route changes and view unmounts.
const activeTab = ref<DeliveryToolActiveTab>('wps_slim');

const dualWord = ref<File | null>(null);
const dualPdf = ref<File | null>(null);
const wpsFile = ref<File | null>(null);
const slimFile = ref<File | null>(null);
const slimPreset = ref<SlimPreset>('balanced');
const linkedHandoff = ref<DeliveryHandoffPreview | null>(null);

const dualLoading = ref(false);
const dualStartedAtMs = ref<number | null>(null);
const dualActiveTitle = ref('');
const dualResult = ref<DualCompareResponse | null>(null);

const wpsLoading = ref(false);
const wpsStartedAtMs = ref<number | null>(null);
const wpsActiveTitle = ref('');
const wpsLastTitle = ref('');
const wpsLastError = ref('');
const wpsResult = ref<WpsDeliverResponse | null>(null);

const wpsDetailOpen = ref(false);
const wpsDetailLoading = ref(false);
const wpsDetailTitle = ref('');
const wpsDetailCreatedAt = ref('');
const wpsDetailRecordId = ref('');
const wpsDetailResult = ref<WpsDeliverResponse | null>(null);
const wpsDetailOutputs = ref<DeliveryToolOutput[]>([]);
const wpsDetailIsLegacy = ref(false);

const slimLoading = ref(false);
const slimStartedAtMs = ref<number | null>(null);
const slimActiveTitle = ref('');
const slimLastTitle = ref('');
const slimLastError = ref('');
const slimResult = ref<CompressBidResponse | null>(null);
const lastFinishedEvent = ref<DeliveryToolFinishedEvent | null>(null);

const historyRecords = ref<DeliveryToolRecordSummary[]>([]);
const historyLoading = ref(false);
const historyError = ref('');
const historyTypeFilter = ref<'all' | DeliveryToolType>('all');
const historySearch = ref('');
const loadingReportId = ref('');
const activeHistoryRecordId = ref('');

const serverActiveTasks = ref<DeliveryToolActiveTask[]>([]);
const clockTick = ref(0);

let dualReqSeq = 0;
let wpsReqSeq = 0;
let slimReqSeq = 0;
let reportReqSeq = 0;
let wpsDetailReqSeq = 0;

let pollTimer: ReturnType<typeof setInterval> | null = null;
let clockTimer: ReturnType<typeof setInterval> | null = null;
let inFlight = false;
let pendingResync = false;
let resetEpoch = 0;

// Server tasks observed running; only these are eligible for finish notifications.
const trackedServerRunningIds = new Set<string>();
// Server running tasks matched to a local request in this session (local flow handles toast/history).
const localServerTaskIds = new Set<string>();
// Terminal server tasks already notified/consumed (prevents duplicate toasts across polls).
const notifiedTerminalIds = new Set<string>();
// Local receive time for each server task, used to smooth elapsed time between polls.
const serverTaskSyncedAtMs = new Map<string, number>();

const toast = useToast();

function toolTypeLabel(toolType: DeliveryToolType): string {
  if (toolType === 'dual_compare') return '双稿比对';
  if (toolType === 'wps_deliver') return 'WPS 刷目录';
  return '体积瘦身';
}

function tabForToolType(toolType: DeliveryToolType): DeliveryToolActiveTab {
  return toolType === 'dual_compare' ? 'dual' : 'wps_slim';
}

function isToolLocallyRunning(toolType: DeliveryToolType): boolean {
  if (toolType === 'dual_compare') return dualLoading.value;
  if (toolType === 'wps_deliver') return wpsLoading.value;
  return slimLoading.value;
}

function hasRunningLocalTask(): boolean {
  return dualLoading.value || wpsLoading.value || slimLoading.value;
}

function hasRunningServerTask(): boolean {
  return serverActiveTasks.value.some((task) => task.status === 'running');
}

function stopTimers(): void {
  if (pollTimer !== null) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  if (clockTimer !== null) {
    clearInterval(clockTimer);
    clockTimer = null;
  }
}

function ensureTimers(): void {
  const serverRunning = hasRunningServerTask();
  const anyRunning = serverRunning || hasRunningLocalTask();
  if (!anyRunning) {
    stopTimers();
    return;
  }
  const timerEpoch = resetEpoch;
  if (serverRunning) {
    if (pollTimer === null) {
      pollTimer = setInterval(() => {
        if (timerEpoch !== resetEpoch) return;
        void syncActiveDeliveryTasks();
      }, 2000);
    }
  } else if (pollTimer !== null) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  if (clockTimer === null) {
    clockTimer = setInterval(() => {
      if (timerEpoch !== resetEpoch) return;
      if (!hasRunningServerTask() && !hasRunningLocalTask()) {
        stopTimers();
        return;
      }
      clockTick.value += 1;
    }, 1000);
  }
}

function formatElapsed(ms: number): string {
  const totalSec = Math.max(0, Math.floor(ms / 1000));
  const mm = String(Math.floor(totalSec / 60)).padStart(2, '0');
  const ss = String(totalSec % 60).padStart(2, '0');
  return `${mm}:${ss}`;
}

function elapsedSince(startedAtMs: number | null): number {
  if (startedAtMs == null) return 0;
  return Math.max(0, Date.now() - startedAtMs);
}

function serverTaskElapsedMs(task: DeliveryToolActiveTask): number {
  let totalMs = Math.max(0, Number(task.elapsed_ms ?? 0));
  if (task.status === 'running') {
    const syncedAt = serverTaskSyncedAtMs.get(task.task_id);
    if (syncedAt != null) {
      totalMs += Math.max(0, Date.now() - syncedAt);
    }
  }
  return totalMs;
}

function runningServerTaskFor(toolType: DeliveryToolType): DeliveryToolActiveTask | undefined {
  return serverActiveTasks.value.find((task) => task.tool_type === toolType && task.status === 'running');
}

function settleLocalServerOverlay(toolType: DeliveryToolType): void {
  const hadRunning = serverActiveTasks.value.some((t) => t.tool_type === toolType && t.status === 'running');
  if (hadRunning) {
    serverActiveTasks.value = serverActiveTasks.value.filter(
      (t) => !(t.tool_type === toolType && t.status === 'running' && localServerTaskIds.has(t.task_id)),
    );
    void syncActiveDeliveryTasks();
  }
}

function wpsResultHasErrors(res: WpsDeliverResponse): boolean {
  return res.status === 'warning' || (res.field_errors?.length ?? 0) > 0;
}

const isDualServerRunning = computed(() =>
  serverActiveTasks.value.some((task) => task.tool_type === 'dual_compare' && task.status === 'running'),
);
const isWpsServerRunning = computed(() =>
  serverActiveTasks.value.some((task) => task.tool_type === 'wps_deliver' && task.status === 'running'),
);
const isSlimServerRunning = computed(() =>
  serverActiveTasks.value.some((task) => task.tool_type === 'compress' && task.status === 'running'),
);

const dualElapsedText = computed(() => {
  void clockTick.value;
  if (dualLoading.value) return formatElapsed(elapsedSince(dualStartedAtMs.value));
  const serverTask = runningServerTaskFor('dual_compare');
  return formatElapsed(serverTask ? serverTaskElapsedMs(serverTask) : 0);
});

const wpsElapsedText = computed(() => {
  void clockTick.value;
  if (wpsLoading.value) return formatElapsed(elapsedSince(wpsStartedAtMs.value));
  const serverTask = runningServerTaskFor('wps_deliver');
  return formatElapsed(serverTask ? serverTaskElapsedMs(serverTask) : 0);
});

const slimElapsedText = computed(() => {
  void clockTick.value;
  if (slimLoading.value) return formatElapsed(elapsedSince(slimStartedAtMs.value));
  const serverTask = runningServerTaskFor('compress');
  return formatElapsed(serverTask ? serverTaskElapsedMs(serverTask) : 0);
});

const runningTasks = computed<DeliveryRunningTaskItem[]>(() => {
  void clockTick.value;
  const items: DeliveryRunningTaskItem[] = [];
  if (wpsLoading.value) {
    items.push({
      key: 'local-wps',
      tool_type: 'wps_deliver',
      toolLabel: toolTypeLabel('wps_deliver'),
      title: wpsActiveTitle.value.trim() || wpsFile.value?.name || linkedHandoff.value?.bid_file.filename || 'WPS 刷目录处理中',
      tab: 'wps_slim',
      elapsedText: wpsElapsedText.value,
    });
  }
  if (slimLoading.value) {
    items.push({
      key: 'local-slim',
      tool_type: 'compress',
      toolLabel: toolTypeLabel('compress'),
      title: slimActiveTitle.value.trim() || slimFile.value?.name || linkedHandoff.value?.bid_file.filename || '体积瘦身处理中',
      tab: 'wps_slim',
      elapsedText: slimElapsedText.value,
    });
  }
  for (const task of serverActiveTasks.value) {
    if (!task || task.status !== 'running') continue;
    if (task.tool_type !== 'wps_deliver' && task.tool_type !== 'compress') continue;
    if (isToolLocallyRunning(task.tool_type)) continue;
    const label = toolTypeLabel(task.tool_type);
    items.push({
      key: `server-${task.task_id}`,
      tool_type: task.tool_type,
      toolLabel: label,
      title: (task.title || '').trim() || `${label}处理中`,
      tab: tabForToolType(task.tool_type),
      elapsedText: formatElapsed(serverTaskElapsedMs(task)),
    });
  }
  return items;
});

const runningCount = computed(() => runningTasks.value.length);

const visibleHistoryRecords = computed(() =>
  historyRecords.value.filter((rec) => rec.tool_type !== 'dual_compare'),
);

const filteredHistory = computed(() => {
  const q = historySearch.value.trim().toLowerCase();
  return historyRecords.value.filter((rec) => {
    if (rec.tool_type === 'dual_compare') return false;
    if (historyTypeFilter.value !== 'all' && rec.tool_type !== historyTypeFilter.value) return false;
    if (!q) return true;
    return rec.title.toLowerCase().includes(q) || toolTypeLabel(rec.tool_type).includes(q);
  });
});

function clearDualDisplay(): void {
  dualResult.value = null;
  activeHistoryRecordId.value = '';
  loadingReportId.value = '';
}

function setDualWord(file: File): void {
  if (dualLoading.value || isDualServerRunning.value) {
    toast.info('当前该工具正在处理中，请稍候完成后再更换文件');
    return;
  }
  dualReqSeq += 1;
  reportReqSeq += 1;
  clearDualDisplay();
  dualStartedAtMs.value = null;
  dualActiveTitle.value = '';
  dualWord.value = file;
}

function setDualPdf(file: File): void {
  if (dualLoading.value || isDualServerRunning.value) {
    toast.info('当前该工具正在处理中，请稍候完成后再更换文件');
    return;
  }
  dualReqSeq += 1;
  reportReqSeq += 1;
  clearDualDisplay();
  dualStartedAtMs.value = null;
  dualActiveTitle.value = '';
  dualPdf.value = file;
}

function setWpsFile(file: File): void {
  if (wpsLoading.value || isWpsServerRunning.value) {
    toast.info('当前该工具正在处理中，请稍候完成后再更换文件');
    return;
  }
  wpsReqSeq += 1;
  wpsResult.value = null;
  wpsLastTitle.value = '';
  wpsStartedAtMs.value = null;
  wpsActiveTitle.value = '';
  wpsFile.value = file;
}

function clearWpsFile(): void {
  if (wpsLoading.value || isWpsServerRunning.value) return;
  wpsFile.value = null;
}

function setSlimFile(file: File): void {
  if (slimLoading.value || isSlimServerRunning.value) {
    toast.info('当前该工具正在处理中，请稍候完成后再更换文件');
    return;
  }
  slimReqSeq += 1;
  slimResult.value = null;
  slimLastTitle.value = '';
  slimStartedAtMs.value = null;
  slimActiveTitle.value = '';
  slimFile.value = file;
}

function clearSlimFile(): void {
  if (slimLoading.value || isSlimServerRunning.value) return;
  slimFile.value = null;
}

function dismissWpsResult(): void {
  wpsResult.value = null;
  wpsLastTitle.value = '';
  wpsLastError.value = '';
}

function dismissSlimResult(): void {
  slimResult.value = null;
  slimLastTitle.value = '';
  slimLastError.value = '';
}

function setLinkedHandoff(preview: DeliveryHandoffPreview | null): void {
  linkedHandoff.value = preview;
}

function clearLinkedHandoff(): void {
  linkedHandoff.value = null;
}

async function startDualCompare(): Promise<void> {
  if (dualLoading.value || isDualServerRunning.value) {
    toast.info('当前该工具正在处理中，请稍候完成后再发起新的处理');
    return;
  }
  const word = dualWord.value;
  const pdf = dualPdf.value;
  if (!word || !pdf) {
    toast.error('请同时选择 Word 定稿 (.docx) 和 盖章扫描 PDF (.pdf)');
    return;
  }
  const reqSeq = ++dualReqSeq;
  const epoch = resetEpoch;
  reportReqSeq += 1;
  clearDualDisplay();
  dualLoading.value = true;
  dualStartedAtMs.value = Date.now();
  dualActiveTitle.value = `${word.name} ↔ ${pdf.name}`;
  ensureTimers();
  try {
    const res = await api.runDualCompare(word, pdf);
    if (epoch !== resetEpoch || reqSeq !== dualReqSeq) return;
    dualResult.value = res;
    activeHistoryRecordId.value = res.record_id || '';
    toast.success('双稿比对与红章检测已完成，结果仅供人工辅助核对');
    void loadHistory();
  } catch (err) {
    if (epoch !== resetEpoch || reqSeq !== dualReqSeq) return;
    clearDualDisplay();
    toast.error(err instanceof ApiError ? err.message : '双稿比对失败');
  } finally {
    if (epoch === resetEpoch && reqSeq === dualReqSeq) {
      dualLoading.value = false;
      dualStartedAtMs.value = null;
      dualActiveTitle.value = '';
      settleLocalServerOverlay('dual_compare');
      ensureTimers();
    }
  }
}

async function startWpsDeliver(): Promise<void> {
  if (wpsLoading.value || isWpsServerRunning.value) {
    toast.info('当前该工具正在处理中，请稍候完成后再发起新的处理');
    return;
  }
  const file = wpsFile.value;
  const handoff = file ? null : linkedHandoff.value;
  if (!file && !handoff) {
    toast.error('请先选择待刷域的 Word (.docx) 文件');
    return;
  }
  const reqSeq = ++wpsReqSeq;
  const epoch = resetEpoch;
  const taskTitle = file?.name || handoff?.bid_file.filename || '';
  wpsResult.value = null;
  wpsLastError.value = '';
  wpsLastTitle.value = taskTitle;
  wpsLoading.value = true;
  wpsStartedAtMs.value = Date.now();
  wpsActiveTitle.value = taskTitle;
  ensureTimers();
  try {
    let res: WpsDeliverResponse;
    if (file) {
      res = await api.runWpsDeliver(file);
    } else if (handoff) {
      res = await api.runWpsDeliver(null, {
        fromProjectId: handoff.project_id,
        fromRunId: handoff.run_id,
      });
    } else {
      return;
    }
    if (epoch !== resetEpoch || reqSeq !== wpsReqSeq) return;
    wpsResult.value = res;
    wpsFile.value = null;
    let evStatus: 'completed' | 'warning' | 'failed' = 'completed';
    if (res.status === 'refreshed' && !wpsResultHasErrors(res)) {
      toast.info('WPS 目录已刷新并导出目录更新版 PDF，请人工复核域与页码');
    } else if (wpsResultHasErrors(res)) {
      evStatus = 'warning';
      toast.error(`WPS 域核验发现 ${res.field_errors?.length ?? 0} 处域错，请下载文件后按页号人工修正`);
    } else {
      evStatus = 'failed';
      wpsLastError.value = res.error_reason || 'WPS 刷域节点不可用';
      toast.error(wpsLastError.value);
    }
    lastFinishedEvent.value = {
      toolType: 'wps_deliver',
      status: evStatus,
      recordId: res.record_id || null,
      title: taskTitle,
      error: wpsLastError.value,
      at: Date.now(),
    };
    void loadHistory();
  } catch (err) {
    if (epoch !== resetEpoch || reqSeq !== wpsReqSeq) return;
    wpsResult.value = null;
    wpsLastError.value = err instanceof ApiError ? err.message : 'WPS 刷域导出失败';
    lastFinishedEvent.value = {
      toolType: 'wps_deliver',
      status: 'failed',
      recordId: null,
      title: taskTitle,
      error: wpsLastError.value,
      at: Date.now(),
    };
    toast.error(wpsLastError.value);
  } finally {
    if (epoch === resetEpoch && reqSeq === wpsReqSeq) {
      wpsLoading.value = false;
      wpsStartedAtMs.value = null;
      wpsActiveTitle.value = '';
      settleLocalServerOverlay('wps_deliver');
      ensureTimers();
    }
  }
}

async function startBidCompress(): Promise<void> {
  if (slimLoading.value || isSlimServerRunning.value) {
    toast.info('当前该工具正在处理中，请稍候完成后再发起新的处理');
    return;
  }
  const file = slimFile.value;
  const handoff = file ? null : linkedHandoff.value;
  if (!file && !handoff) {
    toast.error('请先选择需瘦身的 Word 或 PDF 标书');
    return;
  }
  const opts =
    slimPreset.value === 'strong'
      ? { maxEdge: 1400, jpegQuality: 74 }
      : slimPreset.value === 'hq'
        ? { maxEdge: 2200, jpegQuality: 88 }
        : { maxEdge: 1800, jpegQuality: 82 };
  const reqSeq = ++slimReqSeq;
  const epoch = resetEpoch;
  const taskTitle = file?.name || handoff?.bid_file.filename || '';
  slimResult.value = null;
  slimLastError.value = '';
  slimLastTitle.value = taskTitle;
  slimLoading.value = true;
  slimStartedAtMs.value = Date.now();
  slimActiveTitle.value = taskTitle;
  ensureTimers();
  try {
    let res: CompressBidResponse;
    if (file) {
      res = await api.runBidCompress(file, opts);
    } else if (handoff) {
      res = await api.runBidCompress(null, {
        ...opts,
        fromProjectId: handoff.project_id,
        fromRunId: handoff.run_id,
      });
    } else {
      return;
    }
    if (epoch !== resetEpoch || reqSeq !== slimReqSeq) return;
    slimResult.value = res;
    slimFile.value = null;
    if (res.saved_bytes <= 0 || res.saved_pct <= 0) {
      toast.info('已尝试重压，当前文件暂无可压缩空间（体积未降）');
    } else {
      toast.success(`瘦身完成，体积减少 ${res.saved_pct}%，请人工复核后使用`);
    }
    lastFinishedEvent.value = {
      toolType: 'compress',
      status: 'completed',
      recordId: res.record_id || null,
      title: taskTitle,
      error: '',
      at: Date.now(),
    };
    void loadHistory();
  } catch (err) {
    if (epoch !== resetEpoch || reqSeq !== slimReqSeq) return;
    slimResult.value = null;
    slimLastError.value = err instanceof ApiError ? err.message : '文件瘦身失败';
    lastFinishedEvent.value = {
      toolType: 'compress',
      status: 'failed',
      recordId: null,
      title: taskTitle,
      error: slimLastError.value,
      at: Date.now(),
    };
    toast.error(slimLastError.value);
  } finally {
    if (epoch === resetEpoch && reqSeq === slimReqSeq) {
      slimLoading.value = false;
      slimStartedAtMs.value = null;
      slimActiveTitle.value = '';
      settleLocalServerOverlay('compress');
      ensureTimers();
    }
  }
}

async function loadHistory(): Promise<void> {
  const epoch = resetEpoch;
  historyLoading.value = true;
  historyError.value = '';
  try {
    const res = await api.listDeliveryToolRecords();
    if (epoch !== resetEpoch) return;
    historyRecords.value = res.items || [];
  } catch (err) {
    if (epoch !== resetEpoch) return;
    historyError.value = err instanceof ApiError ? `历史处理记录加载失败：${err.message}。请点击重试。` : '历史处理记录加载失败，请点击重试。';
  } finally {
    if (epoch === resetEpoch) historyLoading.value = false;
  }
}

async function openDualCompareRecord(rec: DeliveryToolRecordSummary): Promise<void> {
  if (loadingReportId.value) return;
  const epoch = resetEpoch;
  const reqSeq = ++reportReqSeq;
  clearDualDisplay();
  loadingReportId.value = rec.record_id;
  try {
    const detail = await api.getDeliveryToolRecord(rec.record_id);
    if (epoch !== resetEpoch || reqSeq !== reportReqSeq) return;
    if (detail.result && detail.result.summary) {
      dualResult.value = { ...(detail.result as DualCompareResponse), record_id: rec.record_id };
      activeHistoryRecordId.value = rec.record_id;
      activeTab.value = 'dual';
      if (typeof window !== 'undefined' && typeof window.scrollTo === 'function') {
        window.scrollTo({ top: 0, behavior: 'smooth' });
      }
      toast.success(`已加载历史双稿比对报告：${rec.title}（仅供人工辅助核对）`);
    } else {
      toast.error('该条记录未包含完整报告数据');
    }
  } catch (err) {
    if (epoch !== resetEpoch || reqSeq !== reportReqSeq) return;
    toast.error(err instanceof ApiError ? err.message : '加载历史比对报告失败');
  } finally {
    if (epoch === resetEpoch && reqSeq === reportReqSeq && loadingReportId.value === rec.record_id) {
      loadingReportId.value = '';
    }
  }
}

function closeWpsDetail(): void {
  wpsDetailReqSeq += 1;
  wpsDetailOpen.value = false;
  wpsDetailLoading.value = false;
  wpsDetailTitle.value = '';
  wpsDetailCreatedAt.value = '';
  wpsDetailRecordId.value = '';
  wpsDetailResult.value = null;
  wpsDetailOutputs.value = [];
  wpsDetailIsLegacy.value = false;
}

function openWpsCurrentDetail(): void {
  const res = wpsResult.value;
  if (!res) {
    toast.info('暂无可查看的 WPS 改动结果');
    return;
  }
  wpsDetailReqSeq += 1;
  const matchedRecord = res.record_id
    ? historyRecords.value.find((rec) => rec.record_id === res.record_id)
    : undefined;
  wpsDetailOpen.value = true;
  wpsDetailLoading.value = false;
  wpsDetailTitle.value =
    wpsLastTitle.value || wpsFile.value?.name || linkedHandoff.value?.bid_file.filename || matchedRecord?.title || '当前处理文件';
  wpsDetailCreatedAt.value = matchedRecord?.created_at || '';
  wpsDetailRecordId.value = res.record_id || '';
  wpsDetailResult.value = res;
  wpsDetailOutputs.value = Array.isArray(res.outputs) ? [...res.outputs] : [];
  wpsDetailIsLegacy.value = !res.change_report;
}

async function openWpsHistoryDetail(rec: DeliveryToolRecordSummary): Promise<void> {
  const epoch = resetEpoch;
  const reqSeq = ++wpsDetailReqSeq;
  wpsDetailOpen.value = true;
  wpsDetailLoading.value = true;
  wpsDetailTitle.value = rec.title || 'WPS 刷目录';
  wpsDetailCreatedAt.value = rec.created_at || '';
  wpsDetailRecordId.value = rec.record_id;
  wpsDetailResult.value = null;
  wpsDetailOutputs.value = [];
  wpsDetailIsLegacy.value = false;
  try {
    const detail = await api.getDeliveryToolRecord(rec.record_id);
    if (epoch !== resetEpoch || reqSeq !== wpsDetailReqSeq) return;
    if (detail.tool_type !== 'wps_deliver' || detail.record_id !== rec.record_id || !detail.result) {
      toast.error('无法读取这条 WPS 处理记录');
      closeWpsDetail();
      return;
    }
    // Older records only have the refresh summary and PDF checks.
    const raw = detail.result;
    const result: WpsDeliverResponse = {
      ...raw,
      record_id: detail.record_id,
      status: raw.status ?? detail.status,
      error_reason: raw.error_reason ?? null,
      page_count: raw.page_count ?? detail.summary.page_count ?? null,
      toc_entry_count: raw.toc_entry_count ?? detail.summary.toc_entry_count ?? null,
      field_errors: raw.field_errors ?? [],
      refreshed_docx_bytes: raw.refreshed_docx_bytes ?? detail.summary.refreshed_docx_bytes,
      refreshed_pdf_bytes: raw.refreshed_pdf_bytes ?? detail.summary.refreshed_pdf_bytes,
    };
    wpsDetailTitle.value = detail.title || rec.title || 'WPS 刷目录';
    wpsDetailCreatedAt.value = detail.created_at || rec.created_at || '';
    wpsDetailResult.value = result;
    wpsDetailOutputs.value = Array.isArray(detail.outputs) ? [...detail.outputs] : [];
    wpsDetailIsLegacy.value = !result.change_report;
    wpsDetailLoading.value = false;
  } catch (err) {
    if (epoch !== resetEpoch || reqSeq !== wpsDetailReqSeq) return;
    toast.error(err instanceof ApiError ? err.message : '加载 WPS 改动详情失败');
    closeWpsDetail();
  }
}

async function deleteDeliveryToolRecord(recordId: string): Promise<void> {
  const epoch = resetEpoch;
  await api.deleteDeliveryToolRecord(recordId);
  if (epoch !== resetEpoch) return;
  if (activeHistoryRecordId.value === recordId || dualResult.value?.record_id === recordId) {
    activeHistoryRecordId.value = '';
    dualResult.value = null;
  }
  if (loadingReportId.value === recordId) {
    reportReqSeq += 1;
    loadingReportId.value = '';
  }
  if (wpsResult.value?.record_id === recordId) {
    wpsResult.value = null;
    wpsLastTitle.value = '';
  }
  if (wpsDetailRecordId.value === recordId) {
    closeWpsDetail();
  }
  if (slimResult.value?.record_id === recordId) {
    slimResult.value = null;
    slimLastTitle.value = '';
  }
  toast.success('已删除处理记录');
  await loadHistory();
}

function resetHistoryFilters(): void {
  historyTypeFilter.value = 'all';
  historySearch.value = '';
}

function notifyServerTaskFinished(task: DeliveryToolActiveTask): void {
  const label = toolTypeLabel(task.tool_type);
  const displayTitle = (task.title || '').trim() || label;
  if (task.status === 'completed') {
    toast.success(
      `${label}任务已完成：${displayTitle}`,
      '后台任务已完成并已刷新历史处理记录，请查看结果并人工复核',
    );
  } else if (task.status === 'warning') {
    toast.warning(
      `${label}任务已完成，请人工核对：${displayTitle}`,
      '后台任务已结束并已刷新历史处理记录，请查看结果并按提示人工复核',
    );
  } else if (task.status === 'failed') {
    toast.error(`${label}任务失败：${displayTitle}`, (task.error || '').trim() || '后台处理中断，请稍后重试');
  }
}

async function syncActiveDeliveryTasks(): Promise<void> {
  if (inFlight) {
    pendingResync = true;
    return;
  }
  inFlight = true;
  const epoch = resetEpoch;
  try {
    const res = await api.listActiveDeliveryToolTasks();
    if (epoch !== resetEpoch) return;
    const items = Array.isArray(res?.items) ? res.items : [];
    const now = Date.now();
    const acceptedTasks: DeliveryToolActiveTask[] = [];
    const seenIds = new Set<string>();
    let shouldReloadHistory = false;
    for (const item of items) {
      if (!item || !item.task_id) continue;
      if (seenIds.has(item.task_id)) continue;
      seenIds.add(item.task_id);
      acceptedTasks.push(item);
      if (item.status === 'running') {
        serverTaskSyncedAtMs.set(item.task_id, now);
        if (isToolLocallyRunning(item.tool_type)) {
          localServerTaskIds.add(item.task_id);
        } else if (!localServerTaskIds.has(item.task_id) && !notifiedTerminalIds.has(item.task_id)) {
          trackedServerRunningIds.add(item.task_id);
        }
        continue;
      }
      serverTaskSyncedAtMs.delete(item.task_id);
      const wasTracked = trackedServerRunningIds.has(item.task_id);
      const wasLocal = localServerTaskIds.has(item.task_id);
      trackedServerRunningIds.delete(item.task_id);
      localServerTaskIds.delete(item.task_id);
      if (wasLocal || !wasTracked || notifiedTerminalIds.has(item.task_id)) continue;
      notifiedTerminalIds.add(item.task_id);
      if (isToolLocallyRunning(item.tool_type)) continue;
      notifyServerTaskFinished(item);
      if (item.tool_type === 'wps_deliver' || item.tool_type === 'compress') {
        lastFinishedEvent.value = {
          toolType: item.tool_type,
          status: item.status === 'failed' ? 'failed' : item.status === 'warning' ? 'warning' : 'completed',
          recordId: item.record_id || null,
          title: (item.title || '').trim() || toolTypeLabel(item.tool_type),
          error: (item.error || '').trim(),
          at: Date.now(),
        };
      }
      shouldReloadHistory = true;
    }
    for (const trackedId of Array.from(trackedServerRunningIds)) {
      if (!seenIds.has(trackedId)) trackedServerRunningIds.delete(trackedId);
    }
    for (const syncedId of Array.from(serverTaskSyncedAtMs.keys())) {
      if (!seenIds.has(syncedId)) serverTaskSyncedAtMs.delete(syncedId);
    }
    serverActiveTasks.value = acceptedTasks;
    if (shouldReloadHistory) void loadHistory();
    ensureTimers();
  } catch {
    if (epoch === resetEpoch) ensureTimers();
  } finally {
    if (epoch === resetEpoch) {
      inFlight = false;
      if (pendingResync) {
        pendingResync = false;
        void syncActiveDeliveryTasks();
      }
    }
  }
}

function resetDeliveryToolTasks(): void {
  resetEpoch += 1;
  pendingResync = false;
  inFlight = false;
  stopTimers();
  activeTab.value = 'wps_slim';
  dualWord.value = null;
  dualPdf.value = null;
  wpsFile.value = null;
  slimFile.value = null;
  linkedHandoff.value = null;
  slimPreset.value = 'balanced';
  dualReqSeq += 1;
  wpsReqSeq += 1;
  slimReqSeq += 1;
  reportReqSeq += 1;
  closeWpsDetail();
  dualLoading.value = false;
  dualStartedAtMs.value = null;
  dualActiveTitle.value = '';
  dualResult.value = null;
  wpsLoading.value = false;
  wpsStartedAtMs.value = null;
  wpsActiveTitle.value = '';
  wpsLastTitle.value = '';
  wpsLastError.value = '';
  wpsResult.value = null;
  slimLoading.value = false;
  slimStartedAtMs.value = null;
  slimActiveTitle.value = '';
  slimLastTitle.value = '';
  slimLastError.value = '';
  slimResult.value = null;
  lastFinishedEvent.value = null;
  historyRecords.value = [];
  historyLoading.value = false;
  historyError.value = '';
  historyTypeFilter.value = 'all';
  historySearch.value = '';
  loadingReportId.value = '';
  activeHistoryRecordId.value = '';
  serverActiveTasks.value = [];
  clockTick.value = 0;
  trackedServerRunningIds.clear();
  localServerTaskIds.clear();
  notifiedTerminalIds.clear();
  serverTaskSyncedAtMs.clear();
}

export function useDeliveryToolTasks() {
  return {
    activeTab,
    dualWord,
    dualPdf,
    wpsFile,
    slimFile,
    slimPreset,
    linkedHandoff,
    dualLoading,
    dualStartedAtMs,
    dualActiveTitle,
    dualResult,
    wpsLoading,
    wpsStartedAtMs,
    wpsActiveTitle,
    wpsLastTitle,
    wpsLastError,
    wpsResult,
    wpsDetailOpen,
    wpsDetailLoading,
    wpsDetailTitle,
    wpsDetailCreatedAt,
    wpsDetailRecordId,
    wpsDetailResult,
    wpsDetailOutputs,
    wpsDetailIsLegacy,
    slimLoading,
    slimStartedAtMs,
    slimActiveTitle,
    slimLastTitle,
    slimLastError,
    slimResult,
    lastFinishedEvent,
    historyRecords,
    historyLoading,
    historyError,
    historyTypeFilter,
    historySearch,
    loadingReportId,
    activeHistoryRecordId,
    serverActiveTasks,
    clockTick,
    runningTasks,
    runningCount,
    dualElapsedText,
    wpsElapsedText,
    slimElapsedText,
    isWpsServerRunning,
    isDualServerRunning,
    isSlimServerRunning,
    visibleHistoryRecords,
    filteredHistory,
    toolTypeLabel,
    setDualWord,
    setDualPdf,
    setWpsFile,
    clearWpsFile,
    setSlimFile,
    clearSlimFile,
    dismissWpsResult,
    dismissSlimResult,
    setLinkedHandoff,
    clearLinkedHandoff,
    startDualCompare,
    startWpsDeliver,
    startBidCompress,
    loadHistory,
    openDualCompareRecord,
    openWpsCurrentDetail,
    openWpsHistoryDetail,
    closeWpsDetail,
    deleteDeliveryToolRecord,
    resetHistoryFilters,
    syncActiveDeliveryTasks,
    resetDeliveryToolTasks,
  };
}
