<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue';
import { Collapse, CollapsePanel, DatePicker, Input } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type { ArchiveSearchMatch, MaterialDetail, MaterialStatus } from '@/api/types';
import Icon from '@/components/Icon.vue';
import CompanyMaterialEditor from '@/components/CompanyMaterialEditor.vue';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import { INGEST_STATUS_META, MATERIAL_STATUS_META, PERSONNEL_FACT_KEYS, categoryLabel, formatStructuredFactPills, formatTime, shortHash } from '@/utils/format';
import { materialDisplayFacts } from '@/utils/materialFields';
import { companySourceUrl, imageFormat, materialPreview, type MaterialPreview } from '@/utils/materialPreview';

const props = withDefaults(defineProps<{ materialId?: string | null; group?: ArchiveSearchMatch | null; editable?: boolean; active?: boolean }>(), { active: true });
const emit = defineEmits<{ close: []; select: [materialId: string]; preview: [target: MaterialPreview]; updated: [] }>();
const { isSuperadmin } = useAuth();
const toast = useToast();
const detail = ref<MaterialDetail | null>(null);
const statusUpdating = ref(false);
const detailFacts = computed(() => detail.value ? formatStructuredFactPills(materialDisplayFacts(detail.value)) : []);
const groupPersonnelFacts = computed(() => {
  const facts = props.group?.facts ?? {};
  return formatStructuredFactPills(Object.fromEntries(PERSONNEL_FACT_KEYS.map((key) => [key, facts[key]])));
});
const groupOtherFacts = computed(() => Object.fromEntries(
  Object.entries(props.group?.facts ?? {}).filter(([key]) => !PERSONNEL_FACT_KEYS.some((field) => field === key)),
));
const loading = ref(false);
const error = ref('');
const showPdf = ref(false);
const closeButton = ref<HTMLButtonElement | null>(null);
const modalBodyRef = ref<HTMLElement | null>(null);
const showRenewBox = ref(false);
const renewFile = ref<File | null>(null);
const renewFileInputRef = ref<HTMLInputElement | null>(null);
const renewValidThrough = ref('');
const renewNote = ref('');
const renewing = ref(false);
const techCollapseKeys = ref<string[]>([]);
const ingestPendingLocal = ref(false);
const ingestElapsedSec = ref(0);
const showRawCandidatesJson = ref(false);
let sequence = 0;
let ingestPollTimer: ReturnType<typeof setInterval> | undefined;
let ingestElapsedTimer: ReturnType<typeof setInterval> | undefined;
let trackedActiveIngest = false;

const isIngestActive = computed(
  () =>
    ingestPendingLocal.value ||
    detail.value?.ingest_status === 'queued' ||
    detail.value?.ingest_status === 'running',
);

const parsedCandidateFields = computed(() =>
  (detail.value?.candidate_fields || [])
    .map((item) => ({
      label: String(item.label ?? '').trim(),
      value: String(item.value ?? '').trim(),
      origin: String(item.origin ?? '').trim(),
    }))
    .filter((item) => item.label || item.value),
);

function stopIngestPolling() {
  if (ingestPollTimer !== undefined) {
    clearInterval(ingestPollTimer);
    ingestPollTimer = undefined;
  }
  if (ingestElapsedTimer !== undefined) {
    clearInterval(ingestElapsedTimer);
    ingestElapsedTimer = undefined;
  }
}

async function pollIngestStatus() {
  const id = props.materialId;
  if (!id) {
    stopIngestPolling();
    return;
  }
  const attempt = sequence;
  try {
    const next = await api.getMaterial(id);
    if (attempt !== sequence || props.materialId !== id) return;
    detail.value = next;
    const st = next.ingest_status;
    if (st === 'queued' || st === 'running') {
      ingestPendingLocal.value = false;
      trackedActiveIngest = true;
      return;
    }
    ingestPendingLocal.value = false;
    stopIngestPolling();
    if (trackedActiveIngest) {
      trackedActiveIngest = false;
      emit('updated');
      if (st === 'succeeded') {
        const cnt = (next.candidate_fields || []).length;
        toast.success(
          '文字识别已完成',
          cnt > 0 ? `已提取 ${cnt} 项候选信息，已在下方展开供核对` : '原件文字已读取完成',
        );
        if (cnt > 0 && !techCollapseKeys.value.includes('candidates')) {
          techCollapseKeys.value = [...techCollapseKeys.value, 'candidates'];
        }
      } else if (st === 'failed') {
        toast.error(
          '文字识别失败',
          next.ingest_error_code ? `错误码：${next.ingest_error_code}` : '请检查原件清晰度或稍后重试',
        );
      }
    }
  } catch {
    // Keep polling on transient network hiccups while modal stays open
  }
}

function startIngestPolling(resetTimer = false) {
  if (resetTimer) ingestElapsedSec.value = 0;
  if (ingestElapsedTimer === undefined) {
    ingestElapsedTimer = setInterval(() => {
      ingestElapsedSec.value += 1;
    }, 1000);
  }
  if (ingestPollTimer === undefined) {
    ingestPollTimer = setInterval(() => {
      void pollIngestStatus();
    }, 1500);
  }
}

function handleIngestStarted() {
  ingestPendingLocal.value = true;
  trackedActiveIngest = true;
  startIngestPolling(true);
  void pollIngestStatus();
  nextTick(() => {
    modalBodyRef.value?.scrollTo({ top: 0, behavior: 'smooth' });
  });
}

function handleBackdropOrEscClose() {
  if (isIngestActive.value) {
    toast.info('正在识别文字，暂不可误触关闭', '请稍候查看进度，或点击进度条右侧「转后台继续」');
    return;
  }
  emit('close');
}

function handleContinueInBackground() {
  stopIngestPolling();
  ingestPendingLocal.value = false;
  trackedActiveIngest = false;
  toast.info('已转入后台识别', '识别任务仍在后台运行，稍后重新打开详情即可查看结果');
  emit('close');
}

onBeforeUnmount(stopIngestPolling);

function toggleRenewBox() {
  showRenewBox.value = !showRenewBox.value;
  if (showRenewBox.value && detail.value) {
    renewFile.value = null;
    renewValidThrough.value = detail.value.valid_through || '';
    renewNote.value = '';
  }
}

function onRenewFileChange(event: Event) {
  const input = event.target as HTMLInputElement;
  renewFile.value = input.files?.[0] || null;
  input.value = '';
}

async function handleRenewVersion() {
  const target = detail.value;
  if (!target || !renewFile.value || renewing.value) return;
  renewing.value = true;
  try {
    const nextMeta: Record<string, unknown> = {
      name: target.name,
      category: target.category,
      status: 'active',
      tags: target.tags,
      structured_facts: target.structured_facts || {},
      source_note: renewNote.value.trim() || '证照到期换新原件（自动升版并保留旧版溯源）',
    };
    if (target.group_key) nextMeta.group_key = target.group_key;
    if (target.group_title) nextMeta.group_title = target.group_title;
    if (target.valid_from) nextMeta.valid_from = target.valid_from;
    if (renewValidThrough.value.trim()) nextMeta.valid_through = renewValidThrough.value.trim();
    if (target.selection) nextMeta.selection = target.selection;
    const updated = await api.uploadMaterialVersion(target.material_id, renewFile.value, nextMeta);
    toast.success(`已换新为 v${updated.version}`, '旧版原件仍完整保留供历史标书溯源');
    showRenewBox.value = false;
    renewFile.value = null;
    refresh();
  } catch (err) {
    toast.error('换新证上传失败', err instanceof ApiError ? err.message : '请检查文件格式后重试。');
  } finally {
    renewing.value = false;
  }
}

async function load() {
  const id = props.materialId;
  const attempt = ++sequence;
  stopIngestPolling();
  ingestPendingLocal.value = false;
  trackedActiveIngest = false;
  ingestElapsedSec.value = 0;
  showRawCandidatesJson.value = false;
  detail.value = null;
  error.value = '';
  showPdf.value = false;
  showRenewBox.value = false;
  renewFile.value = null;
  loading.value = !!id;
  if (!id) return;
  try {
    const next = await api.getMaterial(id);
    if (attempt === sequence) {
      detail.value = next;
      if (next.ingest_status === 'queued' || next.ingest_status === 'running') {
        trackedActiveIngest = true;
        startIngestPolling(true);
      }
    }
  } catch (err) {
    if (attempt === sequence) error.value = err instanceof ApiError ? err.message : '获取资料详情失败。';
  } finally {
    if (attempt === sequence) loading.value = false;
  }
}

function previewGroupFile(item: ArchiveSearchMatch['materials'][number]) {
  const sourceUrl = companySourceUrl(item.file_url);
  if (sourceUrl) emit('preview', { name: item.name, format: item.format, materialId: item.material_id, sourceUrl, description: item.page_role });
}

function refresh() {
  emit('updated');
  void load();
}

async function quickUpdateStatus(nextStatus: MaterialStatus) {
  const target = detail.value;
  if (!target || !isSuperadmin.value || statusUpdating.value) return;
  statusUpdating.value = true;
  try {
    await api.patchMaterial(target.material_id, {
      expected_version: target.version,
      status: nextStatus,
    });
    toast.success(
      nextStatus === 'active'
        ? target.status === 'pending_review'
          ? '已核对通过并启用'
          : '已启用资料'
        : nextStatus === 'inactive'
          ? '已停用资料'
          : '已标记为待核对',
    );
    refresh();
  } catch (err) {
    toast.error('更新状态失败', err instanceof ApiError ? err.message : '请稍后重试。');
  } finally {
    statusUpdating.value = false;
  }
}

watch(() => props.materialId, load, { immediate: true });
watch(() => props.active, async visible => {
  if (visible) { await nextTick(); closeButton.value?.focus(); }
}, { immediate: true });
</script>

<template>
  <Teleport to="body">
    <div v-show="active" class="modal-backdrop" @click.self="handleBackdropOrEscClose" @keydown.esc.stop="handleBackdropOrEscClose">
      <section class="modal-panel wide" role="dialog" aria-modal="true" aria-label="资料详情" data-testid="company-material-detail">
        <header class="modal-header material-head">
          <div>
            <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
              <h3 class="card-title">{{ detail ? `${detail.name}（v${detail.version}）` : materialId ? '资料详情' : group?.title }}</h3>
              <span v-if="detail" class="badge" :class="`badge-${MATERIAL_STATUS_META[detail.status].tone}`">
                {{ MATERIAL_STATUS_META[detail.status].label }}
              </span>
              <span
                v-if="isIngestActive"
                class="badge badge-brand"
                role="status"
              >
                <span class="spinner" style="width: 11px; height: 11px; border-width: 1.5px" />
                <span>{{ detail?.ingest_status === 'running' ? '正在识别文字' : '排队识别中' }}</span>
              </span>
              <span
                v-else-if="detail?.ingest_status && INGEST_STATUS_META[detail.ingest_status]"
                class="badge"
                :class="`badge-${INGEST_STATUS_META[detail.ingest_status].tone}`"
              >
                {{ INGEST_STATUS_META[detail.ingest_status].label }}
              </span>
            </div>
            <div v-if="group && !materialId" class="field-hint">{{ categoryLabel(group.category) }} · 共 {{ group.materials.length }} 份原件</div>
          </div>
          <div class="material-actions">
            <button
              v-if="detail && editable && isSuperadmin"
              type="button"
              class="btn btn-primary btn-sm"
              :disabled="isIngestActive"
              title="直接上传新版原件并更新有效期，覆盖为新版本（旧版保留可追溯），避免重复上传两套"
              @click="toggleRenewBox"
            >
              <Icon name="upload" :size="13" />
              <span>{{ showRenewBox ? '收起换新' : '换新证/升新版' }}</span>
            </button>
            <button
              v-if="detail && editable && isSuperadmin && detail.status === 'inactive'"
              type="button"
              class="btn btn-primary btn-sm"
              :disabled="statusUpdating || isIngestActive"
              @click="quickUpdateStatus('active')"
            >
              重新启用
            </button>
            <button
              v-if="detail && editable && isSuperadmin && detail.status === 'active'"
              type="button"
              class="btn btn-ghost btn-sm"
              :disabled="statusUpdating || isIngestActive"
              @click="quickUpdateStatus('inactive')"
            >
              停用
            </button>
            <a v-if="detail" class="btn btn-secondary btn-sm" :href="materialPreview(detail).downloadUrl"><Icon name="download" :size="14" /> 下载原件</a>
            <button
              ref="closeButton"
              type="button"
              class="btn btn-ghost btn-sm"
              :disabled="isIngestActive"
              :title="isIngestActive ? '正在识别文字，如需先离开请点击下方「转后台继续」' : '关闭'"
              aria-label="关闭"
              @click="emit('close')"
            >
              <Icon name="x" :size="16" />
            </button>
          </div>
        </header>
        <div ref="modalBodyRef" class="modal-body stack-md">
          <div v-if="loading" class="empty-state" role="status"><span class="spinner" /> 正在加载资料详情…</div>
          <div v-else-if="error" class="banner banner-danger" role="alert">{{ error }}</div>
          <template v-else-if="detail">
            <!-- Live Ingest Progress Banner (blocks accidental dismiss & auto-polls until done) -->
            <div v-if="isIngestActive" class="ingest-progress-card" role="status" aria-live="polite" data-testid="material-ingest-progress">
              <div class="ingest-progress-top">
                <div style="display: flex; align-items: center; gap: 10px; min-width: 0">
                  <span class="spinner" style="color: var(--brand)" />
                  <div style="min-width: 0">
                    <div style="font-weight: 600; font-size: 13.5px; color: var(--brand-ink)">
                      {{ detail.ingest_status === 'running' ? '正在识别原件文字与关键字段…' : '文字识别已入队，正在等待后台 Worker 接单…' }}
                    </div>
                    <div class="subtle" style="font-size: 12px; margin-top: 2px">
                      已耗时 {{ ingestElapsedSec }} 秒 · 自动刷新进度中（识别期间已防误触关闭，完成后自动展示提取结果）
                    </div>
                  </div>
                </div>
                <button
                  type="button"
                  class="btn btn-secondary btn-sm"
                  style="flex-shrink: 0"
                  @click="handleContinueInBackground"
                >
                  转后台继续
                </button>
              </div>
              <div class="ingest-progress-bar">
                <div class="ingest-progress-indeterminate" />
              </div>
            </div>

            <div
              v-else-if="detail.ingest_status === 'failed'"
              class="banner banner-danger"
              role="alert"
            >
              <Icon name="alert" :size="16" />
              <div>
                <strong>最近一次文字识别失败</strong>
                <span v-if="detail.ingest_error_code" class="mono">（{{ detail.ingest_error_code }}）</span>
                <span>，可点击下方「重新识别文字」再次尝试。</span>
              </div>
            </div>

            <div
              v-else-if="detail.ingest_status === 'succeeded'"
              class="banner banner-success"
              style="align-items: center; justify-content: space-between; flex-wrap: wrap"
            >
              <div style="display: flex; align-items: center; gap: 8px">
                <Icon name="check" :size="16" />
                <span>
                  <strong>本版本已完成文字识别</strong>
                  <template v-if="parsedCandidateFields.length"> · 共提取 {{ parsedCandidateFields.length }} 项候选字段（仅供参考，请核对原件）</template>
                </span>
              </div>
              <button
                v-if="parsedCandidateFields.length && !techCollapseKeys.includes('candidates')"
                type="button"
                class="btn btn-ghost btn-sm"
                @click="techCollapseKeys = [...techCollapseKeys, 'candidates']"
              >
                展开查看候选字段 →
              </button>
            </div>
            <div
              v-if="showRenewBox && detail && editable && isSuperadmin"
              class="card"
              style="padding: 12px 14px; border: 1px solid var(--brand-500, #c85a32); background: var(--bg-subtle)"
            >
              <div style="font-weight: 600; font-size: 13px; margin-bottom: 6px">
                一步换新证 / 上传替换原件（升级为 v{{ detail.version + 1 }}，自动保留 v{{ detail.version }} 历史版本）
              </div>
              <div class="grid-2" style="align-items: end; gap: 10px">
                <div class="field" style="margin: 0">
                  <label class="field-label">选择新版原件（PDF / PNG / JPG）*</label>
                  <input
                    ref="renewFileInputRef"
                    type="file"
                    accept=".pdf,.docx,.xlsx,.png,.jpg,.jpeg"
                    style="display: none"
                    @change="onRenewFileChange"
                  />
                  <div
                    class="file-picker-trigger"
                    role="button"
                    tabindex="0"
                    @click="renewFileInputRef?.click()"
                    @keydown.enter.prevent="renewFileInputRef?.click()"
                  >
                    <div style="display: flex; align-items: center; gap: 7px; min-width: 0">
                      <Icon name="upload" :size="14" />
                      <span v-if="renewFile" class="file-picker-name">{{ renewFile.name }}</span>
                      <span v-else>选择新版原件…</span>
                    </div>
                    <span class="subtle" style="font-size: 12px; flex-shrink: 0">{{ renewFile ? '更换' : '浏览' }}</span>
                  </div>
                </div>
                <div class="field" style="margin: 0">
                  <label class="field-label">新有效期至（证照选填）</label>
                  <DatePicker
                    :value="renewValidThrough || undefined"
                    value-format="YYYY-MM-DD"
                    placeholder="选择新有效期"
                    style="width: 100%"
                    @update:value="(v) => (renewValidThrough = typeof v === 'string' ? v : '')"
                  />
                </div>
              </div>
              <div style="display: flex; align-items: center; gap: 8px; margin-top: 8px; flex-wrap: wrap">
                <Input
                  v-model:value="renewNote"
                  style="flex: 1; min-width: 180px"
                  placeholder="换证说明（选填，例如：2026年年审换发新证）"
                />
                <button
                  type="button"
                  class="btn btn-primary btn-sm"
                  :disabled="!renewFile || renewing"
                  @click="handleRenewVersion"
                >
                  <span v-if="renewing" class="spinner" />
                  <span>{{ renewing ? '上传中…' : `确认升版为 v${detail.version + 1}` }}</span>
                </button>
              </div>
            </div>
            <div
              v-if="editable && isSuperadmin && detail.status === 'pending_review'"
              class="banner banner-warning material-review-bar"
            >
              <div style="display: flex; align-items: center; gap: 8px; flex: 1; min-width: 220px">
                <Icon name="shield" :size="16" />
                <span><strong>当前待核对：</strong>核对下方原件无误后可直接启用；如需补填证号、效期或社保标记，可在下方编辑保存。</span>
              </div>
              <div class="material-actions">
                <button
                  type="button"
                  class="btn btn-primary btn-sm"
                  :disabled="statusUpdating"
                  @click="quickUpdateStatus('active')"
                >
                  {{ statusUpdating ? '处理中…' : '核对通过并启用' }}
                </button>
                <button
                  type="button"
                  class="btn btn-secondary btn-sm"
                  :disabled="statusUpdating"
                  @click="quickUpdateStatus('inactive')"
                >
                  暂不启用
                </button>
              </div>
            </div>
            <div v-else class="banner banner-warning"><Icon name="shield" :size="16" /> 录入信息与文字识别结果仅供参考，正式使用前请核对原件。</div>
            <button v-if="imageFormat(detail.format)" type="button" class="preview-stage material-zoom" aria-label="放大原件" @click="emit('preview', materialPreview(detail))">
              <img :src="materialPreview(detail).sourceUrl" :alt="detail.name" />
            </button>
            <div v-else-if="detail.format === 'pdf'" class="stack-sm">
              <div class="material-actions">
                <button type="button" class="btn btn-secondary btn-sm" @click="showPdf = !showPdf">{{ showPdf ? '收起 PDF 预览' : '展开 PDF 在线预览' }}</button>
                <a class="btn btn-ghost btn-sm" :href="materialPreview(detail).sourceUrl" target="_blank" rel="noopener">新窗口打开 PDF</a>
              </div>
              <div v-if="showPdf" class="preview-stage"><iframe :src="materialPreview(detail).sourceUrl" :title="detail.name" /></div>
            </div>
            <div v-if="detailFacts.length" class="material-actions">
              <span v-for="fact in detailFacts" :key="fact.key" class="badge badge-muted">{{ fact.text }}</span>
            </div>
            <div :class="{ 'ingest-locked-area': isIngestActive }">
              <CompanyMaterialEditor
                v-if="editable && isSuperadmin"
                :material="detail"
                :ingest-busy="isIngestActive"
                @updated="refresh"
                @ingest-started="handleIngestStarted"
              />
            </div>
            <Collapse
              v-if="isSuperadmin && ((detail.source_provenance && Object.keys(detail.source_provenance).length) || detail.candidate_fields?.length)"
              v-model:activeKey="techCollapseKeys"
              class="w1-collapse"
            >
              <CollapsePanel
                v-if="detail.candidate_fields?.length"
                key="candidates"
                :header="`系统识别候选信息（${parsedCandidateFields.length} 项）`"
              >
                <div class="stack-sm">
                  <div v-if="parsedCandidateFields.length && !showRawCandidatesJson" class="candidate-grid">
                    <div v-for="(cf, idx) in parsedCandidateFields" :key="idx" class="candidate-row">
                      <span class="candidate-label">{{ cf.label || '字段' }}</span>
                      <span class="candidate-val">{{ cf.value }}</span>
                    </div>
                  </div>
                  <pre v-else class="code-block" style="margin: 0">{{ JSON.stringify(detail.candidate_fields, null, 2) }}</pre>
                  <div style="display: flex; justify-content: flex-end">
                    <button type="button" class="btn btn-ghost btn-sm" @click="showRawCandidatesJson = !showRawCandidatesJson">
                      {{ showRawCandidatesJson ? '切换列表视图' : '查看原始 JSON' }}
                    </button>
                  </div>
                </div>
              </CollapsePanel>
              <CollapsePanel
                v-if="detail.source_provenance && Object.keys(detail.source_provenance).length"
                key="provenance"
                header="文件来源记录"
              >
                <pre class="code-block" style="margin: 0">{{ JSON.stringify(detail.source_provenance, null, 2) }}</pre>
              </CollapsePanel>
            </Collapse>
            <section class="card">
              <header class="card-header"><h4 class="card-title">历史版本记录（共 {{ detail.versions.length }} 版）</h4></header>
              <div class="table-wrap"><table class="table">
                <thead><tr><th>版本</th><th>状态</th><th>成套资料</th><th>文件名</th><th v-if="isSuperadmin">校验码</th><th>时间</th></tr></thead>
                <tbody><tr v-for="version in detail.versions" :key="version.version">
                  <td class="mono">v{{ version.version }}</td><td><span class="badge" :class="`badge-${MATERIAL_STATUS_META[version.status].tone}`">{{ MATERIAL_STATUS_META[version.status].label }}</span></td>
                  <td>{{ version.group_title || version.group_key || '—' }}</td><td>{{ version.filename }}</td><td v-if="isSuperadmin" class="mono">{{ shortHash(version.sha256, 12) }}</td><td class="mono">{{ formatTime(version.created_at) }}</td>
                </tr></tbody>
              </table></div>
            </section>
          </template>
          <template v-else-if="group">
            <div class="material-actions">
              <span v-for="fact in groupPersonnelFacts" :key="fact.key" class="badge badge-muted">{{ fact.text }}</span>
              <span v-for="(value, key) in groupOtherFacts" :key="key" class="badge badge-muted">{{ key === 'amount' ? '合同金额（万元）' : ({ owner: '业主', sign_year: '签订年份', service_scope: '服务范围', person_name: '人员姓名', certificate: '证书名称' }[key] || key) }} {{ Array.isArray(value) ? value.join('、') : value }}</span>
            </div>
            <article v-for="item in group.materials" :key="item.material_id" class="material-entry">
              <div><strong>{{ item.name }}</strong><div v-if="item.page_role" class="field-hint">{{ item.page_role }}</div></div>
              <div class="material-actions">
                <button type="button" class="btn btn-secondary btn-sm" @click="emit('select', item.material_id)">查看详情</button>
                <button type="button" class="btn btn-secondary btn-sm" @click="previewGroupFile(item)">放大原件</button>
              </div>
            </article>
          </template>
        </div>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.material-head, .material-actions, .material-entry { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.material-review-bar { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px; }
.material-entry { justify-content: space-between; padding: 10px 12px; background: var(--bg-subtle); border: 1px solid var(--border-hairline); border-radius: var(--radius-md); }
.material-zoom {
  border: 1px solid var(--border-hairline);
  width: 100%;
  flex-shrink: 0;
  min-height: 220px;
  max-height: 360px;
  overflow: hidden;
  padding: 12px;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: zoom-in;
  appearance: none;
}
.material-zoom img {
  display: block;
  width: auto;
  height: auto;
  max-height: 330px;
  max-width: 100%;
  object-fit: contain;
}
.preview-stage iframe { min-height: 350px; width: 100%; }
.material-details { padding: 12px 16px; }
.material-details summary { cursor: pointer; font-weight: 600; }
.material-details pre { max-height: 240px; overflow: auto; }

.ingest-progress-card {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px 16px;
  border-radius: var(--radius-md);
  border: 1px solid var(--brand-border);
  background: var(--brand-soft);
}

.ingest-progress-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.ingest-progress-bar {
  position: relative;
  height: 5px;
  border-radius: 999px;
  background: rgba(194, 83, 45, 0.16);
  overflow: hidden;
}

.ingest-progress-indeterminate {
  position: absolute;
  inset: 0 auto 0 0;
  width: 38%;
  border-radius: 999px;
  background: var(--brand);
  animation: ingest-slide 1.35s ease-in-out infinite;
}

@keyframes ingest-slide {
  0% { transform: translateX(-110%); }
  100% { transform: translateX(300%); }
}

.ingest-locked-area {
  opacity: 0.62;
  pointer-events: none;
  user-select: none;
  transition: opacity 0.18s ease;
}

.candidate-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: 8px;
}

.candidate-row {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-hairline);
  background: var(--bg-surface);
}

.candidate-label {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--ink-muted);
}

.candidate-val {
  font-size: 13px;
  color: var(--ink-primary);
  word-break: break-all;
}
</style>
