import { computed, ref } from 'vue';
import { api, ApiError, generateIdempotencyKey } from '@/api/client';
import type { StandaloneAuditAsyncAccepted, StandaloneAuditProgress } from '@/api/types';
import type { StandaloneAuditCaseCreatePayload, StandaloneAuditRevisionPayload } from '@/api/client';
import { formatBytes } from '@/utils/format';
import { useToast } from '@/stores/toast';

export type StandaloneAuditTaskStatus = 'running' | 'completed' | 'failed';

export interface StandaloneAuditTask extends StandaloneAuditProgress {
  status: StandaloneAuditTaskStatus;
  /** True while the browser is still uploading the file and no 202 has arrived yet. */
  local_uploading?: boolean;
  /** Local receive timestamp used to tick elapsed time smoothly between polls. */
  received_at_ms: number;
  /** Local first-observed timestamp; keeps elapsed time stable when server omits elapsed_ms. */
  first_seen_at_ms?: number;
  /** User-visible hint when background progress polling keeps failing. */
  poll_error?: string | null;
  /** Local ordering sequence for locally-created placeholders (newest first). */
  order_seq?: number;
}

export interface StandaloneAuditCompletedEvent {
  progressId: string;
  mode: string;
  caseId: string | null;
  auditId: string | null;
  versionNo: number | null;
  title: string;
  blockerCount: number;
  warningCount: number;
  at: number;
}

// Module-level singleton state: survives route changes and view unmounts.
const tasks = ref<StandaloneAuditTask[]>([]);
const clockTick = ref(0);
const lastCompletedEvent = ref<StandaloneAuditCompletedEvent | null>(null);

// Local uploads that have not received a 202 yet, keyed by progress_id.
const localUploading = new Map<string, StandaloneAuditTask>();
// Tasks observed as running at least once in this browser session.
const trackedRunningIds = new Set<string>();
// Terminal tasks already notified (prevents duplicate toasts across polls / mounts).
const notifiedTerminalIds = new Set<string>();
// Locally dismissed tasks (also protected against re-appearing on stale polls).
const dismissedIds = new Set<string>();
// Tasks accepted with 202 but not yet observed in /progress/active on a fresh poll.
const pendingAcceptedIds = new Set<string>();

let pollTimer: ReturnType<typeof setInterval> | null = null;
let clockTimer: ReturnType<typeof setInterval> | null = null;
let inFlight = false;
let pendingResync = false;
let resetEpoch = 0;
let nextOrderSeq = 1;
let consecutivePollFailures = 0;
let pollBackoffUntilMs = 0;
let pollStoppedForAuth = false;
const POLL_FAILURE_BACKOFF_THRESHOLD = 5;
const POLL_MAX_BACKOFF_MS = 30_000;

const toast = useToast();

function nextSeq(): number {
  const seq = nextOrderSeq;
  nextOrderSeq += 1;
  return seq;
}

function normalizeStatus(raw?: string): StandaloneAuditTaskStatus {
  if (raw === 'completed') return 'completed';
  if (raw === 'failed') return 'failed';
  return 'running';
}

function hasActiveWork(list: StandaloneAuditTask[] = tasks.value): boolean {
  return list.some((item) => item.status === 'running');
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
  if (pollStoppedForAuth) {
    stopTimers();
    return;
  }
  if (!hasActiveWork()) {
    stopTimers();
    return;
  }
  if (pollTimer === null) {
    pollTimer = setInterval(() => {
      if (Date.now() < pollBackoffUntilMs) return;
      void syncActiveTasks();
    }, 1000);
  }
  if (clockTimer === null) {
    clockTimer = setInterval(() => {
      if (!hasActiveWork()) {
        stopTimers();
        return;
      }
      clockTick.value += 1;
    }, 1000);
  }
}

function removeLocalPlaceholder(progressId: string): void {
  localUploading.delete(progressId);
  pendingAcceptedIds.delete(progressId);
  trackedRunningIds.delete(progressId);
  tasks.value = tasks.value.filter((item) => item.progress_id !== progressId);
  ensureTimers();
}

async function syncActiveTasks(): Promise<void> {
  if (inFlight) {
    pendingResync = true;
    return;
  }
  inFlight = true;
  const epoch = resetEpoch;
  try {
    const res = await api.listActiveStandaloneAuditProgress();
    if (epoch !== resetEpoch) return;
    consecutivePollFailures = 0;
    pollBackoffUntilMs = 0;
    const items = Array.isArray(res?.items) ? res.items : [];
    const now = Date.now();
    const previousById = new Map(tasks.value.map((item) => [item.progress_id, item]));

    // Transition notifications are evaluated against the server list before merging.
    for (const item of items) {
      if (!item || !item.progress_id) continue;
      const id = item.progress_id;
      const status = normalizeStatus(item.status);
      if (status === 'running') {
        if (!notifiedTerminalIds.has(id)) {
          trackedRunningIds.add(id);
        }
        continue;
      }
      if (notifiedTerminalIds.has(id)) {
        trackedRunningIds.delete(id);
        continue;
      }
      const wasTracked = trackedRunningIds.has(id);
      notifiedTerminalIds.add(id);
      trackedRunningIds.delete(id);
      if (!wasTracked) continue;

      const displayTitle = (item.title || '').trim() || item.bid_filename || '成品标书审核';
      if (status === 'completed') {
        const blockerCount = Number(item.blocker_count ?? 0);
        const warningCount = Number(item.warning_count ?? 0);
        const meta = `红线 ${blockerCount} 处 · 预警 ${warningCount} 处${item.version_no ? ` · v${item.version_no}` : ''}`;
        if (blockerCount > 0) {
          toast.error(`审标任务发现红线：${displayTitle}`, `${meta}；请修正并核对原件`);
        } else if (warningCount > 0) {
          toast.warning(`审标任务未检出红线但有预警：${displayTitle}`, `${meta}；请对照原件复核`);
        } else {
          toast.info(`审标任务完成：${displayTitle}`, `${meta}；暂未检出自动异常，仅作辅助，请查看未核实项并对照原件`);
        }
        lastCompletedEvent.value = {
          progressId: id,
          mode: String(item.mode || 'create'),
          caseId: item.case_id ?? null,
          auditId: item.audit_id ?? null,
          versionNo: item.version_no ?? null,
          title: displayTitle,
          blockerCount,
          warningCount,
          at: Date.now(),
        };
      } else {
        toast.error(
          `审标任务失败：${displayTitle}`,
          item.error ? String(item.error) : '后台审核中断，请稍后重试',
        );
      }
    }

    const serverTasks: StandaloneAuditTask[] = [];
    const seenServerIds = new Set<string>();
    for (const item of items) {
      if (!item || !item.progress_id) continue;
      if (dismissedIds.has(item.progress_id)) continue;
      if (seenServerIds.has(item.progress_id)) continue;
      seenServerIds.add(item.progress_id);
      const prev = previousById.get(item.progress_id);
      const firstSeen = prev?.first_seen_at_ms ?? prev?.received_at_ms ?? now;
      serverTasks.push({
        ...item,
        status: normalizeStatus(item.status),
        local_uploading: false,
        received_at_ms: now,
        first_seen_at_ms: firstSeen,
        poll_error: null,
      });
    }

    const localTasks = Array.from(localUploading.values())
      .filter((item) => !dismissedIds.has(item.progress_id) && !seenServerIds.has(item.progress_id))
      .sort((a, b) => (b.order_seq ?? 0) - (a.order_seq ?? 0));

    // Preserve a just-accepted task across a stale in-flight poll until the server lists it.
    const preservedAccepted: StandaloneAuditTask[] = [];
    if (pendingAcceptedIds.size > 0) {
      for (const item of tasks.value) {
        if (!pendingAcceptedIds.has(item.progress_id)) continue;
        if (seenServerIds.has(item.progress_id)) {
          pendingAcceptedIds.delete(item.progress_id);
          continue;
        }
        if (dismissedIds.has(item.progress_id)) continue;
        preservedAccepted.push({ ...item, poll_error: null });
      }
    }

    // Local uploads are newest; server items keep server ordering (running first, newest first).
    tasks.value = [...localTasks, ...preservedAccepted, ...serverTasks];
    ensureTimers();
  } catch (err) {
    if (epoch !== resetEpoch) return;
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
      pollStoppedForAuth = true;
      pendingResync = false;
      stopTimers();
      tasks.value = tasks.value.map((item) =>
        item.status === 'running'
          ? {
              ...item,
              poll_error: '登录状态已失效或无权访问，已停止自动同步进度；请重新登录后刷新页面。',
            }
          : item,
      );
      return;
    }
    consecutivePollFailures += 1;
    if (consecutivePollFailures >= POLL_FAILURE_BACKOFF_THRESHOLD) {
      const exponent = Math.min(consecutivePollFailures - POLL_FAILURE_BACKOFF_THRESHOLD, 4);
      const delayMs = Math.min(POLL_MAX_BACKOFF_MS, 3000 * 2 ** exponent);
      pollBackoffUntilMs = Date.now() + delayMs;
      tasks.value = tasks.value.map((item) =>
        item.status === 'running'
          ? {
              ...item,
              poll_error: `实时进度同步连续失败 ${consecutivePollFailures} 次，已自动降低刷新频率并重试；请检查网络或登录状态，必要时刷新页面。`,
            }
          : item,
      );
    }
    ensureTimers();
  } finally {
    inFlight = false;
    if (pendingResync) {
      pendingResync = false;
      if (!pollStoppedForAuth && Date.now() >= pollBackoffUntilMs) {
        void syncActiveTasks();
      }
    }
  }
}

function makeLocalUploadTask(opts: {
  progressId: string;
  mode: 'create' | 'revision';
  title: string;
  bidFilename: string;
  bidSize: number;
  caseId: string | null;
}): StandaloneAuditTask {
  const now = Date.now();
  const prefix = opts.mode === 'revision' ? '正在上传修订版' : '正在上传';
  return {
    found: true,
    progress_id: opts.progressId,
    status: 'running',
    mode: opts.mode,
    phase: 'uploading',
    percent: 4,
    title: opts.title,
    bid_filename: opts.bidFilename,
    case_id: opts.caseId,
    audit_id: null,
    version_no: null,
    label: `${prefix} ${opts.bidFilename}（${formatBytes(opts.bidSize)}）…`,
    detail: '文件上传完成后将自动展示扫描图识别与智能核验进度',
    ocr_done: 0,
    ocr_total: 0,
    steps: [],
    llm_modules: {},
    elapsed_ms: 0,
    error: null,
    local_uploading: true,
    received_at_ms: now,
    first_seen_at_ms: now,
    poll_error: null,
    order_seq: nextSeq(),
  };
}

function titleFromFilename(name: string): string {
  const stem = name.replace(/\.[^.]+$/, '').trim();
  return stem || '成品标书审核';
}

async function startCreateAudit(
  payload: StandaloneAuditCaseCreatePayload,
): Promise<StandaloneAuditAsyncAccepted> {
  const progressId = generateIdempotencyKey('aud');
  const bidFilename = payload.bidFile?.name || payload.handoffFilename || '已关联标书文件';
  const bidSize = payload.bidFile?.size ?? payload.handoffSizeBytes ?? 0;
  const localTask = makeLocalUploadTask({
    progressId,
    mode: 'create',
    title: payload.title?.trim() || titleFromFilename(bidFilename),
    bidFilename,
    bidSize,
    caseId: null,
  });
  localUploading.set(progressId, localTask);
  trackedRunningIds.add(progressId);
  tasks.value = [localTask, ...tasks.value.filter((item) => item.progress_id !== progressId)];
  ensureTimers();

  try {
    const accepted = await api.createStandaloneAuditCaseAsync({ ...payload, progressId });
    localUploading.delete(progressId);
    const trackedId = accepted.progress_id || progressId;
    pendingAcceptedIds.add(trackedId);
    if (trackedId !== progressId) {
      trackedRunningIds.delete(progressId);
      trackedRunningIds.add(trackedId);
    }
    tasks.value = tasks.value.map((item) =>
      item.progress_id === progressId
        ? {
            ...item,
            progress_id: trackedId,
            local_uploading: false,
            phase: 'initializing',
            percent: Math.max(5, item.percent ?? 5),
            label: '后台任务已受理，正在同步实时进度…',
            received_at_ms: Date.now(),
          }
        : item,
    );
    void syncActiveTasks();
    return { ...accepted, progress_id: trackedId };
  } catch (err) {
    removeLocalPlaceholder(progressId);
    toast.error('标书审核提交失败', err instanceof ApiError ? err.message : '请检查文件格式后重试');
    throw err;
  }
}

async function startRevisionAudit(
  caseId: string,
  caseTitle: string,
  payload: StandaloneAuditRevisionPayload,
): Promise<StandaloneAuditAsyncAccepted> {
  const progressId = generateIdempotencyKey('aud');
  const localTask = makeLocalUploadTask({
    progressId,
    mode: 'revision',
    title: caseTitle?.trim() || titleFromFilename(payload.bidFile.name),
    bidFilename: payload.bidFile.name,
    bidSize: payload.bidFile.size,
    caseId,
  });
  localUploading.set(progressId, localTask);
  trackedRunningIds.add(progressId);
  tasks.value = [localTask, ...tasks.value.filter((item) => item.progress_id !== progressId)];
  ensureTimers();

  try {
    const accepted = await api.uploadStandaloneAuditRevisionAsync(caseId, { ...payload, progressId });
    localUploading.delete(progressId);
    const trackedId = accepted.progress_id || progressId;
    pendingAcceptedIds.add(trackedId);
    if (trackedId !== progressId) {
      trackedRunningIds.delete(progressId);
      trackedRunningIds.add(trackedId);
    }
    tasks.value = tasks.value.map((item) =>
      item.progress_id === progressId
        ? {
            ...item,
            progress_id: trackedId,
            local_uploading: false,
            phase: 'initializing',
            percent: Math.max(5, item.percent ?? 5),
            label: '后台复审任务已受理，正在同步实时进度…',
            received_at_ms: Date.now(),
          }
        : item,
    );
    void syncActiveTasks();
    return { ...accepted, progress_id: trackedId };
  } catch (err) {
    removeLocalPlaceholder(progressId);
    toast.error('上传修订版失败', err instanceof ApiError ? err.message : '请稍后重试');
    throw err;
  }
}

async function dismissTask(progressId: string): Promise<void> {
  const target = tasks.value.find((item) => item.progress_id === progressId);
  if (!target || target.status === 'running') return;
  dismissedIds.add(progressId);
  tasks.value = tasks.value.filter((item) => item.progress_id !== progressId);
  ensureTimers();
  try {
    await api.dismissStandaloneAuditProgress(progressId);
  } catch {
    // Local removal stands even if the server-side dismissal request fails.
  }
}

function formatTaskElapsed(
  task: StandaloneAuditProgress & { received_at_ms?: number; first_seen_at_ms?: number },
): string {
  // Read the tick so template/computed consumers stay reactive every second.
  void clockTick.value;
  const rawElapsed = task.elapsed_ms;
  const hasServerElapsed =
    rawElapsed !== undefined && rawElapsed !== null && Number.isFinite(Number(rawElapsed));
  let totalMs = hasServerElapsed ? Math.max(0, Number(rawElapsed)) : 0;
  if (!hasServerElapsed) {
    const started = Number(task.first_seen_at_ms ?? task.received_at_ms ?? Date.now());
    const ended = task.status === 'running' ? Date.now() : Number(task.received_at_ms ?? Date.now());
    totalMs = Math.max(0, ended - started);
  } else if (task.status === 'running') {
    const received = Number(task.received_at_ms ?? Date.now());
    totalMs += Math.max(0, Date.now() - received);
  }
  const totalSec = Math.floor(totalMs / 1000);
  const mm = String(Math.floor(totalSec / 60)).padStart(2, '0');
  const ss = String(totalSec % 60).padStart(2, '0');
  return `${mm}:${ss}`;
}

function resetStandaloneAuditTasks(): void {
  resetEpoch += 1;
  pendingResync = false;
  consecutivePollFailures = 0;
  pollBackoffUntilMs = 0;
  pollStoppedForAuth = false;
  stopTimers();
  tasks.value = [];
  localUploading.clear();
  pendingAcceptedIds.clear();
  trackedRunningIds.clear();
  notifiedTerminalIds.clear();
  dismissedIds.clear();
  lastCompletedEvent.value = null;
  clockTick.value = 0;
}

export function useStandaloneAuditTasks() {
  const runningTasks = computed(() => tasks.value.filter((item) => item.status === 'running'));
  const runningCount = computed(() => runningTasks.value.length);

  return {
    tasks,
    runningTasks,
    runningCount,
    clockTick,
    lastCompletedEvent,
    syncActiveTasks,
    startCreateAudit,
    startRevisionAudit,
    dismissTask,
    formatTaskElapsed,
    resetStandaloneAuditTasks,
  };
}
