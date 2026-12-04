<script setup lang="ts">
import { computed, ref } from 'vue';
import { api, ApiError } from '@/api/client';
import type {
  ArchiveIntakeAnalysis, ArchiveIntakeGroup, ArchiveIntakeGroupInput, ArchiveIntakeItem,
  ArchiveIntakeOcrStatus, ArchiveIntakeReceipt, ArchiveIntakeSession, MaterialCategory,
} from '@/api/types';
import Icon from '@/components/Icon.vue';
import { MATERIAL_CATEGORIES, STRUCTURED_FACT_SCHEMAS, categoryLabel, formatBytes } from '@/utils/format';

const emit = defineEmits<{ committed: [] }>();
type EditableGroup = ArchiveIntakeGroup & { deactivate_material_ids: string[] };
const files = ref<File[]>([]);
const instruction = ref('');
const session = ref<ArchiveIntakeSession | null>(null);
const analysis = ref<ArchiveIntakeAnalysis | null>(null);
const groups = ref<EditableGroup[]>([]);
const receipt = ref<ArchiveIntakeReceipt | null>(null);
const busy = ref<'preflight' | 'analyze' | 'commit' | null>(null);
const dragging = ref(false);
const error = ref('');
const humanVerified = ref(false);
const ocrLabels: Record<ArchiveIntakeOcrStatus, string> = {
  native: '原生文字', cached: '复用 OCR', pending: '待识别', simulated: '离线模拟',
  recognized: '已识别', failed: '识别失败，待手填',
};
const includedCount = computed(() => groups.value.reduce((count, group) =>
  count + group.items.filter(item => item.include).length, 0));

function pickFiles(picked: FileList | null) {
  if (busy.value || !picked?.length) return;
  const next = Array.from(picked);
  if (next.some(file => !/\.(pdf|png|jpe?g|zip)$/i.test(file.name))) {
    error.value = '请选择 PDF、PNG、JPG 或 ZIP 文件。';
    return;
  }
  files.value = next;
  error.value = '';
}

function onFileInput(event: Event) {
  const input = event.target as HTMLInputElement;
  pickFiles(input.files);
}

function onDrop(event: DragEvent) {
  dragging.value = false;
  pickFiles(event.dataTransfer?.files ?? null);
}

function reset() {
  files.value = [];
  instruction.value = '';
  session.value = null;
  analysis.value = null;
  groups.value = [];
  receipt.value = null;
  humanVerified.value = false;
  error.value = '';
}

async function preflight() {
  if (busy.value || !files.value.length) return;
  busy.value = 'preflight';
  error.value = '';
  try {
    session.value = await api.createArchiveIntake(files.value, instruction.value.trim());
  } catch (err) {
    error.value = err instanceof ApiError ? err.message : '无法盘点资料，请重试。';
  } finally {
    busy.value = null;
  }
}

async function analyze(confirmOcr: boolean) {
  if (busy.value || !session.value || (session.value.requires_ocr_confirmation && !confirmOcr)) return;
  busy.value = 'analyze';
  error.value = '';
  try {
    const draft = await api.analyzeArchiveIntake(session.value.session_id, {
      confirm_ocr: confirmOcr, instruction: instruction.value.trim() || null,
    });
    groups.value = draft.groups.map(group => ({ ...group, deactivate_material_ids: [] }));
    analysis.value = draft;
  } catch (err) {
    error.value = err instanceof ApiError ? err.message : '无法生成入库草案，请重试。';
  } finally {
    busy.value = null;
  }
}

function targetValue(category: MaterialCategory, key: string | null) {
  return key === null ? '' : `${category}:${key}`;
}

function updateTarget(group: EditableGroup, value: string) {
  const target = analysis.value?.existing_groups.find(entry => targetValue(entry.category, entry.group_key) === value);
  group.target_group_key = target?.group_key ?? null;
  group.deactivate_material_ids = [];
  if (target) {
    group.category = target.category;
    group.group_title = target.group_title;
  }
}

function changeGroupAction(group: EditableGroup) {
  updateTarget(group, '');
}

function suggestedDeactivations(group: EditableGroup) {
  const original = analysis.value?.groups.find(entry => entry.draft_group_id === group.draft_group_id);
  return group.action === 'append_existing' && group.target_group_key &&
    group.category === original?.category && group.target_group_key === original.target_group_key
    ? group.suggested_deactivate_material_ids : [];
}

function factFields(category: MaterialCategory, item: ArchiveIntakeItem) {
  const labels = analysis.value?.fact_labels ?? {};
  const fields = new Map(STRUCTURED_FACT_SCHEMAS[category]
    .filter(field => field.key !== 'page_role' && field.key in labels).map(field => [field.key, field]));
  for (const [key, value] of Object.entries(item.structured_facts)) {
    if (key === 'page_role' || !(key in labels) || fields.has(key)) continue;
    const kind = typeof value === 'number' ? 'number' : typeof value === 'boolean' ? 'boolean' : 'text';
    fields.set(key, { key, label: labels[key], kind });
  }
  return [...fields.values()];
}

function factText(item: ArchiveIntakeItem, key: string): string {
  const value = item.structured_facts[key];
  return Array.isArray(value) ? value.join('、') : String(value ?? '');
}

function updateFact(item: ArchiveIntakeItem, key: string, kind: string, event: Event) {
  const value = (event.target as HTMLInputElement | HTMLSelectElement).value;
  if (!value.trim()) {
    item.structured_facts[key] = null;
  } else if (kind === 'boolean') {
    item.structured_facts[key] = value === 'true';
  } else if (kind === 'number') {
    item.structured_facts[key] = Number(value);
  } else if (Array.isArray(item.structured_facts[key])) {
    item.structured_facts[key] = value.split(/[、，,]/).map(entry => entry.trim()).filter(Boolean);
  } else {
    item.structured_facts[key] = value.trim();
  }
}

function commitGroups(): ArchiveIntakeGroupInput[] {
  return groups.value.filter(group => group.items.some(item => item.include)).map(group => ({
    draft_group_id: group.draft_group_id,
    action: group.action,
    target_group_key: group.action === 'append_existing' ? group.target_group_key : null,
    group_title: group.group_title.trim(),
    category: group.category,
    deactivate_material_ids: group.deactivate_material_ids,
    items: group.items.map(item => ({
      page_id: item.page_id,
      include: item.include,
      name: item.include ? item.name.trim() : item.name.trim() || item.filename.slice(0, 200),
      page_role: item.page_role,
      structured_facts: Object.fromEntries(Object.entries(item.structured_facts)
        .filter(([key]) => key !== 'page_role' && key in (analysis.value?.fact_labels ?? {}))),
      valid_from: item.valid_from || null,
      valid_through: item.valid_through || null,
    })),
  }));
}

async function commit() {
  if (!session.value || !includedCount.value || busy.value || receipt.value) return;
  const reviewed = commitGroups();
  if (reviewed.some(group => group.action === 'append_existing' && !group.target_group_key)) {
    error.value = '请选择要归入的已有套包。';
    return;
  }
  if (reviewed.some(group => !group.group_title)) {
    error.value = '请填写套包名称。';
    return;
  }
  if (reviewed.some(group => group.items.some(item => item.include && !item.name))) {
    error.value = '请填写收录页的资料名称。';
    return;
  }
  if (reviewed.some(group => group.items.some(item => item.include && item.valid_from &&
    item.valid_through && item.valid_from > item.valid_through))) {
    error.value = '生效日期不能晚于有效期至。';
    return;
  }
  busy.value = 'commit';
  error.value = '';
  try {
    receipt.value = await api.commitArchiveIntake(session.value.session_id, {
      groups: reviewed, mark_human_verified: humanVerified.value,
    });
    emit('committed');
  } catch (err) {
    error.value = err instanceof ApiError ? err.message : '写入档案库失败，请重试。';
  } finally {
    busy.value = null;
  }
}
</script>

<template>
  <div class="stack-md">
    <div v-if="receipt" class="banner banner-success" role="status" data-testid="archive-intake-receipt">
      已写入档案库。新增 {{ receipt.created_count }} 份，复用 {{ receipt.reused_count }} 份，停用 {{ receipt.deactivated_count }} 份。
      <button type="button" class="btn btn-secondary btn-sm" @click="reset">继续录入</button>
    </div>

    <form v-else-if="!session" class="stack-md" @submit.prevent="preflight">
      <div
        class="dropzone intake-dropzone" :class="{ dragging }"
        @dragover.prevent="dragging = true" @dragleave="dragging = false" @drop.prevent="onDrop"
      >
        <label class="field intake-file-field">
          <span class="field-label"><Icon name="upload" :size="16" /> 选择或拖入成套资料</span>
          <input
            type="file" class="input" aria-label="成套资料文件" accept=".pdf,.png,.jpg,.jpeg,.zip"
            multiple :disabled="!!busy" @change="onFileInput"
          />
          <span class="field-hint">支持多个 PDF、图片或 ZIP，可保留 ZIP 内的分组目录。</span>
        </label>
      </div>
      <ul v-if="files.length" class="intake-file-list">
        <li v-for="(file, index) in files" :key="index">{{ file.name }} <span class="field-hint">{{ formatBytes(file.size) }}</span></li>
      </ul>
      <label class="field">
        <span class="field-label">录入备注（选填）</span>
        <textarea v-model="instruction" class="textarea" maxlength="500" :disabled="!!busy" placeholder="例如：按人员姓名分组，社保证明请保留月份" />
      </label>
      <div><button type="submit" class="btn btn-primary" :disabled="!files.length || !!busy">
        {{ busy === 'preflight' ? '正在盘点资料…' : '拆包并检查扫描页' }}
      </button></div>
    </form>

    <div v-else-if="!analysis" class="stack-md">
      <div class="intake-stats" data-testid="archive-intake-stats">
        <span>文件 <strong>{{ session.total_files }}</strong></span>
        <span>页数 <strong>{{ session.total_pages }}</strong></span>
        <span>原生文字 <strong>{{ session.native_pages }}</strong></span>
        <span>已有转录 <strong>{{ session.cached_ocr_pages }}</strong></span>
        <span>待识别 <strong>{{ session.pending_ocr_pages }}</strong></span>
      </div>
      <div v-if="session.requires_ocr_confirmation" class="banner banner-warning" role="status" data-testid="archive-ocr-quote">
        {{ session.message || `发现 ${session.pending_ocr_pages} 页扫描页，预计 OCR 费用约 ¥${session.estimated_ocr_cny}，点确认开始识别` }}
      </div>
      <details v-if="session.pages.length">
        <summary>查看原件页</summary>
        <ul class="intake-file-list">
          <li v-for="page in session.pages" :key="page.page_id">
            <a :href="page.preview_url" target="_blank" rel="noopener">{{ page.relative_path || page.filename }} · 第 {{ page.physical_page }} 页</a>
            <span class="field-hint">{{ ocrLabels[page.ocr_status] }}</span>
          </li>
        </ul>
      </details>
      <div class="intake-actions">
        <button type="button" class="btn btn-secondary" :disabled="!!busy" @click="reset">重新选择资料</button>
        <button type="button" class="btn btn-primary" :disabled="!!busy" @click="analyze(session.requires_ocr_confirmation)">
          {{ busy === 'analyze' ? '正在生成入库草案…' : session.requires_ocr_confirmation ? '确认开始识别' : '生成入库草案' }}
        </button>
      </div>
    </div>

    <form v-else class="stack-md" @submit.prevent="commit">
      <div>
        <h3 class="card-title">核对入库草案</h3>
        <p class="field-hint">请对照原件核对候选字段。已复用 {{ analysis.ocr_summary.ocr_cache_hits }} 页转录，{{ analysis.ocr_summary.ocr_failed_pages }} 页识别失败。</p>
      </div>
      <fieldset v-for="group in groups" :key="group.draft_group_id" class="intake-group stack-md" :disabled="!!busy" data-testid="archive-intake-group">
        <legend>{{ group.group_title }}</legend>
        <div class="grid-2">
          <label class="field">
            <span class="field-label">入库方式</span>
            <select v-model="group.action" class="select" @change="changeGroupAction(group)">
              <option value="create_new">新建套包</option>
              <option value="append_existing">归入已有套包</option>
            </select>
          </label>
          <label v-if="group.action === 'append_existing'" class="field">
            <span class="field-label">已有套包</span>
            <select class="select" :value="targetValue(group.category, group.target_group_key)" @change="updateTarget(group, ($event.target as HTMLSelectElement).value)">
              <option value="">请选择</option>
              <option v-for="target in analysis.existing_groups" :key="targetValue(target.category, target.group_key)" :value="targetValue(target.category, target.group_key)">
                {{ target.group_title }} · {{ categoryLabel(target.category) }}
              </option>
            </select>
          </label>
          <template v-else>
            <label class="field"><span class="field-label">套包分类</span>
              <select v-model="group.category" class="select">
                <option v-for="category in MATERIAL_CATEGORIES" :key="category.value" :value="category.value">{{ category.label }}</option>
              </select>
            </label>
            <label class="field"><span class="field-label">套包名称</span><input v-model="group.group_title" class="input" maxlength="200" /></label>
          </template>
        </div>
        <ul v-if="group.warnings.length" class="banner banner-warning intake-warnings">
          <li v-for="(warning, index) in group.warnings" :key="index">{{ warning }}</li>
        </ul>
        <fieldset v-if="suggestedDeactivations(group).length" class="intake-deactivation stack-sm">
          <legend>选择要停用的旧社保证明</legend>
          <label v-for="candidate in suggestedDeactivations(group)" :key="candidate.material_id">
            <input v-model="group.deactivate_material_ids" type="checkbox" :value="candidate.material_id" /> {{ candidate.name }}
          </label>
        </fieldset>
        <article v-for="item in group.items" :key="item.page_id" class="intake-page" data-testid="archive-intake-item">
          <a :href="item.preview_url" target="_blank" rel="noopener" class="intake-preview" :title="`打开原件 ${item.filename}`">
            <img :src="item.preview_url" :alt="`${item.filename} 原件预览`" loading="lazy" />
          </a>
          <div class="stack-sm intake-page-fields">
            <div class="intake-actions">
              <label><input v-model="item.include" type="checkbox" /> 收录本页</label>
              <span class="field-hint">{{ item.filename }}</span>
              <span :class="['badge', item.ocr_status === 'failed' ? 'badge-warning' : 'badge-muted']" :title="item.ocr_error_code || undefined">{{ ocrLabels[item.ocr_status] }}</span>
            </div>
            <fieldset v-if="item.include" class="intake-item-fields grid-2">
              <label class="field"><span class="field-label">资料名称</span><input v-model="item.name" class="input" maxlength="200" required /></label>
              <label class="field"><span class="field-label">页面角色</span>
                <select v-model="item.page_role" class="select">
                  <option value="">待核对</option>
                  <option v-if="item.page_role && !analysis.page_roles.includes(item.page_role)" :value="item.page_role">{{ item.page_role }}</option>
                  <option v-for="role in analysis.page_roles" :key="role" :value="role">{{ role }}</option>
                </select>
              </label>
              <label class="field"><span class="field-label">生效日期</span><input v-model="item.valid_from" type="date" class="input" /></label>
              <label class="field"><span class="field-label">有效期至</span><input v-model="item.valid_through" type="date" class="input" /></label>
              <label v-for="field in factFields(group.category, item)" :key="field.key" class="field">
                <span class="field-label">{{ field.label }}</span>
                <select v-if="field.kind === 'boolean'" class="select" :value="factText(item, field.key)" @change="updateFact(item, field.key, field.kind, $event)">
                  <option value="">待核对</option><option value="true">有</option><option value="false">无</option>
                </select>
                <input v-else :type="field.kind" :step="field.kind === 'number' ? 'any' : undefined" class="input"
                  :value="factText(item, field.key)" @change="updateFact(item, field.key, field.kind, $event)" />
              </label>
            </fieldset>
          </div>
        </article>
      </fieldset>
      <div class="intake-actions">
        <label><input v-model="humanVerified" type="checkbox" :disabled="!!busy" /> 我已对照原件核验所填事实</label>
        <span class="field-hint">选中 {{ includedCount }} 页</span>
      </div>
      <div class="intake-actions">
        <button type="button" class="btn btn-secondary" :disabled="!!busy" @click="reset">重新选择资料</button>
        <button type="submit" class="btn btn-primary" :disabled="!includedCount || !!busy">
          {{ busy === 'commit' ? '正在写入档案库…' : '确认写入档案库' }}
        </button>
      </div>
    </form>

    <div v-if="error" class="banner banner-danger" role="alert">{{ error }}</div>
  </div>
</template>

<style scoped>
.intake-dropzone { padding: 14px 18px; }
.intake-file-field { max-width: 34rem; text-align: left; }
.intake-file-field .field-label, .intake-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.intake-file-list { margin: 6px 0 0; padding-left: 1.3rem; overflow-wrap: anywhere; }
.intake-file-list li + li { margin-top: 4px; }
.intake-file-list .field-hint { margin-left: 6px; }
.intake-stats { display: flex; flex-wrap: wrap; gap: 8px 22px; padding: 10px 14px; background: var(--bg-subtle); border-radius: var(--radius-md); }
.intake-stats strong { color: var(--ink-primary); }
.intake-group, .intake-deactivation { min-width: 0; border: 1px solid var(--border-hairline); border-radius: var(--radius-md); padding: 12px 14px; }
.intake-group legend { padding: 0 6px; font-weight: 650; }
.intake-warnings { margin: 0; padding-left: 2rem; display: block; }
.intake-page { display: grid; grid-template-columns: minmax(5rem, 7rem) minmax(0, 1fr); gap: 14px; border-top: 1px solid var(--border-hairline); padding-top: 12px; }
.intake-preview { display: block; background: var(--bg-subtle); border: 1px solid var(--border-hairline); align-self: start; }
.intake-preview img { display: block; width: 100%; max-height: 150px; object-fit: contain; }
.intake-page-fields { min-width: 0; overflow-wrap: anywhere; }
.intake-item-fields { min-width: 0; border: 0; padding: 0; }
@media (max-width: 600px) { .intake-page { grid-template-columns: 1fr; } .intake-preview { width: 7rem; } }
</style>
