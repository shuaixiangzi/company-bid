<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { Select, SelectOption } from 'ant-design-vue';
import { api, ApiError, IdempotentKeyTracker } from '@/api/client';
import type {
  DeliverableFile,
  DiagnosticArtifact,
  NodeKey,
  ProjectSummary,
  RunDetail,
  RunDiagnostics,
  RunSummary,
} from '@/api/types';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import {
  ARTIFACT_ROLE_META,
  NODE_META,
  formatBytes,
  formatDurationMs,
  formatTime,
  formatCny,
  runStatusLabel,
  runStatusTone,
  shortHash,
} from '@/utils/format';
import Icon from '@/components/Icon.vue';

const route = useRoute();
const router = useRouter();
const { user } = useAuth();
const toast = useToast();

const projects = ref<ProjectSummary[]>([]);
const projectRuns = ref<RunSummary[]>([]);
const selectedProjectId = ref('');
const selectedRunId = ref('');
const compareRunId = ref('');

const loadingProjects = ref(true);
const loadingDiagnostics = ref(false);
const errorMsg = ref('');

const primaryRun = ref<RunDetail | null>(null);
const primaryDiag = ref<RunDiagnostics | null>(null);
const primaryArtifacts = ref<DeliverableFile[]>([]);
const compareRun = ref<RunDetail | null>(null);
const compareDiag = ref<RunDiagnostics | null>(null);
const compareArtifacts = ref<DeliverableFile[]>([]);

const activeTab = ref<'timeline' | 'calls' | 'artifacts' | 'diff'>('timeline');
const nodeFilter = ref<string>('all');

// Debug commands (only enabled when superadmin owns the selected project)
const targetNode = ref<NodeKey>('N3');
const commandBusy = ref(false);
const cmdKeys = new IdempotentKeyTracker();

// Controlled JSON artifact preview modal (kept strictly in memory, never persisted)
const previewArtifact = ref<DiagnosticArtifact | null>(null);
const previewContent = ref('');
const previewLoading = ref(false);

const selectedProject = computed(
  () => projects.value.find((p) => p.project_id === selectedProjectId.value) || null,
);

const isProjectOwner = computed(
  () => selectedProject.value !== null && selectedProject.value.owner_user_id === user.value?.user_id,
);
const needsPreWritingReview = computed(() => primaryRun.value?.pause_reason === 'pre_writing_review');
const canContinueRun = computed(() => {
  const status = primaryRun.value?.status;
  return !needsPreWritingReview.value && (status === 'failed' || status === 'paused_debug');
});

const sortedRuns = computed(() =>
  [...projectRuns.value].sort((a, b) => b.created_at.localeCompare(a.created_at)),
);

function versionLabel(runId: string): number {
  const index = sortedRuns.value.findIndex((r) => r.run_id === runId);
  return index === -1 ? 0 : sortedRuns.value.length - index;
}

const filteredNodeAttempts = computed(() => {
  const rows = primaryDiag.value?.node_attempts || [];
  if (nodeFilter.value === 'all') return rows;
  return rows.filter((row) => row.node_key === nodeFilter.value);
});

const callStats = computed(() => {
  const rows = primaryDiag.value?.provider_call_attempts || [];
  const billing = primaryDiag.value?.billing_cny;
  let modelCalls = 0;
  let ocrCalls = 0;
  let ocrPages = 0;
  let inputTokens = 0;
  let outputTokens = 0;
  let knownCny = 0;
  let upperCny = 0;
  let simulatedCount = 0;
  for (const row of rows) {
    if (row.call_kind === 'ocr') {
      ocrCalls += 1;
      ocrPages += Number(row.ocr_pages || 1);
    } else {
      modelCalls += 1;
    }
    if (row.simulated) simulatedCount += 1;
    inputTokens += Number(row.input_tokens || 0);
    outputTokens += Number(row.output_tokens || 0);
    knownCny += Number(row.known_usage_cost_cny ?? ((Number(row.known_usage_cost_estimate_usd || 0) * 20) / 3));
    upperCny += Number(row.estimated_upper_cny ?? ((Number(row.estimated_upper_usd || 0) * 20) / 3));
  }
  const billingTotalCny = billing ? Number(billing.total_cost_cny || 0) : knownCny;
  const billingUpperCny = billing ? Number(billing.estimated_upper_cny || upperCny) : upperCny;
  const peakCalls = billing?.peak_calls ?? 0;
  const offPeakCalls = billing?.off_peak_calls ?? 0;
  const offPeakSavedCny = Number(billing?.off_peak_saved_cny || 0);
  const cacheSavedCny = Number(billing?.cache_saved_cny || 0);
  const sdkModelCalls = peakCalls + offPeakCalls;
  return {
    total: rows.length || (sdkModelCalls + ocrCalls),
    modelCalls: modelCalls || sdkModelCalls,
    ocrCalls,
    ocrPages,
    inputTokens: inputTokens || ((billing?.cache_hit_tokens ?? 0) + (billing?.cache_miss_tokens ?? 0)),
    outputTokens: outputTokens || (billing?.output_tokens ?? 0),
    knownCny: billingTotalCny,
    upperCny: billingUpperCny,
    peakCalls,
    offPeakCalls,
    offPeakSavedCny,
    cacheSavedCny,
    simulatedCount,
  };
});

const versionDiff = computed(() => {
  if (!primaryRun.value || !compareRun.value || !primaryDiag.value || !compareDiag.value) {
    return null;
  }
  const aCheckpoints = new Map(primaryDiag.value.node_checkpoints.map((c) => [c.node_key, c]));
  const bCheckpoints = new Map(compareDiag.value.node_checkpoints.map((c) => [c.node_key, c]));
  const aTimeline = new Map((primaryRun.value.node_timeline || []).map((n) => [n.node_key, n]));
  const bTimeline = new Map((compareRun.value.node_timeline || []).map((n) => [n.node_key, n]));

  const nodeKeys: NodeKey[] = ['N0', 'N1', 'N2', 'N3', 'N4', 'N5', 'N6'];
  const nodeRows = nodeKeys.map((key) => {
    const aCp = aCheckpoints.get(key);
    const bCp = bCheckpoints.get(key);
    const aTm = aTimeline.get(key);
    const bTm = bTimeline.get(key);
    const sameOutput = Boolean(aCp?.output_hash && bCp?.output_hash && aCp.output_hash === bCp.output_hash);
    return {
      node_key: key,
      aStatus: aTm?.status || '-',
      bStatus: bTm?.status || '-',
      aHash: aCp?.output_hash || null,
      bHash: bCp?.output_hash || null,
      aReused: aCp?.reused_from_run_id || null,
      bReused: bCp?.reused_from_run_id || null,
      aMs: aTm?.duration_ms ?? null,
      bMs: bTm?.duration_ms ?? null,
      sameOutput,
    };
  });

  const aIssues = new Set(primaryRun.value.l1_summary?.issue_ids || []);
  const bIssues = new Set(compareRun.value.l1_summary?.issue_ids || []);
  const addedInA = [...aIssues].filter((id) => !bIssues.has(id));
  const removedInA = [...bIssues].filter((id) => !aIssues.has(id));

  const deliverableList = (run: RunDetail, fallback: DeliverableFile[], pid: string) => {
    if (run.l1_summary?.files?.length) return run.l1_summary.files;
    return fallback.map((f) => ({
      ...f,
      filename: f.filename || ARTIFACT_ROLE_META[f.role]?.title || `${f.role}.docx`,
      download_url: f.download_url || `/projects/${pid}/runs/${run.run_id}/artifacts/${f.artifact_id}`,
    }));
  };
  const aFiles = new Map(
    deliverableList(primaryRun.value, primaryArtifacts.value, selectedProjectId.value).map((a) => [a.role, a]),
  );
  const bFiles = new Map(
    deliverableList(compareRun.value, compareArtifacts.value, selectedProjectId.value).map((a) => [a.role, a]),
  );
  const fileRoles = ['bid_docx', 'issues_docx', 'review_appendix_docx'];
  const fileRows = fileRoles.map((role) => {
    const af = aFiles.get(role) || null;
    const bf = bFiles.get(role) || null;
    return {
      role,
      label: ARTIFACT_ROLE_META[role]?.title || role,
      aFile: af,
      bFile: bf,
      sameBytes: Boolean(af && bf && af.sha256 === bf.sha256),
    };
  });

  const sumCny = (d: RunDiagnostics) => {
    if (d.billing_cny) return Number(d.billing_cny.total_cost_cny || 0);
    return d.provider_call_attempts.reduce(
      (acc, r) => acc + Number(r.known_usage_cost_cny ?? ((Number(r.known_usage_cost_estimate_usd || 0) * 20) / 3)),
      0,
    );
  };

  return {
    nodeRows,
    addedInA,
    removedInA,
    fileRows,
    aCalls: primaryDiag.value.provider_call_attempts.length || ((primaryDiag.value.billing_cny?.peak_calls ?? 0) + (primaryDiag.value.billing_cny?.off_peak_calls ?? 0)),
    bCalls: compareDiag.value.provider_call_attempts.length || ((compareDiag.value.billing_cny?.peak_calls ?? 0) + (compareDiag.value.billing_cny?.off_peak_calls ?? 0)),
    aCny: sumCny(primaryDiag.value),
    bCny: sumCny(compareDiag.value),
  };
});

async function loadProjects() {
  loadingProjects.value = true;
  errorMsg.value = '';
  try {
    projects.value = await api.listProjects();
    const routeProj = typeof route.params.projectId === 'string' ? route.params.projectId : '';
    const routeRun = typeof route.params.runId === 'string' ? route.params.runId : '';
    const routeCompare = typeof route.query.compare === 'string' ? route.query.compare : '';

    if (routeProj && projects.value.some((p) => p.project_id === routeProj)) {
      selectedProjectId.value = routeProj;
    } else if (projects.value.length) {
      selectedProjectId.value = projects.value[0].project_id;
    }

    if (selectedProjectId.value) {
      await loadProjectRuns(routeRun, routeCompare);
    }
  } catch (err) {
    errorMsg.value = err instanceof ApiError ? err.message : '加载项目列表失败。';
  } finally {
    loadingProjects.value = false;
  }
}

async function loadProjectRuns(preferredRunId = '', preferredCompareId = '') {
  if (!selectedProjectId.value) {
    projectRuns.value = [];
    selectedRunId.value = '';
    compareRunId.value = '';
    return;
  }
  try {
    projectRuns.value = await api.listRuns(selectedProjectId.value);
    const ordered = sortedRuns.value;
    if (preferredRunId && ordered.some((r) => r.run_id === preferredRunId)) {
      selectedRunId.value = preferredRunId;
    } else if (ordered.length) {
      selectedRunId.value = ordered[0].run_id;
    } else {
      selectedRunId.value = '';
    }

    if (
      preferredCompareId &&
      preferredCompareId !== selectedRunId.value &&
      ordered.some((r) => r.run_id === preferredCompareId)
    ) {
      compareRunId.value = preferredCompareId;
      activeTab.value = 'diff';
    } else {
      compareRunId.value = ordered.find((r) => r.run_id !== selectedRunId.value)?.run_id || '';
    }

    await loadSelectedDiagnostics();
  } catch (err) {
    errorMsg.value = err instanceof ApiError ? err.message : '加载项目运行列表失败。';
  }
}

async function loadSelectedDiagnostics() {
  if (!selectedProjectId.value || !selectedRunId.value) {
    primaryRun.value = null;
    primaryDiag.value = null;
    primaryArtifacts.value = [];
    compareRun.value = null;
    compareDiag.value = null;
    compareArtifacts.value = [];
    return;
  }
  loadingDiagnostics.value = true;
  errorMsg.value = '';
  try {
    const [runA, diagA, artsA] = await Promise.all([
      api.getRun(selectedProjectId.value, selectedRunId.value),
      api.getRunDiagnostics(selectedProjectId.value, selectedRunId.value),
      api.listRunArtifacts(selectedProjectId.value, selectedRunId.value),
    ]);
    primaryRun.value = runA;
    primaryDiag.value = diagA;
    primaryArtifacts.value = artsA;
    await loadCompareDiagnostics();
  } catch (err) {
    errorMsg.value = err instanceof ApiError ? err.message : '加载超管诊断信息失败。';
  } finally {
    loadingDiagnostics.value = false;
  }
}

async function loadCompareDiagnostics() {
  if (!selectedProjectId.value || !compareRunId.value || compareRunId.value === selectedRunId.value) {
    compareRun.value = null;
    compareDiag.value = null;
    compareArtifacts.value = [];
    return;
  }
  try {
    const [runB, diagB, artsB] = await Promise.all([
      api.getRun(selectedProjectId.value, compareRunId.value),
      api.getRunDiagnostics(selectedProjectId.value, compareRunId.value),
      api.listRunArtifacts(selectedProjectId.value, compareRunId.value),
    ]);
    compareRun.value = runB;
    compareDiag.value = diagB;
    compareArtifacts.value = artsB;
  } catch {
    compareRun.value = null;
    compareDiag.value = null;
    compareArtifacts.value = [];
  }
}

async function onSelectProject() {
  compareRunId.value = '';
  await loadProjectRuns();
  if (selectedProjectId.value && selectedRunId.value) {
    await router.replace(`/debug/${selectedProjectId.value}/${selectedRunId.value}`);
  }
}

async function onSelectRun() {
  if (compareRunId.value === selectedRunId.value) {
    compareRunId.value = sortedRuns.value.find((r) => r.run_id !== selectedRunId.value)?.run_id || '';
  }
  if (selectedProjectId.value && selectedRunId.value) {
    await router.replace(`/debug/${selectedProjectId.value}/${selectedRunId.value}`);
  }
  await loadSelectedDiagnostics();
}

async function runDebugCommand(action: 'step' | 'resume' | 'rerun' | 'repair' | 'cancel') {
  if (!primaryRun.value || !isProjectOwner.value || commandBusy.value) return;
  const rev = primaryRun.value.revision;
  const pid = selectedProjectId.value;
  const rid = primaryRun.value.run_id;
  const key = cmdKeys.forPayload(action, { pid, rid, rev, node: targetNode.value });
  commandBusy.value = true;
  try {
    let result: RunSummary;
    if (action === 'step') {
      result = await api.stepRun(pid, rid, rev, targetNode.value, key);
      toast.success('已触发单步执行', `将在 ${targetNode.value} 完成后自动暂停。`);
    } else if (action === 'resume') {
      result = await api.resumeRun(pid, rid, rev, key);
      if (result.run_id === rid) {
        toast.success('已触发续跑');
      } else {
        toast.success('已创建续跑子版本', '从已保存的检查点继续，父版本的运行记录保留。');
      }
    } else if (action === 'rerun') {
      result = await api.rerunFrom(pid, rid, rev, targetNode.value, key);
      toast.success('已派生调试子版本', `从 ${targetNode.value} 重跑，父版本保持不可变。`);
    } else if (action === 'repair') {
      result = await api.repairRun(pid, rid, rev, key);
      toast.success('已创建检查点修复子版本');
    } else {
      result = await api.cancelRun(pid, rid, rev, key);
      toast.info('已发送取消指令');
    }
    cmdKeys.reset();
    await loadProjectRuns(result.run_id, rid !== result.run_id ? rid : compareRunId.value);
    if (result.run_id !== rid) {
      await router.replace(`/debug/${pid}/${result.run_id}`);
    }
  } catch (err) {
    toast.error('调试命令执行失败', err instanceof ApiError ? err.message : '请刷新状态重试。');
  } finally {
    commandBusy.value = false;
  }
}

const MAX_ARTIFACT_PREVIEW_CHARS = 262_144;

async function openArtifactPreview(artifact: DiagnosticArtifact) {
  if (!selectedProjectId.value || !selectedRunId.value) return;
  previewArtifact.value = artifact;
  previewContent.value = '';
  previewLoading.value = true;
  try {
    const raw = await api.fetchDiagnosticText(selectedProjectId.value, selectedRunId.value, artifact.artifact_id);
    if (raw.length > MAX_ARTIFACT_PREVIEW_CHARS) {
      const kb = Math.round(raw.length / 1024);
      previewContent.value =
        `[预览已截断：原内容约 ${kb} KB，为避免浏览器卡顿仅展示前 256 KB；请点击上方下载按钮查看完整文件]\n\n` +
        raw.slice(0, MAX_ARTIFACT_PREVIEW_CHARS) +
        '\n\n…（后续内容已截断）';
      return;
    }
    try {
      const formatted = JSON.stringify(JSON.parse(raw), null, 2);
      previewContent.value =
        formatted.length > MAX_ARTIFACT_PREVIEW_CHARS
          ? formatted.slice(0, MAX_ARTIFACT_PREVIEW_CHARS) + '\n\n…（格式化内容超过 256 KB 已截断，请下载查看完整文件）'
          : formatted;
    } catch {
      previewContent.value = raw;
    }
  } catch (err) {
    previewContent.value = err instanceof ApiError ? err.message : '读取受控诊断产物失败。';
  } finally {
    previewLoading.value = false;
  }
}

watch(
  () => [route.params.projectId, route.params.runId, route.query.compare],
  ([p, r, c]) => {
    const pStr = typeof p === 'string' ? p : '';
    const rStr = typeof r === 'string' ? r : '';
    const cStr = typeof c === 'string' ? c : '';
    if (pStr && pStr !== selectedProjectId.value) {
      selectedProjectId.value = pStr;
      void loadProjectRuns(rStr, cStr);
    } else if (rStr && rStr !== selectedRunId.value) {
      selectedRunId.value = rStr;
      if (cStr) compareRunId.value = cStr;
      void loadSelectedDiagnostics();
    }
  },
);

onMounted(loadProjects);
</script>

<template>
  <div class="stack-md">
    <div class="page-header">
      <div>
        <div class="breadcrumb">工作台 / 运维与调试 / 超管调试工作台</div>
        <h1 class="page-title">超管调试工作台</h1>
        <p class="page-subtitle">
          仅超级管理员可见：查看全平台运行节点与 Unit 尝试、复用链、费用账本、受控诊断产物及同项目两版本逐字节对比。
        </p>
      </div>
      <div class="header-actions">
        <button type="button" class="btn btn-secondary" @click="loadSelectedDiagnostics" :disabled="loadingDiagnostics">
          <Icon name="refresh" :size="15" />
          <span>刷新诊断</span>
        </button>
      </div>
    </div>

    <div v-if="errorMsg" class="banner banner-danger">
      <Icon name="alert" :size="16" />
      <span>{{ errorMsg }}</span>
    </div>

    <!-- Selector Bar -->
    <div class="card">
      <div class="card-body grid-3">
        <div class="field">
          <label class="field-label">选择项目（全平台可见）</label>
          <Select v-model:value="selectedProjectId" style="width: 100%" :disabled="loadingProjects" @change="onSelectProject">
            <SelectOption v-if="!projects.length" value="">暂无项目</SelectOption>
            <SelectOption v-for="p in projects" :key="p.project_id" :value="p.project_id">
              {{ p.name }}（{{ p.owner_user_id === user?.user_id ? '本人' : '成员只读' }}）
            </SelectOption>
          </Select>
        </div>

        <div class="field">
          <label class="field-label">主查看版本 (Run A)</label>
          <Select v-model:value="selectedRunId" style="width: 100%" :disabled="!sortedRuns.length" @change="onSelectRun">
            <SelectOption v-if="!sortedRuns.length" value="">该项目暂无运行记录</SelectOption>
            <SelectOption v-for="r in sortedRuns" :key="r.run_id" :value="r.run_id">
              第 {{ versionLabel(r.run_id) }} 版 · {{ shortHash(r.run_id, 10) }} · {{ runStatusLabel(r.status) }}
            </SelectOption>
          </Select>
        </div>

        <div class="field">
          <label class="field-label">对比版本 (Run B · 用于差异对比)</label>
          <Select
            v-model:value="compareRunId"
            style="width: 100%"
            :disabled="sortedRuns.length < 2"
            @change="loadCompareDiagnostics"
          >
            <SelectOption value="">不对比</SelectOption>
            <SelectOption
              v-for="r in sortedRuns.filter((item) => item.run_id !== selectedRunId)"
              :key="r.run_id"
              :value="r.run_id"
            >
              第 {{ versionLabel(r.run_id) }} 版 · {{ shortHash(r.run_id, 10) }} · {{ runStatusLabel(r.status) }}
            </SelectOption>
          </Select>
        </div>
      </div>
    </div>

    <div v-if="loadingDiagnostics" class="card card-body empty-state">
      <span class="spinner" /> 正在拉取受控诊断与账本数据…
    </div>

    <div v-else-if="!primaryRun || !primaryDiag" class="card card-body empty-state">
      请选择包含运行记录的项目查看节点时间线、调用账本与版本差异。
    </div>

    <template v-else>
      <!-- Debug Controls -->
      <div class="card">
        <div class="card-header">
          <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
            <span class="card-title mono">Run A: {{ primaryRun.run_id }}</span>
            <span class="badge" :class="`badge-${runStatusTone(primaryRun.status)}`">
              {{ runStatusLabel(primaryRun.status, primaryRun.pause_reason) }}
            </span>
            <span v-if="primaryRun.parent_run_id" class="badge badge-info">
              父版 {{ shortHash(primaryRun.parent_run_id, 8) }} · 自 {{ primaryRun.fork_from_node }}
            </span>
            <span class="badge" :class="isProjectOwner ? 'badge-brand' : 'badge-muted'">
              {{ isProjectOwner ? '本人项目 · 可执行调试命令' : '成员项目 · 仅只读审计' }}
            </span>
          </div>
          <RouterLink
            :to="`/projects/${selectedProjectId}/runs/${primaryRun.run_id}`"
            class="btn btn-secondary btn-sm"
          >
            打开业务结果页
          </RouterLink>
        </div>

        <div class="card-body stack-md">
          <div class="grid-4">
            <div class="kpi-tile">
              <div class="kpi-label">节点与单元尝试</div>
              <div class="kpi-value mono">{{ primaryDiag.node_attempts.length }}</div>
              <div class="kpi-sub">Job 领取 {{ primaryDiag.job_attempts.length }} 次 · 检查点 {{ primaryDiag.node_checkpoints.length }} 个</div>
            </div>
            <div class="kpi-tile">
              <div class="kpi-label">外部调用账本</div>
              <div class="kpi-value mono">{{ callStats.total }}</div>
              <div class="kpi-sub">模型 {{ callStats.modelCalls }} 笔 · OCR {{ callStats.ocrCalls }} 笔（{{ callStats.ocrPages }} 页）</div>
            </div>
            <div class="kpi-tile">
              <div class="kpi-label">DeepSeek 费用（人民币）</div>
              <div class="kpi-value mono">{{ formatCny(callStats.knownCny) }}</div>
              <div class="kpi-sub">
                <template v-if="callStats.offPeakCalls > 0 || callStats.peakCalls > 0">
                  空闲5折 {{ callStats.offPeakCalls }} / 高峰 {{ callStats.peakCalls }}
                  <template v-if="callStats.offPeakSavedCny > 0"> · 峰谷省 {{ formatCny(callStats.offPeakSavedCny) }}</template>
                  <template v-if="callStats.cacheSavedCny > 0"> · 缓存省 {{ formatCny(callStats.cacheSavedCny) }}</template>
                </template>
                <template v-else>
                  峰值预留 {{ formatCny(callStats.upperCny) }}
                </template>
                {{ callStats.simulatedCount > 0 ? `· 含 ${callStats.simulatedCount} 笔离线模拟` : '' }}
              </div>
            </div>
            <div class="kpi-tile">
              <div class="kpi-label">受控诊断产物 & 观测</div>
              <div class="kpi-value mono">{{ primaryDiag.artifacts.length }}</div>
              <div class="kpi-sub mono">
                events={{ primaryDiag.observability.events || '-' }} · spans={{ primaryDiag.observability.spans || '-' }}
              </div>
            </div>
          </div>

          <!-- Owner-only Debug Command Row -->
          <div v-if="isProjectOwner" class="debug-toolbar">
            <RouterLink
              v-if="needsPreWritingReview"
              :to="`/projects/${selectedProjectId}/runs/${selectedRunId}`"
              class="btn btn-secondary btn-sm"
            >
              前往写标前核对
            </RouterLink>
            <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
              <span class="field-label">目标节点：</span>
              <Select v-model:value="targetNode" size="small" style="width: 176px">
                <SelectOption v-for="k in (['N0', 'N1', 'N2', 'N3', 'N4', 'N5', 'N6'] as NodeKey[])" :key="k" :value="k">
                  {{ NODE_META[k].label }}
                </SelectOption>
              </Select>
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                :disabled="commandBusy || !canContinueRun"
                @click="runDebugCommand('step')"
              >
                单步运行至 {{ targetNode }}
              </button>
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                :disabled="commandBusy || !canContinueRun"
                @click="runDebugCommand('resume')"
              >
                断点续跑
              </button>
              <button
                type="button"
                class="btn btn-primary btn-sm"
                :disabled="commandBusy"
                @click="runDebugCommand('rerun')"
              >
                从 {{ targetNode }} 派生子 run
              </button>
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                :disabled="commandBusy || primaryRun.status !== 'failed'"
                @click="runDebugCommand('repair')"
              >
                修复损坏检查点
              </button>
              <button
                v-if="['queued', 'running', 'retry_wait'].includes(primaryRun.status)"
                type="button"
                class="btn btn-danger-outline btn-sm"
                :disabled="commandBusy"
                @click="runDebugCommand('cancel')"
              >
                取消
              </button>
            </div>
          </div>
        </div>
      </div>

      <!-- Diagnostic Tabs -->
      <div class="tabs">
        <button
          type="button"
          class="tab-btn"
          :class="{ active: activeTab === 'timeline' }"
          @click="activeTab = 'timeline'"
        >
          节点检查点与 Unit 时间线
        </button>
        <button
          type="button"
          class="tab-btn"
          :class="{ active: activeTab === 'calls' }"
          @click="activeTab = 'calls'"
        >
          外部调用与费用账本（{{ primaryDiag.provider_call_attempts.length }}）
        </button>
        <button
          type="button"
          class="tab-btn"
          :class="{ active: activeTab === 'artifacts' }"
          @click="activeTab = 'artifacts'"
        >
          受控诊断产物（{{ primaryDiag.artifacts.length }}）
        </button>
        <button
          type="button"
          class="tab-btn"
          :class="{ active: activeTab === 'diff' }"
          data-testid="debug-diff-tab"
          @click="activeTab = 'diff'"
        >
          两版本差异对比 {{ compareRun ? '✓' : '' }}
        </button>
      </div>

      <!-- Tab 1: Timeline & Checkpoints -->
      <div v-if="activeTab === 'timeline'" class="stack-md">
        <div class="card">
          <div class="card-header">
            <h3 class="card-title">节点检查点与复用谱系（node_checkpoints）</h3>
          </div>
          <div class="table-wrap">
            <table class="table">
              <thead>
                <tr>
                  <th>节点</th>
                  <th>版本</th>
                  <th>来源复用</th>
                  <th>input_hash</th>
                  <th>output_hash</th>
                  <th>Trace / Span</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="cp in primaryDiag.node_checkpoints" :key="cp.node_key">
                  <td class="mono" style="font-weight: 600">{{ cp.node_key }}</td>
                  <td class="mono">{{ cp.node_version }}</td>
                  <td>
                    <span v-if="cp.reused_from_run_id" class="badge badge-info mono">
                      复用自 {{ shortHash(cp.reused_from_run_id, 10) }}
                    </span>
                    <span v-else class="subtle">本次新产</span>
                  </td>
                  <td class="mono">{{ shortHash(cp.input_hash, 12) }}</td>
                  <td class="mono">{{ shortHash(cp.output_hash, 12) }}</td>
                  <td class="mono" style="font-size: 11.5px">
                    {{ cp.trace_id ? `${shortHash(cp.trace_id, 12)} / ${cp.span_id}` : '-' }}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <div class="card">
          <div class="card-header">
            <h3 class="card-title">节点与 Unit 尝试明细（{{ filteredNodeAttempts.length }} 条）</h3>
            <Select v-model:value="nodeFilter" size="small" style="width: 140px">
              <SelectOption value="all">全部节点</SelectOption>
              <SelectOption v-for="k in ['N0', 'N1', 'N2', 'N3', 'N4', 'N5', 'N6']" :key="k" :value="k">{{ k }}</SelectOption>
            </Select>
          </div>
          <div class="table-wrap">
            <table class="table">
              <thead>
                <tr>
                  <th>节点 / Unit</th>
                  <th>Token</th>
                  <th>状态</th>
                  <th>耗时</th>
                  <th>错误码</th>
                  <th>Trace ID</th>
                  <th>开始时间</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="att in filteredNodeAttempts" :key="att.attempt_id">
                  <td>
                    <span class="mono" style="font-weight: 600">{{ att.node_key }}</span>
                    <span v-if="att.unit_id" class="mono subtle" style="margin-left: 6px">{{ att.unit_id }}</span>
                    <span v-else class="badge badge-brand" style="margin-left: 6px; font-size: 11px">节点主过程</span>
                  </td>
                  <td class="mono">#{{ att.fencing_token }}</td>
                  <td>
                    <span
                      class="badge"
                      :class="att.status === 'succeeded' ? 'badge-success' : att.status === 'failed' ? 'badge-danger' : 'badge-info'"
                    >
                      {{ att.status }}
                    </span>
                  </td>
                  <td class="mono">{{ formatDurationMs(att.duration_ms) }}</td>
                  <td class="mono" style="color: var(--danger)">{{ att.error_code || '-' }}</td>
                  <td class="mono" style="font-size: 11.5px">{{ shortHash(att.trace_id, 12) }}</td>
                  <td class="mono" style="font-size: 12px">{{ formatTime(att.started_at) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <div class="card">
          <div class="card-header">
            <h3 class="card-title">Worker 领取与租约尝试（job_attempts）</h3>
          </div>
          <div class="table-wrap">
            <table class="table">
              <thead>
                <tr>
                  <th>Fencing Token</th>
                  <th>Worker ID</th>
                  <th>状态</th>
                  <th>错误码</th>
                  <th>Trace 状态</th>
                  <th>开始 / 结束</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="ja in primaryDiag.job_attempts" :key="ja.fencing_token">
                  <td class="mono" style="font-weight: 600">#{{ ja.fencing_token }}</td>
                  <td class="mono">{{ shortHash(ja.worker_id, 14) }}</td>
                  <td>
                    <span class="badge" :class="`badge-${runStatusTone(ja.status)}`">{{ ja.status }}</span>
                  </td>
                  <td class="mono" style="color: var(--danger)">{{ ja.error_code || '-' }}</td>
                  <td class="mono">{{ ja.trace_status || '-' }}</td>
                  <td class="mono" style="font-size: 12px">{{ formatTime(ja.started_at) }} → {{ formatTime(ja.ended_at) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <!-- Tab 2: Provider Call Ledger -->
      <div v-else-if="activeTab === 'calls'" class="card">
        <div class="card-header">
          <h3 class="card-title">外部模型 / OCR 调用账本（provider_call_attempts）</h3>
          <div class="mono subtle" style="font-size: 12px">
            输入 Token {{ callStats.inputTokens }} · 输出 Token {{ callStats.outputTokens }}
          </div>
        </div>
        <div v-if="!primaryDiag.provider_call_attempts.length" class="empty-state">
          本次运行未发起外部模型或 OCR 调用（例如纯离线模拟节点或全部复用检查点）。
        </div>
        <div v-else class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th>Call ID / 尝试</th>
                <th>类型</th>
                <th>传输状态</th>
                <th>Tokens (入/出)</th>
                <th>实结估算（¥）</th>
                <th>峰值预留（¥）</th>
                <th>响应 SHA-256</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="call in primaryDiag.provider_call_attempts" :key="`${call.call_id}-${call.call_attempt}`">
                <td class="mono">{{ shortHash(call.call_id, 12) }} #{{ call.call_attempt }}</td>
                <td>
                  <span class="badge badge-brand">{{ call.call_kind || 'model' }}</span>
                  <span v-if="call.simulated" class="badge badge-muted" style="margin-left: 4px">离线模拟</span>
                </td>
                <td class="mono">{{ call.transport_status || call.settlement_status }}</td>
                <td class="mono">{{ call.input_tokens ?? '-' }} / {{ call.output_tokens ?? '-' }}</td>
                <td class="mono">
                  {{ formatCny(call.known_usage_cost_cny ?? (call.known_usage_cost_estimate_usd != null ? (Number(call.known_usage_cost_estimate_usd) * 20) / 3 : null)) }}
                  <span v-if="call.pricing_tier === 'off_peak'" class="badge badge-success" style="margin-left: 4px">空闲5折</span>
                  <span v-else-if="call.pricing_tier === 'peak'" class="badge badge-muted" style="margin-left: 4px">高峰</span>
                </td>
                <td class="mono">{{ formatCny(call.estimated_upper_cny ?? ((Number(call.estimated_upper_usd || 0) * 20) / 3)) }}</td>
                <td class="mono">{{ shortHash(call.response_sha256, 12) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- Tab 3: Controlled Diagnostic Artifacts -->
      <div v-else-if="activeTab === 'artifacts'" class="card">
        <div class="card-header">
          <h3 class="card-title">受控运行产物索引（仅超管授权访问）</h3>
          <span class="badge badge-warning">含完整原文/输入输出，严禁外泄</span>
        </div>
        <div class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th>Artifact ID</th>
                <th>角色 / 类型</th>
                <th>大小</th>
                <th>SHA-256</th>
                <th style="text-align: right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="art in primaryDiag.artifacts" :key="art.artifact_id">
                <td class="mono">{{ shortHash(art.artifact_id, 14) }}</td>
                <td>
                  <span class="badge badge-muted mono">{{ art.role }}</span>
                  <span class="subtle" style="font-size: 11.5px; margin-left: 6px">{{ art.media_type }}</span>
                </td>
                <td class="mono">{{ formatBytes(art.size_bytes) }}</td>
                <td class="mono">{{ shortHash(art.sha256, 16) }}</td>
                <td style="text-align: right; white-space: nowrap">
                  <div style="display: inline-flex; gap: 6px">
                    <button
                      v-if="art.media_type.includes('json') && art.size_bytes <= 512 * 1024"
                      type="button"
                      class="btn btn-secondary btn-sm"
                      @click="openArtifactPreview(art)"
                    >
                      <Icon name="eye" :size="14" />
                      <span>预览 JSON</span>
                    </button>
                    <a
                      :href="`/projects/${selectedProjectId}/runs/${selectedRunId}/diagnostics/artifacts/${art.artifact_id}`"
                      class="btn btn-ghost btn-sm"
                      download
                    >
                      <Icon name="download" :size="14" />
                      <span>下载</span>
                    </a>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- Tab 4: Two-Version Side-by-Side Diff -->
      <div v-else class="stack-md">
        <div v-if="!versionDiff || !compareRun" class="card card-body empty-state">
          请在上方“对比版本 (Run B)”下拉框中选择同项目的另一个版本，以对比节点哈希、L1 待补变化与三份 Word 字节一致性。
        </div>

        <template v-else>
          <div class="grid-2">
            <div class="card card-body">
              <div class="kpi-label">主版本 Run A</div>
              <div class="mono" style="font-weight: 700; margin-top: 4px">{{ primaryRun.run_id }}</div>
              <div class="subtle" style="font-size: 12.5px; margin-top: 6px">
                状态：{{ runStatusLabel(primaryRun.status, primaryRun.pause_reason) }} · 耗时 {{ formatDurationMs(primaryRun.duration_ms) }} ·
                调用 {{ versionDiff.aCalls }} 笔 · 估算 {{ formatCny(versionDiff.aCny) }}
              </div>
            </div>
            <div class="card card-body">
              <div class="kpi-label">对比版本 Run B</div>
              <div class="mono" style="font-weight: 700; margin-top: 4px">{{ compareRun.run_id }}</div>
              <div class="subtle" style="font-size: 12.5px; margin-top: 6px">
                状态：{{ runStatusLabel(compareRun.status, compareRun.pause_reason) }} · 耗时 {{ formatDurationMs(compareRun.duration_ms) }} ·
                调用 {{ versionDiff.bCalls }} 笔 · 估算 {{ formatCny(versionDiff.bCny) }}
              </div>
            </div>
          </div>

          <!-- Deliverable Byte-Level Diff -->
          <div class="card">
            <div class="card-header">
              <h3 class="card-title">三份正式 Word 不可变字节对比（SHA-256）</h3>
            </div>
            <div class="table-wrap">
              <table class="table">
                <thead>
                  <tr>
                    <th>交付角色</th>
                    <th>Run A 文件 SHA-256 & 大小</th>
                    <th>Run B 文件 SHA-256 & 大小</th>
                    <th>比对结论</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in versionDiff.fileRows" :key="row.role">
                    <td>
                      <div style="font-weight: 600">{{ row.label }}</div>
                      <div class="mono subtle" style="font-size: 11px">{{ row.role }}</div>
                    </td>
                    <td class="mono">
                      <template v-if="row.aFile">
                        <div>{{ shortHash(row.aFile.sha256, 16) }}（{{ formatBytes(row.aFile.size_bytes) }}）</div>
                        <a :href="row.aFile.download_url" :download="row.aFile.filename" style="font-size: 12px">下载 A 版</a>
                      </template>
                      <span v-else class="subtle">未发布</span>
                    </td>
                    <td class="mono">
                      <template v-if="row.bFile">
                        <div>{{ shortHash(row.bFile.sha256, 16) }}（{{ formatBytes(row.bFile.size_bytes) }}）</div>
                        <a :href="row.bFile.download_url" :download="row.bFile.filename" style="font-size: 12px">下载 B 版</a>
                      </template>
                      <span v-else class="subtle">未发布</span>
                    </td>
                    <td>
                      <span v-if="row.sameBytes" class="badge badge-success">字节完全一致</span>
                      <span v-else-if="row.aFile && row.bFile" class="badge badge-warning">内容有变化（两版各自独立保存）</span>
                      <span v-else class="badge badge-muted">单侧未发布</span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>

          <!-- Node-by-Node Diff -->
          <div class="card">
            <div class="card-header">
              <h3 class="card-title">逐节点检查点输出对比（N0～N6）</h3>
            </div>
            <div class="table-wrap">
              <table class="table">
                <thead>
                  <tr>
                    <th>节点</th>
                    <th>Run A 状态 / 耗时 / 复用</th>
                    <th>Run B 状态 / 耗时 / 复用</th>
                    <th>Run A output_hash</th>
                    <th>Run B output_hash</th>
                    <th>输出对比</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in versionDiff.nodeRows" :key="row.node_key">
                    <td class="mono" style="font-weight: 600">{{ row.node_key }}</td>
                    <td class="mono" style="font-size: 12px">
                      {{ row.aStatus }} · {{ formatDurationMs(row.aMs) }}
                      <span v-if="row.aReused" class="badge badge-info" style="margin-left: 4px">复用</span>
                    </td>
                    <td class="mono" style="font-size: 12px">
                      {{ row.bStatus }} · {{ formatDurationMs(row.bMs) }}
                      <span v-if="row.bReused" class="badge badge-info" style="margin-left: 4px">复用</span>
                    </td>
                    <td class="mono">{{ shortHash(row.aHash, 12) }}</td>
                    <td class="mono">{{ shortHash(row.bHash, 12) }}</td>
                    <td>
                      <span v-if="row.sameOutput" class="badge badge-success">一致</span>
                      <span v-else-if="row.aHash && row.bHash" class="badge badge-warning">变更</span>
                      <span v-else class="badge badge-muted">-</span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>

          <!-- L1 Diff -->
          <div class="card">
            <div class="card-header">
              <h3 class="card-title">L1 待补与高危项对比</h3>
            </div>
            <div class="card-body grid-3">
              <div class="kpi-tile">
                <div class="kpi-label">高危核查项数量 (A vs B)</div>
                <div class="kpi-value mono">
                  {{ primaryRun.l1_summary?.high_risk_count ?? '-' }} / {{ compareRun.l1_summary?.high_risk_count ?? '-' }}
                </div>
              </div>
              <div class="kpi-tile">
                <div class="kpi-label">Run A 新增 M 编号（{{ versionDiff.addedInA.length }}）</div>
                <div class="mono" style="font-size: 12px; margin-top: 6px">
                  {{ versionDiff.addedInA.length ? versionDiff.addedInA.slice(0, 12).join(', ') : '无新增' }}
                </div>
              </div>
              <div class="kpi-tile">
                <div class="kpi-label">Run A 消除 M 编号（{{ versionDiff.removedInA.length }}）</div>
                <div class="mono" style="font-size: 12px; margin-top: 6px; color: var(--success)">
                  {{ versionDiff.removedInA.length ? versionDiff.removedInA.slice(0, 12).join(', ') : '无消除' }}
                </div>
              </div>
            </div>
          </div>
        </template>
      </div>
    </template>

    <!-- Controlled Artifact Preview Modal -->
    <div v-if="previewArtifact" class="modal-backdrop" @click.self="previewArtifact = null">
      <div class="modal-panel wide">
        <div class="modal-header">
          <h3 class="card-title mono">受控产物只读预览 · {{ previewArtifact.role }} ({{ shortHash(previewArtifact.artifact_id, 10) }})</h3>
          <button type="button" class="btn btn-ghost btn-sm" @click="previewArtifact = null">
            <Icon name="x" :size="16" />
          </button>
        </div>
        <div class="modal-body">
          <div v-if="previewLoading" class="empty-state"><span class="spinner" /> 正在读取…</div>
          <pre v-else class="code-block">{{ previewContent }}</pre>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn btn-secondary" @click="previewArtifact = null">关闭</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.debug-toolbar {
  padding-top: 12px;
  border-top: 1px solid var(--border-hairline);
}
</style>
