<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue';
import { api, ApiError } from '@/api/client';
import type {
  CompanyArchiveSummary,
  CompanyProfile,
  LibraryHealth,
  MaterialCategory,
  MaterialStatus,
  MaterialSummary,
  StructuredFactValue,
} from '@/api/types';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import {
  INGEST_STATUS_META,
  MATERIAL_CATEGORIES,
  MATERIAL_STATUS_META,
  PERSONNEL_FACT_KEYS,
  PERSONNEL_STATUS_OPTIONS,
  PROFILE_FIELD_LIST,
  STRUCTURED_FACT_SCHEMAS,
  categoryLabel,
  formatBytes,
  formatStructuredFactPills,
  shortHash,
  validityBadge,
} from '@/utils/format';
import Icon from '@/components/Icon.vue';
import CompanyMaterialDetailModal from '@/components/CompanyMaterialDetailModal.vue';
import CompanyMaterialPreviewModal from '@/components/CompanyMaterialPreviewModal.vue';
import { collectStructuredFacts, makeAutoGroupKey, materialDisplayFacts, parsePages, parseTags, resetFactsObject } from '@/utils/materialFields';
import { type MaterialPreview, materialPreview } from '@/utils/materialPreview';

const { isSuperadmin } = useAuth();
const toast = useToast();

const activeTab = ref<'materials' | 'profile'>('materials');
const loading = ref(true);
const loadError = ref('');

// Company profile state
const profile = ref<CompanyProfile>({ revision: 0, fields: {}, sources: {} });
const profileDraft = reactive<Record<string, string>>({});
const profileSourceNote = ref('');
const savingProfile = ref(false);

// Library health & materials state
const health = ref<LibraryHealth | null>(null);
const archiveSummary = ref<CompanyArchiveSummary | null>(null);
const materials = ref<MaterialSummary[]>([]);
const filterCategory = ref<string>('all');
const filterStatus = ref<string>('all');
const personnelFilters = reactive({ employment_status: 'all', dispatch_status: 'all' });
const showPersonnelFilters = computed(() => ['all', 'personnel_social_security'].includes(filterCategory.value));
const searchText = ref('');
const viewMode = ref<'grouped' | 'table'>('grouped');
const collapsedGroups = reactive<Record<string, boolean>>({});

// Batch selection state (superadmin)
const selectedIds = ref<string[]>([]);
const batchUpdating = ref(false);

const previewTarget = ref<MaterialPreview | null>(null);
const detailId = ref<string | null>(null);
const queueingIngest = ref(false);

// Upload modal (supports single or multi-file batch into same group)
const personnelStatusTarget = ref<MaterialGroupBucket | null>(null);
const personnelStatusForm = reactive({
  employment_status: 'unknown',
  dispatch_status: 'unknown',
  current_project: '',
  available_after: '',
});
const savingPersonnelStatus = ref(false);
const personnelStatusError = ref('');

function openPersonnelStatusModal(bucket: MaterialGroupBucket) {
  personnelStatusTarget.value = bucket;
  personnelStatusError.value = '';
  const facts = bucket.mergedFacts || {};
  personnelStatusForm.employment_status = String(facts.employment_status || 'unknown');
  personnelStatusForm.dispatch_status = String(facts.dispatch_status || 'unknown');
  personnelStatusForm.current_project = facts.current_project ? String(facts.current_project) : '';
  personnelStatusForm.available_after = facts.available_after ? String(facts.available_after) : '';
}

async function handleSavePersonnelGroupStatus() {
  const target = personnelStatusTarget.value;
  if (!target || !isSuperadmin.value) return;
  savingPersonnelStatus.value = true;
  personnelStatusError.value = '';
  try {
    const res = await api.updatePersonnelGroupStatus(target.group_key, {
      employment_status: personnelStatusForm.employment_status,
      dispatch_status: personnelStatusForm.dispatch_status,
      current_project: personnelStatusForm.current_project.trim() || null,
      available_after: personnelStatusForm.available_after.trim() || null,
    });
    personnelStatusTarget.value = null;
    toast.success(
      `已更新「${target.group_title}」人员状态`,
      `已同步到该人员整套 ${res.total_count} 件资料，向量索引已自动刷新。`,
    );
    await loadAll();
  } catch (err) {
    personnelStatusError.value = err instanceof ApiError ? err.message : '更新人员状态失败。';
  } finally {
    savingPersonnelStatus.value = false;
  }
}
const showUploadModal = ref(false);
const uploadFiles = ref<File[]>([]);
const uploadDragging = ref(false);
const uploading = ref(false);
const uploadProgressText = ref('');
const uploadError = ref('');
const uploadGroupPreset = ref<string>('__new__');
const uploadForm = reactive({
  name: '',
  category: 'business_license' as MaterialCategory,
  status: 'pending_review' as MaterialStatus,
  group_key: '',
  group_title: '',
  tagsText: '',
  valid_from: '',
  valid_through: '',
  pagesText: '',
  source_note: '',
});
const uploadFacts = reactive<Record<string, string | boolean>>({});

const PROFILE_SECTIONS: Array<{ key: 'identity' | 'contact' | 'banking'; title: string }> = [
  { key: 'identity', title: '主体证照与企业属性' },
  { key: 'contact', title: '投标常用联系信息' },
  { key: 'banking', title: '基本存款账户与开票信息' },
];

function isImageFormat(fmt: string): boolean {
  return fmt === 'png' || fmt === 'jpeg' || fmt === 'jpg';
}

function isExpiringOrExpired(item: MaterialSummary): boolean {
  if (!item.valid_through) return false;
  const badge = validityBadge(item.valid_through);
  return badge !== null;
}

const existingGroups = computed(() => {
  const map = new Map<string, { category: MaterialCategory; group_key: string; group_title: string; count: number }>();
  for (const item of materials.value) {
    if (!item.group_key) continue;
    const composite = `${item.category}::${item.group_key}`;
    const existing = map.get(composite);
    if (existing) {
      existing.count += 1;
      if (!existing.group_title && item.group_title) existing.group_title = item.group_title;
    } else {
      map.set(composite, {
        category: item.category,
        group_key: item.group_key,
        group_title: item.group_title || item.group_key,
        count: 1,
      });
    }
  }
  return Array.from(map.values()).sort((a, b) => a.group_title.localeCompare(b.group_title, 'zh-CN'));
});

const matchingCategoryGroups = computed(() =>
  existingGroups.value.filter((g) => g.category === uploadForm.category),
);

const filteredMaterials = computed(() => {
  const q = searchText.value.trim().toLowerCase();
  return materials.value.filter((item) => {
    if (filterCategory.value !== 'all' && item.category !== filterCategory.value) return false;
    if (filterStatus.value === 'expiring') {
      if (!isExpiringOrExpired(item)) return false;
    } else if (filterStatus.value !== 'all' && item.status !== filterStatus.value) {
      return false;
    }
    const facts = materialDisplayFacts(item);
    if (showPersonnelFilters.value && Object.entries(personnelFilters).some(([key, value]) =>
      value !== 'all' && (item.category !== 'personnel_social_security' || facts[key] !== value),
    )) return false;
    if (!q) return true;
    const factValues = [...Object.values(facts).map((v) => Array.isArray(v) ? v.join(' ') : String(v)),
      ...formatStructuredFactPills(facts).map((pill) => pill.text)]
      .join(' ')
      .toLowerCase();
    return (
      item.name.toLowerCase().includes(q) ||
      item.filename.toLowerCase().includes(q) ||
      (item.group_title || '').toLowerCase().includes(q) ||
      (item.group_key || '').toLowerCase().includes(q) ||
      item.tags.some((t) => t.toLowerCase().includes(q)) ||
      factValues.includes(q)
    );
  });
});

interface MaterialGroupBucket {
  compositeKey: string;
  category: MaterialCategory;
  group_key: string;
  group_title: string;
  items: MaterialSummary[];
  mergedFacts: Record<string, StructuredFactValue>;
  activeCount: number;
  pendingCount: number;
  inactiveCount: number;
}

const groupedViewData = computed(() => {
  const groupMap = new Map<string, MaterialGroupBucket>();
  const standalone: MaterialSummary[] = [];
  for (const item of filteredMaterials.value) {
    if (!item.group_key) {
      standalone.push(item);
      continue;
    }
    const compositeKey = `${item.category}::${item.group_key}`;
    let bucket = groupMap.get(compositeKey);
    if (!bucket) {
      bucket = {
        compositeKey,
        category: item.category,
        group_key: item.group_key,
        group_title: item.group_title || item.name,
        items: [],
        mergedFacts: {},
        activeCount: 0,
        pendingCount: 0,
        inactiveCount: 0,
      };
      groupMap.set(compositeKey, bucket);
    }
    bucket.items.push(item);
    if (item.group_title && bucket.group_title === bucket.group_key) {
      bucket.group_title = item.group_title;
    }
    for (const [fk, fv] of Object.entries(item.structured_facts || {})) {
      if (fk === 'page_role') continue;
      if (bucket.mergedFacts[fk] === undefined && fv !== '' && fv !== false) {
        bucket.mergedFacts[fk] = fv;
      }
    }
    if (item.status === 'active') bucket.activeCount += 1;
    else if (item.status === 'pending_review') bucket.pendingCount += 1;
    else bucket.inactiveCount += 1;
  }
  for (const bucket of groupMap.values()) {
    if (bucket.category !== 'personnel_social_security') continue;
    const facts = materialDisplayFacts(bucket.items.find((item) => item.status === 'active') ?? bucket.items[0]);
    for (const key of PERSONNEL_FACT_KEYS) {
      delete bucket.mergedFacts[key];
      if (facts[key] != null) bucket.mergedFacts[key] = facts[key];
    }
  }
  return {
    groups: Array.from(groupMap.values()),
    standalone,
  };
});

const statusStats = computed(() => {
  if (health.value) return health.value.counts;
  return {
    total: materials.value.length,
    active: materials.value.filter((m) => m.status === 'active').length,
    pending_review: materials.value.filter((m) => m.status === 'pending_review').length,
    inactive: materials.value.filter((m) => m.status === 'inactive').length,
    groups: existingGroups.value.length,
    expired_active: 0,
    expiring_30d_active: 0,
  };
});

const selectedItems = computed(() => {
  const idSet = new Set(selectedIds.value);
  return materials.value.filter((m) => idSet.has(m.material_id));
});

const allFilteredSelected = computed(() => {
  if (!filteredMaterials.value.length) return false;
  const idSet = new Set(selectedIds.value);
  return filteredMaterials.value.every((m) => idSet.has(m.material_id));
});

function categoryTotalCount(category: MaterialCategory): number {
  const bucket = health.value?.category_counts?.[category];
  if (bucket) return bucket.active + bucket.pending_review + bucket.inactive;
  return materials.value.filter((m) => m.category === category).length;
}

function syncProfileDraft(data: CompanyProfile) {
  for (const field of PROFILE_FIELD_LIST) {
    profileDraft[field.key] = data.fields[field.key] || '';
  }
}

watch(
  () => uploadForm.category,
  (nextCat) => {
    uploadGroupPreset.value = '__new__';
    resetFactsObject(uploadFacts, nextCat);
  },
);

watch(uploadGroupPreset, (preset) => {
  if (preset === '__new__') return;
  const found = matchingCategoryGroups.value.find((g) => g.group_key === preset);
  if (found) {
    uploadForm.group_key = found.group_key;
    uploadForm.group_title = found.group_title;
  }
});

async function loadAll() {
  loading.value = true;
  loadError.value = '';
  try {
    const [prof, mats, libHealth, archive] = await Promise.all([
      api.getCompanyProfile(),
      api.listMaterials(),
      api.getLibraryHealth(),
      api.getCompanyArchiveSummary().catch(() => null),
    ]);
    profile.value = prof;
    syncProfileDraft(prof);
    materials.value = mats;
    health.value = libHealth;
    archiveSummary.value = archive;
    const validIds = new Set(mats.map((m) => m.material_id));
    selectedIds.value = selectedIds.value.filter((id) => validIds.has(id));
  } catch (err) {
    loadError.value = err instanceof ApiError ? err.message : '加载公司资料库失败。';
  } finally {
    loading.value = false;
  }
}

function handleReadinessClick(key: string) {
  if (key === 'profile_core') {
    activeTab.value = 'profile';
    return;
  }
  activeTab.value = 'materials';
  filterCategory.value = key;
  filterStatus.value = 'all';
}

function toggleSelectAllFiltered() {
  if (allFilteredSelected.value) {
    const filteredSet = new Set(filteredMaterials.value.map((m) => m.material_id));
    selectedIds.value = selectedIds.value.filter((id) => !filteredSet.has(id));
  } else {
    const merged = new Set(selectedIds.value);
    for (const m of filteredMaterials.value) merged.add(m.material_id);
    selectedIds.value = Array.from(merged);
  }
}

function selectAllPendingFiltered() {
  selectedIds.value = filteredMaterials.value
    .filter((m) => m.status === 'pending_review')
    .map((m) => m.material_id);
}

function toggleSelection(materialId: string) {
  if (selectedIds.value.includes(materialId)) {
    selectedIds.value = selectedIds.value.filter((id) => id !== materialId);
  } else {
    selectedIds.value = [...selectedIds.value, materialId];
  }
}

async function handleBatchStatus(targetStatus: MaterialStatus, explicitItems?: MaterialSummary[]) {
  if (!isSuperadmin.value || batchUpdating.value) return;
  const targets = explicitItems || selectedItems.value;
  if (!targets.length) return;
  batchUpdating.value = true;
  try {
    const res = await api.batchUpdateMaterialStatus({
      items: targets.map((m) => ({ material_id: m.material_id, expected_version: m.version })),
      status: targetStatus,
    });
    const label = MATERIAL_STATUS_META[targetStatus].label;
    toast.success(`批量更新成功（${res.updated_count} 份）`, `已全部设为「${label}」，新任务将使用最新快照。`);
    selectedIds.value = [];
    await loadAll();
  } catch (err) {
    toast.error('批量更新状态失败', err instanceof ApiError ? err.message : '部分资料版本已变动，请刷新重试。');
  } finally {
    batchUpdating.value = false;
  }
}

async function handleSaveProfile() {
  if (!isSuperadmin.value) return;
  const fields: Record<string, string> = {};
  const sources: Record<string, string> = {};
  const existingSources = profile.value.sources || {};
  const note = profileSourceNote.value.trim();

  for (const item of PROFILE_FIELD_LIST) {
    const val = (profileDraft[item.key] || '').trim();
    if (!val) continue;
    fields[item.key] = val;
    if (val === profile.value.fields[item.key] && existingSources[item.key]) {
      sources[item.key] = existingSources[item.key];
    } else if (note) {
      sources[item.key] = note;
    } else if (existingSources[item.key]) {
      sources[item.key] = existingSources[item.key];
    }
  }

  const missingSource = Object.keys(fields).some((k) => !sources[k]);
  if (missingSource && !note) {
    toast.warning('请填写来源说明', '所有已填公司事实均需记录明确原件或人工核对来源。');
    return;
  }

  savingProfile.value = true;
  try {
    const updated = await api.updateCompanyProfile({
      expected_revision: profile.value.revision,
      fields,
      sources,
      ...(note ? { source_note: note } : {}),
    });
    profile.value = updated;
    syncProfileDraft(updated);
    profileSourceNote.value = '';
    toast.success('公司基础档案已保存', `当前生效修订号：v${updated.revision}`);
    await loadAll();
  } catch (err) {
    toast.error('保存档案失败', err instanceof ApiError ? err.message : '请刷新后重试。');
  } finally {
    savingProfile.value = false;
  }
}

function openUploadModal(presetCategory?: MaterialCategory) {
  uploadFiles.value = [];
  uploadError.value = '';
  uploadProgressText.value = '';
  uploadGroupPreset.value = '__new__';
  uploadForm.name = '';
  uploadForm.category = presetCategory || (filterCategory.value !== 'all' ? (filterCategory.value as MaterialCategory) : 'business_license');
  uploadForm.status = 'pending_review';
  uploadForm.group_key = '';
  uploadForm.group_title = '';
  uploadForm.tagsText = '';
  uploadForm.valid_from = '';
  uploadForm.valid_through = '';
  uploadForm.pagesText = '';
  uploadForm.source_note = '';
  resetFactsObject(uploadFacts, uploadForm.category);
  showUploadModal.value = true;
}

function pickUploadFiles(list: FileList | null) {
  if (!list || !list.length) return;
  const picked = Array.from(list);
  uploadFiles.value = picked;
  uploadError.value = '';
  if (picked.length === 1 && !uploadForm.name.trim()) {
    uploadForm.name = picked[0].name.replace(/\.[^.]+$/, '');
  } else if (picked.length > 1 && !uploadForm.group_title.trim()) {
    uploadForm.group_title = picked[0].name.replace(/\.[^.]+$/, '').replace(/[_-]?\d+$/, '') || '新建成套资料';
  }
}

function onUploadFileChange(event: Event) {
  const input = event.target as HTMLInputElement;
  pickUploadFiles(input.files);
  input.value = '';
}

function onUploadDrop(event: DragEvent) {
  uploadDragging.value = false;
  pickUploadFiles(event.dataTransfer?.files || null);
}

async function handleUploadMaterial() {
  if (!uploadFiles.value.length) {
    uploadError.value = '请先选择要上传的原件文件（支持一次选择多个文件归入同一成套资料）。';
    return;
  }
  const isBatch = uploadFiles.value.length > 1;
  if (!isBatch && !uploadForm.name.trim()) {
    uploadError.value = '请填写资料名称。';
    return;
  }

  let groupKey = uploadForm.group_key.trim().toLowerCase();
  const groupTitle = uploadForm.group_title.trim();
  if (groupTitle && !groupKey) {
    groupKey = makeAutoGroupKey(uploadForm.category, groupTitle);
  }
  if (groupKey && !/^[a-z0-9][a-z0-9_-]{0,79}$/.test(groupKey)) {
    uploadError.value = '分组编号仅支持小写字母、数字、短横线或下划线（如 perf-jiuquan-2026）。';
    return;
  }

  const pages = !isBatch ? parsePages(uploadForm.pagesText) : null;
  const tags = parseTags(uploadForm.tagsText);
  const structuredFacts = collectStructuredFacts(uploadFacts, uploadForm.category);

  uploadError.value = '';
  uploading.value = true;
  let successCount = 0;
  try {
    for (let i = 0; i < uploadFiles.value.length; i += 1) {
      const file = uploadFiles.value[i];
      uploadProgressText.value = isBatch ? `正在上传 ${i + 1} / ${uploadFiles.value.length}：${file.name}` : '正在上传校验…';
      const displayName = isBatch
        ? file.name.replace(/\.[^.]+$/, '') || `${groupTitle || '资料'}-${i + 1}`
        : uploadForm.name.trim();
      const metadata: Record<string, unknown> = {
        name: displayName.slice(0, 200),
        category: uploadForm.category,
        status: uploadForm.status,
        tags,
        structured_facts: structuredFacts,
      };
      if (groupKey) metadata.group_key = groupKey;
      if (groupTitle) metadata.group_title = groupTitle;
      if (uploadForm.valid_from) metadata.valid_from = uploadForm.valid_from;
      if (uploadForm.valid_through) metadata.valid_through = uploadForm.valid_through;
      if (uploadForm.source_note.trim()) metadata.source_note = uploadForm.source_note.trim();
      if (pages) {
        metadata.selection = {
          pages,
          package_parts: [],
          crop_box_normalized: null,
          rotate_clockwise: 0,
        };
      }
      await api.uploadMaterial(file, metadata);
      successCount += 1;
    }
    showUploadModal.value = false;
    toast.success(
      isBatch ? `批量上传完成（${successCount} 份）` : '资料已上传入库',
      groupTitle ? `已归入成套资料「${groupTitle}」` : undefined,
    );
    await loadAll();
  } catch (err) {
    const msg = err instanceof ApiError ? err.message : '上传资料失败。';
    uploadError.value = successCount > 0 ? `已成功上传 ${successCount} 份，后续文件失败：${msg}` : msg;
    if (successCount > 0) await loadAll();
  } finally {
    uploading.value = false;
    uploadProgressText.value = '';
  }
}

function openPreview(item: MaterialSummary) {
  previewTarget.value = materialPreview(item);
}

function openDetail(materialId: string) {
  detailId.value = materialId;
}

function openDetailFromPreview(materialId: string) {
  previewTarget.value = null;
  openDetail(materialId);
}

async function handleQuickToggleStatus(item: MaterialSummary) {
  if (!isSuperadmin.value) return;
  const nextStatus: MaterialStatus = item.status === 'active' ? 'inactive' : 'active';
  try {
    await api.patchMaterial(item.material_id, {
      expected_version: item.version,
      status: nextStatus,
    });
    toast.success(
      nextStatus === 'active' ? '已启用该公共资料' : '已停用该公共资料',
      '新创建的标书任务将使用最新快照；历史任务不受影响。',
    );
    await loadAll();
  } catch (err) {
    toast.error('切换状态失败', err instanceof ApiError ? err.message : '请刷新重试。');
  }
}

async function handleQueueIngest(materialId: string, version: number) {
  if (!isSuperadmin.value) return;
  queueingIngest.value = true;
  try {
    await api.queueMaterialIngest(materialId, version);
    toast.success('已加入后台解析/OCR 队列', 'Worker 将异步读取原件并生成待核候选字段。');
    await loadAll();
  } catch (err) {
    toast.error('触发解析入队失败', err instanceof ApiError ? err.message : '请稍后重试。');
  } finally {
    queueingIngest.value = false;
  }
}

onMounted(loadAll);
</script>

<template>
  <div class="stack-md">
    <div class="page-header">
      <div>
        <div class="breadcrumb">标书制作工作台 / 公司档案中心</div>
        <h1 class="page-title">公司档案中心</h1>
        <p class="page-subtitle">
          全员共用的公司业绩、人员证书、资质与财务审计成套资料库；制作标书时自动按签章、发票与社保齐全度优先匹配。
        </p>
      </div>
      <div class="header-actions">
        <RouterLink to="/company/assistant" class="btn btn-primary">
          <Icon name="message" :size="15" />
          <span>档案智能助手</span>
        </RouterLink>
        <button type="button" class="btn btn-secondary" @click="loadAll" :disabled="loading">
          <Icon name="refresh" :size="15" />
          <span>刷新</span>
        </button>
        <button
          v-if="isSuperadmin"
          type="button"
          class="btn btn-secondary"
          data-testid="upload-material-btn"
          @click="openUploadModal()"
        >
          <Icon name="upload" :size="15" />
          <span>上传 / 批量入库</span>
        </button>
      </div>
    </div>

    <div v-if="loadError" class="banner banner-danger">
      <Icon name="alert" :size="16" />
      <span>{{ loadError }}</span>
    </div>

    <section v-if="!loadError" class="card" aria-labelledby="archive-summary-title">
      <div class="card-header">
        <div>
          <h2 id="archive-summary-title" class="card-title">公司成套资料概览</h2>
          <div v-if="archiveSummary?.archive_scope_note" class="subtle" style="font-size: 12px; margin-top: 2px">
            {{ archiveSummary.archive_scope_note }}
          </div>
        </div>
        <span v-if="archiveSummary" class="badge badge-info">已启用 {{ archiveSummary.total_groups }} 套资料</span>
      </div>
      <div v-if="archiveSummary" class="card-body">
        <div class="grid-3">
          <div class="kpi-tile">
            <div class="kpi-label">
              <span>公司业绩</span>
              <span class="badge badge-muted">按项目归套</span>
            </div>
            <div class="kpi-value mono">{{ archiveSummary.performances.total }}</div>
            <div class="kpi-sub">
              含合同签章 <strong class="mono" style="color: var(--success)">{{ archiveSummary.performances.with_contract_stamp }}</strong> ·
              含发票 <strong class="mono" style="color: var(--ink-primary)">{{ archiveSummary.performances.with_invoice }}</strong>
            </div>
          </div>
          <div class="kpi-tile">
            <div class="kpi-label">
              <span>在册人员档案</span>
              <span class="badge badge-success">含社保状态</span>
            </div>
            <div class="kpi-value mono">{{ archiveSummary.personnel.total }}</div>
            <div class="kpi-sub">
              含社保材料（日期待核）
              <strong class="mono" style="color: var(--success)">
                {{ archiveSummary.personnel.with_recent_social_security }} / {{ archiveSummary.personnel.total }}
              </strong>
            </div>
          </div>
          <div class="kpi-tile">
            <div class="kpi-label">
              <span>资质与财务审计</span>
              <span class="badge badge-brand">原件核验</span>
            </div>
            <div class="kpi-value mono">
              {{ archiveSummary.by_category.qualification_certificate ?? 0 }} /
              {{ archiveSummary.by_category.financial_audit ?? 0 }}
            </div>
            <div class="kpi-sub">资质体系证书 / 年度财务审计报告</div>
          </div>
        </div>
      </div>
      <div v-else class="card-body subtle" role="status">
        {{ loading ? '正在读取资料统计…' : '暂未获取资料统计，可刷新重试。' }}
      </div>
    </section>

    <!-- Top KPI strip -->
    <div class="grid-4">
      <div class="kpi-tile">
        <div class="kpi-label">公司档案修订</div>
        <div class="kpi-value mono">v{{ profile.revision }}</div>
        <div class="kpi-sub">
          {{ profile.fields.company_name || '尚未填写公司名称' }}
          <span v-if="health"> · 已填 {{ health.profile.filled_count }}/{{ health.profile.total_count }} 项</span>
        </div>
      </div>
      <div class="kpi-tile">
        <div class="kpi-label">全部文件与成套资料</div>
        <div class="kpi-value mono">
          {{ statusStats.total }}
          <span class="subtle" style="font-size: 14px; font-weight: 500">
            / {{ statusStats.groups }} 套
          </span>
        </div>
        <div class="kpi-sub">全员共用 · 制作标书时自动锁定版本</div>
      </div>
      <div class="kpi-tile">
        <div class="kpi-label">当前已启用</div>
        <div class="kpi-value mono" style="color: var(--success)">{{ statusStats.active }}</div>
        <div class="kpi-sub">做标书时会自动选用这些资料</div>
      </div>
      <div class="kpi-tile">
        <div class="kpi-label">待核对 / 到期预警</div>
        <div class="kpi-value mono">
          <span style="color: var(--warning)">{{ statusStats.pending_review }}</span>
          <span class="subtle" style="font-size: 15px"> / </span>
          <span
            :style="{
              color:
                statusStats.expired_active + statusStats.expiring_30d_active > 0
                  ? 'var(--danger)'
                  : 'var(--ink-muted)',
            }"
          >
            {{ statusStats.expired_active + statusStats.expiring_30d_active }}
          </span>
        </div>
        <div class="kpi-sub">待核对与已过期证照不自动参与匹配</div>
      </div>
    </div>

    <!-- Readiness strip -->
    <div v-if="health" class="card">
      <div class="card-header" style="padding: 11px 18px">
        <div style="display: flex; align-items: center; gap: 8px">
          <Icon name="shield" :size="15" />
          <span style="font-weight: 600; font-size: 13.5px">投标资料齐备度体检</span>
          <span class="subtle" style="font-size: 12px">点击任一项快速定位</span>
        </div>
        <button
          v-if="statusStats.expired_active + statusStats.expiring_30d_active > 0"
          type="button"
          class="btn btn-ghost btn-sm"
          style="color: var(--danger)"
          @click="activeTab = 'materials'; filterCategory = 'all'; filterStatus = 'expiring'"
        >
          查看 {{ statusStats.expired_active + statusStats.expiring_30d_active }} 项到期预警 →
        </button>
      </div>
      <div class="card-body" style="padding: 12px 18px 16px">
        <div class="readiness-grid">
          <button
            v-for="check in health.readiness_checks"
            :key="check.key"
            type="button"
            class="readiness-card"
            @click="handleReadinessClick(check.key)"
          >
            <span class="readiness-dot" :class="check.status" />
            <div>
              <div class="readiness-label">{{ check.label }}</div>
              <div class="readiness-summary">{{ check.summary }}</div>
            </div>
          </button>
        </div>

        <div
          v-if="health.expiring_items.length"
          class="banner banner-warning"
          style="margin-top: 12px; padding: 9px 13px"
        >
          <Icon name="clock" :size="15" />
          <div style="font-size: 12.5px">
            <strong>证照效期提醒：</strong>
            <span v-for="(exp, idx) in health.expiring_items.slice(0, 4)" :key="exp.material_id">
              <a href="#" @click.prevent="openDetail(exp.material_id)" style="font-weight: 600">
                {{ exp.group_title || exp.name }}
              </a>
              （{{ exp.days_remaining < 0 ? `已过期 ${Math.abs(exp.days_remaining)} 天` : `剩 ${exp.days_remaining} 天` }}）
              <span v-if="idx < Math.min(health.expiring_items.length, 4) - 1">；</span>
            </span>
          </div>
        </div>
      </div>
    </div>

    <div class="tabs">
      <button
        type="button"
        class="tab-btn"
        :class="{ active: activeTab === 'materials' }"
        @click="activeTab = 'materials'"
      >
        公共资料库（{{ materials.length }}）
      </button>
      <button
        type="button"
        class="tab-btn"
        :class="{ active: activeTab === 'profile' }"
        @click="activeTab = 'profile'"
      >
        固定公司基础档案（v{{ profile.revision }}）
      </button>
    </div>

    <!-- Tab 1: Materials -->
    <div v-if="activeTab === 'materials'" class="card">
      <div class="card-header" style="gap: 10px; flex-wrap: wrap">
        <div class="chip-row">
          <button
            type="button"
            class="chip"
            :class="{ active: filterCategory === 'all' }"
            @click="filterCategory = 'all'"
          >
            全部分类（{{ materials.length }}）
          </button>
          <button
            v-for="cat in MATERIAL_CATEGORIES"
            :key="cat.value"
            type="button"
            class="chip"
            :class="{ active: filterCategory === cat.value }"
            @click="filterCategory = cat.value"
          >
            {{ cat.label }}（{{ categoryTotalCount(cat.value) }}）
          </button>
        </div>

        <div class="filter-right" style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
          <template v-if="showPersonnelFilters">
            <select v-model="personnelFilters.employment_status" class="select" aria-label="在职状态筛选">
              <option value="all">全部在职状态</option>
              <option v-for="option in PERSONNEL_STATUS_OPTIONS.employment_status" :key="option.value" :value="option.value">{{ option.label }}</option>
            </select>
            <select v-model="personnelFilters.dispatch_status" class="select" aria-label="可派状态筛选">
              <option value="all">全部可派状态</option>
              <option v-for="option in PERSONNEL_STATUS_OPTIONS.dispatch_status" :key="option.value" :value="option.value">{{ option.label }}</option>
            </select>
          </template>
          <select v-model="filterStatus" class="select" style="width: 124px" aria-label="状态筛选">
            <option value="all">全部状态</option>
            <option value="active">已启用</option>
            <option value="pending_review">待核对</option>
            <option value="inactive">已停用</option>
            <option value="expiring">效期预警</option>
          </select>
          <input
            v-model="searchText"
            type="search"
            class="input"
            style="width: 220px"
            placeholder="搜名称、业主、人名、标签…"
          />
          <div class="view-toggle" role="group" aria-label="视图切换">
            <button
              type="button"
              :class="{ active: viewMode === 'grouped' }"
              @click="viewMode = 'grouped'"
            >
              按成套查看
            </button>
            <button
              type="button"
              :class="{ active: viewMode === 'table' }"
              @click="viewMode = 'table'"
            >
              按单页查看
            </button>
          </div>
        </div>
      </div>

      <!-- Superadmin batch review bar -->
      <div v-if="isSuperadmin && filteredMaterials.length" class="batch-bar">
        <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
          <label style="display: inline-flex; align-items: center; gap: 6px; font-size: 12.5px; cursor: pointer">
            <input type="checkbox" :checked="allFilteredSelected" @change="toggleSelectAllFiltered" />
            <span>全选当前（{{ filteredMaterials.length }}）</span>
          </label>
          <button
            v-if="filteredMaterials.some((m) => m.status === 'pending_review')"
            type="button"
            class="btn btn-secondary btn-sm"
            @click="selectAllPendingFiltered"
          >
            仅选待核对（{{ filteredMaterials.filter((m) => m.status === 'pending_review').length }}）
          </button>
          <span v-if="selectedItems.length" class="badge badge-brand">
            已选 {{ selectedItems.length }} 份
          </span>
        </div>
        <div v-if="selectedItems.length" style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
          <button
            type="button"
            class="btn btn-primary btn-sm"
            :disabled="batchUpdating"
            data-testid="batch-activate-btn"
            @click="handleBatchStatus('active')"
          >
            <Icon name="check" :size="13" />
            <span>批量启用</span>
          </button>
          <button
            type="button"
            class="btn btn-secondary btn-sm"
            :disabled="batchUpdating"
            @click="handleBatchStatus('inactive')"
          >
            批量停用
          </button>
          <button
            type="button"
            class="btn btn-secondary btn-sm"
            :disabled="batchUpdating"
            @click="handleBatchStatus('pending_review')"
          >
            置为待核
          </button>
          <button type="button" class="btn btn-ghost btn-sm" @click="selectedIds = []">清空选择</button>
        </div>
      </div>

      <div v-if="loading" class="empty-state">
        <span class="spinner" /> 正在加载公共资料…
      </div>
      <div v-else-if="!filteredMaterials.length" class="empty-state">
        暂无匹配的公共资料。{{ isSuperadmin ? '点击右上角「上传 / 批量入库」添加营业执照、资质、成套业绩或人员档案。' : '' }}
      </div>

      <!-- Grouped Pack View -->
      <div v-else-if="viewMode === 'grouped'" class="lib-group-list">
        <div
          v-for="bucket in groupedViewData.groups"
          :key="bucket.compositeKey"
          class="lib-group-card"
        >
          <div class="lib-group-head">
            <div style="flex: 1; min-width: 220px">
              <div class="lib-group-title-row">
                <span class="badge badge-brand">{{ categoryLabel(bucket.category) }}</span>
                <span class="lib-group-title">{{ bucket.group_title }}</span>
                <span class="badge badge-muted mono">{{ bucket.items.length }} 件</span>
                <span v-if="bucket.activeCount" class="badge badge-success">启用 {{ bucket.activeCount }}</span>
                <span v-if="bucket.pendingCount" class="badge badge-warning">待核 {{ bucket.pendingCount }}</span>
                <span v-if="bucket.inactiveCount" class="badge badge-muted">停用 {{ bucket.inactiveCount }}</span>
              </div>
              <div v-if="formatStructuredFactPills(bucket.mergedFacts).length" class="lib-fact-pills">
                <span
                  v-for="pill in formatStructuredFactPills(bucket.mergedFacts)"
                  :key="pill.key"
                  class="fact-pill"
                >
                  {{ pill.text }}
                </span>
              </div>
            </div>
            <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
              <button
                v-if="isSuperadmin && bucket.category === 'personnel_social_security'"
                type="button"
                class="btn btn-primary btn-sm"
                data-testid="edit-personnel-group-status-btn"
                @click="openPersonnelStatusModal(bucket)"
              >
                维护人员状态
              </button>
              <button
                v-if="isSuperadmin && bucket.activeCount < bucket.items.length"
                type="button"
                class="btn btn-secondary btn-sm"
                :disabled="batchUpdating"
                @click="handleBatchStatus('active', bucket.items)"
              >
                整套启用
              </button>
              <button
                v-if="isSuperadmin && bucket.activeCount > 0"
                type="button"
                class="btn btn-ghost btn-sm"
                :disabled="batchUpdating"
                @click="handleBatchStatus('inactive', bucket.items)"
              >
                整套停用
              </button>
              <button
                type="button"
                class="btn btn-ghost btn-sm"
                @click="collapsedGroups[bucket.compositeKey] = !collapsedGroups[bucket.compositeKey]"
              >
                {{ collapsedGroups[bucket.compositeKey] ? '展开明细' : '收起' }}
              </button>
            </div>
          </div>

          <div v-if="!collapsedGroups[bucket.compositeKey]" class="table-wrap">
            <table class="table">
              <tbody>
                <tr v-for="item in bucket.items" :key="item.material_id">
                  <td v-if="isSuperadmin" style="width: 34px; padding-right: 4px">
                    <input
                      type="checkbox"
                      :checked="selectedIds.includes(item.material_id)"
                      @change="toggleSelection(item.material_id)"
                    />
                  </td>
                  <td style="width: 58px; padding-right: 4px">
                    <button
                      type="button"
                      class="lib-thumb-btn"
                      :title="`预览 ${item.name}`"
                      @click="openPreview(item)"
                    >
                      <img
                        v-if="isImageFormat(item.format)"
                        :src="api.materialFileUrl(item.material_id, { version: item.version })"
                        :alt="item.name"
                        loading="lazy"
                      />
                      <span v-else class="mono" style="font-size: 11px; font-weight: 700">
                        {{ item.format.toUpperCase() }}
                      </span>
                    </button>
                  </td>
                  <td>
                    <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                      <span style="font-weight: 600">{{ item.name }}</span>
                      <span v-if="item.structured_facts?.page_role" class="fact-pill">
                        {{ item.structured_facts.page_role }}
                      </span>
                    </div>
                    <div class="subtle" style="font-size: 12px">
                      {{ item.filename }} · {{ formatBytes(item.size_bytes) }} ·
                      <span class="mono">v{{ item.version }}</span> ·
                      <span class="mono">{{ shortHash(item.sha256, 8) }}</span>
                    </div>
                  </td>
                  <td style="width: 96px">
                    <span class="badge" :class="`badge-${MATERIAL_STATUS_META[item.status].tone}`">
                      {{ MATERIAL_STATUS_META[item.status].label }}
                    </span>
                  </td>
                  <td style="width: 155px">
                    <div v-if="item.valid_from || item.valid_through" class="mono" style="font-size: 12px">
                      {{ item.valid_from || '起不限' }} ~ {{ item.valid_through || '长期' }}
                    </div>
                    <span v-else class="subtle" style="font-size: 12px">未标注效期</span>
                    <div v-if="validityBadge(item.valid_through)" style="margin-top: 3px">
                      <span class="badge" :class="`badge-${validityBadge(item.valid_through)!.tone}`">
                        {{ validityBadge(item.valid_through)!.label }}
                      </span>
                    </div>
                  </td>
                  <td style="width: 132px">
                    <span
                      v-if="item.ingest_status"
                      class="badge"
                      :class="`badge-${INGEST_STATUS_META[item.ingest_status]?.tone || 'muted'}`"
                    >
                      {{ INGEST_STATUS_META[item.ingest_status]?.label || item.ingest_status }}
                    </span>
                    <span v-else class="subtle" style="font-size: 12px">未识别</span>
                  </td>
                  <td style="text-align: right; white-space: nowrap">
                    <div style="display: inline-flex; gap: 5px">
                      <button type="button" class="btn btn-secondary btn-sm" @click="openPreview(item)">
                        <Icon name="eye" :size="13" />
                        <span>预览</span>
                      </button>
                      <button type="button" class="btn btn-secondary btn-sm" @click="openDetail(item.material_id)">
                        详情
                      </button>
                      <button
                        v-if="isSuperadmin"
                        type="button"
                        class="btn btn-ghost btn-sm"
                        @click="handleQuickToggleStatus(item)"
                      >
                        {{ item.status === 'active' ? '停用' : '启用' }}
                      </button>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <!-- Standalone ungrouped materials -->
        <div v-if="groupedViewData.standalone.length" class="lib-group-card">
          <div v-if="groupedViewData.groups.length" class="lib-group-head">
            <div class="lib-group-title-row">
              <span class="lib-group-title">独立单件资料</span>
              <span class="badge badge-muted mono">{{ groupedViewData.standalone.length }} 件</span>
            </div>
          </div>
          <div class="table-wrap">
            <table class="table">
              <thead>
                <tr>
                  <th v-if="isSuperadmin" style="width: 34px" />
                  <th style="width: 58px">原件</th>
                  <th>资料名称与关键信息</th>
                  <th>分类</th>
                  <th>启用状态</th>
                  <th>有效期</th>
                  <th>文字识别</th>
                  <th style="text-align: right">操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="item in groupedViewData.standalone" :key="item.material_id">
                  <td v-if="isSuperadmin" style="padding-right: 4px">
                    <input
                      type="checkbox"
                      :checked="selectedIds.includes(item.material_id)"
                      @change="toggleSelection(item.material_id)"
                    />
                  </td>
                  <td style="padding-right: 4px">
                    <button type="button" class="lib-thumb-btn" :title="`预览 ${item.name}`" @click="openPreview(item)">
                      <img
                        v-if="isImageFormat(item.format)"
                        :src="api.materialFileUrl(item.material_id, { version: item.version })"
                        :alt="item.name"
                        loading="lazy"
                      />
                      <span v-else class="mono" style="font-size: 11px; font-weight: 700">
                        {{ item.format.toUpperCase() }}
                      </span>
                    </button>
                  </td>
                  <td>
                    <div style="font-weight: 600">{{ item.name }}</div>
                    <div class="subtle" style="font-size: 12px">
                      {{ item.filename }} · {{ formatBytes(item.size_bytes) }} ·
                      <span class="mono">v{{ item.version }}</span> ·
                      <span class="mono">{{ shortHash(item.sha256, 8) }}</span>
                    </div>
                    <div v-if="formatStructuredFactPills(materialDisplayFacts(item)).length" class="lib-fact-pills">
                      <span
                        v-for="pill in formatStructuredFactPills(materialDisplayFacts(item))"
                        :key="pill.key"
                        class="fact-pill"
                      >
                        {{ pill.text }}
                      </span>
                    </div>
                    <div v-if="item.tags.length" class="chip-row" style="margin-top: 4px">
                      <span v-for="tag in item.tags" :key="tag" class="badge badge-muted">{{ tag }}</span>
                    </div>
                  </td>
                  <td><span class="badge badge-brand">{{ categoryLabel(item.category) }}</span></td>
                  <td>
                    <span class="badge" :class="`badge-${MATERIAL_STATUS_META[item.status].tone}`">
                      {{ MATERIAL_STATUS_META[item.status].label }}
                    </span>
                  </td>
                  <td>
                    <div v-if="item.valid_from || item.valid_through" class="mono" style="font-size: 12px">
                      {{ item.valid_from || '起不限' }} ~ {{ item.valid_through || '长期' }}
                    </div>
                    <span v-else class="subtle">未标注</span>
                    <div v-if="validityBadge(item.valid_through)" style="margin-top: 4px">
                      <span class="badge" :class="`badge-${validityBadge(item.valid_through)!.tone}`">
                        {{ validityBadge(item.valid_through)!.label }}
                      </span>
                    </div>
                  </td>
                  <td>
                    <span
                      v-if="item.ingest_status"
                      class="badge"
                      :class="`badge-${INGEST_STATUS_META[item.ingest_status]?.tone || 'muted'}`"
                    >
                      {{ INGEST_STATUS_META[item.ingest_status]?.label || item.ingest_status }}
                    </span>
                    <span v-else class="subtle">尚未识别文字</span>
                    <div v-if="item.ingest_error_code" class="mono" style="font-size: 11px; color: var(--danger)">
                      {{ item.ingest_error_code }}
                    </div>
                  </td>
                  <td style="text-align: right; white-space: nowrap">
                    <div style="display: inline-flex; gap: 5px">
                      <button type="button" class="btn btn-secondary btn-sm" @click="openPreview(item)">
                        <Icon name="eye" :size="13" />
                        <span>预览</span>
                      </button>
                      <button type="button" class="btn btn-secondary btn-sm" @click="openDetail(item.material_id)">
                        详情
                      </button>
                      <button
                        v-if="isSuperadmin"
                        type="button"
                        class="btn btn-secondary btn-sm"
                        @click="handleQueueIngest(item.material_id, item.version)"
                        :disabled="queueingIngest"
                      >
                        识别文字
                      </button>
                      <button
                        v-if="isSuperadmin"
                        type="button"
                        class="btn btn-ghost btn-sm"
                        @click="handleQuickToggleStatus(item)"
                      >
                        {{ item.status === 'active' ? '停用' : '启用' }}
                      </button>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <!-- Flat Table View -->
      <div v-else class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <th v-if="isSuperadmin" style="width: 34px" />
              <th style="width: 58px">原件</th>
              <th>资料名称、所属成套资料与关键信息</th>
              <th>分类</th>
              <th>启用状态</th>
              <th>有效期</th>
              <th>文字识别</th>
              <th style="text-align: right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in filteredMaterials" :key="item.material_id">
              <td v-if="isSuperadmin" style="padding-right: 4px">
                <input
                  type="checkbox"
                  :checked="selectedIds.includes(item.material_id)"
                  @change="toggleSelection(item.material_id)"
                />
              </td>
              <td style="padding-right: 4px">
                <button type="button" class="lib-thumb-btn" :title="`预览 ${item.name}`" @click="openPreview(item)">
                  <img
                    v-if="isImageFormat(item.format)"
                    :src="api.materialFileUrl(item.material_id, { version: item.version })"
                    :alt="item.name"
                    loading="lazy"
                  />
                  <span v-else class="mono" style="font-size: 11px; font-weight: 700">
                    {{ item.format.toUpperCase() }}
                  </span>
                </button>
              </td>
              <td>
                <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                  <span style="font-weight: 600">{{ item.name }}</span>
                  <span v-if="item.group_title || item.group_key" class="badge badge-info">
                    成套：{{ item.group_title || item.group_key }}
                  </span>
                </div>
                <div class="subtle" style="font-size: 12px">
                  {{ item.filename }} · {{ formatBytes(item.size_bytes) }} ·
                  <span class="mono">v{{ item.version }}</span> ·
                  <span class="mono">{{ shortHash(item.sha256, 8) }}</span>
                </div>
                <div v-if="formatStructuredFactPills(materialDisplayFacts(item)).length" class="lib-fact-pills">
                  <span
                    v-for="pill in formatStructuredFactPills(materialDisplayFacts(item))"
                    :key="pill.key"
                    class="fact-pill"
                  >
                    {{ pill.text }}
                  </span>
                </div>
                <div v-if="item.tags.length" class="chip-row" style="margin-top: 4px">
                  <span v-for="tag in item.tags" :key="tag" class="badge badge-muted">{{ tag }}</span>
                </div>
              </td>
              <td><span class="badge badge-brand">{{ categoryLabel(item.category) }}</span></td>
              <td>
                <span class="badge" :class="`badge-${MATERIAL_STATUS_META[item.status].tone}`">
                  {{ MATERIAL_STATUS_META[item.status].label }}
                </span>
              </td>
              <td>
                <div v-if="item.valid_from || item.valid_through" class="mono" style="font-size: 12px">
                  {{ item.valid_from || '起不限' }} ~ {{ item.valid_through || '长期' }}
                </div>
                <span v-else class="subtle">未标注</span>
                <div v-if="validityBadge(item.valid_through)" style="margin-top: 4px">
                  <span class="badge" :class="`badge-${validityBadge(item.valid_through)!.tone}`">
                    {{ validityBadge(item.valid_through)!.label }}
                  </span>
                </div>
              </td>
              <td>
                <span
                  v-if="item.ingest_status"
                  class="badge"
                  :class="`badge-${INGEST_STATUS_META[item.ingest_status]?.tone || 'muted'}`"
                >
                  {{ INGEST_STATUS_META[item.ingest_status]?.label || item.ingest_status }}
                </span>
                <span v-else class="subtle">尚未入库解析</span>
                <div v-if="item.ingest_error_code" class="mono" style="font-size: 11px; color: var(--danger)">
                  {{ item.ingest_error_code }}
                </div>
              </td>
              <td style="text-align: right; white-space: nowrap">
                <div style="display: inline-flex; gap: 5px">
                  <button type="button" class="btn btn-secondary btn-sm" @click="openPreview(item)">
                    <Icon name="eye" :size="13" />
                    <span>预览</span>
                  </button>
                  <button type="button" class="btn btn-secondary btn-sm" @click="openDetail(item.material_id)">
                    详情
                  </button>
                  <button
                    v-if="isSuperadmin"
                    type="button"
                    class="btn btn-secondary btn-sm"
                    @click="handleQueueIngest(item.material_id, item.version)"
                    :disabled="queueingIngest"
                  >
                    识别文字
                  </button>
                  <button
                    v-if="isSuperadmin"
                    type="button"
                    class="btn btn-ghost btn-sm"
                    @click="handleQuickToggleStatus(item)"
                  >
                    {{ item.status === 'active' ? '停用' : '启用' }}
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Tab 2: Fixed Company Profile -->
    <div v-else class="card">
      <div class="card-header">
        <div>
          <h2 class="card-title">固定公司基础档案</h2>
          <div class="subtle" style="font-size: 12.5px; margin-top: 2px">
            所有已填写字段均记录来源，制作标书时自动填入对应位置，未填字段保留待补。
          </div>
        </div>
        <span class="badge badge-brand mono">修订 v{{ profile.revision }}</span>
      </div>

      <div class="card-body stack-md">
        <div v-if="!isSuperadmin" class="banner banner-info">
          <Icon name="shield" :size="16" />
          <span>当前为成员只读视图，仅展示基础识别摘要。如需修改公司档案，请联系超级管理员。</span>
        </div>

        <form v-if="isSuperadmin" class="stack-md" @submit.prevent="handleSaveProfile">
          <div v-for="section in PROFILE_SECTIONS" :key="section.key" class="profile-section-card">
            <h3 class="profile-section-title">{{ section.title }}</h3>
            <div class="grid-2">
              <div
                v-for="field in PROFILE_FIELD_LIST.filter((f) => f.section === section.key)"
                :key="field.key"
                class="field"
              >
                <label class="field-label" :for="`prof-${field.key}`">
                  {{ field.label }}
                  <span v-if="field.core && !profileDraft[field.key]" style="color: var(--warning); font-weight: 500">
                    （推荐填写）
                  </span>
                </label>
                <input
                  :id="`prof-${field.key}`"
                  v-model="profileDraft[field.key]"
                  class="input"
                  type="text"
                  :placeholder="field.placeholder"
                />
                <span v-if="profile.sources?.[field.key]" class="field-hint">
                  当前来源：{{ profile.sources[field.key] }}
                </span>
              </div>
            </div>
          </div>

          <div class="field">
            <label class="field-label" for="prof-source-note">本次修订来源说明（新增或修改字段时必填）</label>
            <input
              id="prof-source-note"
              v-model="profileSourceNote"
              class="input"
              type="text"
              placeholder="例如：核对 2026 年营业执照副本、基本户开户许可证及财务纳税证明原件"
            />
          </div>

          <div style="display: flex; justify-content: flex-end; gap: 10px">
            <button type="button" class="btn btn-secondary" @click="syncProfileDraft(profile)">
              还原未保存修改
            </button>
            <button type="submit" class="btn btn-primary" :disabled="savingProfile">
              <span v-if="savingProfile" class="spinner" />
              <span>保存为修订 v{{ profile.revision + 1 }}</span>
            </button>
          </div>
        </form>

        <div v-else class="grid-2">
          <div class="kpi-tile">
            <div class="kpi-label">公司名称</div>
            <div style="font-size: 16px; font-weight: 600; margin-top: 6px">
              {{ profile.fields.company_name || '尚未维护' }}
            </div>
          </div>
          <div class="kpi-tile">
            <div class="kpi-label">统一社会信用代码</div>
            <div class="mono" style="font-size: 16px; font-weight: 600; margin-top: 6px">
              {{ profile.fields.unified_social_credit_code || '尚未维护' }}
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Upload / Batch Upload Material Modal -->
    <div v-if="showUploadModal" class="modal-backdrop" @click.self="showUploadModal = false">
      <div class="modal-panel wide">
        <div class="modal-header">
          <h3 class="card-title">上传公司公共资料（支持多文件归入同一成套资料）</h3>
          <button type="button" class="btn btn-ghost btn-sm" @click="showUploadModal = false">
            <Icon name="x" :size="16" />
          </button>
        </div>
        <div class="modal-body stack-md">
          <div v-if="uploadError" class="banner banner-danger" role="alert">
            <Icon name="alert" :size="16" />
            <span>{{ uploadError }}</span>
          </div>

          <div
            class="dropzone"
            :class="{ dragging: uploadDragging }"
            @dragover.prevent="uploadDragging = true"
            @dragleave.prevent="uploadDragging = false"
            @drop.prevent="onUploadDrop"
            @click="($refs.matFileInput as HTMLInputElement)?.click()"
          >
            <input
              ref="matFileInput"
              type="file"
              multiple
              accept=".pdf,.docx,.xlsx,.png,.jpg,.jpeg"
              style="display: none"
              @change="onUploadFileChange"
            />
            <Icon name="upload" :size="24" />
            <div style="font-weight: 600; margin-top: 6px">
              {{
                uploadFiles.length === 0
                  ? '点击或拖拽上传原件文件（可一次多选整套合同/人员证件图）'
                  : uploadFiles.length === 1
                    ? uploadFiles[0].name
                    : `已选择 ${uploadFiles.length} 个文件`
              }}
            </div>
            <div class="subtle" style="font-size: 12px; margin-top: 4px">
              {{
                uploadFiles.length === 1
                  ? formatBytes(uploadFiles[0].size)
                  : uploadFiles.length > 1
                    ? uploadFiles.slice(0, 4).map((f) => f.name).join('、') + (uploadFiles.length > 4 ? ' 等' : '')
                    : '支持未加密 PDF、DOCX、XLSX、PNG、JPG（拒绝宏与压缩包）'
              }}
            </div>
          </div>

          <div class="grid-3">
            <div class="field">
              <label class="field-label">资料分类 *</label>
              <select v-model="uploadForm.category" class="select">
                <option v-for="c in MATERIAL_CATEGORIES" :key="c.value" :value="c.value">
                  {{ c.label }}
                </option>
              </select>
            </div>
            <div class="field">
              <label class="field-label">{{ uploadFiles.length > 1 ? '单件命名方式' : '资料名称 *' }}</label>
              <input
                v-if="uploadFiles.length <= 1"
                v-model="uploadForm.name"
                class="input"
                placeholder="例如：营业执照副本（2026）"
              />
              <input
                v-else
                class="input"
                disabled
                value="自动采用各原件文件名"
              />
            </div>
            <div class="field">
              <label class="field-label">初始状态</label>
              <select v-model="uploadForm.status" class="select">
                <option value="pending_review">待核对（推荐）</option>
                <option value="active">立即启用</option>
                <option value="inactive">暂不启用</option>
              </select>
            </div>
          </div>

          <!-- Grouping block -->
          <div class="profile-section-card stack-sm">
            <div class="profile-section-title" style="margin-bottom: 4px">
              成套资料分组（可选：把同一份业绩多页图或同一人多本证书归为一套管理）
            </div>
            <div class="grid-3">
              <div class="field">
                <label class="field-label">归入已有成套资料</label>
                <select v-model="uploadGroupPreset" class="select">
                  <option value="__new__">不选 / 新建成套资料</option>
                  <option v-for="g in matchingCategoryGroups" :key="g.group_key" :value="g.group_key">
                    {{ g.group_title }}（{{ g.count }} 件）
                  </option>
                </select>
              </div>
              <div class="field">
                <label class="field-label">成套资料名称</label>
                <input
                  v-model="uploadForm.group_title"
                  class="input"
                  placeholder="例如：2025 酒泉阴保运维合同 / 张三-项目负责人"
                />
              </div>
              <div class="field">
                <label class="field-label">分组编号（留空自动生成）</label>
                <input
                  v-model="uploadForm.group_key"
                  class="input mono"
                  placeholder="例如：perf-jiuquan-2025"
                />
              </div>
            </div>
          </div>

          <!-- Dynamic structured facts for chosen category -->
          <div class="profile-section-card stack-sm">
            <div class="profile-section-title" style="margin-bottom: 4px">
              {{ categoryLabel(uploadForm.category) }} · 关键筛选信息（选填，方便做标书时精准查找）
            </div>
            <div class="grid-2">
              <div
                v-for="spec in STRUCTURED_FACT_SCHEMAS[uploadForm.category]"
                :key="spec.key"
                class="field"
              >
                <label v-if="spec.kind === 'boolean'" class="checkbox-line" style="margin-top: 22px">
                  <input v-model="uploadFacts[spec.key]" type="checkbox" />
                  <span>{{ spec.label }}</span>
                </label>
                <template v-else>
                  <label class="field-label" :for="`upload-fact-${spec.key}`">{{ spec.label }}</label>
                  <select v-if="spec.kind === 'select'" :id="`upload-fact-${spec.key}`" v-model="uploadFacts[spec.key]" class="select">
                    <option v-for="option in spec.options" :key="option.value" :value="option.value">{{ option.label }}</option>
                  </select>
                  <input
                    v-else
                    :id="`upload-fact-${spec.key}`"
                    v-model="uploadFacts[spec.key]"
                    class="input"
                    :type="spec.kind"
                    :step="spec.kind === 'number' ? 'any' : undefined"
                    :maxlength="spec.maxLength"
                    :placeholder="spec.placeholder"
                  />
                </template>
              </div>
            </div>
          </div>

          <div class="grid-3">
            <div class="field">
              <label class="field-label">有效期起</label>
              <input v-model="uploadForm.valid_from" class="input" type="date" />
            </div>
            <div class="field">
              <label class="field-label">有效期至</label>
              <input v-model="uploadForm.valid_through" class="input" type="date" />
            </div>
            <div class="field">
              <label class="field-label">检索标签（逗号分隔）</label>
              <input v-model="uploadForm.tagsText" class="input" placeholder="例如：阴保, 壹级资质, 国家管网" />
            </div>
          </div>

          <div class="grid-2">
            <div v-if="uploadFiles.length <= 1" class="field">
              <label class="field-label">PDF 选定物理页（可选）</label>
              <input v-model="uploadForm.pagesText" class="input" placeholder="例如：1 或 1,2,3" />
            </div>
            <div class="field">
              <label class="field-label">来源备注（可选）</label>
              <input v-model="uploadForm.source_note" class="input" placeholder="说明文件来源或适用范围" />
            </div>
          </div>
        </div>
        <div class="modal-footer">
          <span v-if="uploadProgressText" class="subtle" style="margin-right: auto; font-size: 12.5px">
            {{ uploadProgressText }}
          </span>
          <button type="button" class="btn btn-secondary" @click="showUploadModal = false">取消</button>
          <button type="button" class="btn btn-primary" :disabled="uploading" @click="handleUploadMaterial">
            <span v-if="uploading" class="spinner" />
            <span>{{ uploading ? '上传处理中…' : uploadFiles.length > 1 ? `确认批量上传（${uploadFiles.length} 份）` : '确认上传' }}</span>
          </button>
        </div>
      </div>
    </div>

    <!-- Personnel Package Status Modal -->
    <div
      v-if="personnelStatusTarget"
      class="modal-backdrop"
      @click.self="personnelStatusTarget = null"
    >
      <div class="modal-panel" style="max-width: 520px" role="dialog" aria-modal="true" aria-label="维护人员状态">
        <div class="modal-header">
          <div>
            <h3 class="card-title">维护人员状态 · {{ personnelStatusTarget.group_title }}</h3>
            <div class="subtle" style="font-size: 12px; margin-top: 2px">
              保存后将一次性同步到该人员整套 {{ personnelStatusTarget.items.length }} 件资料并刷新检索索引
            </div>
          </div>
          <button type="button" class="btn btn-ghost btn-sm" @click="personnelStatusTarget = null">
            <Icon name="x" :size="16" />
          </button>
        </div>
        <div class="modal-body stack-md">
          <div v-if="personnelStatusError" class="banner banner-danger" role="alert">
            {{ personnelStatusError }}
          </div>
          <div class="grid-2">
            <div class="field">
              <label class="field-label" for="group-emp-status">在职状态</label>
              <select id="group-emp-status" v-model="personnelStatusForm.employment_status" class="select">
                <option v-for="opt in PERSONNEL_STATUS_OPTIONS.employment_status" :key="opt.value" :value="opt.value">
                  {{ opt.label }}
                </option>
              </select>
            </div>
            <div class="field">
              <label class="field-label" for="group-disp-status">当前可派状态</label>
              <select id="group-disp-status" v-model="personnelStatusForm.dispatch_status" class="select">
                <option v-for="opt in PERSONNEL_STATUS_OPTIONS.dispatch_status" :key="opt.value" :value="opt.value">
                  {{ opt.label }}
                </option>
              </select>
            </div>
          </div>
          <div class="grid-2">
            <div class="field">
              <label class="field-label" for="group-curr-proj">当前在建 / 占用项目</label>
              <input
                id="group-curr-proj"
                v-model="personnelStatusForm.current_project"
                class="input"
                maxlength="200"
                placeholder="在建占用时填写项目名称，清空则清除"
              />
            </div>
            <div class="field">
              <label class="field-label" for="group-avail-after">预计释放日期</label>
              <input
                id="group-avail-after"
                v-model="personnelStatusForm.available_after"
                class="input"
                type="date"
              />
            </div>
          </div>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn btn-secondary" @click="personnelStatusTarget = null">取消</button>
          <button
            type="button"
            class="btn btn-primary"
            :disabled="savingPersonnelStatus"
            @click="handleSavePersonnelGroupStatus"
          >
            <span v-if="savingPersonnelStatus" class="spinner" />
            <span>{{ savingPersonnelStatus ? '正在同步整套…' : '保存并同步整套资料' }}</span>
          </button>
        </div>
      </div>
    </div>

    <!-- Online Preview Lightbox Modal -->
    <CompanyMaterialDetailModal
      v-if="detailId"
      :material-id="detailId"
      :active="!previewTarget"
      editable
      @close="detailId = null"
      @select="openDetail"
      @preview="previewTarget = $event"
      @updated="loadAll"
    />
    <CompanyMaterialPreviewModal
      v-if="previewTarget"
      :target="previewTarget"
      @close="previewTarget = null"
      @detail="openDetailFromPreview"
    />
  </div>
</template>
