<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { api, ApiError } from '@/api/client';
import type { ArchiveSearchMatch, MaterialDetail } from '@/api/types';
import Icon from '@/components/Icon.vue';
import CompanyMaterialEditor from '@/components/CompanyMaterialEditor.vue';
import { useAuth } from '@/stores/auth';
import { MATERIAL_STATUS_META, PERSONNEL_FACT_KEYS, categoryLabel, formatStructuredFactPills, formatTime, shortHash } from '@/utils/format';
import { materialDisplayFacts } from '@/utils/materialFields';
import { companySourceUrl, imageFormat, materialPreview, type MaterialPreview } from '@/utils/materialPreview';

const props = withDefaults(defineProps<{ materialId?: string | null; group?: ArchiveSearchMatch | null; editable?: boolean; active?: boolean }>(), { active: true });
const emit = defineEmits<{ close: []; select: [materialId: string]; preview: [target: MaterialPreview]; updated: [] }>();
const { isSuperadmin } = useAuth();
const detail = ref<MaterialDetail | null>(null);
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
let sequence = 0;

async function load() {
  const id = props.materialId;
  const attempt = ++sequence;
  detail.value = null;
  error.value = '';
  showPdf.value = false;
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
          <div><h3 class="card-title">{{ detail ? `${detail.name}（v${detail.version}）` : materialId ? '资料详情' : group?.title }}</h3>
            <div v-if="group && !materialId" class="field-hint">{{ categoryLabel(group.category) }} · 共 {{ group.materials.length }} 份原件</div>
          </div>
          <div class="material-actions">
            <a v-if="detail" class="btn btn-secondary btn-sm" :href="materialPreview(detail).downloadUrl"><Icon name="download" :size="14" /> 下载原件</a>
            <button ref="closeButton" type="button" class="btn btn-ghost btn-sm" aria-label="关闭" @click="emit('close')"><Icon name="x" :size="16" /></button>
          </div>
        </header>
        <div class="modal-body stack-md">
          <div v-if="loading" class="empty-state" role="status"><span class="spinner" /> 正在加载资料详情…</div>
          <div v-else-if="error" class="banner banner-danger" role="alert">{{ error }}</div>
          <template v-else-if="detail">
            <div class="banner banner-warning"><Icon name="shield" :size="16" /> 录入信息与文字识别结果仅供参考，正式使用前请核对原件。</div>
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
.material-entry { justify-content: space-between; padding: 10px 12px; background: var(--bg-subtle); border: 1px solid var(--border-hairline); border-radius: var(--radius-md); }
.material-zoom { border: 1px solid var(--border-hairline); width: 100%; cursor: zoom-in; }
.material-zoom img { max-height: 330px; max-width: 100%; object-fit: contain; }
.preview-stage iframe { min-height: 350px; width: 100%; }
.material-details { padding: 12px 16px; }
.material-details summary { cursor: pointer; font-weight: 600; }
.material-details pre { max-height: 240px; overflow: auto; }
</style>
