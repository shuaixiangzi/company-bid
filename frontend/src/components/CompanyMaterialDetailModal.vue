<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { DatePicker } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type { ArchiveSearchMatch, MaterialDetail, MaterialStatus } from '@/api/types';
import Icon from '@/components/Icon.vue';
import CompanyMaterialEditor from '@/components/CompanyMaterialEditor.vue';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import { MATERIAL_STATUS_META, PERSONNEL_FACT_KEYS, categoryLabel, formatStructuredFactPills, formatTime, shortHash } from '@/utils/format';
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
const showRenewBox = ref(false);
const renewFile = ref<File | null>(null);
const renewValidThrough = ref('');
const renewNote = ref('');
const renewing = ref(false);
let sequence = 0;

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
  detail.value = null;
  error.value = '';
  showPdf.value = false;
  showRenewBox.value = false;
  renewFile.value = null;
  loading.value = !!id;
  if (!id) return;
  try {
    const next = await api.getMaterial(id);
    if (attempt === sequence) detail.value = next;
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
    <div v-show="active" class="modal-backdrop" @click.self="emit('close')" @keydown.esc.stop="emit('close')">
      <section class="modal-panel wide" role="dialog" aria-modal="true" aria-label="资料详情" data-testid="company-material-detail">
        <header class="modal-header material-head">
          <div>
            <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
              <h3 class="card-title">{{ detail ? `${detail.name}（v${detail.version}）` : materialId ? '资料详情' : group?.title }}</h3>
              <span v-if="detail" class="badge" :class="`badge-${MATERIAL_STATUS_META[detail.status].tone}`">
                {{ MATERIAL_STATUS_META[detail.status].label }}
              </span>
            </div>
            <div v-if="group && !materialId" class="field-hint">{{ categoryLabel(group.category) }} · 共 {{ group.materials.length }} 份原件</div>
          </div>
          <div class="material-actions">
            <button
              v-if="detail && editable && isSuperadmin"
              type="button"
              class="btn btn-primary btn-sm"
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
              :disabled="statusUpdating"
              @click="quickUpdateStatus('active')"
            >
              重新启用
            </button>
            <button
              v-if="detail && editable && isSuperadmin && detail.status === 'active'"
              type="button"
              class="btn btn-ghost btn-sm"
              :disabled="statusUpdating"
              @click="quickUpdateStatus('inactive')"
            >
              停用
            </button>
            <a v-if="detail" class="btn btn-secondary btn-sm" :href="materialPreview(detail).downloadUrl"><Icon name="download" :size="14" /> 下载原件</a>
            <button ref="closeButton" type="button" class="btn btn-ghost btn-sm" aria-label="关闭" @click="emit('close')"><Icon name="x" :size="16" /></button>
          </div>
        </header>
        <div class="modal-body stack-md">
          <div v-if="loading" class="empty-state" role="status"><span class="spinner" /> 正在加载资料详情…</div>
          <div v-else-if="error" class="banner banner-danger" role="alert">{{ error }}</div>
          <template v-else-if="detail">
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
                  <input type="file" accept=".pdf,.docx,.xlsx,.png,.jpg,.jpeg" @change="onRenewFileChange" />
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
                <input
                  v-model="renewNote"
                  class="input"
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
            <CompanyMaterialEditor v-if="editable && isSuperadmin" :material="detail" @updated="refresh" />
            <details v-if="isSuperadmin && detail.source_provenance && Object.keys(detail.source_provenance).length" class="card material-details">
              <summary>文件来源记录</summary><pre class="code-block">{{ JSON.stringify(detail.source_provenance, null, 2) }}</pre>
            </details>
            <details v-if="isSuperadmin && detail.candidate_fields?.length" class="card material-details">
              <summary>系统识别候选信息</summary><pre class="code-block">{{ JSON.stringify(detail.candidate_fields, null, 2) }}</pre>
            </details>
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
</style>
