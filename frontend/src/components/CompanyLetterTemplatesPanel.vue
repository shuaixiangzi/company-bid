<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue';
import { Input, InputNumber, Select, SelectOption, Switch, Textarea } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type {
  LetterPlaceholderItem,
  LetterTemplateExtractResponse,
  LetterTemplateItem,
} from '@/api/types';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import Icon from '@/components/Icon.vue';

const { isSuperadmin } = useAuth();
const toast = useToast();

const loading = ref(true);
const loadError = ref('');
const precedenceRule = ref('');
const categories = ref<string[]>([
  '保密与廉洁',
  '人员与在建',
  '劳务与工资',
  '信誉与合规',
  '财务与资质',
  '质量与服务',
  '通用声明',
]);
const placeholders = ref<LetterPlaceholderItem[]>([
  { token: '{{采购人名称}}', label: '采购人全称' },
  { token: '{{项目名称}}', label: '项目名称' },
  { token: '{{项目编号}}', label: '项目编号' },
  { token: '{{响应人名称}}', label: '我公司全称' },
  { token: '{{法定代表人}}', label: '法定代表人' },
  { token: '{{项目经理姓名}}', label: '项目经理' },
  { token: '{{证书编号}}', label: '注册/资格证号' },
  { token: '{{质保期}}', label: '质保期限' },
]);
const items = ref<LetterTemplateItem[]>([]);
const categoryFilter = ref<string>('全部');
const expandedIds = ref<Record<string, boolean>>({});
const togglingId = ref<string | null>(null);
const downloadingId = ref<string | null>(null);
const resetting = ref(false);

// Split-pane Studio Modal
const studioOpen = ref(false);
const editingId = ref<string | null>(null);
const saving = ref(false);
const studioDownloading = ref(false);
const formError = ref('');
const bodyTextareaRef = ref<{ resizableTextArea?: { textArea?: HTMLTextAreaElement }; $el?: HTMLElement } | null>(null);

// Word (.docx) snippet AI import modal
const importModalOpen = ref(false);
const importTargetMode = ref<'create' | 'fill_current'>('create');
const importFile = ref<File | null>(null);
const importHint = ref('');
const importDragging = ref(false);
const importing = ref(false);
const importError = ref('');
const importFileInput = ref<HTMLInputElement | null>(null);
const aiExtractedMeta = ref<{
  sourceFilename: string;
  summary: string;
  stats: LetterTemplateExtractResponse['document_stats'];
} | null>(null);

const DEFAULT_SIGNOFF = [
  '响应人（盖章）：{{响应人名称}}',
  '法定代表人或其委托代理人（签字）：',
  '____年__月__日',
];

const form = reactive({
  title: '',
  category: '通用声明',
  bid_types_text: '通用',
  sort_order: 100,
  enabled: true,
  trigger_hint: '',
  when_to_skip: '若本次招标文件已给出本承诺书/声明的固定格式或官方原段，必须无条件沿用招标原式，跳过本模板。',
  salutation: '致：{{采购人名称}}',
  body_text: '',
  signoff_text: DEFAULT_SIGNOFF.join('\n'),
  adapt_notes: '',
});

const enabledCount = computed(() => items.value.filter((i) => i.enabled).length);

const filteredItems = computed(() => {
  if (categoryFilter.value === '全部') return items.value;
  return items.value.filter((i) => i.category === categoryFilter.value);
});

const categoryTabs = computed(() => {
  const seen = new Set<string>(['全部']);
  for (const c of categories.value) seen.add(c);
  for (const item of items.value) seen.add(item.category);
  return Array.from(seen);
});

function fillSamplePreview(text: string): string {
  const map: Record<string, string> = {
    '{{采购人名称}}': '某某采购单位（示例）',
    '{{项目名称}}': '某某管道防腐及阴极保护技术服务项目（示例）',
    '{{项目编号}}': 'DEMO-2026-001',
    '{{响应人名称}}': '青岛雅合科技发展有限公司',
    '{{法定代表人}}': '王红军',
    '{{项目经理姓名}}': '王力志',
    '{{证书编号}}': '鲁2372022202270996',
    '{{质保期}}': '1年',
  };
  let out = text || '';
  for (const [k, v] of Object.entries(map)) {
    out = out.split(k).join(v);
  }
  return out;
}

const previewParagraphs = computed(() =>
  (form.body_text || '')
    .split(/\r?\n/)
    .map((ln) => fillSamplePreview(ln.trim()))
    .filter(Boolean),
);

const previewSignoffLines = computed(() =>
  (form.signoff_text || '')
    .split(/\r?\n/)
    .map((ln) => fillSamplePreview(ln.trim()))
    .filter(Boolean),
);

async function loadTemplates() {
  loading.value = true;
  loadError.value = '';
  try {
    const res = await api.listLetterTemplates(false);
    precedenceRule.value = res.precedence_rule;
    if (res.categories?.length) categories.value = res.categories;
    if (res.placeholders?.length) placeholders.value = res.placeholders;
    items.value = res.items || [];
  } catch (err) {
    loadError.value = err instanceof ApiError ? err.message : '加载常用函件模板失败。';
  } finally {
    loading.value = false;
  }
}

onMounted(loadTemplates);

function toggleExpand(id: string) {
  expandedIds.value[id] = !expandedIds.value[id];
}

function resetFormToNew() {
  editingId.value = null;
  formError.value = '';
  aiExtractedMeta.value = null;
  form.title = '';
  form.category = '通用声明';
  form.bid_types_text = '通用';
  form.sort_order = 100;
  form.enabled = true;
  form.trigger_hint = '';
  form.when_to_skip = '若本次招标文件已给出本承诺书/声明的固定格式或官方原段，必须无条件沿用招标原式，跳过本模板。';
  form.salutation = '致：{{采购人名称}}';
  form.body_text = '';
  form.signoff_text = DEFAULT_SIGNOFF.join('\n');
  form.adapt_notes = '';
}

function openCreateStudio() {
  resetFormToNew();
  studioOpen.value = true;
}

function openEditStudio(item: LetterTemplateItem) {
  editingId.value = item.template_id;
  formError.value = '';
  aiExtractedMeta.value = null;
  form.title = item.title;
  form.category = item.category || '通用声明';
  form.bid_types_text = (item.bid_types || ['通用']).join('、');
  form.sort_order = item.sort_order ?? 100;
  form.enabled = item.enabled;
  form.trigger_hint = item.trigger_hint || '';
  form.when_to_skip = item.when_to_skip || '';
  form.salutation = item.salutation || '';
  form.body_text = item.body_text || '';
  form.signoff_text = (item.signoff_lines || DEFAULT_SIGNOFF).join('\n');
  form.adapt_notes = item.adapt_notes || '';
  studioOpen.value = true;
}

function insertPlaceholder(token: string) {
  const inst = bodyTextareaRef.value;
  const el =
    inst?.resizableTextArea?.textArea ||
    (inst?.$el?.tagName === 'TEXTAREA' ? (inst.$el as HTMLTextAreaElement) : inst?.$el?.querySelector?.('textarea')) ||
    null;
  if (!el) {
    form.body_text += token;
    return;
  }
  const start = el.selectionStart ?? form.body_text.length;
  const end = el.selectionEnd ?? start;
  form.body_text = form.body_text.slice(0, start) + token + form.body_text.slice(end);
  requestAnimationFrame(() => {
    el.focus();
    const pos = start + token.length;
    el.setSelectionRange(pos, pos);
  });
}

function parseBidTypes(raw: string): string[] {
  const parts = raw
    .split(/[、,，/;\s]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  return parts.length ? Array.from(new Set(parts)).slice(0, 8) : ['通用'];
}

function parseSignoffLines(raw: string): string[] {
  const lines = raw
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean);
  return lines.length ? lines.slice(0, 8) : [...DEFAULT_SIGNOFF];
}

async function saveStudio() {
  formError.value = '';
  if (!form.title.trim()) {
    formError.value = '请填写模板名称。';
    return;
  }
  if (!form.trigger_hint.trim()) {
    formError.value = '请填写“什么时候选用”的一句话提示。';
    return;
  }
  if (form.body_text.trim().length < 10) {
    formError.value = '请填写正式函件正文（至少 10 个字）。';
    return;
  }
  saving.value = true;
  try {
    const payload = {
      title: form.title.trim(),
      category: form.category.trim() || '通用声明',
      bid_types: parseBidTypes(form.bid_types_text),
      enabled: form.enabled,
      sort_order: Number(form.sort_order) || 100,
      trigger_hint: form.trigger_hint.trim(),
      when_to_skip: form.when_to_skip.trim(),
      salutation: form.salutation.trim(),
      body_text: form.body_text.trim(),
      signoff_lines: parseSignoffLines(form.signoff_text),
      adapt_notes: form.adapt_notes.trim(),
    };
    if (editingId.value) {
      await api.updateLetterTemplate(editingId.value, payload);
      toast.success('已更新函件模板，将在下次写标时生效。');
    } else {
      await api.createLetterTemplate(payload);
      toast.success('已新增函件模板，将在下次写标时生效。');
    }
    studioOpen.value = false;
    await loadTemplates();
  } catch (err) {
    formError.value = err instanceof ApiError ? err.message : '保存失败，请检查输入内容。';
  } finally {
    saving.value = false;
  }
}

async function toggleEnabled(item: LetterTemplateItem, nextVal: boolean) {
  if (!isSuperadmin.value) return;
  togglingId.value = item.template_id;
  try {
    const updated = await api.updateLetterTemplate(item.template_id, { enabled: nextVal });
    const idx = items.value.findIndex((i) => i.template_id === item.template_id);
    if (idx >= 0) items.value[idx] = updated;
    toast.success(nextVal ? `已启用「${item.title}」` : `已停用「${item.title}」`);
  } catch (err) {
    toast.error(err instanceof ApiError ? err.message : '切换状态失败。');
  } finally {
    togglingId.value = null;
  }
}

async function removeTemplate(item: LetterTemplateItem) {
  if (item.is_builtin) return;
  if (!window.confirm(`确定删除自定义模板「${item.title}」吗？`)) return;
  try {
    await api.deleteLetterTemplate(item.template_id);
    toast.success(`已删除「${item.title}」`);
    await loadTemplates();
  } catch (err) {
    toast.error(err instanceof ApiError ? err.message : '删除失败。');
  }
}

async function resetDefaults() {
  if (!window.confirm('将把全部内置常用函件模板恢复为默认版本（自定义模板不受影响），确定继续吗？')) return;
  resetting.value = true;
  try {
    const res = await api.resetLetterTemplates();
    items.value = res.items || [];
    toast.success('已恢复内置常用函件模板默认版本。');
  } catch (err) {
    toast.error(err instanceof ApiError ? err.message : '恢复默认失败。');
  } finally {
    resetting.value = false;
  }
}

function triggerBlobDownload(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function downloadItemSample(item: LetterTemplateItem) {
  downloadingId.value = item.template_id;
  try {
    const { blob, filename } = await api.downloadLetterTemplateSampleDocx({
      title: item.title,
      salutation: item.salutation,
      body_text: item.body_text,
      signoff_lines: item.signoff_lines,
    });
    triggerBlobDownload(blob, filename);
  } catch (err) {
    toast.error(err instanceof ApiError ? err.message : '下载 Word 样稿失败。');
  } finally {
    downloadingId.value = null;
  }
}

async function downloadStudioSample() {
  studioDownloading.value = true;
  try {
    const { blob, filename } = await api.downloadLetterTemplateSampleDocx({
      title: form.title.trim() || '承诺书样稿',
      salutation: form.salutation.trim(),
      body_text: form.body_text.trim(),
      signoff_lines: parseSignoffLines(form.signoff_text),
    });
    triggerBlobDownload(blob, filename);
  } catch (err) {
    toast.error(err instanceof ApiError ? err.message : '下载 Word 样稿失败。');
  } finally {
    studioDownloading.value = false;
  }
}

// Word (.docx) AI extraction handlers
function openImportModal(mode: 'create' | 'fill_current') {
  importTargetMode.value = mode;
  importFile.value = null;
  importHint.value = '';
  importError.value = '';
  importModalOpen.value = true;
}

function onPickImportFile(e: Event) {
  const input = e.target as HTMLInputElement;
  const f = input.files?.[0] || null;
  if (f) assignImportFile(f);
  input.value = '';
}

function onDropImportFile(e: DragEvent) {
  importDragging.value = false;
  const f = e.dataTransfer?.files?.[0] || null;
  if (f) assignImportFile(f);
}

function assignImportFile(f: File) {
  importError.value = '';
  if (!f.name.toLowerCase().endsWith('.docx')) {
    importError.value = '请上传 .docx 格式的 Word 片段（若为旧版 .doc 请先另存为 .docx）。';
    return;
  }
  importFile.value = f;
}

async function runWordExtract() {
  if (!importFile.value) {
    importError.value = '请先选择一个 .docx 文件。';
    return;
  }
  importing.value = true;
  importError.value = '';
  try {
    const res = await api.extractLetterTemplateFromDocx(importFile.value, importHint.value);
    if (importTargetMode.value === 'create') {
      resetFormToNew();
    }
    const d = res.draft;
    form.title = d.title || '';
    form.category = d.category || '通用声明';
    form.bid_types_text = (d.bid_types || ['通用']).join('、');
    form.trigger_hint = d.trigger_hint || '';
    form.when_to_skip = d.when_to_skip || form.when_to_skip;
    form.salutation = d.salutation || '';
    form.body_text = d.body_text || '';
    form.signoff_text = (d.signoff_lines || DEFAULT_SIGNOFF).join('\n');
    form.adapt_notes = d.adapt_notes || '';
    aiExtractedMeta.value = {
      sourceFilename: res.source_filename,
      summary: res.extraction_summary,
      stats: res.document_stats,
    };
    importModalOpen.value = false;
    studioOpen.value = true;
    toast.success(`AI 已从《${res.source_filename}》提炼出标准模板，请核对右侧样稿后保存。`);
  } catch (err) {
    importError.value = err instanceof ApiError ? err.message : 'Word 解析失败，请检查文件或模型服务。';
  } finally {
    importing.value = false;
  }
}
</script>

<template>
  <section class="lt-panel">
    <!-- Top header + actions -->
    <div class="lt-header">
      <div>
        <h3 class="lt-title">常用函件与承诺书模板库</h3>
        <p class="lt-subtitle">
          维护高频“格式自拟”承诺书与声明的公司标准底稿（当前启用 {{ enabledCount }} / {{ items.length }} 份）。写标 AI 仅在招标未给格式时按需选用并核补本次招标特有条款。
        </p>
      </div>
      <div v-if="isSuperadmin" class="lt-actions">
        <button type="button" class="btn btn-primary" @click="openImportModal('create')">
          <Icon name="sparkles" :size="15" />
          上传 Word 片段自动生成
        </button>
        <button type="button" class="btn btn-secondary" @click="openCreateStudio">
          <Icon name="plus" :size="15" />
          手动新建模板
        </button>
        <button type="button" class="btn btn-ghost" :disabled="resetting" @click="resetDefaults">
          {{ resetting ? '恢复中…' : '恢复内置默认' }}
        </button>
      </div>
    </div>

    <!-- Precedence iron rule callout -->
    <div class="lt-rule-banner">
      <div class="lt-rule-title">优先级铁律：本次招标文件指定格式 &gt; 公司常用函件模板（仅限“格式自拟”）</div>
      <p class="lt-rule-body">{{ precedenceRule || '凡本次招标文件已给出原格式的承诺书或声明，必须无条件沿用招标原式，严禁用公司模板覆盖；仅在招标注明“格式自拟”或未提供格式时按需选用本库底稿并逐条核补本次招标条款。' }}</p>
    </div>

    <!-- Category filter pills -->
    <div class="lt-filters">
      <button
        v-for="cat in categoryTabs"
        :key="cat"
        type="button"
        class="lt-pill"
        :class="{ active: categoryFilter === cat }"
        @click="categoryFilter = cat"
      >
        {{ cat }}
      </button>
    </div>

    <!-- Loading / Error -->
    <div v-if="loading" class="lt-state">正在加载常用函件模板…</div>
    <div v-else-if="loadError" class="lt-state error">{{ loadError }}</div>
    <div v-else-if="!filteredItems.length" class="lt-state">当前分类下暂无模板。</div>

    <!-- Template Cards -->
    <div v-else class="lt-list">
      <article
        v-for="item in filteredItems"
        :key="item.template_id"
        class="lt-card"
        :class="{ disabled: !item.enabled }"
      >
        <div class="lt-card-top">
          <div class="lt-card-meta">
            <span class="lt-card-title">{{ item.title }}</span>
            <span class="lt-tag scope">{{ item.category }}</span>
            <span v-for="bt in item.bid_types" :key="bt" class="lt-tag bid">{{ bt }}</span>
            <span class="lt-tag origin">{{ item.is_builtin ? '内置' : '自定义' }}</span>
          </div>
          <div class="lt-card-ops">
            <Switch
              v-if="isSuperadmin"
              :checked="item.enabled"
              :loading="togglingId === item.template_id"
              size="small"
              @change="(v: any) => toggleEnabled(item, Boolean(v))"
            />
            <button
              type="button"
              class="lt-link-btn"
              :disabled="downloadingId === item.template_id"
              @click="downloadItemSample(item)"
            >
              {{ downloadingId === item.template_id ? '生成中…' : '下载样稿' }}
            </button>
            <button type="button" class="lt-link-btn" @click="toggleExpand(item.template_id)">
              {{ expandedIds[item.template_id] ? '收起正文' : '查看正文' }}
            </button>
            <button v-if="isSuperadmin" type="button" class="lt-link-btn primary" @click="openEditStudio(item)">
              编辑
            </button>
            <button
              v-if="isSuperadmin && !item.is_builtin"
              type="button"
              class="lt-link-btn danger"
              @click="removeTemplate(item)"
            >
              删除
            </button>
          </div>
        </div>

        <p class="lt-trigger"><strong>适用场景：</strong>{{ item.trigger_hint }}</p>
        <div class="lt-skip">
          <span class="lt-skip-badge">招标优先·退让条件</span>
          <span>{{ item.when_to_skip }}</span>
        </div>

        <div v-if="expandedIds[item.template_id]" class="lt-expanded">
          <div class="lt-letter-box">
            <div class="lt-letter-heading">{{ item.title }}</div>
            <div v-if="item.salutation" class="lt-letter-sal">{{ item.salutation }}</div>
            <p
              v-for="(line, idx) in item.body_text.split(/\r?\n/).filter((x) => x.trim())"
              :key="idx"
              class="lt-letter-para"
            >
              {{ line }}
            </p>
            <div class="lt-letter-signoff">
              <div v-for="(s, sIdx) in item.signoff_lines" :key="sIdx">{{ s }}</div>
            </div>
          </div>
          <div v-if="item.adapt_notes" class="lt-adapt-note">
            <strong>AI 核补提示：</strong>{{ item.adapt_notes }}
          </div>
        </div>
      </article>
    </div>

    <!-- Split-Pane Studio Modal -->
    <div v-if="studioOpen" class="lt-backdrop" @click.self="studioOpen = false">
      <div class="lt-modal studio" role="dialog" aria-modal="true" aria-label="编辑常用函件模板">
        <div class="lt-modal-header">
          <div>
            <h4>{{ editingId ? '编辑常用函件模板' : '新增常用函件模板' }}</h4>
            <p class="lt-modal-sub">左侧维护正文与占位变量，右侧实时预览标准宋体公文版式；保存后即供写标 AI 在“格式自拟”时选用。</p>
          </div>
          <button type="button" class="lt-close" @click="studioOpen = false">✕</button>
        </div>

        <div class="lt-studio-grid">
          <!-- Left Form -->
          <div class="lt-studio-left">
            <div v-if="aiExtractedMeta" class="lt-ai-banner">
              <div class="lt-ai-banner-head">
                <span>AI 已从《{{ aiExtractedMeta.sourceFilename }}》自动提取标准底稿</span>
                <button type="button" class="lt-link-btn primary" @click="openImportModal('fill_current')">
                  换个 Word 重新提取
                </button>
              </div>
              <p>{{ aiExtractedMeta.summary }}</p>
            </div>

            <div v-if="formError" class="lt-form-error">{{ formError }}</div>

            <div class="lt-row-2">
              <div class="lt-field">
                <span>模板名称 *</span>
                <Input v-model:value="form.title" placeholder="如：保密承诺书" />
              </div>
              <div class="lt-field">
                <span>所属分类</span>
                <Select v-model:value="form.category" style="width: 100%">
                  <SelectOption v-for="c in categories" :key="c" :value="c">{{ c }}</SelectOption>
                </Select>
              </div>
            </div>

            <div class="lt-row-2">
              <div class="lt-field">
                <span>适用标类（顿号分隔）</span>
                <Input v-model:value="form.bid_types_text" placeholder="通用 / 工程施工、服务类" />
              </div>
              <div class="lt-field">
                <span>排序权重（越小越靠前）</span>
                <InputNumber v-model:value="form.sort_order" :min="0" :max="9999" :precision="0" style="width: 100%" />
              </div>
            </div>

            <div class="lt-field">
              <span>什么时候选用（一句话概括）*</span>
              <Input v-model:value="form.trigger_hint" placeholder="如：招标要求提交保密承诺书且未提供固定格式时选用。" />
            </div>

            <div class="lt-field">
              <span>与招标文件冲突时的退让条件</span>
              <Textarea v-model:value="form.when_to_skip" :rows="2" />
            </div>

            <div class="lt-field">
              <span>抬头称呼</span>
              <Input v-model:value="form.salutation" placeholder="致：{{采购人名称}}" />
            </div>

            <div class="lt-field">
              <div class="lt-field-label-row">
                <span>函件正文（每行一段）*</span>
                <span class="lt-hint-mini">点击下方标签插入标准变量</span>
              </div>
              <div class="lt-placeholder-chips">
                <button
                  v-for="ph in placeholders"
                  :key="ph.token"
                  type="button"
                  class="lt-chip"
                  :title="ph.label"
                  @click="insertPlaceholder(ph.token)"
                >
                  + {{ ph.label }}
                </button>
              </div>
              <Textarea
                ref="bodyTextareaRef"
                v-model:value="form.body_text"
                :rows="9"
                placeholder="输入正式严谨的承诺条文，项目可变项用 {{采购人名称}}、{{项目名称}}、{{项目编号}} 占位。"
              />
            </div>

            <div class="lt-field">
              <span>落款签章行（每行一行，导出自动右移对齐）</span>
              <Textarea v-model:value="form.signoff_text" :rows="3" />
            </div>

            <div class="lt-field">
              <span>AI 核补要点（提醒 AI 选用后需对照招标原文补齐哪些特有要件）</span>
              <Textarea
                v-model:value="form.adapt_notes"
                :rows="2"
                placeholder="如：核对本次招标原文要求的核查起止日期、指定查询网站与特殊失信条款，不得漏项。"
              />
            </div>
          </div>

          <!-- Right Live A4 Preview -->
          <div class="lt-studio-right">
            <div class="lt-preview-bar">
              <div>
                <div class="lt-preview-title">实时 Word 排版效果预览</div>
                <div class="lt-preview-sub">左侧修改实时联动（宋体·小四·1.5倍行距·首行缩进2字符）</div>
              </div>
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                :disabled="studioDownloading"
                @click="downloadStudioSample"
              >
                {{ studioDownloading ? '生成中…' : '下载真实 Word 样稿 (.docx)' }}
              </button>
            </div>

            <div class="lt-paper">
              <div class="lt-paper-title">{{ form.title.trim() || '承诺书样稿' }}</div>
              <div v-if="form.salutation.trim()" class="lt-paper-sal">
                {{ fillSamplePreview(form.salutation.trim()) }}
              </div>
              <p v-for="(para, idx) in previewParagraphs" :key="idx" class="lt-paper-p">
                {{ para }}
              </p>
              <div v-if="!previewParagraphs.length" class="lt-paper-empty">
                请在左侧输入正式函件正文，此处实时显示 A4 宋体效果…
              </div>
              <div class="lt-paper-signoff">
                <div v-for="(s, idx) in previewSignoffLines" :key="idx">{{ s }}</div>
              </div>
            </div>
          </div>
        </div>

        <div class="lt-modal-footer">
          <button type="button" class="btn btn-ghost" @click="studioOpen = false">取消</button>
          <button type="button" class="btn btn-primary" :disabled="saving" @click="saveStudio">
            {{ saving ? '保存中…' : '保存并立即生效' }}
          </button>
        </div>
      </div>
    </div>

    <!-- Word Snippet AI Import Modal -->
    <div v-if="importModalOpen" class="lt-backdrop" @click.self="importModalOpen = false">
      <div class="lt-modal import" role="dialog" aria-modal="true" aria-label="上传 Word 片段自动生成模板">
        <div class="lt-modal-header">
          <div>
            <h4>上传 Word 片段，AI 自动提炼标准函件模板</h4>
            <p class="lt-modal-sub">从历史标书里复制粘贴 1~3 页承诺书或声明另存为 `.docx` 上传，系统自动剥离具体项目名并替换成标准变量，你只需核对保存。</p>
          </div>
          <button type="button" class="lt-close" @click="importModalOpen = false">✕</button>
        </div>

        <div class="lt-import-body">
          <div v-if="importError" class="lt-form-error">{{ importError }}</div>

          <div
            class="lt-dropzone"
            :class="{ dragging: importDragging, ready: Boolean(importFile) }"
            @click="importFileInput?.click()"
            @dragover.prevent="importDragging = true"
            @dragleave.prevent="importDragging = false"
            @drop.prevent="onDropImportFile"
          >
            <input
              ref="importFileInput"
              type="file"
              accept=".docx"
              style="display: none"
              @change="onPickImportFile"
            />
            <div v-if="importFile" class="lt-drop-chosen">
              <strong>{{ importFile.name }}</strong>
              <span>{{ (importFile.size / 1024).toFixed(1) }} KB · 点击或拖入其他 .docx 文件可替换</span>
            </div>
            <div v-else class="lt-drop-empty">
              <strong>点击选择或拖入 .docx 函件片段</strong>
              <span>支持从历史标书截取的保密承诺书、无在建承诺书、不拖欠工资承诺书等</span>
            </div>
          </div>

          <div class="lt-field">
            <span>补充关注点（可选）</span>
            <Input
              v-model:value="importHint"
              placeholder="如：只提取其中的《不拖欠农民工工资承诺书》，保留第1至第3条"
            />
          </div>
        </div>

        <div class="lt-modal-footer">
          <button type="button" class="btn btn-ghost" @click="importModalOpen = false">取消</button>
          <button
            type="button"
            class="btn btn-primary"
            :disabled="importing || !importFile"
            @click="runWordExtract"
          >
            {{ importing ? 'AI 识别提取中…' : '开始 AI 提取并自动填表' }}
          </button>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.lt-panel {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.lt-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
}

.lt-title {
  margin: 0;
  font-size: 18px;
  font-weight: 700;
  color: #2b211a;
}

.lt-subtitle {
  margin: 4px 0 0;
  font-size: 13px;
  color: #705c4f;
}

.lt-actions {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.lt-rule-banner {
  background: #fdf6ec;
  border: 1px solid #f0d7b5;
  border-radius: 12px;
  padding: 12px 16px;
}

.lt-rule-title {
  font-size: 13px;
  font-weight: 700;
  color: #9a4a1c;
}

.lt-rule-body {
  margin: 4px 0 0;
  font-size: 12.5px;
  line-height: 1.6;
  color: #6b4d38;
}

.lt-filters {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.lt-pill {
  padding: 5px 12px;
  border-radius: 999px;
  border: 1px solid #e5d8cc;
  background: #fff;
  color: #5d4a3d;
  font-size: 12.5px;
  cursor: pointer;
  transition: all 0.15s;
}

.lt-pill.active {
  background: #c85328;
  border-color: #c85328;
  color: #fff;
  font-weight: 600;
}

.lt-state {
  padding: 28px;
  text-align: center;
  color: #7c685a;
  background: #fff;
  border-radius: 12px;
  border: 1px solid #ece3da;
}

.lt-state.error {
  color: #b91c1c;
  background: #fef2f2;
  border-color: #fecaca;
}

.lt-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.lt-card {
  background: #fff;
  border: 1px solid #eadfd5;
  border-radius: 12px;
  padding: 14px 18px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.lt-card.disabled {
  opacity: 0.62;
  background: #faf8f6;
}

.lt-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.lt-card-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.lt-card-title {
  font-size: 15px;
  font-weight: 700;
  color: #2b211a;
}

.lt-tag {
  font-size: 11.5px;
  padding: 2px 8px;
  border-radius: 6px;
}

.lt-tag.scope {
  background: #e6f4ee;
  color: #186a4c;
  font-weight: 600;
}

.lt-tag.bid {
  background: #f5efe9;
  color: #6b5344;
}

.lt-tag.origin {
  background: #eef2ff;
  color: #3f4f9c;
}

.lt-card-ops {
  display: flex;
  align-items: center;
  gap: 10px;
}

.lt-link-btn {
  background: none;
  border: none;
  padding: 2px 4px;
  font-size: 12.5px;
  color: #6b5344;
  cursor: pointer;
}

.lt-link-btn:hover {
  color: #2b211a;
  text-decoration: underline;
}

.lt-link-btn.primary {
  color: #c85328;
  font-weight: 600;
}

.lt-link-btn.danger {
  color: #b91c1c;
}

.lt-trigger {
  margin: 0;
  font-size: 13px;
  color: #46372d;
  line-height: 1.55;
}

.lt-skip {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  font-size: 12.5px;
  color: #7c5636;
  background: #fdf9f3;
  border-radius: 8px;
  padding: 6px 10px;
}

.lt-skip-badge {
  flex-shrink: 0;
  background: #f3e1c9;
  color: #8f4719;
  font-weight: 600;
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
}

.lt-expanded {
  margin-top: 4px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.lt-letter-box {
  background: #fcfbfa;
  border: 1px solid #e7ddd3;
  border-radius: 10px;
  padding: 16px 22px;
  font-family: 'SimSun', 'Songti SC', serif;
  color: #1f1b18;
  line-height: 1.7;
  font-size: 13.5px;
}

.lt-letter-heading {
  text-align: center;
  font-size: 16px;
  font-weight: 700;
  margin-bottom: 10px;
}

.lt-letter-sal {
  margin-bottom: 6px;
}

.lt-letter-para {
  margin: 4px 0;
  text-indent: 2em;
}

.lt-letter-signoff {
  margin-top: 16px;
  margin-left: 52%;
  line-height: 1.8;
}

.lt-adapt-note {
  font-size: 12.5px;
  color: #54463c;
  background: #f4f7fb;
  border: 1px solid #dce5f2;
  border-radius: 8px;
  padding: 8px 12px;
}

/* Modal */
.lt-backdrop {
  position: fixed;
  inset: 0;
  background: rgba(24, 18, 14, 0.48);
  z-index: 1200;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
}

.lt-modal {
  background: #fff;
  border-radius: 16px;
  box-shadow: 0 24px 60px rgba(0, 0, 0, 0.22);
  display: flex;
  flex-direction: column;
  max-height: 92vh;
  overflow: hidden;
}

.lt-modal.studio {
  width: min(1140px, 96vw);
}

.lt-modal.import {
  width: min(620px, 94vw);
}

.lt-modal-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  padding: 16px 22px;
  border-bottom: 1px solid #efe6de;
}

.lt-modal-header h4 {
  margin: 0;
  font-size: 16px;
  font-weight: 700;
  color: #2b211a;
}

.lt-modal-sub {
  margin: 4px 0 0;
  font-size: 12.5px;
  color: #7c685a;
}

.lt-close {
  border: none;
  background: none;
  font-size: 18px;
  color: #8c786a;
  cursor: pointer;
}

.lt-studio-grid {
  display: grid;
  grid-template-columns: 1.05fr 0.95fr;
  min-height: 0;
  flex: 1;
  overflow: hidden;
}

.lt-studio-left {
  padding: 16px 20px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 12px;
  border-right: 1px solid #efe6de;
}

.lt-studio-right {
  padding: 16px 20px;
  overflow-y: auto;
  background: #f7f3ee;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.lt-ai-banner {
  background: #effaf3;
  border: 1px solid #bde5cc;
  border-radius: 10px;
  padding: 10px 14px;
  font-size: 12.5px;
  color: #1c5b3b;
}

.lt-ai-banner-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-weight: 700;
  margin-bottom: 4px;
}

.lt-ai-banner p {
  margin: 0;
  line-height: 1.5;
}

.lt-form-error {
  background: #fef2f2;
  border: 1px solid #fecaca;
  color: #b91c1c;
  border-radius: 8px;
  padding: 8px 12px;
  font-size: 12.5px;
}

.lt-row-2 {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
}

.lt-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
  font-size: 12.5px;
  color: var(--ink-secondary);
  font-weight: 600;
}

.lt-field-label-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.lt-hint-mini {
  font-size: 11.5px;
  font-weight: 400;
  color: #8c786a;
}

.lt-placeholder-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.lt-chip {
  font-size: 11.5px;
  padding: 3px 8px;
  border-radius: 6px;
  border: 1px solid #e2d1c1;
  background: #faf5ef;
  color: #8c4720;
  cursor: pointer;
}

.lt-chip:hover {
  background: #f5e6d8;
}

.lt-preview-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.lt-preview-title {
  font-size: 13.5px;
  font-weight: 700;
  color: #2b211a;
}

.lt-preview-sub {
  font-size: 11.5px;
  color: #7c685a;
}

.lt-paper {
  background: #fff;
  border: 1px solid #e3d8cd;
  border-radius: 6px;
  box-shadow: 0 4px 16px rgba(45, 32, 20, 0.06);
  padding: 32px 34px;
  min-height: 460px;
  font-family: 'SimSun', 'Songti SC', serif;
  color: #161412;
  font-size: 13.5px;
  line-height: 1.85;
}

.lt-paper-title {
  text-align: center;
  font-size: 17px;
  font-weight: 700;
  margin-bottom: 14px;
}

.lt-paper-sal {
  margin-bottom: 6px;
}

.lt-paper-p {
  margin: 4px 0;
  text-indent: 2em;
}

.lt-paper-empty {
  color: #a6978c;
  text-align: center;
  padding: 60px 12px;
  font-family: inherit;
}

.lt-paper-signoff {
  margin-top: 24px;
  margin-left: 46%;
  line-height: 1.9;
}

.lt-import-body {
  padding: 18px 22px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.lt-dropzone {
  border: 2px dashed #d8c8b8;
  border-radius: 12px;
  padding: 28px 18px;
  text-align: center;
  cursor: pointer;
  background: #fcfaf7;
  transition: all 0.15s;
}

.lt-dropzone.dragging {
  border-color: #c85328;
  background: #fff6f0;
}

.lt-dropzone.ready {
  border-color: #2c8a5b;
  background: #f2fbf6;
}

.lt-drop-chosen,
.lt-drop-empty {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.lt-drop-chosen strong,
.lt-drop-empty strong {
  font-size: 14px;
  color: #2b211a;
}

.lt-drop-chosen span,
.lt-drop-empty span {
  font-size: 12px;
  color: #7c685a;
}

.lt-modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
  padding: 12px 22px;
  border-top: 1px solid #efe6de;
  background: #fcfaf8;
}

.btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 7px 14px;
  border-radius: 8px;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  border: 1px solid transparent;
}

.btn-sm {
  padding: 5px 10px;
  font-size: 12px;
}

.btn-primary {
  background: #c85328;
  color: #fff;
}

.btn-primary:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.btn-secondary {
  background: #fff;
  color: #3c2e24;
  border-color: #d8c8b8;
}

.btn-ghost {
  background: transparent;
  color: #6b5344;
  border-color: #e5d8cc;
}

@media (max-width: 900px) {
  .lt-studio-grid {
    grid-template-columns: 1fr;
  }
  .lt-studio-left {
    border-right: none;
    border-bottom: 1px solid #efe6de;
  }
}
</style>
