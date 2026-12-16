<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { Checkbox, Select, SelectOption } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type { BatchEnrichEstimateResponse, BatchEnrichJobStatus, BatchEnrichOcrEngine } from '@/api/types';
import Icon from '@/components/Icon.vue';
import { useToast } from '@/stores/toast';

const props = defineProps<{
  open: boolean;
  presetEntityIds?: string[] | null;
  presetTitle?: string;
}>();

const emit = defineEmits<{
  close: [];
  completed: [];
  openPdfTagger: [payload: { entity_id: string; title: string }];
  openFastReview: [entityIds: string[]];
}>();

const toast = useToast();
const hotSinceYear = ref(2023);
const limitCount = ref(10);
const ocrEngine = ref<BatchEnrichOcrEngine>('auto');
const redactSensitive = ref(true);
const includeAiExtracted = ref(false);
const estimating = ref(false);
const starting = ref(false);
const stopping = ref(false);
const errorText = ref('');
const estimate = ref<BatchEnrichEstimateResponse | null>(null);
const activeJob = ref<BatchEnrichJobStatus | null>(null);
const recentJobs = ref<BatchEnrichJobStatus[]>([]);
const onlyShowNeedsReview = ref(false);

let pollTimer: ReturnType<typeof setInterval> | undefined;

const isPresetTargets = computed(() => Boolean(props.presetEntityIds && props.presetEntityIds.length > 0));
const isMultiPreset = computed(() => Boolean(props.presetEntityIds && props.presetEntityIds.length > 1));
const isJobRunning = computed(() => activeJob.value?.status === 'running');
const isJobCompleted = computed(() => activeJob.value?.status === 'completed');
const modalHeading = computed(() => {
  if (isJobCompleted.value) return `AI 识别已完成（${activeJob.value?.enriched_entities ?? 0}/${activeJob.value?.total_entities ?? 0} 份）`;
  if (isJobRunning.value) return `正在 AI 识别原件（${activeJob.value?.processed_entities ?? 0}/${activeJob.value?.total_entities ?? 0} 份）`;
  if (isMultiPreset.value) return `AI 批量识别所选合同（共 ${props.presetEntityIds!.length} 份）`;
  if (isPresetTargets.value) return `AI 识别原件 · ${props.presetTitle || ''}`;
  return 'AI 批量识别与信息提取';
});
const displayedJobResults = computed(() => {
  const list = activeJob.value?.results || [];
  if (!onlyShowNeedsReview.value) return list;
  return list.filter((r) => r.needs_human_review || (r.conflicts && r.conflicts.length > 0) || r.status !== 'enriched');
});
const reviewNeededCount = computed(() =>
  (activeJob.value?.results || []).filter(
    (r) => r.needs_human_review || (r.conflicts && r.conflicts.length > 0) || r.status !== 'enriched',
  ).length,
);
const intranetBlocked = computed(() => {
  const e = estimate.value;
  if (!e) return false;
  return e.ocr_engine === 'intranet_paddle' && e.counts.pending_ocr_pages > 0 && !e.intranet_ocr.ok;
});
const dashscopeBlocked = computed(() => {
  const e = estimate.value;
  if (!e) return false;
  return e.ocr_engine === 'dashscope' && e.counts.pending_ocr_pages > 0 && !e.dashscope_ocr?.ok;
});
const ocrEngineBadgeText = computed(() => {
  const eng = estimate.value?.ocr_engine;
  if (eng === 'intranet_paddle') return '方案 A · 内网 GPU OCR（原图不出内网）';
  if (eng === 'dashscope') return `阿里云百炼 OCR（${estimate.value?.dashscope_ocr?.model || 'qwen3.5-ocr'}）`;
  if (eng === 'deepseek') return 'DeepSeek 官网 OCR';
  return '本地离线演练（¥0）';
});
const progressPercent = computed(() => {
  const j = activeJob.value;
  if (!j) return 0;
  if (j.status === 'completed') return 100;
  if (j.total_pages_planned && j.total_pages_planned > 0) {
    const pct = Math.round(((j.processed_pages ?? 0) / j.total_pages_planned) * 100);
    return Math.min(99, Math.max(j.status === 'running' ? 2 : 0, pct));
  }
  if (!j.total_entities) return 0;
  return Math.min(100, Math.round((j.processed_entities / j.total_entities) * 100));
});

const currentStageText = computed(() => {
  const j = activeJob.value;
  if (!j || j.status !== 'running') return '';
  if (j.current_stage === 'planning') return '正在规划待识别页…';
  if (j.current_stage === 'ocr') {
    const idx = j.current_page_index || 0;
    const tot = j.current_page_total || 0;
    const fname = j.current_page_filename || '';
    const pno = j.current_page_no || 0;
    if (tot > 0 && idx > 0) {
      const detail = fname ? ` · ${fname}${pno > 0 ? ` 第${pno}页` : ''}` : '';
      return `正在识页 ${idx}/${tot}${detail}`;
    }
    return '正在读取扫描页…';
  }
  if (j.current_stage === 'llm') return '正在 DeepSeek 整理结构化卡片与关键页…';
  if (j.current_stage === 'saving') return '正在核验原文并写入档案库…';
  return '';
});

function stopPolling() {
  if (pollTimer !== undefined) {
    clearInterval(pollTimer);
    pollTimer = undefined;
  }
}

onBeforeUnmount(stopPolling);

function buildPayload() {
  return {
    ...(isPresetTargets.value ? { entity_ids: props.presetEntityIds } : {}),
    category: 'performance_contract',
    hot_since_year: hotSinceYear.value,
    only_unverified: true,
    include_ai_extracted: isPresetTargets.value ? true : includeAiExtracted.value,
    limit: isPresetTargets.value ? (props.presetEntityIds?.length || 1) : limitCount.value,
    full_ocr_limit: 40,
    ocr_engine: ocrEngine.value,
    redact_sensitive: redactSensitive.value,
  };
}

async function loadRecentJobs() {
  try {
    const res = await api.listBatchEnrichmentJobs(6);
    recentJobs.value = res.items;
    const running = res.items.find((j) => j.status === 'running');
    if (running) {
      activeJob.value = running;
      startPolling(running.job_id);
    }
  } catch {
    // non-fatal
  }
}

async function handleEstimate() {
  if (estimating.value) return;
  estimating.value = true;
  errorText.value = '';
  try {
    estimate.value = await api.estimateBatchEnrichment(buildPayload());
  } catch (err) {
    errorText.value = err instanceof ApiError ? err.message : '计算待识别页数与费用失败。';
  } finally {
    estimating.value = false;
  }
}

function startPolling(jobId: string) {
  stopPolling();
  pollTimer = setInterval(async () => {
    try {
      const status = await api.getBatchEnrichmentJob(jobId);
      activeJob.value = status;
      if (status.status !== 'running') {
        stopPolling();
        emit('completed');
        if (status.status === 'completed') {
          const revCnt = status.review_entities || status.conflicts_entities || 0;
          toast.success(
            `AI 识别完成（${status.enriched_entities}/${status.total_entities} 份）`,
            revCnt > 0
              ? `其中 ${revCnt} 份命中低置信度/红章/表格或台账差异，请点击「核对原图」复核`
              : `已缓存并入库 ${status.ocr_called_pages} 页新 OCR + ${status.ocr_cached_pages} 页缓存复用`,
          );
        }
        void loadRecentJobs();
      }
    } catch {
      stopPolling();
    }
  }, 1500);
}

async function handleStart() {
  if (starting.value || isJobRunning.value) return;
  starting.value = true;
  errorText.value = '';
  try {
    const job = await api.startBatchEnrichment(buildPayload());
    activeJob.value = job;
    toast.info('已启动 AI 识别与信息提取', '每份合同独立保存，支持随时暂停与断点续跑');
    startPolling(job.job_id);
  } catch (err) {
    errorText.value = err instanceof ApiError ? err.message : '启动 AI 识别任务失败。';
  } finally {
    starting.value = false;
  }
}

async function handleStop() {
  if (!activeJob.value || stopping.value) return;
  stopping.value = true;
  try {
    await api.stopBatchEnrichmentJob(activeJob.value.job_id);
    toast.info('已发送安全暂停信号', '当前正在处理的这份合同完成后会立即停止，已完成进度保留');
  } catch (err) {
    toast.error(err instanceof ApiError ? err.message : '暂停请求失败');
  } finally {
    stopping.value = false;
  }
}

function resetToConfigure() {
  stopPolling();
  activeJob.value = null;
  onlyShowNeedsReview.value = false;
  void handleEstimate();
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      errorText.value = '';
      estimate.value = null;
      onlyShowNeedsReview.value = false;
      if (!isJobRunning.value) activeJob.value = null;
      void loadRecentJobs();
      void handleEstimate();
    } else {
      stopPolling();
    }
  },
);
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="modal-backdrop" @click.self="emit('close')" @keydown.esc.stop="emit('close')">
      <section
        class="modal-panel wide"
        style="max-width: 960px; width: 95vw"
        role="dialog"
        aria-modal="true"
        aria-label="AI 批量识别与信息提取"
        data-testid="batch-enrich-modal"
      >
        <header class="modal-header">
          <div>
            <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
              <h3 class="card-title">
                {{ modalHeading }}
              </h3>
              <span v-if="estimate" class="badge" :class="estimate.ocr_engine === 'intranet_paddle' || estimate.ocr_engine === 'dashscope' ? 'badge-success' : estimate.backend === 'deepseek' ? 'badge-brand' : 'badge-muted'">
                {{ ocrEngineBadgeText }}
              </span>
              <span v-if="estimate && estimate.backend === 'deepseek'" class="badge badge-brand">
                DeepSeek 脱敏文本整理
              </span>
            </div>
            <div class="subtle" style="font-size: 12px; margin-top: 2px">
              自动识读原件文字并填写合同信息、标注关键页与拆专业分项 · 原图留在内网不外传 · 疑难页自动标红供人工复核
            </div>
          </div>
          <button type="button" class="btn btn-ghost btn-sm" @click="emit('close')">
            <Icon name="x" :size="16" />
          </button>
        </header>

        <div class="modal-body stack-md" style="max-height: 75vh; overflow-y: auto">
          <div v-if="errorText" class="banner banner-danger" role="alert">
            <Icon name="alert" :size="15" />
            <span>{{ errorText }}</span>
          </div>

          <!-- PHASE 1: Pre-flight Configuration & Quote (hidden once a job starts/finishes) -->
          <template v-if="!activeJob">
            <!-- DashScope OCR readiness banner -->
            <div
              v-if="estimate && estimate.ocr_engine === 'dashscope' && estimate.dashscope_ocr"
              class="banner"
              :class="estimate.dashscope_ocr.ok ? 'banner-info' : 'banner-danger'"
              style="font-size: 12.5px"
            >
              <Icon :name="estimate.dashscope_ocr.ok ? 'check' : 'alert'" :size="15" />
              <span v-if="estimate.dashscope_ocr.ok">
                阿里云百炼 OCR 已就绪：<code>{{ estimate.dashscope_ocr.model }}</code>（按量估算约 ¥{{ estimate.dashscope_ocr.estimated_cny_per_page.toFixed(3) }}/页）— 识别结果按图 SHA-256 永久缓存，送 DeepSeek 前仍自动加密脱敏分项报价。
              </span>
              <span v-else>
                阿里云百炼 OCR 未配置密钥（{{ estimate.dashscope_ocr.error }}），请先检查 <code>.local/credentials/dashscope.key</code>。
              </span>
            </div>

            <!-- Intranet OCR live health banner -->
            <div
              v-if="estimate && estimate.ocr_engine === 'intranet_paddle' && estimate.intranet_ocr.configured"
              class="banner"
              :class="estimate.intranet_ocr.ok ? 'banner-info' : 'banner-danger'"
              style="font-size: 12.5px"
            >
              <Icon :name="estimate.intranet_ocr.ok ? 'check' : 'alert'" :size="15" />
              <span v-if="estimate.intranet_ocr.ok">
                内网 OCR 在线：<code>{{ estimate.intranet_ocr.url }}</code>
                <span v-if="estimate.intranet_ocr.device || estimate.intranet_ocr.model">
                  （{{ [estimate.intranet_ocr.device, estimate.intranet_ocr.model || estimate.intranet_ocr.engine].filter(Boolean).join(' · ') }}）
                </span>
                — 扫描原图 100% 留在内网识别，不回退云端 OCR。
              </span>
              <span v-else>
                内网 OCR 未连通（<code>{{ estimate.intranet_ocr.url }}</code>：{{ estimate.intranet_ocr.error }}）。按方案 A 安全约束，系统不会自动回退到云端 OCR，请先恢复内网服务或手动切换其他 OCR 引擎。
              </span>
            </div>

            <!-- Engine & Redaction strip -->
            <div style="display: flex; align-items: center; gap: 12px; flex-wrap: wrap">
              <div style="display: flex; align-items: center; gap: 6px">
                <label class="field-label" style="margin: 0">OCR 引擎：</label>
                <Select v-model:value="ocrEngine" style="width: 280px" @change="handleEstimate">
                  <SelectOption value="auto">自动（按当前服务默认引擎）</SelectOption>
                  <SelectOption value="intranet_paddle">仅内网 PaddleOCR（原图不出内网）</SelectOption>
                  <SelectOption value="dashscope">阿里云百炼 OCR（qwen3.5-ocr · 约 ¥0.003/页）</SelectOption>
                  <SelectOption value="deepseek">DeepSeek 官网 OCR</SelectOption>
                  <SelectOption value="offline">本地离线演练</SelectOption>
                </Select>
              </div>
              <Checkbox v-model:checked="redactSensitive">
                送 DeepSeek 前自动脱敏分项单价/合价、身份证、银行账号与手机号（合同总价保留，分项价加密落库）
              </Checkbox>
            </div>

            <!-- Configuration strip (hidden when explicit contract ids are targeted) -->
            <div v-if="!isPresetTargets" style="display: flex; align-items: center; gap: 12px; flex-wrap: wrap">
              <div style="display: flex; align-items: center; gap: 6px">
                <label class="field-label" style="margin: 0">热区起始年份：</label>
                <input v-model.number="hotSinceYear" class="input mono" type="number" min="2000" max="2035" style="width: 88px" />
              </div>
              <div style="display: flex; align-items: center; gap: 6px">
                <label class="field-label" style="margin: 0">本批上限：</label>
                <input v-model.number="limitCount" class="input mono" type="number" min="1" max="500" style="width: 78px" />
                <button type="button" class="chip" :class="{ active: limitCount === 10 }" @click="limitCount = 10; handleEstimate()">10份试点</button>
                <button type="button" class="chip" :class="{ active: limitCount === 50 }" @click="limitCount = 50; handleEstimate()">50份</button>
                <button type="button" class="chip" :class="{ active: limitCount === 200 }" @click="limitCount = 200; handleEstimate()">200份</button>
              </div>
              <Checkbox v-model:checked="includeAiExtracted" @change="handleEstimate">
                包含已 AI 识别过的合同（始终跳过人工已核定）
              </Checkbox>
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                style="margin-left: auto"
                :disabled="estimating"
                data-testid="batch-enrich-estimate-btn"
                @click="handleEstimate"
              >
                <span v-if="estimating" class="spinner" />
                <span>重新估算报价</span>
              </button>
            </div>

            <!-- Estimate KPIs -->
            <template v-if="estimate">
              <div class="enrich-kpi-grid">
                <div class="kpi-tile">
                  <div class="kpi-label">本批待处理合同</div>
                  <div class="enrich-kpi-num">{{ estimate.counts.target_entities }} 份</div>
                  <div class="subtle" style="font-size: 11.5px">已自动跳过人工已核定项</div>
                </div>
                <div class="kpi-tile">
                  <div class="kpi-label">待新调 OCR 页 / 复用页</div>
                  <div class="enrich-kpi-num">{{ estimate.counts.pending_ocr_pages }} 页</div>
                  <div class="subtle" style="font-size: 11.5px">
                    原生 {{ estimate.counts.native_text_pages }} · 缓存复用 {{ estimate.counts.cached_ocr_pages }}
                  </div>
                </div>
                <div class="kpi-tile">
                  <div class="kpi-label">预计总费用（参考估算）</div>
                  <div class="enrich-kpi-num">
                    {{ estimate.backend === 'offline' ? '¥0.00' : `约 ¥${estimate.counts.estimated_total_cny.toFixed(2)}` }}
                  </div>
                  <div class="subtle" style="font-size: 11.5px">
                    OCR ¥{{ estimate.counts.estimated_ocr_cny.toFixed(2) }} + 整理 ¥{{ estimate.counts.estimated_llm_cny.toFixed(2) }}
                  </div>
                </div>
                <div class="kpi-tile">
                  <div class="kpi-label">预计耗时</div>
                  <div class="enrich-kpi-num">约 {{ estimate.counts.estimated_minutes }} 分钟</div>
                  <div class="subtle" style="font-size: 11.5px">每份独立保存，随时可暂停</div>
                </div>
              </div>
            </template>

            <!-- Preview target list -->
            <div v-if="estimate && estimate.entities.length">
              <div style="font-weight: 600; font-size: 13px; margin-bottom: 6px">
                本批将处理的合同列表（前 {{ Math.min(estimate.entities.length, 20) }} / {{ estimate.entities.length }} 份）
              </div>
              <div class="table-wrap" style="max-height: 260px; overflow-y: auto">
                <table class="table">
                  <thead>
                    <tr>
                      <th>合同名称</th>
                      <th style="width: 72px">年份</th>
                      <th style="width: 76px; text-align: right">文档数</th>
                      <th style="width: 195px; text-align: right">选中页（原生 / 缓存 / 待OCR）</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="e in estimate.entities.slice(0, 20)" :key="e.entity_id">
                      <td>
                        <span v-if="e.contract_code" class="badge badge-muted mono" style="margin-right: 4px">{{ e.contract_code }}</span>
                        <span style="font-weight: 500; font-size: 12.5px">{{ e.title }}</span>
                      </td>
                      <td class="mono">{{ e.sign_year || '—' }}</td>
                      <td style="text-align: right" class="mono">{{ e.doc_count }}</td>
                      <td style="text-align: right; font-size: 12px" class="mono">
                        {{ e.selected_pages }}（{{ e.native_pages }} / {{ e.cached_pages }} / <b>{{ e.pending_ocr_pages }}</b>）
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
            <div v-else-if="estimate && !estimate.entities.length" class="empty-state">
              当前筛选条件下没有待识别的合同（所选合同均已 AI 识别或已人工核定；如需重跑已识别合同，请勾选上方「包含已 AI 识别过的合同」）。
            </div>
          </template>

          <!-- PHASE 2: Running / Completed Result Report (replaces preflight quote completely!) -->
          <template v-else>
            <div class="enrich-kpi-grid">
              <div class="kpi-tile">
                <div class="kpi-label">{{ isJobCompleted ? '识别完成' : '识别进度' }}</div>
                <div class="enrich-kpi-num">{{ activeJob.enriched_entities }} / {{ activeJob.total_entities }} 份</div>
                <div class="subtle" style="font-size: 11.5px">
                  {{
                    isJobRunning
                      ? activeJob.total_pages_planned
                        ? `处理中（${progressPercent}% · ${activeJob.processed_pages ?? 0}/${activeJob.total_pages_planned} 页）`
                        : `处理中（${progressPercent}%）`
                      : isJobCompleted
                        ? `耗时 ${activeJob.elapsed_seconds ?? 0} 秒 · 已全部写入档案库`
                        : activeJob.stop_reason || activeJob.status
                  }}
                </div>
              </div>
              <div class="kpi-tile">
                <div class="kpi-label">OCR 识别与缓存复用</div>
                <div class="enrich-kpi-num">新识 {{ activeJob.ocr_called_pages }} 页</div>
                <div class="subtle" style="font-size: 11.5px">
                  缓存复用 {{ activeJob.ocr_cached_pages }} · 原生直读 {{ activeJob.ocr_native_pages }}
                </div>
              </div>
              <div class="kpi-tile">
                <div class="kpi-label">人工复核提醒</div>
                <div class="enrich-kpi-num" :style="{ color: reviewNeededCount > 0 ? 'var(--warning)' : 'var(--success, #16a34a)' }">
                  {{ reviewNeededCount > 0 ? `${reviewNeededCount} 份待核` : '全部正常' }}
                </div>
                <div class="subtle" style="font-size: 11.5px">
                  {{
                    activeJob.conflicts_entities
                      ? `含 ${activeJob.conflicts_entities} 份台账/金额差异`
                      : reviewNeededCount > 0
                        ? '点右侧「核对原图」可直接抽查'
                        : '无低置信度或金额冲突'
                  }}
                </div>
              </div>
              <div class="kpi-tile">
                <div class="kpi-label">脱敏与估算费用</div>
                <div class="enrich-kpi-num">
                  {{ activeJob.backend === 'deepseek' ? `约 ¥${activeJob.estimated_spent_cny.toFixed(3)}` : '¥0.00' }}
                </div>
                <div class="subtle" style="font-size: 11.5px">
                  已脱敏 {{ activeJob.redacted_total ?? 0 }} 处（分项报价 {{ activeJob.redacted_pricing_total ?? 0 }} 处 · 加密库 {{ activeJob.protected_pricing_items_total ?? 0 }} 条）
                </div>
              </div>
            </div>

            <div class="profile-section-card stack-sm">
              <div style="display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap">
                <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
                  <strong>{{ isJobCompleted ? '识别结果明细' : `正在处理（${activeJob.job_id}）` }}</strong>
                  <span
                    class="badge"
                    :class="activeJob.status === 'completed' ? 'badge-success' : activeJob.status === 'running' ? 'badge-brand' : 'badge-warning'"
                  >
                    {{
                      activeJob.status === 'running'
                        ? `处理中 ${activeJob.processed_entities}/${activeJob.total_entities}`
                        : activeJob.status === 'completed'
                          ? '全部完成'
                          : activeJob.status === 'paused'
                            ? '已暂停（可续跑）'
                            : `已停止 (${activeJob.stop_reason || ''})`
                    }}
                  </span>
                  <span v-if="activeJob.current_title" class="subtle" style="font-size: 12px; display: inline-flex; align-items: center; gap: 6px">
                    <span v-if="isJobRunning" class="spinner" style="width: 12px; height: 12px" />
                    <span>当前：<b>{{ activeJob.current_title }}</b></span>
                    <span v-if="currentStageText" style="color: var(--brand-ink)">· {{ currentStageText }}</span>
                  </span>
                </div>
                <Checkbox v-if="reviewNeededCount > 0" v-model:checked="onlyShowNeedsReview">
                  只看需核对（{{ reviewNeededCount }} 份）
                </Checkbox>
              </div>

              <div v-if="isJobRunning" class="enrich-progress-track">
                <div class="enrich-progress-fill" :style="{ width: `${progressPercent}%` }" />
              </div>

              <div v-if="displayedJobResults.length" class="table-wrap" style="max-height: 46vh; overflow-y: auto">
                <table class="table">
                  <thead>
                    <tr>
                      <th>合同</th>
                      <th style="width: 80px">结果</th>
                      <th style="width: 145px">OCR（原生/缓存/新调）</th>
                      <th>提取与校验摘要</th>
                      <th style="width: 88px; text-align: right">查看</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="r in displayedJobResults" :key="r.entity_id">
                      <td>
                        <div style="font-weight: 600; font-size: 12.5px">{{ r.title }}</div>
                        <div v-if="r.contract_code" class="subtle mono" style="font-size: 11px">{{ r.contract_code }}</div>
                      </td>
                      <td>
                        <span
                          class="badge"
                          :class="r.status === 'enriched' ? (r.needs_human_review || r.conflicts?.length ? 'badge-warning' : 'badge-success') : 'badge-danger'"
                        >
                          {{
                            r.status === 'enriched'
                              ? (r.conflicts?.length ? '有差异' : r.needs_human_review ? '需核对' : 'AI 已识别')
                              : r.status
                          }}
                        </span>
                      </td>
                      <td class="mono" style="font-size: 12px">
                        <div>{{ r.ocr_native ?? 0 }} / {{ r.ocr_cached ?? 0 }} / {{ r.ocr_called ?? 0 }}</div>
                        <div v-if="r.quality_summary?.avg_page_score != null" class="subtle" style="font-size: 11px">
                          均分 {{ r.quality_summary.avg_page_score.toFixed(2) }}
                        </div>
                      </td>
                      <td style="font-size: 12px">
                        <template v-if="r.status === 'enriched'">
                          <span>
                            核验字段 {{ r.verified_fields?.length || 0 }} 项 ·
                            全页分类 {{ r.pages_classified ?? 0 }} 页（核心引用 {{ r.key_pages_tagged || 0 }} 页）
                          </span>
                          <span v-if="r.sub_items_extracted"> · 综合分项 {{ r.sub_items_extracted }} 条</span>
                          <div
                            v-if="r.page_role_summary && Object.keys(r.page_role_summary).length"
                            class="subtle"
                            style="font-size: 11px; margin-top: 2px"
                          >
                            页分类：{{
                              Object.entries(r.page_role_summary)
                                .slice(0, 6)
                                .map(([role, cnt]) => `${role}×${cnt}`)
                                .join(' · ')
                            }}
                          </div>
                          <div v-if="r.conflicts?.length" style="color: var(--warning); font-size: 11.5px; margin-top: 2px">
                            台账差异：{{ r.conflicts.map((c) => `${c.field}(原件${c.original_ocr} vs 台账${c.ledger})`).join('；') }}
                          </div>
                          <div v-if="r.review_pages?.length" style="color: var(--warning); font-size: 11.5px; margin-top: 2px">
                            核心页需核对（{{ r.review_pages.length }}页）：{{ r.review_pages.slice(0, 2).map((p) => `第${p.page_no}页 ${p.reasons[0] || ''}`).join('；') }}
                          </div>
                          <div v-if="r.missing_core_fields?.length" style="color: var(--warning); font-size: 11.5px; margin-top: 2px">
                            缺少核心项：{{ r.missing_core_fields.join('、') }}
                          </div>
                        </template>
                        <span v-else style="color: var(--danger)">{{ r.error_message || r.error_code || '未处理' }}</span>
                      </td>
                      <td style="text-align: right">
                        <button
                          type="button"
                          class="btn btn-ghost btn-sm"
                          @click="emit('openPdfTagger', { entity_id: r.entity_id, title: r.title })"
                        >
                          {{ r.needs_human_review ? '核对原图' : '看关键页' }}
                        </button>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </template>
        </div>

        <footer class="modal-footer">
          <template v-if="!activeJob">
            <button type="button" class="btn btn-secondary" @click="emit('close')">取消</button>
            <button
              v-if="estimate && estimate.counts.target_entities > 0"
              type="button"
              class="btn btn-primary"
              :disabled="starting || estimating || intranetBlocked || dashscopeBlocked"
              data-testid="batch-enrich-start-btn"
              @click="handleStart"
            >
              <span v-if="starting" class="spinner" />
              <span>
                {{
                  starting
                    ? '正在启动…'
                    : intranetBlocked
                      ? '内网 OCR 未连通（已阻止外传）'
                      : dashscopeBlocked
                        ? '百炼 OCR 未配置密钥'
                        : `开始识别（${estimate.counts.target_entities} 份 · ${estimate.counts.estimated_total_cny <= 0 ? '¥0.00' : `约 ¥${estimate.counts.estimated_total_cny.toFixed(2)}`}）`
                }}
              </span>
            </button>
          </template>
          <template v-else-if="isJobRunning">
            <button
              type="button"
              class="btn btn-secondary"
              style="color: var(--danger); margin-right: auto"
              :disabled="stopping"
              @click="handleStop"
            >
              安全暂停
            </button>
            <button type="button" class="btn btn-secondary" @click="emit('close')">后台运行并关闭窗口</button>
          </template>
          <template v-else>
            <button
              type="button"
              class="btn btn-ghost"
              style="margin-right: auto"
              @click="resetToConfigure"
            >
              {{ isJobCompleted ? '重新配置 / 再识别' : '返回重新估算' }}
            </button>
            <button
              v-if="isJobCompleted && reviewNeededCount > 0"
              type="button"
              class="btn btn-secondary"
              @click="emit('openFastReview', (activeJob?.results || []).filter((x) => x.needs_human_review || x.conflicts?.length).map((x) => x.entity_id))"
            >
              <Icon name="eye" :size="14" />
              <span>立即快速核对这 {{ reviewNeededCount }} 份 →</span>
            </button>
            <button
              type="button"
              class="btn btn-primary"
              data-testid="batch-enrich-done-btn"
              @click="emit('close')"
            >
              完成并返回档案列表
            </button>
          </template>
        </footer>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.enrich-kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}
.enrich-kpi-num {
  font-size: 20px;
  font-weight: 700;
  margin: 4px 0 2px;
}
.enrich-progress-track {
  height: 8px;
  border-radius: 99px;
  background: var(--border-hairline, #e5e7eb);
  overflow: hidden;
}
.enrich-progress-fill {
  height: 100%;
  background: var(--brand, #2563eb);
  transition: width 0.3s ease;
}
@media (max-width: 780px) {
  .enrich-kpi-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
