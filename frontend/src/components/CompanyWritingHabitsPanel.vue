<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue';
import { Checkbox, Input, Select, SelectOption, Slider, Switch, Textarea } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type {
  WritingHabitExtractResponse,
  WritingHabitItem,
  WritingHabitVisualConfig,
  WritingHabitVisualKind,
} from '@/api/types';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import Icon from '@/components/Icon.vue';
import WritingHabitPaperPreview from '@/components/WritingHabitPaperPreview.vue';

const { isSuperadmin } = useAuth();
const toast = useToast();

const loading = ref(true);
const loadError = ref('');
const items = ref<WritingHabitItem[]>([]);
const scopeFilter = ref<string>('全部');
const togglingId = ref<string | null>(null);
const downloadingId = ref<string | null>(null);
const resetting = ref(false);

// Split-pane Visual Studio Modal ("左改右看")
const studioOpen = ref(false);
const editingHabitId = ref<string | null>(null);
const saving = ref(false);
const studioDownloading = ref(false);
const formError = ref('');

// One-click Word (.docx) snippet AI import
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
  stats: WritingHabitExtractResponse['document_stats'];
} | null>(null);

const SCOPE_OPTIONS = ['人员管理', '身份与授权', '企业业绩', '证照资质', '信誉情况', '财务审计', '评审索引', '报价清单', '技术方案', '通用'];
const STYLE_TEMPLATE_OPTIONS: Array<{ value: WritingHabitVisualKind; label: string; desc: string }> = [
  { value: 'proof_card', label: '跨页重复表头卡片框', desc: '如人员证照卡：顶部表头跨页自动重复，下方贴多页原件' },
  { value: 'image_grid', label: '多列并排粘贴框', desc: '如法人/代理人身份证正反面双列并排粘贴' },
  { value: 'ordered_sections', label: '分项子标题排序清单', desc: '如证照固定顺序、信誉分网站截图小节、财务分节' },
  { value: 'paired_layout', label: '汇总表 + 逐项成套排布', desc: '如业绩总表配逐项情况表与原件，或简历表紧邻证照卡' },
  { value: 'index_links', label: '评审索引精准跳转', desc: '评审表页码栏动态超链到细分小节，不写死静态页码' },
  { value: 'custom_rule', label: '自定义文字规范', desc: '用大白话描述任意专属写作或排版要求' },
];

const form = reactive({
  title: '',
  chapter_scope: '通用',
  bid_types_text: '通用',
  sort_order: 100,
  enabled: true,
  trigger_hint: '',
  when_to_skip: '',
  // Structured visual_config fields
  kind: 'custom_rule' as WritingHabitVisualKind,
  // proof_card
  cardColumns: [
    { label: '姓名', sample: '王力志', field_hint: '拟派人员姓名' },
    { label: '职务', sample: '项目经理', field_hint: '本次投标拟任职务' },
  ] as Array<{ label: string; sample: string; field_hint: string }>,
  repeatHeader: true,
  roleOrder: ['项目经理（项目负责人）', '技术负责人', '安全负责人', '现场技术员', '资料员'] as string[],
  missingPlaceholder: '',
  // image_grid
  gridCols: 2,
  gridHeightCm: 5.2,
  gridCells: [
    { label: '法定代表人身份证正面', placeholder: '【待办-P0：粘贴法定代表人身份证正面复印件并盖公章】' },
    { label: '法定代表人身份证反面', placeholder: '【待办-P0：粘贴法定代表人身份证反面复印件并盖公章】' },
  ] as Array<{ label: string; placeholder: string }>,
  // ordered_sections
  leadSection: '',
  oneHeadingPerItem: true,
  sectionItems: [] as Array<{ title: string; note: string }>,
  // paired_layout
  pairedVariant: 'performance_showcase' as 'resume_and_card' | 'performance_showcase',
  summaryColumnsText: '序号、项目名称、委托人/发包人、合同金额、签订/服务时间、备注',
  itemPrefix: '业绩',
  pairDetailAndProof: true,
  prefillKnownFacts: true,
  separateBuckets: true,
  // index_links
  linkGranularity: 'subsection' as 'subsection' | 'chapter',
  keepDeviationTodo: true,
  // shared human note
  extraNotes: '',
});

const liveVisualConfig = computed<WritingHabitVisualConfig>(() => {
  if (form.kind === 'proof_card') {
    return {
      kind: 'proof_card',
      columns: form.cardColumns.map((c) => ({
        label: c.label.trim(),
        sample: c.sample.trim(),
        field_hint: c.field_hint.trim(),
      })).filter((c) => c.label),
      repeat_header: form.repeatHeader,
      role_order: form.roleOrder.map((r) => r.trim()).filter(Boolean),
      missing_placeholder: form.missingPlaceholder.trim(),
      extra_notes: form.extraNotes.trim(),
    };
  }
  if (form.kind === 'image_grid') {
    return {
      kind: 'image_grid',
      columns: Math.max(1, Math.min(3, Number(form.gridCols) || 2)),
      min_row_height_cm: Math.max(1, Math.min(6, Number(form.gridHeightCm) || 5.2)),
      cells: form.gridCells.map((c) => ({
        label: c.label.trim(),
        placeholder: c.placeholder.trim(),
      })).filter((c) => c.label || c.placeholder),
      extra_notes: form.extraNotes.trim(),
    };
  }
  if (form.kind === 'ordered_sections') {
    return {
      kind: 'ordered_sections',
      lead_section: form.leadSection.trim(),
      one_heading_per_item: form.oneHeadingPerItem,
      items: form.sectionItems.map((it) => ({
        title: it.title.trim(),
        note: it.note.trim(),
      })).filter((it) => it.title),
      extra_notes: form.extraNotes.trim(),
    };
  }
  if (form.kind === 'paired_layout') {
    if (form.pairedVariant === 'resume_and_card') {
      return {
        kind: 'paired_layout',
        variant: 'resume_and_card',
        pair_detail_and_proof: form.pairDetailAndProof,
        prefill_known_facts: form.prefillKnownFacts,
        extra_notes: form.extraNotes.trim(),
      };
    }
    return {
      kind: 'paired_layout',
      variant: 'performance_showcase',
      summary_columns: form.summaryColumnsText.split(/[、,，|/\s]+/).map((s) => s.trim()).filter(Boolean),
      item_prefix: form.itemPrefix.trim() || '业绩',
      pair_detail_and_proof: form.pairDetailAndProof,
      separate_buckets: form.separateBuckets,
      extra_notes: form.extraNotes.trim(),
    };
  }
  if (form.kind === 'index_links') {
    return {
      kind: 'index_links',
      link_granularity: form.linkGranularity,
      keep_deviation_todo: form.keepDeviationTodo,
      extra_notes: form.extraNotes.trim(),
    };
  }
  return {
    kind: 'custom_rule',
    extra_notes: form.extraNotes.trim(),
  };
});

const availableScopes = computed(() => {
  const set = new Set<string>(['全部']);
  for (const item of items.value) {
    if (item.chapter_scope) set.add(item.chapter_scope);
  }
  return [...set];
});

const scopeSelectOptions = computed(() => {
  const cur = form.chapter_scope.trim();
  if (cur && !SCOPE_OPTIONS.includes(cur)) {
    return [cur, ...SCOPE_OPTIONS];
  }
  return SCOPE_OPTIONS;
});

const enabledCount = computed(() => items.value.filter((it) => it.enabled).length);
const filteredItems = computed(() =>
  scopeFilter.value === '全部'
    ? items.value
    : items.value.filter((it) => it.chapter_scope === scopeFilter.value),
);

function styleKindLabel(vc?: WritingHabitVisualConfig): string {
  const k = vc?.kind || 'custom_rule';
  return STYLE_TEMPLATE_OPTIONS.find((o) => o.value === k)?.label || '自定义规范';
}

function applyFieldsToForm(src: {
  title: string;
  chapter_scope?: string;
  bid_types?: string[];
  sort_order?: number;
  enabled?: boolean;
  trigger_hint: string;
  when_to_skip?: string;
  guidance?: string;
  visual_config?: WritingHabitVisualConfig;
}) {
  formError.value = '';
  form.title = src.title || '';
  form.chapter_scope = src.chapter_scope || '通用';
  form.bid_types_text = (src.bid_types && src.bid_types.length ? src.bid_types : ['通用']).join('、');
  if (typeof src.sort_order === 'number') {
    form.sort_order = src.sort_order;
  }
  if (typeof src.enabled === 'boolean') {
    form.enabled = src.enabled;
  }
  form.trigger_hint = src.trigger_hint || '';
  form.when_to_skip = src.when_to_skip || '';

  const vc = src.visual_config || {};
  form.kind = (vc.kind as WritingHabitVisualKind) || 'custom_rule';
  form.extraNotes = vc.extra_notes || (form.kind === 'custom_rule' ? src.guidance : '') || '';

  // proof_card
  form.cardColumns = Array.isArray(vc.columns) && vc.columns.length
    ? vc.columns.map((c) => ({
      label: String(c.label || ''),
      sample: String(c.sample || ''),
      field_hint: String(c.field_hint || ''),
    }))
    : [
      { label: '姓名', sample: '王力志', field_hint: '拟派人员姓名' },
      { label: '职务', sample: '项目经理', field_hint: '本次投标拟任职务' },
    ];
  form.repeatHeader = vc.repeat_header !== false;
  form.roleOrder = Array.isArray(vc.role_order) && vc.role_order.length
    ? [...vc.role_order]
    : ['项目经理（项目负责人）', '技术负责人', '安全负责人', '现场技术员', '资料员'];
  form.missingPlaceholder = vc.missing_placeholder || '';

  // image_grid
  form.gridCols = typeof vc.columns === 'number' ? vc.columns : 2;
  form.gridHeightCm = Number(vc.min_row_height_cm) || 5.2;
  form.gridCells = Array.isArray(vc.cells) && vc.cells.length
    ? vc.cells.map((c) => ({ label: String(c.label || ''), placeholder: String(c.placeholder || '') }))
    : [
      { label: '法定代表人身份证正面', placeholder: '【待办-P0：粘贴法定代表人身份证正面复印件并盖公章】' },
      { label: '法定代表人身份证反面', placeholder: '【待办-P0：粘贴法定代表人身份证反面复印件并盖公章】' },
    ];

  // ordered_sections
  form.leadSection = vc.lead_section || '';
  form.oneHeadingPerItem = vc.one_heading_per_item !== false;
  form.sectionItems = Array.isArray(vc.items) && vc.items.length
    ? vc.items.map((it) => ({ title: String(it.title || ''), note: String(it.note || '') }))
    : [{ title: '示例小节一', note: '附对应扫描原件' }];

  // paired_layout
  form.pairedVariant = vc.variant === 'resume_and_card' ? 'resume_and_card' : 'performance_showcase';
  form.summaryColumnsText = Array.isArray(vc.summary_columns) && vc.summary_columns.length
    ? vc.summary_columns.join('、')
    : '序号、项目名称、委托人/发包人、合同金额、签订/服务时间、备注';
  form.itemPrefix = vc.item_prefix || '业绩';
  form.pairDetailAndProof = vc.pair_detail_and_proof !== false;
  form.prefillKnownFacts = vc.prefill_known_facts !== false;
  form.separateBuckets = vc.separate_buckets !== false;

  // index_links
  form.linkGranularity = vc.link_granularity === 'chapter' ? 'chapter' : 'subsection';
  form.keepDeviationTodo = vc.keep_deviation_todo !== false;
}

function hydrateFormFromItem(item: WritingHabitItem) {
  editingHabitId.value = item.habit_id;
  aiExtractedMeta.value = null;
  applyFieldsToForm(item);
}

function openStudioForItem(item: WritingHabitItem) {
  hydrateFormFromItem(item);
  studioOpen.value = true;
}

function openCreateStudio() {
  editingHabitId.value = null;
  aiExtractedMeta.value = null;
  formError.value = '';
  form.title = '';
  form.chapter_scope = '通用';
  form.bid_types_text = '通用';
  form.sort_order = (items.value.length + 1) * 10;
  form.enabled = true;
  form.trigger_hint = '';
  form.when_to_skip = '若招标文件格式章已提供专用原表或明确规定了排版方式，必须优先服从招标文件并跳过本习惯。';
  form.kind = 'custom_rule';
  form.extraNotes = '';
  form.sectionItems = [
    { title: '第一项内容', note: '说明或原件位' },
    { title: '第二项内容', note: '说明或原件位' },
  ];
  studioOpen.value = true;
}

function openWordImportModal(mode: 'create' | 'fill_current' = 'create') {
  importTargetMode.value = mode;
  importFile.value = null;
  importHint.value = '';
  importError.value = '';
  importDragging.value = false;
  importModalOpen.value = true;
}

function handleImportFileSelected(file: File | null) {
  importError.value = '';
  if (!file) {
    importFile.value = null;
    return;
  }
  if (!file.name.toLowerCase().endsWith('.docx')) {
    importError.value = '仅支持上传 .docx 格式的 Word 片段（若为旧版 .doc 请先在 Word / WPS 中另存为 .docx）。';
    return;
  }
  importFile.value = file;
}

function onImportInputChange(event: Event) {
  const input = event.target as HTMLInputElement;
  handleImportFileSelected(input.files?.[0] || null);
  input.value = '';
}

function onImportDrop(event: DragEvent) {
  importDragging.value = false;
  const file = event.dataTransfer?.files?.[0] || null;
  handleImportFileSelected(file);
}

async function handleRunWordExtract() {
  if (!importFile.value) {
    importError.value = '请先选择一个 .docx 格式的 Word 片段文件。';
    return;
  }
  importing.value = true;
  importError.value = '';
  try {
    const res = await api.extractWritingHabitFromDocx(importFile.value, importHint.value);
    if (importTargetMode.value === 'create') {
      editingHabitId.value = null;
      form.sort_order = (items.value.length + 1) * 10;
      form.enabled = true;
    }
    applyFieldsToForm({
      ...res.draft,
      sort_order: importTargetMode.value === 'create' ? (items.value.length + 1) * 10 : form.sort_order,
      enabled: importTargetMode.value === 'create' ? true : form.enabled,
    });
    aiExtractedMeta.value = {
      sourceFilename: res.source_filename,
      summary: res.extraction_summary,
      stats: res.document_stats,
    };
    importModalOpen.value = false;
    studioOpen.value = true;
    toast.success('AI 已从 Word 片段自动填好全部配置', '请核对右侧 Word 预览，确认无误直接点保存即可。');
  } catch (err) {
    importError.value = err instanceof ApiError ? err.message : 'AI 解析 Word 片段失败，请稍后重试。';
  } finally {
    importing.value = false;
  }
}

function moveArrayItem<T>(arr: T[], idx: number, dir: -1 | 1) {
  const next = idx + dir;
  if (next < 0 || next >= arr.length) return;
  const tmp = arr[idx];
  arr[idx] = arr[next];
  arr[next] = tmp;
}

function applyIdGridPreset(mode: 'legal_only' | 'legal_and_agent') {
  form.gridCols = 2;
  if (mode === 'legal_only') {
    form.gridCells = [
      { label: '法定代表人身份证正面', placeholder: '【待办-P0：粘贴法定代表人身份证正面复印件并盖公章】' },
      { label: '法定代表人身份证反面', placeholder: '【待办-P0：粘贴法定代表人身份证反面复印件并盖公章】' },
    ];
  } else {
    form.gridCells = [
      { label: '法定代表人身份证正面', placeholder: '【待办-P0：粘贴法定代表人身份证正面复印件并盖公章】' },
      { label: '法定代表人身份证反面', placeholder: '【待办-P0：粘贴法定代表人身份证反面复印件并盖公章】' },
      { label: '委托代理人身份证正面', placeholder: '【待办-P1：如委托代理则粘贴代理人身份证正面复印件】' },
      { label: '委托代理人身份证反面', placeholder: '【待办-P1：如委托代理则粘贴代理人身份证反面复印件】' },
    ];
  }
}

function triggerBlobDownload(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function downloadSampleForCard(item: WritingHabitItem) {
  downloadingId.value = item.habit_id;
  try {
    const { blob, filename } = await api.downloadWritingHabitSampleDocx({
      title: item.title,
      chapter_scope: item.chapter_scope,
      trigger_hint: item.trigger_hint,
      when_to_skip: item.when_to_skip,
      guidance: item.guidance,
      visual_config: item.visual_config || {},
    });
    triggerBlobDownload(blob, filename);
    toast.success('已生成真实 Word 样例', `可在 WPS / Word 中查看「${filename}」`);
  } catch (err) {
    toast.error('生成样例失败', err instanceof ApiError ? err.message : '请稍后重试。');
  } finally {
    downloadingId.value = null;
  }
}

async function downloadSampleFromStudio() {
  studioDownloading.value = true;
  try {
    const { blob, filename } = await api.downloadWritingHabitSampleDocx({
      title: form.title.trim() || '写标习惯预览样例',
      chapter_scope: form.chapter_scope,
      trigger_hint: form.trigger_hint.trim(),
      when_to_skip: form.when_to_skip.trim(),
      guidance: form.extraNotes.trim(),
      visual_config: liveVisualConfig.value,
    });
    triggerBlobDownload(blob, filename);
    toast.success('已生成当前配置的真实 Word 样例', `可在 WPS / Word 中直接核对排版效果`);
  } catch (err) {
    toast.error('生成样例失败', err instanceof ApiError ? err.message : '请稍后重试。');
  } finally {
    studioDownloading.value = false;
  }
}

async function loadHabits() {
  loading.value = true;
  loadError.value = '';
  try {
    const res = await api.listWritingHabits(false);
    items.value = res.items;
  } catch (err) {
    loadError.value = err instanceof ApiError ? err.message : '加载公司写标习惯失败。';
  } finally {
    loading.value = false;
  }
}

async function handleToggle(item: WritingHabitItem, checked: boolean) {
  togglingId.value = item.habit_id;
  try {
    const updated = await api.updateWritingHabit(item.habit_id, { enabled: checked });
    const idx = items.value.findIndex((x) => x.habit_id === item.habit_id);
    if (idx >= 0) items.value[idx] = updated;
    toast.success(checked ? '已启用该写标习惯' : '已停用该写标习惯', updated.title);
  } catch (err) {
    toast.error('状态更新失败', err instanceof ApiError ? err.message : '请稍后重试。');
  } finally {
    togglingId.value = null;
  }
}

async function handleSaveStudio() {
  formError.value = '';
  const bidTypes = form.bid_types_text.split(/[、,，/\s]+/).map((s) => s.trim()).filter(Boolean);
  if (form.title.trim().length < 2) {
    formError.value = '请填写习惯名称（至少 2 个字）。';
    return;
  }
  if (form.trigger_hint.trim().length < 4) {
    formError.value = '请简短说明什么场景下启用本习惯（至少 4 个字）。';
    return;
  }
  if (form.kind === 'custom_rule' && form.extraNotes.trim().length < 6) {
    formError.value = '请用大白话写清期望的排版或编写要求（至少 6 个字）。';
    return;
  }
  saving.value = true;
  try {
    const payload = {
      title: form.title.trim(),
      chapter_scope: form.chapter_scope.trim() || '通用',
      bid_types: bidTypes.length ? bidTypes : ['通用'],
      sort_order: Number(form.sort_order) || 100,
      enabled: form.enabled,
      trigger_hint: form.trigger_hint.trim(),
      when_to_skip: form.when_to_skip.trim(),
      visual_config: liveVisualConfig.value,
      ...(form.kind === 'custom_rule' ? { guidance: form.extraNotes.trim() } : {}),
    };
    if (editingHabitId.value) {
      await api.updateWritingHabit(editingHabitId.value, payload);
      toast.success('写标习惯已保存', '已同步更新 AI 执行规范，下次写标立即生效。');
    } else {
      await api.createWritingHabit(payload);
      toast.success('已新增写标习惯', '下次写标时 AI 将自动识别并在合适章节采用。');
    }
    studioOpen.value = false;
    await loadHabits();
  } catch (err) {
    formError.value = err instanceof ApiError ? err.message : '保存失败，请检查填写内容。';
  } finally {
    saving.value = false;
  }
}

async function handleDelete(item: WritingHabitItem) {
  if (!window.confirm(`确定删除自定义写标习惯「${item.title}」吗？`)) return;
  try {
    await api.deleteWritingHabit(item.habit_id);
    toast.success('已删除写标习惯', item.title);
    await loadHabits();
  } catch (err) {
    toast.error('删除失败', err instanceof ApiError ? err.message : '请稍后重试。');
  }
}

async function handleResetDefaults() {
  if (!window.confirm('将恢复 8 条内置公司写标习惯为初始推荐样式（不会删除您手动新增的自定义习惯），确认继续？')) {
    return;
  }
  resetting.value = true;
  try {
    const res = await api.resetWritingHabits();
    items.value = res.items;
    toast.success('已恢复内置写标习惯默认样式');
  } catch (err) {
    toast.error('恢复失败', err instanceof ApiError ? err.message : '请稍后重试。');
  } finally {
    resetting.value = false;
  }
}

onMounted(loadHabits);
</script>

<template>
  <div class="card" data-testid="company-writing-habits-panel">
    <div class="card-header">
      <div>
        <h2 class="card-title">公司写标习惯与版式样例</h2>
        <div class="subtle" style="font-size: 12.5px; margin-top: 2px">
          可视化查看并调整团队常用的标书排版习惯，支持直接下载真实 Word 样例核对；修改后下次 AI 写标自动生效。
        </div>
      </div>
      <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
        <span class="badge badge-brand">已启用 {{ enabledCount }}/{{ items.length }} 项</span>
        <template v-if="isSuperadmin">
          <button type="button" class="btn btn-secondary btn-sm" :disabled="resetting" @click="handleResetDefaults">
            恢复默认样式
          </button>
          <button type="button" class="btn btn-secondary btn-sm" @click="openCreateStudio">
            + 手动新建
          </button>
          <button type="button" class="btn btn-primary btn-sm" @click="openWordImportModal('create')">
            <Icon name="sparkles" :size="14" />
            <span>上传 Word 片段自动生成</span>
          </button>
        </template>
      </div>
    </div>

    <div class="card-body stack-md">
      <div class="habit-precedence-box">
        <Icon name="shield" :size="16" />
        <div>
          <div style="font-weight: 600; font-size: 13px">第一导向：本次招标文件指定格式 ＞ 公司写标习惯 ＞ 系统默认版式</div>
          <div style="font-size: 12px; margin-top: 2px; opacity: 0.92">
            以下样式仅在招标文件未限定具体格式或注明“格式自拟”时由 AI 自动采用；若招标文件已自带原表、粘贴框或摆放要求，系统始终以招标文件为准。
          </div>
        </div>
      </div>

      <div v-if="loadError" class="banner banner-danger" role="alert">
        <Icon name="alert" :size="16" />
        <span>{{ loadError }}</span>
      </div>

      <div v-else-if="loading" class="subtle" style="padding: 20px 0">正在加载写标习惯与版式预览…</div>

      <template v-else>
        <div class="chip-row">
          <button
            v-for="sc in availableScopes"
            :key="sc"
            type="button"
            class="chip"
            :class="{ active: scopeFilter === sc }"
            @click="scopeFilter = sc"
          >
            {{ sc }}
          </button>
        </div>

        <div class="habit-gallery">
          <div
            v-for="item in filteredItems"
            :key="item.habit_id"
            class="habit-demo-card"
            :class="{ disabled: !item.enabled }"
          >
            <div class="habit-demo-head">
              <div class="habit-demo-title-wrap">
                <strong class="habit-demo-title">{{ item.title }}</strong>
                <div class="habit-demo-tags">
                  <span class="badge badge-info">{{ item.chapter_scope }}</span>
                  <span class="badge badge-muted">{{ styleKindLabel(item.visual_config) }}</span>
                  <span v-if="!item.is_builtin" class="badge badge-brand">自定义</span>
                </div>
              </div>
              <Switch
                v-if="isSuperadmin"
                :checked="item.enabled"
                :loading="togglingId === item.habit_id"
                size="small"
                @change="(v) => handleToggle(item, Boolean(v))"
              />
              <span v-else class="badge" :class="item.enabled ? 'badge-success' : 'badge-muted'">
                {{ item.enabled ? '已启用' : '已停用' }}
              </span>
            </div>

            <div class="habit-demo-summary">{{ item.trigger_hint }}</div>

            <!-- Live Word A4 Mini Demo right on every card -->
            <div class="habit-demo-preview-click" @click="openStudioForItem(item)">
              <WritingHabitPaperPreview
                :title="item.title"
                :trigger-hint="item.trigger_hint"
                :guidance="item.guidance"
                :visual-config="item.visual_config || {}"
                compact
              />
            </div>

            <div v-if="item.when_to_skip" class="habit-skip-compact" :title="item.when_to_skip">
              <span class="habit-skip-tag">招标优先</span>
              <span class="habit-skip-text">{{ item.when_to_skip }}</span>
            </div>

            <div class="habit-demo-footer">
              <button type="button" class="btn btn-secondary btn-sm" @click="openStudioForItem(item)">
                {{ isSuperadmin ? '可视化调整样式' : '查看大图预览' }}
              </button>
              <button
                type="button"
                class="btn btn-ghost btn-sm"
                :disabled="downloadingId === item.habit_id"
                @click="downloadSampleForCard(item)"
              >
                <Icon name="download" :size="13" />
                <span>{{ downloadingId === item.habit_id ? '生成中…' : '下载 Word 样例' }}</span>
              </button>
              <button
                v-if="isSuperadmin && !item.is_builtin"
                type="button"
                class="btn btn-ghost btn-sm"
                style="color: var(--danger); margin-left: auto"
                @click="handleDelete(item)"
              >
                删除
              </button>
            </div>
          </div>
        </div>
      </template>
    </div>

    <!-- Split-Pane Visual Studio Modal ("左改右看") -->
    <div v-if="studioOpen" class="modal-backdrop" @click.self="studioOpen = false">
      <div class="studio-modal" role="dialog" aria-modal="true" :aria-label="editingHabitId ? '可视化调整写标样式' : '新增写标习惯'">
        <div class="modal-header">
          <div>
            <h3 class="card-title">
              {{ editingHabitId ? (isSuperadmin ? '可视化调整写标样式' : '查看写标版式样例') : '新增公司写标习惯' }}
            </h3>
            <div class="subtle" style="font-size: 12px; margin-top: 2px">
              左侧直接调整样式与顺序，右侧实时预览 Word 效果；系统自动同步给 AI 执行，无需编写代码。
            </div>
          </div>
          <button type="button" class="btn btn-ghost btn-sm" @click="studioOpen = false">
            <Icon name="x" :size="16" />
          </button>
        </div>

        <div class="studio-body">
          <!-- Left: Zero-code human visual editor -->
          <div class="studio-left">
            <!-- AI Extracted Review Banner OR Quick Upload Bar -->
            <div v-if="aiExtractedMeta" class="studio-ai-banner">
              <div class="studio-ai-banner-top">
                <span class="studio-ai-pill">
                  <Icon name="sparkles" :size="13" />
                  <span>AI 已从《{{ aiExtractedMeta.sourceFilename }}》自动填写全部字段</span>
                </span>
                <button
                  v-if="isSuperadmin"
                  type="button"
                  class="btn btn-ghost btn-sm"
                  @click="openWordImportModal('fill_current')"
                >
                  换个 Word 重新识别
                </button>
              </div>
              <div class="studio-ai-summary">{{ aiExtractedMeta.summary }}</div>
              <div class="studio-ai-stats">
                识别结构：{{ aiExtractedMeta.stats.paragraphs }} 段正文 · {{ aiExtractedMeta.stats.tables }} 张表格 · {{ aiExtractedMeta.stats.images }} 张图片
                <template v-if="aiExtractedMeta.stats.repeat_header_tables">
                  · {{ aiExtractedMeta.stats.repeat_header_tables }} 张跨页重复表头
                </template>
                —— 请直接核对右侧预览效果，微调后点击保存即可。
              </div>
            </div>
            <div v-else-if="isSuperadmin" class="studio-quick-import-bar">
              <div>
                <strong style="font-size: 12.5px">嫌手动填写麻烦？直接上传一份标书 Word 片段</strong>
                <div class="subtle" style="font-size: 11.5px">AI 自动识别里面的表头、粘贴框、章节顺序与退让条件，填好后你只需核对保存。</div>
              </div>
              <button type="button" class="btn btn-secondary btn-sm" @click="openWordImportModal('fill_current')">
                <Icon name="upload" :size="13" />
                <span>上传 Word 自动填表</span>
              </button>
            </div>

            <div v-if="formError" class="banner banner-danger" role="alert">{{ formError }}</div>

            <div class="grid-2">
              <div class="field">
                <label class="field-label">习惯名称 *</label>
                <Input v-model:value="form.title" :disabled="!isSuperadmin" placeholder="如：人员证照跨页表头卡" />
              </div>
              <div class="field">
                <label class="field-label">适用章节</label>
                <Select v-model:value="form.chapter_scope" style="width: 100%" :disabled="!isSuperadmin">
                  <SelectOption v-for="sc in scopeSelectOptions" :key="sc" :value="sc">{{ sc }}</SelectOption>
                </Select>
              </div>
            </div>

            <div class="grid-2">
              <div class="field">
                <label class="field-label">版式类型</label>
                <Select v-model:value="form.kind" style="width: 100%" :disabled="!isSuperadmin">
                  <SelectOption v-for="opt in STYLE_TEMPLATE_OPTIONS" :key="opt.value" :value="opt.value">
                    {{ opt.label }}
                  </SelectOption>
                </Select>
              </div>
              <div class="field">
                <label class="field-label">适用标类（顿号分隔）</label>
                <Input v-model:value="form.bid_types_text" :disabled="!isSuperadmin" placeholder="通用 / 施工工程、技术服务" />
              </div>
            </div>

            <div class="field">
              <label class="field-label">什么时候使用（一句话概括）*</label>
              <Input v-model:value="form.trigger_hint" :disabled="!isSuperadmin" placeholder="例如：附拟派人员证书和社保时，每人用跨页表头卡归集原件" />
            </div>

            <!-- Dynamic Visual Controls by kind -->
            <div class="studio-section-box">
              <!-- A. Proof Card Controls -->
              <template v-if="form.kind === 'proof_card'">
                <div class="studio-box-head">
                  <strong>卡片表头列设置</strong>
                  <button
                    v-if="isSuperadmin && form.cardColumns.length < 6"
                    type="button"
                    class="btn btn-secondary btn-sm"
                    @click="form.cardColumns.push({ label: '职称', sample: '工程师', field_hint: '职称或等级' })"
                  >
                    + 加一列
                  </button>
                </div>
                <div class="stack-xs">
                  <div v-for="(col, idx) in form.cardColumns" :key="idx" class="inline-edit-row">
                    <Input v-model:value="col.label" size="small" :disabled="!isSuperadmin" placeholder="表头列名（如 姓名）" />
                    <Input v-model:value="col.sample" size="small" :disabled="!isSuperadmin" placeholder="预览示例值（如 王力志）" />
                    <Input v-model:value="col.field_hint" size="small" :disabled="!isSuperadmin" placeholder="AI填写说明" />
                    <button
                      v-if="isSuperadmin && form.cardColumns.length > 1"
                      type="button"
                      class="btn btn-ghost btn-sm"
                      title="删除列"
                      @click="form.cardColumns.splice(idx, 1)"
                    >
                      <Icon name="trash" :size="13" />
                    </button>
                  </div>
                </div>

                <div class="studio-check-row" style="margin-top: 8px">
                  <Checkbox v-model:checked="form.repeatHeader" :disabled="!isSuperadmin">
                    <strong>跨页自动重复表头</strong>（扫描件超过 1 页时，后续每页顶部自动带上「{{ form.cardColumns.map(c => c.label).filter(Boolean).join(' | ') }}」表头）
                  </Checkbox>
                </div>

                <div class="studio-box-head" style="margin-top: 10px">
                  <strong>人员岗位排布顺序</strong>
                  <button
                    v-if="isSuperadmin && form.roleOrder.length < 10"
                    type="button"
                    class="btn btn-secondary btn-sm"
                    @click="form.roleOrder.push('质检员')"
                  >
                    + 加岗位
                  </button>
                </div>
                <div class="stack-xs">
                  <div v-for="(_, idx) in form.roleOrder" :key="idx" class="inline-order-row">
                    <span class="order-idx">{{ idx + 1 }}</span>
                    <Input v-model:value="form.roleOrder[idx]" size="small" :disabled="!isSuperadmin" />
                    <template v-if="isSuperadmin">
                      <button type="button" class="btn btn-ghost btn-sm" :disabled="idx === 0" @click="moveArrayItem(form.roleOrder, idx, -1)">↑</button>
                      <button type="button" class="btn btn-ghost btn-sm" :disabled="idx === form.roleOrder.length - 1" @click="moveArrayItem(form.roleOrder, idx, 1)">↓</button>
                      <button type="button" class="btn btn-ghost btn-sm" @click="form.roleOrder.splice(idx, 1)">
                        <Icon name="trash" :size="13" />
                      </button>
                    </template>
                  </div>
                </div>

                <div class="field" style="margin-top: 8px">
                  <label class="field-label">缺页时的红字待办提示（可选）</label>
                  <Input v-model:value="form.missingPlaceholder" size="small" :disabled="!isSuperadmin" placeholder="如：【待办-P1：补齐该人员近三个月社保证明】" />
                </div>
              </template>

              <!-- B. Image Grid Controls -->
              <template v-else-if="form.kind === 'image_grid'">
                <div class="studio-box-head">
                  <strong>粘贴框布局</strong>
                  <div v-if="isSuperadmin" style="display: flex; gap: 6px; flex-wrap: wrap">
                    <button type="button" class="btn btn-ghost btn-sm" @click="applyIdGridPreset('legal_only')">仅法人（2格）</button>
                    <button type="button" class="btn btn-ghost btn-sm" @click="applyIdGridPreset('legal_and_agent')">法人+代理人（4格）</button>
                  </div>
                </div>
                <div class="grid-2">
                  <div class="field">
                    <label class="field-label">并排列数</label>
                    <Select v-model:value="form.gridCols" size="small" style="width: 100%" :disabled="!isSuperadmin">
                      <SelectOption :value="2">2 列左右并排（推荐，紧凑占 1 页）</SelectOption>
                      <SelectOption :value="1">1 列上下单排</SelectOption>
                      <SelectOption :value="3">3 列并排</SelectOption>
                    </Select>
                  </div>
                  <div class="field">
                    <label class="field-label">空白粘贴框保底高度：<strong>{{ Number(form.gridHeightCm).toFixed(1) }} cm</strong></label>
                    <Slider
                      v-model:value="form.gridHeightCm"
                      :min="2.5"
                      :max="6.0"
                      :step="0.2"
                      :disabled="!isSuperadmin"
                      style="margin: 6px 4px 2px"
                    />
                  </div>
                </div>

                <div class="studio-box-head" style="margin-top: 8px">
                  <strong>各格标题与缺图提示</strong>
                  <button
                    v-if="isSuperadmin && form.gridCells.length < 8"
                    type="button"
                    class="btn btn-secondary btn-sm"
                    @click="form.gridCells.push({ label: '新增证件位', placeholder: '【待办-P1：粘贴对应复印件】' })"
                  >
                    + 加一格
                  </button>
                </div>
                <div class="stack-xs">
                  <div v-for="(cell, idx) in form.gridCells" :key="idx" class="inline-grid-cell-row">
                    <Input v-model:value="cell.label" size="small" :disabled="!isSuperadmin" placeholder="格顶标题" />
                    <Input v-model:value="cell.placeholder" size="small" :disabled="!isSuperadmin" placeholder="缺扫描件时的红字待办提示" />
                    <button
                      v-if="isSuperadmin && form.gridCells.length > 1"
                      type="button"
                      class="btn btn-ghost btn-sm"
                      @click="form.gridCells.splice(idx, 1)"
                    >
                      <Icon name="trash" :size="13" />
                    </button>
                  </div>
                </div>
              </template>

              <!-- C. Ordered Sections Controls -->
              <template v-else-if="form.kind === 'ordered_sections'">
                <div class="field">
                  <label class="field-label">章节前置声明/承诺小节（可选，留空则不加）</label>
                  <Input v-model:value="form.leadSection" size="small" :disabled="!isSuperadmin" placeholder="如：信用承诺函 / 财务状况声明" />
                </div>
                <div class="studio-check-row" style="margin: 6px 0 8px">
                  <Checkbox v-model:checked="form.oneHeadingPerItem" :disabled="!isSuperadmin">
                    每项独立设子标题（自动进入目录，便于评审索引精准跳转）
                  </Checkbox>
                </div>
                <div class="studio-box-head">
                  <strong>子节展示顺序（可上下调序）</strong>
                  <button
                    v-if="isSuperadmin && form.sectionItems.length < 15"
                    type="button"
                    class="btn btn-secondary btn-sm"
                    @click="form.sectionItems.push({ title: '新增子节', note: '' })"
                  >
                    + 加一项
                  </button>
                </div>
                <div class="stack-xs">
                  <div v-for="(it, idx) in form.sectionItems" :key="idx" class="inline-order-row">
                    <span class="order-idx">{{ idx + 1 }}</span>
                    <Input v-model:value="it.title" size="small" :disabled="!isSuperadmin" placeholder="子标题名称" />
                    <Input v-model:value="it.note" size="small" :disabled="!isSuperadmin" placeholder="简短说明（可选）" />
                    <template v-if="isSuperadmin">
                      <button type="button" class="btn btn-ghost btn-sm" :disabled="idx === 0" @click="moveArrayItem(form.sectionItems, idx, -1)">↑</button>
                      <button type="button" class="btn btn-ghost btn-sm" :disabled="idx === form.sectionItems.length - 1" @click="moveArrayItem(form.sectionItems, idx, 1)">↓</button>
                      <button type="button" class="btn btn-ghost btn-sm" @click="form.sectionItems.splice(idx, 1)">
                        <Icon name="trash" :size="13" />
                      </button>
                    </template>
                  </div>
                </div>
              </template>

              <!-- D. Paired Layout Controls -->
              <template v-else-if="form.kind === 'paired_layout'">
                <div class="field">
                  <label class="field-label">成套场景</label>
                  <Select v-model:value="form.pairedVariant" size="small" style="width: 100%" :disabled="!isSuperadmin">
                    <SelectOption value="performance_showcase">业绩总表 + 逐项成套排布</SelectOption>
                    <SelectOption value="resume_and_card">个人简历表 + 证照卡紧邻成套</SelectOption>
                  </Select>
                </div>
                <template v-if="form.pairedVariant === 'performance_showcase'">
                  <div class="grid-2" style="margin-top: 6px">
                    <div class="field">
                      <label class="field-label">分节编号前缀</label>
                      <Input v-model:value="form.itemPrefix" size="small" :disabled="!isSuperadmin" placeholder="业绩" />
                    </div>
                    <div class="field">
                      <label class="field-label">汇总表默认列（招标无原表时）</label>
                      <Input v-model:value="form.summaryColumnsText" size="small" :disabled="!isSuperadmin" />
                    </div>
                  </div>
                  <div class="studio-check-row" style="margin-top: 6px">
                    <Checkbox v-model:checked="form.pairDetailAndProof" :disabled="!isSuperadmin">
                      单项目情况表与该项目合同/验收原件紧邻成套，不拆成两堆
                    </Checkbox>
                  </div>
                  <div class="studio-check-row">
                    <Checkbox v-model:checked="form.separateBuckets" :disabled="!isSuperadmin">
                      资格业绩、商务评分业绩与项目经理业绩分区展示
                    </Checkbox>
                  </div>
                </template>
                <template v-else>
                  <div class="studio-check-row" style="margin-top: 6px">
                    <Checkbox v-model:checked="form.pairDetailAndProof" :disabled="!isSuperadmin">
                      每人简历表正下方紧跟该人的跨页表头证照卡
                    </Checkbox>
                  </div>
                  <div class="studio-check-row">
                    <Checkbox v-model:checked="form.prefillKnownFacts" :disabled="!isSuperadmin">
                      自动填实库内已核清的姓名、职称、建造师与安考证号（不整表留白）
                    </Checkbox>
                  </div>
                </template>
              </template>

              <!-- E. Review Index Hyperlinks Controls -->
              <template v-else-if="form.kind === 'index_links'">
                <div class="field">
                  <label class="field-label">跳转精准度</label>
                  <Select v-model:value="form.linkGranularity" size="small" style="width: 100%" :disabled="!isSuperadmin">
                    <SelectOption value="subsection">精准跳转到具体证照/人员三级子节（推荐）</SelectOption>
                    <SelectOption value="chapter">跳转到对应一级/二级大章首页</SelectOption>
                  </Select>
                </div>
                <div class="studio-check-row" style="margin-top: 6px">
                  <Checkbox v-model:checked="form.keepDeviationTodo" :disabled="!isSuperadmin">
                    偏离情况栏保留经办复核待办，禁止 AI 未经确认擅自填“无偏离”
                  </Checkbox>
                </div>
              </template>

              <!-- F. Shared extra human notes / custom rule body -->
              <div class="field" style="margin-top: 8px">
                <label class="field-label">{{ form.kind === 'custom_rule' ? '期望的排版或编写要求（用大白话写清即可）*' : '补充细节说明（可选）' }}</label>
                <Textarea
                  v-model:value="form.extraNotes"
                  :rows="form.kind === 'custom_rule' ? 5 : 2"
                  :disabled="!isSuperadmin"
                  placeholder="直接用平时带同事做标书的大白话写清楚要求即可"
                />
              </div>
            </div>

            <div class="field">
              <label class="field-label">与招标文件冲突时的退让条件（始终以招标文件为第一导向）</label>
              <Textarea
                v-model:value="form.when_to_skip"
                :rows="2"
                :disabled="!isSuperadmin"
                placeholder="例如：若招标文件已提供自带原表或规定了不同摆放方式，优先按招标文件执行，跳过本习惯。"
              />
            </div>
          </div>

          <!-- Right: Live Word A4 Preview + Download Real .docx -->
          <div class="studio-right">
            <div class="studio-preview-bar">
              <div>
                <strong style="font-size: 13px">实时 Word 排版效果预览</strong>
                <div class="subtle" style="font-size: 11.5px">左侧修改时此处即时联动更新</div>
              </div>
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                :disabled="studioDownloading"
                @click="downloadSampleFromStudio"
              >
                <Icon name="download" :size="13" />
                <span>{{ studioDownloading ? '正在生成…' : '下载真实 Word 样例 (.docx)' }}</span>
              </button>
            </div>

            <WritingHabitPaperPreview
              :title="form.title || '写标习惯样例'"
              :trigger-hint="form.trigger_hint"
              :guidance="form.extraNotes"
              :visual-config="liveVisualConfig"
            />

            <div class="studio-preview-tip">
              <Icon name="shield" :size="14" />
              <span>下载的 .docx 由正式写标 Word 引擎实时渲染，可在 WPS / Word 中核对真实的字体、边框与跨页重复表头效果。</span>
            </div>
          </div>
        </div>

        <div class="studio-footer">
          <button type="button" class="btn btn-secondary" @click="studioOpen = false">关闭</button>
          <button v-if="isSuperadmin" type="button" class="btn btn-primary" :disabled="saving" @click="handleSaveStudio">
            <span v-if="saving" class="spinner" />
            <span>{{ saving ? '保存中…' : '保存并立即生效' }}</span>
          </button>
        </div>
      </div>
    </div>

    <!-- One-Click Word (.docx) Snippet AI Import Modal -->
    <div v-if="importModalOpen" class="modal-backdrop" @click.self="!importing && (importModalOpen = false)">
      <div class="import-modal" role="dialog" aria-modal="true" aria-label="上传 Word 片段自动生成写标习惯">
        <div class="modal-header">
          <div>
            <h3 class="card-title">
              <span style="display: inline-flex; align-items: center; gap: 6px">
                <Icon name="sparkles" :size="16" />
                <span>上传 Word 片段，AI 自动填好全部配置</span>
              </span>
            </h3>
            <div class="subtle" style="font-size: 12px; margin-top: 2px">
              从历史标书里复制粘贴 1～5 页样例另存为 .docx 上传，系统自动识别排版样式并生成预览，您只需审核并点击保存。
            </div>
          </div>
          <button type="button" class="btn btn-ghost btn-sm" :disabled="importing" @click="importModalOpen = false">
            <Icon name="x" :size="16" />
          </button>
        </div>

        <div class="import-body">
          <div v-if="importError" class="banner banner-danger" role="alert">
            <Icon name="alert" :size="15" />
            <span>{{ importError }}</span>
          </div>

          <input
            ref="importFileInput"
            type="file"
            accept=".docx,application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            style="display: none"
            @change="onImportInputChange"
          />

          <div
            class="import-dropzone"
            :class="{ dragging: importDragging, selected: !!importFile, busy: importing }"
            @dragover.prevent="importDragging = true"
            @dragleave.prevent="importDragging = false"
            @drop.prevent="onImportDrop"
            @click="!importing && importFileInput?.click()"
          >
            <Icon :name="importFile ? 'file' : 'upload'" :size="26" />
            <template v-if="importFile">
              <strong class="import-file-name">{{ importFile.name }}</strong>
              <span class="subtle" style="font-size: 12px">
                {{ (importFile.size / 1024).toFixed(1) }} KB · 点击或拖入其他 .docx 文件可替换
              </span>
            </template>
            <template v-else>
              <strong style="font-size: 14px">点击选择或拖拽 .docx 样例文件到此处</strong>
              <span class="subtle" style="font-size: 12px">
                支持带表格、跨页表头、图片粘贴框、多级标题或评审索引链接的真实标书片段（≤ 200 MB）
              </span>
            </template>
          </div>

          <div class="field">
            <label class="field-label">补充关注点（可选，不填则由 AI 自动识别全片段）</label>
            <Input
              v-model:value="importHint"
              :disabled="importing"
              placeholder="例如：只提取里面的身份证双列粘贴框；或：这是我们施工类项目业绩表的标准样式"
            />
          </div>

          <div v-if="importing" class="import-progress-box">
            <span class="spinner" />
            <div>
              <div style="font-weight: 600; font-size: 13px">正在解析 Word 结构并由 AI 自动填写表单…</div>
              <div class="subtle" style="font-size: 12px">正在读取标题层级、表格行列、跨页表头标记、贴图分布与链接域，通常耗时 5～15 秒。</div>
            </div>
          </div>
        </div>

        <div class="studio-footer">
          <button type="button" class="btn btn-secondary" :disabled="importing" @click="importModalOpen = false">取消</button>
          <button
            type="button"
            class="btn btn-primary"
            :disabled="!importFile || importing"
            @click="handleRunWordExtract"
          >
            <span v-if="importing" class="spinner" />
            <Icon v-else name="sparkles" :size="14" />
            <span>{{ importing ? 'AI 识别中…' : '开始 AI 识别并自动填表' }}</span>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.habit-precedence-box {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid #f3c48f;
  background: #fff8ee;
  color: #7c4200;
}

.habit-gallery {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(380px, 1fr));
  gap: 14px;
}

.habit-demo-card {
  border: 1px solid var(--border-hairline);
  border-radius: 14px;
  background: var(--bg-surface);
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  transition: border-color 0.16s ease, box-shadow 0.16s ease;
}

.habit-demo-card:hover {
  border-color: var(--border-strong);
  box-shadow: 0 4px 16px rgba(32, 26, 18, 0.05);
}

.habit-demo-card.disabled {
  opacity: 0.58;
  background: var(--bg-subtle);
}

.habit-demo-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
}

.habit-demo-title-wrap {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
}

.habit-demo-title {
  font-size: 14.5px;
  color: var(--ink-primary);
}

.habit-demo-tags {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.habit-demo-summary {
  font-size: 12.5px;
  color: var(--ink-secondary);
  line-height: 1.5;
}

.habit-demo-preview-click {
  cursor: pointer;
  border-radius: 10px;
  transition: transform 0.14s ease;
}

.habit-demo-preview-click:hover {
  transform: translateY(-1px);
}

.habit-skip-compact {
  display: flex;
  align-items: baseline;
  gap: 6px;
  font-size: 11.5px;
  color: #7c4200;
  background: #fffaf2;
  border: 1px solid #f5dfc0;
  border-radius: 8px;
  padding: 5px 9px;
  line-height: 1.4;
}

.habit-skip-tag {
  flex-shrink: 0;
  font-weight: 600;
  font-size: 10.5px;
  padding: 1px 5px;
  border-radius: 4px;
  background: #fde8c8;
  color: #7c4200;
}

.habit-skip-text {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.habit-demo-footer {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: auto;
  padding-top: 4px;
}

/* Split-pane visual studio modal */
.studio-modal {
  width: min(1160px, 95vw);
  max-height: 92vh;
  background: var(--bg-surface);
  border-radius: 16px;
  border: 1px solid var(--border-hairline);
  box-shadow: 0 24px 60px rgba(20, 16, 12, 0.24);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.studio-body {
  display: grid;
  grid-template-columns: minmax(0, 1.08fr) minmax(360px, 0.92fr);
  gap: 18px;
  padding: 18px 20px;
  overflow-y: auto;
  flex: 1;
}

@media (max-width: 960px) {
  .studio-body {
    grid-template-columns: 1fr;
  }
}

.studio-left {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}

.studio-right {
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-width: 0;
}

.studio-preview-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.studio-preview-tip {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  font-size: 11.5px;
  color: var(--ink-secondary);
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  border-radius: 8px;
  padding: 8px 10px;
  line-height: 1.45;
}

.studio-section-box {
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  border-radius: 12px;
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.studio-box-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12.5px;
}

.inline-edit-row {
  display: grid;
  grid-template-columns: 1fr 1fr 1.2fr auto;
  gap: 6px;
  align-items: center;
}

.inline-grid-cell-row {
  display: grid;
  grid-template-columns: 1fr 1.6fr auto;
  gap: 6px;
  align-items: center;
}

.inline-order-row {
  display: flex;
  align-items: center;
  gap: 6px;
}

.order-idx {
  width: 20px;
  height: 20px;
  border-radius: 50%;
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 11px;
  font-weight: 600;
  color: var(--ink-secondary);
  flex-shrink: 0;
}

.input-sm {
  padding: 5px 8px;
  font-size: 12.5px;
}

.studio-check-row {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  font-size: 12.5px;
  color: var(--ink-primary);
  cursor: pointer;
  line-height: 1.45;
}

.studio-footer {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 10px;
  padding: 12px 20px;
  border-top: 1px solid var(--border-hairline);
  background: var(--bg-subtle);
}

.studio-ai-banner {
  background: #effaf3;
  border: 1px solid #9ad9b1;
  border-radius: 12px;
  padding: 10px 13px;
  display: flex;
  flex-direction: column;
  gap: 5px;
  color: #165934;
}

.studio-ai-banner-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.studio-ai-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-weight: 600;
  font-size: 12.5px;
}

.studio-ai-summary {
  font-size: 12.5px;
  line-height: 1.5;
  color: #194d2f;
}

.studio-ai-stats {
  font-size: 11.5px;
  color: #2f6c47;
}

.studio-quick-import-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px dashed var(--border-strong);
  background: var(--bg-subtle);
}

.import-modal {
  width: min(580px, 94vw);
  background: var(--bg-surface);
  border-radius: 16px;
  border: 1px solid var(--border-hairline);
  box-shadow: 0 24px 60px rgba(20, 16, 12, 0.24);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.import-body {
  padding: 18px 20px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.import-dropzone {
  border: 2px dashed var(--border-strong);
  border-radius: 12px;
  background: var(--bg-subtle);
  padding: 28px 18px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  gap: 8px;
  cursor: pointer;
  color: var(--ink-primary);
  transition: border-color 0.15s ease, background 0.15s ease;
}

.import-dropzone:hover,
.import-dropzone.dragging {
  border-color: var(--brand);
  background: var(--brand-soft, #fff5ef);
}

.import-dropzone.selected {
  border-style: solid;
  border-color: #2d8a56;
  background: #f2fbf6;
}

.import-dropzone.busy {
  opacity: 0.7;
  cursor: wait;
}

.import-file-name {
  font-size: 14px;
  color: #165934;
  word-break: break-all;
}

.import-progress-box {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  border-radius: 10px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
}
</style>
