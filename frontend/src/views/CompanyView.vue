<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue';
import { Dropdown, Input, Menu, MenuItem, Segmented, Select } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type {
  ArchiveEntityPagesResponse,
  ArchiveEntitySummary,
  CompanyArchiveSummary,
  CompanyProfile,
  LibraryHealth,
  MaterialCategory,
  MaterialStatus,
  MaterialSummary,
  PersonnelComplianceAlertsResponse,
  StructuredFactValue,
} from '@/api/types';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import {
  MATERIAL_CATEGORIES,
  MATERIAL_STATUS_META,
  PERSONNEL_FACT_KEYS,
  PERSONNEL_STATUS_OPTIONS,
  PROFILE_FIELD_LIST,
  STRUCTURED_FACT_SCHEMAS,
  categoryLabel,
  formatStructuredFactPills,
  validityBadge,
} from '@/utils/format';
import Icon from '@/components/Icon.vue';
import CompanyMaterialDetailModal from '@/components/CompanyMaterialDetailModal.vue';
import CompanyMaterialPreviewModal from '@/components/CompanyMaterialPreviewModal.vue';
import {
  collectStructuredFacts,
  makeAutoGroupKey,
  materialDisplayFacts,
  parsePages,
  parseTags,
  resetFactsObject,
} from '@/utils/materialFields';
import { type MaterialPreview, materialPreview } from '@/utils/materialPreview';
import { inferFilenameHints, mergePerFileHints } from '@/utils/filenameHints';

const { isSuperadmin } = useAuth();
const toast = useToast();

const activeTab = ref<'materials' | 'profile'>('materials');
const loading = ref(true);
const loadError = ref('');
const showHealthDrawer = ref(false);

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
const showPersonnelFilters = computed(() => filterCategory.value === 'personnel_social_security');
const searchText = ref('');
const debouncedSearch = ref('');
let searchDebounceTimer: ReturnType<typeof setTimeout> | undefined;
const TABLE_PAGE_SIZE = 50;
const GROUP_PAGE_SIZE = 40;
const visibleTableCount = ref(TABLE_PAGE_SIZE);
const visibleGroupCount = ref(GROUP_PAGE_SIZE);

watch(searchText, (val) => {
  clearTimeout(searchDebounceTimer);
  searchDebounceTimer = setTimeout(() => {
    debouncedSearch.value = val;
  }, 180);
});

onBeforeUnmount(() => {
  clearTimeout(searchDebounceTimer);
});

const viewMode = ref<'grouped' | 'table' | 'entities'>('grouped');
const LARGE_ARCHIVE_THRESHOLD = 500;
const entityItems = ref<ArchiveEntitySummary[]>([]);
const entityTotal = ref(0);
const entityPage = ref(1);
const entityPageSize = ref(50);
const entityLoading = ref(false);
const entityExpanded = reactive<Record<string, boolean>>({});
const entityPagesCache = reactive<Record<string, ArchiveEntityPagesResponse | undefined>>({});
const entityPagesLoading = reactive<Record<string, boolean>>({});
const personnelAlerts = ref<PersonnelComplianceAlertsResponse | null>(null);
const showPersonnelAlertsDetail = ref(false);

interface EditableSubItemRow {
  sub_item_id: string | null;
  discipline_tag: string;
  title_or_summary: string;
  amount_wan: string;
  source_pages_text: string;
  source_quote: string;
}
const subItemsModal = reactive<{
  open: boolean;
  entityId: string;
  title: string;
  loading: boolean;
  saving: boolean;
  rows: EditableSubItemRow[];
}>({
  open: false,
  entityId: '',
  title: '',
  loading: false,
  saving: false,
  rows: [],
});

const personnelAlertUrgentCount = computed(() => {
  const s = personnelAlerts.value?.summary;
  if (!s) return 0;
  return s.expired_certs + s.expiring_30 + s.expiring_60 + s.expiring_90 + s.ss_gap_count + s.ss_stale_count + s.ss_missing_count;
});

function entityIdForPerformanceBucket(bucket: { group_key: string | null; items: MaterialSummary[] }): string {
  if (bucket.group_key) return `library-group-performance_contract-${bucket.group_key}`;
  return `library-single-${bucket.items[0]?.material_id || ''}`;
}

async function openSubItemsModal(entityId: string, title: string) {
  if (!entityId) return;
  subItemsModal.open = true;
  subItemsModal.entityId = entityId;
  subItemsModal.title = title;
  subItemsModal.loading = true;
  subItemsModal.rows = [];
  try {
    const resp = await api.getArchiveEntityPages(entityId, { page: 1, page_size: 20 });
    entityPagesCache[entityId] = resp;
    subItemsModal.rows = resp.sub_items.map((si) => ({
      sub_item_id: si.sub_item_id,
      discipline_tag: si.discipline_tag || '',
      title_or_summary: si.title_or_summary || '',
      amount_wan: si.amount_wan != null ? String(si.amount_wan) : '',
      source_pages_text: (si.source_pages || []).join(','),
      source_quote: si.source_quote || '',
    }));
  } catch (err) {
    toast.error(err instanceof ApiError ? err.message : '加载综合合同分项失败。');
    subItemsModal.open = false;
  } finally {
    subItemsModal.loading = false;
  }
}

function addSubItemRow() {
  subItemsModal.rows.push({
    sub_item_id: null,
    discipline_tag: '',
    title_or_summary: '',
    amount_wan: '',
    source_pages_text: '',
    source_quote: '',
  });
}

function removeSubItemRow(index: number) {
  subItemsModal.rows.splice(index, 1);
}

function parsePageList(text: string): number[] {
  const out: number[] = [];
  for (const part of text.split(/[,，、\s]+/u)) {
    const n = Number.parseInt(part.trim(), 10);
    if (Number.isInteger(n) && n >= 1 && !out.includes(n)) out.push(n);
  }
  return out;
}

async function handleSaveSubItems() {
  if (subItemsModal.saving || !subItemsModal.entityId) return;
  let cleaned: Array<{
    sub_item_id: string | null;
    discipline_tag: string | null;
    title_or_summary: string;
    amount_wan: number | null;
    source_pages: number[];
    source_quote: string | null;
  }>;
  try {
    cleaned = subItemsModal.rows
      .map((row) => {
        const summary = row.title_or_summary.trim();
        if (!summary) return null;
        const amtRaw = row.amount_wan.trim();
        const amt = amtRaw === '' ? null : Number(amtRaw);
        if (amt !== null && (!Number.isFinite(amt) || amt < 0)) {
          throw new Error(`分项金额格式无效：${amtRaw}`);
        }
        return {
          sub_item_id: row.sub_item_id || null,
          discipline_tag: row.discipline_tag.trim() || null,
          title_or_summary: summary,
          amount_wan: amt,
          source_pages: parsePageList(row.source_pages_text),
          source_quote: row.source_quote.trim() || null,
        };
      })
      .filter((x): x is NonNullable<typeof x> => x !== null);
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '分项格式有误。');
    return;
  }

  subItemsModal.saving = true;
  try {
    const res = await api.replaceArchiveEntitySubItems(subItemsModal.entityId, cleaned);
    if (entityPagesCache[subItemsModal.entityId]) {
      entityPagesCache[subItemsModal.entityId] = {
        ...entityPagesCache[subItemsModal.entityId]!,
        sub_items: res.sub_items,
      };
    }
    toast.success(`已保存 ${res.count} 条综合合同分项并同步多粒度检索向量。`);
    subItemsModal.open = false;
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '保存综合合同分项失败。');
  } finally {
    subItemsModal.saving = false;
  }
}

function focusPersonFromAlert(personName: string, materialId: string | null) {
  if (materialId) {
    openDetail(materialId);
    return;
  }
  activeTab.value = 'materials';
  filterCategory.value = 'personnel_social_security';
  filterStatus.value = 'active';
  searchText.value = personName;
  debouncedSearch.value = personName;
  showHealthDrawer.value = false;
}
const MISSING_FLAG_LABELS: Record<string, string> = {
  expired: '已过期',
  contract_stamp: '缺签章',
  acceptance: '缺验收',
  invoice: '缺发票',
  amount_wan: '缺金额',
  signed_year: '缺年份',
  client_name: '缺业主',
  social_security: '缺社保',
  labor_contract: '缺劳动合同',
  person_name: '缺姓名',
  valid_through: '缺效期',
};
// Collapsed by default to keep initial scan calm and avoid eager full-library thumbnail loading.
const expandedGroups = reactive<Record<string, boolean>>({});

// Batch selection state (shown only on demand)
const batchMode = ref(false);
const selectedIds = ref<string[]>([]);
const batchUpdating = ref(false);
const showBatchBar = computed(() => isSuperadmin.value && (batchMode.value || selectedIds.value.length > 0));

const previewTarget = ref<MaterialPreview | null>(null);
const detailId = ref<string | null>(null);

// Rename group modal
const renameTarget = ref<MaterialGroupBucket | null>(null);
const renameTitle = ref('');
const renameError = ref('');
const renamingGroup = ref(false);

// Personnel package status modal
const personnelStatusTarget = ref<MaterialGroupBucket | null>(null);
const personnelStatusForm = reactive({
  employment_status: 'unknown',
  dispatch_status: 'unknown',
  current_project: '',
  available_after: '',
});
const savingPersonnelStatus = ref(false);
const personnelStatusError = ref('');

// Upload modal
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

const SHORT_CATEGORY_LABELS: Record<MaterialCategory, string> = {
  business_license: '营业执照',
  qualification_certificate: '资质证书',
  personnel_social_security: '人员与社保',
  performance_contract: '业绩合同',
  financial_audit: '财务审计',
  technical_reference: '参考方案',
  other: '其他',
};

const statusFilterOptions = [
  { value: 'all', label: '全部状态' },
  { value: 'active', label: '已启用' },
  { value: 'pending_review', label: '待核对' },
  { value: 'inactive', label: '已停用' },
  { value: 'expiring', label: '效期预警' },
];

const employmentFilterOptions = [
  { value: 'all', label: '全部在职' },
  ...PERSONNEL_STATUS_OPTIONS.employment_status,
];

const dispatchFilterOptions = [
  { value: 'all', label: '全部可派' },
  ...PERSONNEL_STATUS_OPTIONS.dispatch_status,
];

const viewModeOptions = [
  { value: 'grouped', label: '成套' },
  { value: 'table', label: '单页' },
  { value: 'entities', label: '分页主档' },
];

const PROFILE_SECTIONS: Array<{ key: 'identity' | 'contact' | 'banking'; title: string }> = [
  { key: 'identity', title: '主体证照与企业属性' },
  { key: 'contact', title: '投标常用联系信息' },
  { key: 'banking', title: '基本存款账户与开票信息' },
];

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
  expiringCount: number;
  certSummary: string;
  earliestValidThrough: string | null;
  flags: {
    stamp: boolean;
    invoice: boolean;
    acceptance: boolean;
    social: boolean;
    labor: boolean;
  };
}

function shortCategoryLabel(cat: MaterialCategory): string {
  return SHORT_CATEGORY_LABELS[cat] || categoryLabel(cat);
}

function isImageFormat(fmt: string): boolean {
  return fmt === 'png' || fmt === 'jpeg' || fmt === 'jpg';
}

function isExpiringOrExpired(item: MaterialSummary): boolean {
  return Boolean(item.valid_through && validityBadge(item.valid_through));
}

function thumbUrl(item: MaterialSummary): string {
  return api.materialFileUrl(item.material_id, { version: item.version, thumb: true });
}

function toggleExpand(compositeKey: string) {
  expandedGroups[compositeKey] = !expandedGroups[compositeKey];
}

const existingGroups = computed(() => {
  const map = new Map<string, { category: MaterialCategory; group_key: string; group_title: string; count: number }>();
  for (const item of materials.value) {
    if (!item.group_key || item.status === 'inactive') continue;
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

const materialSearchMeta = computed(() => {
  const map = new Map<string, { facts: Record<string, StructuredFactValue>; blob: string }>();
  for (const item of materials.value) {
    const facts = materialDisplayFacts(item);
    const parts = [
      item.name,
      item.filename,
      item.group_title || '',
      item.group_key || '',
      ...item.tags,
      ...Object.values(facts).map((v) => (Array.isArray(v) ? v.join(' ') : String(v))),
      ...formatStructuredFactPills(facts).map((pill) => pill.text),
    ];
    map.set(item.material_id, { facts, blob: parts.join(' ').toLowerCase() });
  }
  return map;
});

const filteredMaterials = computed(() => {
  const q = debouncedSearch.value.trim().toLowerCase();
  const metaMap = materialSearchMeta.value;
  return materials.value.filter((item) => {
    if (filterCategory.value !== 'all' && item.category !== filterCategory.value) return false;
    if (filterStatus.value === 'expiring') {
      if (!isExpiringOrExpired(item)) return false;
    } else if (filterStatus.value !== 'all' && item.status !== filterStatus.value) {
      return false;
    }
    const meta = metaMap.get(item.material_id);
    const facts = meta ? meta.facts : materialDisplayFacts(item);
    if (
      showPersonnelFilters.value &&
      Object.entries(personnelFilters).some(
        ([key, value]) => value !== 'all' && (item.category !== 'personnel_social_security' || facts[key] !== value),
      )
    ) {
      return false;
    }
    if (!q) return true;
    return (meta ? meta.blob : '').includes(q);
  });
});

watch(
  [filterCategory, filterStatus, debouncedSearch, viewMode, () => personnelFilters.employment_status, () => personnelFilters.dispatch_status],
  () => {
    visibleTableCount.value = TABLE_PAGE_SIZE;
    visibleGroupCount.value = GROUP_PAGE_SIZE;
  },
);

const visibleTableMaterials = computed(() => filteredMaterials.value.slice(0, visibleTableCount.value));
const remainingTableMaterials = computed(() => Math.max(0, filteredMaterials.value.length - visibleTableCount.value));

function computeCertSummary(items: MaterialSummary[], merged: Record<string, StructuredFactValue>): string {
  const tokens: string[] = [];
  const pushUnique = (val: string) => {
    const t = val.trim();
    if (t && !tokens.includes(t)) tokens.push(t);
  };
  for (const item of items) {
    const f = item.structured_facts || {};
    const cname = typeof f.certificate_name === 'string' ? f.certificate_name : '';
    const major = typeof f.registered_major === 'string' ? f.registered_major : '';
    const level = typeof f.certificate_level === 'string' ? f.certificate_level : '';
    if (cname) pushUnique(major ? `${cname}（${major}）` : cname);
    else if (major) pushUnique(major);
    if (level && !tokens.some((x) => x.includes(level))) pushUnique(level);
  }
  if (!tokens.length && typeof merged.role_title === 'string') {
    pushUnique(merged.role_title);
  }
  if (!tokens.length) {
    for (const item of items) {
      const hint = String(item.structured_facts?.page_role || item.name || '').trim();
      if (hint && hint.length <= 24) pushUnique(hint);
      if (tokens.length >= 2) break;
    }
  }
  return tokens.slice(0, 3).join(' · ') || '待补证书信息';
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
        expiringCount: 0,
        certSummary: '',
        earliestValidThrough: null,
        flags: { stamp: false, invoice: false, acceptance: false, social: false, labor: false },
      };
      groupMap.set(compositeKey, bucket);
    }
    bucket.items.push(item);
    if (item.group_title && bucket.group_title === bucket.group_key) {
      bucket.group_title = item.group_title;
    }
    const sf = item.structured_facts || {};
    for (const [fk, fv] of Object.entries(sf)) {
      if (fk === 'page_role') continue;
      if (bucket.mergedFacts[fk] === undefined && fv !== '' && fv !== false) {
        bucket.mergedFacts[fk] = fv;
      }
    }
    const hint = `${String(sf.page_role || '')} ${item.name} ${item.filename}`;
    if (sf.has_contract_stamp === true || /签章|盖章|签署/.test(hint)) bucket.flags.stamp = true;
    if (sf.has_invoice === true || /发票/.test(hint)) bucket.flags.invoice = true;
    if (sf.has_acceptance === true || /验收|交工|竣工/.test(hint)) bucket.flags.acceptance = true;
    if (sf.has_social_security === true || Boolean(sf.social_security_period) || /社保|养老|缴费/.test(hint)) {
      bucket.flags.social = true;
    }
    if (sf.has_labor_contract === true || /劳动合同|聘用/.test(hint)) bucket.flags.labor = true;

    if (item.status === 'active') bucket.activeCount += 1;
    else if (item.status === 'pending_review') bucket.pendingCount += 1;
    else bucket.inactiveCount += 1;
    if (isExpiringOrExpired(item)) bucket.expiringCount += 1;
    if (item.valid_through && (!bucket.earliestValidThrough || item.valid_through < bucket.earliestValidThrough)) {
      bucket.earliestValidThrough = item.valid_through;
    }
  }
  for (const bucket of groupMap.values()) {
    if (bucket.category === 'personnel_social_security') {
      const facts = materialDisplayFacts(bucket.items.find((item) => item.status === 'active') ?? bucket.items[0]);
      for (const key of PERSONNEL_FACT_KEYS) {
        delete bucket.mergedFacts[key];
        if (facts[key] != null) bucket.mergedFacts[key] = facts[key];
      }
      bucket.certSummary = computeCertSummary(bucket.items, bucket.mergedFacts);
    }
  }
  return {
    groups: Array.from(groupMap.values()),
    standalone,
  };
});

const allExpanded = computed(() => {
  const groups = visibleGroups.value;
  return groups.length > 0 && groups.every((g) => Boolean(expandedGroups[g.compositeKey]));
});

function toggleExpandAll() {
  const next = !allExpanded.value;
  for (const g of visibleGroups.value) {
    expandedGroups[g.compositeKey] = next;
  }
}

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

const statusScopedMaterials = computed(() =>
  materials.value.filter((item) => {
    if (filterStatus.value === 'expiring') return isExpiringOrExpired(item);
    if (filterStatus.value !== 'all') return item.status === filterStatus.value;
    return true;
  }),
);

function countPacks(list: MaterialSummary[], category?: MaterialCategory): number {
  const seen = new Set<string>();
  let standaloneCount = 0;
  for (const m of list) {
    if (category && m.category !== category) continue;
    if (m.group_key) seen.add(`${m.category}::${m.group_key}`);
    else standaloneCount += 1;
  }
  return seen.size + standaloneCount;
}

const activePackCount = computed(() =>
  countPacks(materials.value.filter((m) => m.status === 'active')),
);

const categoryPackCounts = computed(() => {
  const counts: Record<string, number> = {};
  const scoped = statusScopedMaterials.value;
  for (const cat of MATERIAL_CATEGORIES) {
    counts[cat.value] = countPacks(scoped, cat.value);
  }
  return counts;
});

function categoryPackCount(category: MaterialCategory): number {
  return categoryPackCounts.value[category] || 0;
}

const categoryDisplayCounts = computed(() => {
  if (viewMode.value === 'grouped') return categoryPackCounts.value;
  const counts: Record<string, number> = {};
  for (const m of statusScopedMaterials.value) {
    counts[m.category] = (counts[m.category] || 0) + 1;
  }
  return counts;
});

function categoryDisplayCount(category: MaterialCategory): number {
  return categoryDisplayCounts.value[category] || 0;
}

const totalPackCount = computed(() => countPacks(statusScopedMaterials.value));
const visibleGroups = computed(() => groupedViewData.value.groups.slice(0, visibleGroupCount.value));
const remainingGroups = computed(() => Math.max(0, groupedViewData.value.groups.length - visibleGroupCount.value));
const selectedIdSet = computed(() => new Set(selectedIds.value));

function switchViewMode(next: 'grouped' | 'table' | 'entities') {
  if (viewMode.value === next) return;
  exitBatchMode();
  viewMode.value = next;
  if (next === 'entities') {
    entityPage.value = 1;
    void loadEntities();
  } else if (!materials.value.length && (health.value?.counts.total || 0) <= LARGE_ARCHIVE_THRESHOLD) {
    void api.listMaterials().then((mats) => {
      materials.value = mats;
    }).catch(() => {});
  }
}

async function loadEntities(targetPage = entityPage.value) {
  entityLoading.value = true;
  try {
    const resp = await api.listArchiveEntities({
      category: filterCategory.value === 'all' ? undefined : filterCategory.value,
      status: filterStatus.value === 'all' ? undefined : filterStatus.value,
      keyword: debouncedSearch.value.trim() || undefined,
      employment_status:
        filterCategory.value === 'personnel_social_security' && personnelFilters.employment_status !== 'all'
          ? personnelFilters.employment_status
          : undefined,
      dispatch_status:
        filterCategory.value === 'personnel_social_security' && personnelFilters.dispatch_status !== 'all'
          ? personnelFilters.dispatch_status
          : undefined,
      include_resigned: personnelFilters.employment_status === 'resigned',
      page: targetPage,
      page_size: entityPageSize.value,
    });
    entityItems.value = resp.items;
    entityTotal.value = resp.total;
    entityPage.value = resp.page;
  } catch (err) {
    toast.error(err instanceof ApiError ? err.message : '加载分页主档失败。');
  } finally {
    entityLoading.value = false;
  }
}

async function toggleEntityExpand(entityId: string) {
  const next = !entityExpanded[entityId];
  entityExpanded[entityId] = next;
  if (next && !entityPagesCache[entityId] && !entityPagesLoading[entityId]) {
    entityPagesLoading[entityId] = true;
    try {
      entityPagesCache[entityId] = await api.getArchiveEntityPages(entityId, { page: 1, page_size: 50 });
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : '加载套包页明细失败。');
    } finally {
      entityPagesLoading[entityId] = false;
    }
  }
}

const expiringCount = computed(() => statusStats.value.expired_active + statusStats.value.expiring_30d_active);

const healthAttentionCount = computed(() => {
  const warnChecks = (health.value?.readiness_checks || []).filter((c) => c.status !== 'ok').length;
  return expiringCount.value + (statusStats.value.pending_review > 0 ? 1 : 0) + (expiringCount.value === 0 ? warnChecks : 0);
});

const healthPillLabel = computed(() => {
  if (expiringCount.value > 0) return `${expiringCount.value} 项效期预警`;
  const warnChecks = (health.value?.readiness_checks || []).filter((c) => c.status !== 'ok').length;
  if (warnChecks > 0) return `${warnChecks} 项待补齐`;
  return '档案齐备';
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

function concisePackFacts(bucket: MaterialGroupBucket): string[] {
  const f = bucket.mergedFacts || {};
  if (bucket.category === 'performance_contract') {
    const out: string[] = [];
    if (f.client_name) out.push(String(f.client_name));
    if (f.signed_year) out.push(`${f.signed_year} 年`);
    if (f.contract_amount_wan != null && f.contract_amount_wan !== '') out.push(`${f.contract_amount_wan} 万元`);
    if (f.project_manager_name) out.push(`PM：${f.project_manager_name}`);
    return out.slice(0, 3);
  }
  if (bucket.category === 'personnel_social_security') {
    const out: string[] = [];
    if (bucket.certSummary && bucket.certSummary !== '待补证书信息') out.push(bucket.certSummary);
    if (f.current_project) out.push(`占用：${f.current_project}`);
    if (f.available_after) out.push(`预计释放 ${f.available_after}`);
    return out.slice(0, 3);
  }
  const hidden = new Set(['employment_status', 'dispatch_status', 'has_contract_stamp', 'has_invoice', 'has_acceptance', 'has_award_notice', 'has_social_security', 'has_labor_contract']);
  return formatStructuredFactPills(f)
    .filter((p) => !hidden.has(p.key))
    .slice(0, 3)
    .map((p) => p.text);
}

function personnelStatusTag(facts: Record<string, StructuredFactValue>): { label: string; tone: string } {
  const emp = String(facts.employment_status || 'unknown');
  const disp = String(facts.dispatch_status || 'unknown');
  if (emp === 'resigned') return { label: '已离职', tone: 'muted' };
  const empPrefix = emp === 'retired_rehire' ? '返聘 · ' : emp === 'active' ? '在职 · ' : '';
  if (disp === 'available') return { label: `${empPrefix}可拟派`, tone: 'success' };
  if (disp === 'assigned') return { label: `${empPrefix}在建占用`, tone: 'warning' };
  if (disp === 'restricted') return { label: `${empPrefix}暂不可派`, tone: 'danger' };
  if (emp === 'active') return { label: '在职 · 可派待维护', tone: 'muted' };
  if (emp === 'retired_rehire') return { label: '退休返聘', tone: 'info' };
  return { label: '状态待维护', tone: 'muted' };
}

function quickJumpCategory(cat: string) {
  activeTab.value = 'materials';
  filterCategory.value = cat;
  filterStatus.value = 'all';
  if (cat !== 'personnel_social_security') {
    personnelFilters.employment_status = 'all';
    personnelFilters.dispatch_status = 'all';
  }
}

function syncProfileDraft(data: CompanyProfile) {
  for (const field of PROFILE_FIELD_LIST) {
    profileDraft[field.key] = data.fields[field.key] || '';
  }
}

watch(
  () => uploadForm.category,
  (nextCat) => {
    if (uploadGroupPreset.value !== '__new__') {
      const stillValid = existingGroups.value.some(
        (g) => g.category === nextCat && g.group_key === uploadGroupPreset.value,
      );
      if (!stillValid) uploadGroupPreset.value = '__new__';
    }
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

watch(filterCategory, (next) => {
  if (next !== 'personnel_social_security') {
    personnelFilters.employment_status = 'all';
    personnelFilters.dispatch_status = 'all';
  }
});

watch(
  [filterCategory, filterStatus, debouncedSearch, () => personnelFilters.employment_status, () => personnelFilters.dispatch_status],
  () => {
    if (viewMode.value === 'entities') {
      entityPage.value = 1;
      void loadEntities(1);
    }
  },
);

async function loadAll() {
  loading.value = true;
  loadError.value = '';
  try {
    const [prof, libHealth, archive, pAlerts] = await Promise.all([
      api.getCompanyProfile(),
      api.getLibraryHealth(),
      api.getCompanyArchiveSummary().catch(() => null),
      api.getPersonnelComplianceAlerts({ window_days: 90, ss_stale_days: 60 }).catch(() => null),
    ]);
    profile.value = prof;
    syncProfileDraft(prof);
    health.value = libHealth;
    archiveSummary.value = archive;
    personnelAlerts.value = pAlerts;
    if ((libHealth.counts.total || 0) > LARGE_ARCHIVE_THRESHOLD) {
      viewMode.value = 'entities';
      materials.value = [];
      selectedIds.value = [];
      await loadEntities(1);
    } else {
      const mats = await api.listMaterials();
      materials.value = mats;
      const validIds = new Set(mats.map((m) => m.material_id));
      selectedIds.value = selectedIds.value.filter((id) => validIds.has(id));
      if (viewMode.value === 'entities') {
        await loadEntities(entityPage.value);
      }
    }
  } catch (err) {
    loadError.value = err instanceof ApiError ? err.message : '加载公司资料库失败。';
  } finally {
    loading.value = false;
  }
}

function handleReadinessClick(key: string) {
  showHealthDrawer.value = false;
  if (key === 'profile_core') {
    activeTab.value = 'profile';
    return;
  }
  quickJumpCategory(key);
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

function exitBatchMode() {
  batchMode.value = false;
  selectedIds.value = [];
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
    toast.success(`已更新 ${res.updated_count} 份资料`, `当前状态：${label}`);
    selectedIds.value = [];
    await loadAll();
  } catch (err) {
    toast.error('批量更新状态失败', err instanceof ApiError ? err.message : '部分资料版本已变动，请刷新重试。');
  } finally {
    batchUpdating.value = false;
  }
}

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
    toast.success(`已更新「${target.group_title}」状态`, `已同步到整套 ${res.total_count} 件资料`);
    await loadAll();
  } catch (err) {
    personnelStatusError.value = err instanceof ApiError ? err.message : '更新人员状态失败。';
  } finally {
    savingPersonnelStatus.value = false;
  }
}

function openRenameModal(bucket: MaterialGroupBucket) {
  renameTarget.value = bucket;
  renameTitle.value = bucket.group_title;
  renameError.value = '';
}

async function handleSaveRename() {
  const target = renameTarget.value;
  if (!target || !isSuperadmin.value) return;
  const next = renameTitle.value.trim();
  if (!next) {
    renameError.value = '请填写新的套包名称。';
    return;
  }
  if (next === target.group_title) {
    renameTarget.value = null;
    return;
  }
  renamingGroup.value = true;
  renameError.value = '';
  try {
    const res = await api.renameMaterialGroup(target.group_key, {
      group_title: next,
      category: target.category,
    });
    renameTarget.value = null;
    toast.success('套包名称已更新', `已同步到整套 ${res.total_count} 件资料`);
    await loadAll();
  } catch (err) {
    renameError.value = err instanceof ApiError ? err.message : '重命名套包失败。';
  } finally {
    renamingGroup.value = false;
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
    toast.warning('请填写来源说明', '新增或修改公司事实需记录原件或人工核对来源。');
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
    toast.success('公司基础档案已保存', `当前修订：v${updated.revision}`);
    await loadAll();
  } catch (err) {
    toast.error('保存档案失败', err instanceof ApiError ? err.message : '请刷新后重试。');
  } finally {
    savingProfile.value = false;
  }
}

function openUploadModal(presetCategory?: MaterialCategory, presetGroup?: MaterialGroupBucket) {
  uploadFiles.value = [];
  uploadError.value = '';
  uploadProgressText.value = '';
  const targetCat =
    presetGroup?.category ||
    presetCategory ||
    (filterCategory.value !== 'all' ? (filterCategory.value as MaterialCategory) : 'business_license');
  uploadForm.category = targetCat;
  uploadForm.name = '';
  uploadForm.status = 'pending_review';
  uploadForm.group_key = presetGroup?.group_key || '';
  uploadForm.group_title = presetGroup?.group_title || '';
  uploadGroupPreset.value = presetGroup?.group_key || '__new__';
  uploadForm.tagsText = '';
  uploadForm.valid_from = '';
  uploadForm.valid_through = '';
  uploadForm.pagesText = '';
  uploadForm.source_note = '';
  resetFactsObject(uploadFacts, targetCat);
  showUploadModal.value = true;
}

function pickUploadFiles(list: FileList | null) {
  if (!list || !list.length) return;
  const picked = Array.from(list);
  uploadFiles.value = picked;
  uploadError.value = '';
  if (picked.length === 1) {
    if (!uploadForm.name.trim()) {
      uploadForm.name = picked[0].name.replace(/\.[^.]+$/, '');
    }
    const hints = inferFilenameHints(picked[0].name, uploadForm.category);
    if (hints.valid_through && !uploadForm.valid_through) {
      uploadForm.valid_through = hints.valid_through;
    }
    for (const [k, v] of Object.entries(hints)) {
      if (k === 'valid_through' || v === undefined) continue;
      if (uploadFacts[k] === '' || uploadFacts[k] === undefined || uploadFacts[k] === null || uploadFacts[k] === false) {
        uploadFacts[k] = v;
      }
    }
  } else if (picked.length > 1) {
    const firstHints = inferFilenameHints(picked[0].name, uploadForm.category);
    if (uploadForm.category === 'personnel_social_security' && firstHints.person_name) {
      if (!uploadFacts.person_name) uploadFacts.person_name = firstHints.person_name;
      if (!uploadForm.group_title.trim()) uploadForm.group_title = `${firstHints.person_name} · 人员资质`;
    } else if (!uploadForm.group_title.trim()) {
      uploadForm.group_title = picked[0].name.replace(/\.[^.]+$/, '').replace(/[_-]?\d+$/, '') || '新建成套资料';
    }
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
    uploadError.value = '请先选择要上传的原件文件。';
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
    uploadError.value = '分组编号仅支持小写字母、数字、短横线或下划线。';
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
      const perFile = isBatch
        ? mergePerFileHints(structuredFacts, file, uploadForm.category)
        : { facts: structuredFacts, validThrough: undefined, appliedKeys: [] as string[] };
      const metadata: Record<string, unknown> = {
        name: displayName.slice(0, 200),
        category: uploadForm.category,
        status: uploadForm.status,
        tags,
        structured_facts: perFile.facts,
      };
      if (groupKey) metadata.group_key = groupKey;
      if (groupTitle) metadata.group_title = groupTitle;
      if (uploadForm.valid_from) metadata.valid_from = uploadForm.valid_from;
      const effectiveValidThrough = uploadForm.valid_through || perFile.validThrough;
      if (effectiveValidThrough) metadata.valid_through = effectiveValidThrough;
      const effectiveNote =
        uploadForm.source_note.trim() ||
        (perFile.appliedKeys.length > 0 ? '含文件名自动预填候选（待核对原件）' : '');
      if (effectiveNote) metadata.source_note = effectiveNote;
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
      groupTitle ? `已归入「${groupTitle}」` : undefined,
    );
    await loadAll();
  } catch (err) {
    const msg = err instanceof ApiError ? err.message : '上传资料失败。';
    uploadError.value = successCount > 0 ? `已上传 ${successCount} 份，后续失败：${msg}` : msg;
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

const togglingId = ref<string | null>(null);

function quickStatusLabel(status: MaterialStatus): string {
  if (status === 'pending_review') return '核对启用';
  return status === 'active' ? '停用' : '启用';
}

const previewMaterial = computed(() => {
  const id = previewTarget.value?.materialId;
  return id ? materials.value.find((m) => m.material_id === id) || null : null;
});

async function handleQuickToggleStatus(item: MaterialSummary) {
  if (!isSuperadmin.value || togglingId.value) return;
  const wasPending = item.status === 'pending_review';
  const nextStatus: MaterialStatus = item.status === 'active' ? 'inactive' : 'active';
  togglingId.value = item.material_id;
  try {
    await api.patchMaterial(item.material_id, {
      expected_version: item.version,
      status: nextStatus,
    });
    toast.success(
      wasPending ? '已核对并启用资料' : nextStatus === 'active' ? '已启用资料' : '已停用资料',
    );
    await loadAll();
  } catch (err) {
    toast.error('切换状态失败', err instanceof ApiError ? err.message : '请刷新重试。');
  } finally {
    togglingId.value = null;
  }
}

async function handleApproveFromPreview() {
  const item = previewMaterial.value;
  if (!item || item.status !== 'pending_review') return;
  await handleQuickToggleStatus(item);
}

function jumpToPendingReview() {
  activeTab.value = 'materials';
  filterCategory.value = 'all';
  filterStatus.value = 'pending_review';
  viewMode.value = 'table';
  showHealthDrawer.value = false;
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
          {{ profile.fields.company_name || '全员共用公共资料库' }} · 在用 {{ activePackCount }} 套（{{ statusStats.active }} 件已启用<template v-if="statusStats.pending_review > 0"> · {{ statusStats.pending_review }} 件待核</template><template v-if="statusStats.inactive > 0"> · {{ statusStats.inactive }} 件已停用</template>）
        </p>
      </div>
      <div class="header-actions">
        <RouterLink to="/company/assistant" class="btn btn-primary">
          <Icon name="message" :size="15" />
          <span>档案智能助手</span>
        </RouterLink>
        <button
          v-if="isSuperadmin"
          type="button"
          class="btn btn-secondary"
          data-testid="upload-material-btn"
          @click="openUploadModal()"
        >
          <Icon name="upload" :size="15" />
          <span>上传资料</span>
        </button>
        <button type="button" class="btn btn-ghost" title="刷新资料库" aria-label="刷新资料库" @click="loadAll" :disabled="loading">
          <Icon name="refresh" :size="15" />
        </button>
      </div>
    </div>

    <div v-if="loadError" class="banner banner-danger">
      <Icon name="alert" :size="16" />
      <span>{{ loadError }}</span>
    </div>

    <!-- Single compact overview strip (replaces 3 stacked KPI/readiness cards) -->
    <div v-if="!loadError" class="archive-strip">
      <div class="archive-strip-metrics">
        <button
          type="button"
          class="archive-metric-btn"
          :class="{ active: activeTab === 'materials' && filterCategory === 'all' }"
          :title="`共 ${statusStats.total} 件原件，已启用 ${statusStats.active} 件`"
          @click="quickJumpCategory('all')"
        >
          <span class="archive-metric-num">{{ activePackCount }}</span>
          <span>在用成套</span>
        </button>
        <span class="archive-metric-sep" aria-hidden="true" />
        <button
          type="button"
          class="archive-metric-btn"
          :class="{ active: activeTab === 'materials' && filterCategory === 'performance_contract' }"
          @click="quickJumpCategory('performance_contract')"
        >
          <span class="archive-metric-num">{{ archiveSummary?.performances.total ?? categoryPackCount('performance_contract') }}</span>
          <span>业绩合同</span>
        </button>
        <span class="archive-metric-sep" aria-hidden="true" />
        <button
          type="button"
          class="archive-metric-btn"
          :class="{ active: activeTab === 'materials' && filterCategory === 'personnel_social_security' }"
          @click="quickJumpCategory('personnel_social_security')"
        >
          <span class="archive-metric-num">{{ archiveSummary?.personnel.total ?? categoryPackCount('personnel_social_security') }}</span>
          <span>在册人员</span>
        </button>
        <span class="archive-metric-sep" aria-hidden="true" />
        <button
          type="button"
          class="archive-metric-btn"
          :class="{ active: activeTab === 'materials' && filterCategory === 'qualification_certificate' }"
          @click="quickJumpCategory('qualification_certificate')"
        >
          <span class="archive-metric-num">
            {{ (archiveSummary?.by_category.qualification_certificate ?? categoryPackCount('qualification_certificate')) + (archiveSummary?.by_category.financial_audit ?? categoryPackCount('financial_audit')) }}
          </span>
          <span>资质与审计</span>
        </button>
      </div>

      <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
        <button
          v-if="statusStats.pending_review > 0"
          type="button"
          class="archive-health-toggle has-alert"
          title="切换到待核对清单逐件核验并启用"
          @click="jumpToPendingReview"
        >
          <span class="status-dot warning" />
          <span>{{ statusStats.pending_review }} 件待核对 →</span>
        </button>
        <button
          v-if="health"
          type="button"
          class="archive-health-toggle"
          :class="{
            'has-danger': expiringCount > 0,
            'has-alert': expiringCount === 0 && healthAttentionCount > 0,
          }"
          :aria-expanded="showHealthDrawer"
          @click="showHealthDrawer = !showHealthDrawer"
        >
          <span
            class="status-dot"
            :class="{
              danger: expiringCount > 0,
              warning: expiringCount === 0 && healthAttentionCount > 0,
            }"
          />
          <span>{{ healthPillLabel }}</span>
          <span style="opacity: 0.65">{{ showHealthDrawer ? '▴' : '▾' }}</span>
        </button>
      </div>
    </div>

    <!-- Collapsible readiness & expiry drawer (collapsed by default) -->
    <div v-if="health && showHealthDrawer" class="archive-health-drawer stack-sm">
      <div style="display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap">
        <span style="font-size: 13px; font-weight: 600">投标资料齐备度体检</span>
        <div style="display: flex; gap: 8px; align-items: center">
          <span v-if="archiveSummary" class="subtle" style="font-size: 12px">
            业绩含签章 {{ archiveSummary.performances.with_contract_stamp }}/{{ archiveSummary.performances.total }} ·
            含发票 {{ archiveSummary.performances.with_invoice }}/{{ archiveSummary.performances.total }} ·
            人员含社保 {{ archiveSummary.personnel.with_recent_social_security }}/{{ archiveSummary.personnel.total }}
          </span>
          <button
            v-if="statusStats.pending_review > 0"
            type="button"
            class="btn btn-ghost btn-sm"
            style="color: var(--warning)"
            @click="jumpToPendingReview"
          >
            仅看待核对（{{ statusStats.pending_review }}） →
          </button>
          <button
            v-if="expiringCount > 0"
            type="button"
            class="btn btn-ghost btn-sm"
            style="color: var(--danger)"
            @click="activeTab = 'materials'; filterCategory = 'all'; filterStatus = 'expiring'; showHealthDrawer = false"
          >
            仅看效期预警 →
          </button>
        </div>
      </div>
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
      <div v-if="health.expiring_items.length" class="banner banner-warning" style="padding: 8px 12px">
        <Icon name="clock" :size="14" />
        <div style="font-size: 12.5px">
          <strong>效期提醒：</strong>
          <span v-for="(exp, idx) in health.expiring_items.slice(0, 5)" :key="exp.material_id">
            <a href="#" style="font-weight: 600" @click.prevent="openDetail(exp.material_id)">
              {{ exp.group_title || exp.name }}
            </a>（{{ exp.days_remaining < 0 ? `已过期 ${Math.abs(exp.days_remaining)} 天` : `剩 ${exp.days_remaining} 天` }}）<span v-if="idx < Math.min(health.expiring_items.length, 5) - 1">；</span>
          </span>
        </div>
      </div>
      <div
        v-if="personnelAlerts && personnelAlertUrgentCount > 0"
        class="banner banner-info"
        style="padding: 8px 12px; margin-top: 6px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px"
      >
        <div style="font-size: 12.5px">
          <strong>人员合规预警（90天）：</strong>
          <span v-if="personnelAlerts.summary.expired_certs">证照已过期 <b>{{ personnelAlerts.summary.expired_certs }}</b> 项；</span>
          <span v-if="personnelAlerts.summary.expiring_30 + personnelAlerts.summary.expiring_60 + personnelAlerts.summary.expiring_90">
            临期 <b>{{ personnelAlerts.summary.expiring_30 + personnelAlerts.summary.expiring_60 + personnelAlerts.summary.expiring_90 }}</b> 项；
          </span>
          <span v-if="personnelAlerts.summary.ss_gap_count">社保断档 <b>{{ personnelAlerts.summary.ss_gap_count }}</b> 处；</span>
          <span v-if="personnelAlerts.summary.ss_stale_count">社保超期未更新 <b>{{ personnelAlerts.summary.ss_stale_count }}</b> 人；</span>
          <span v-if="personnelAlerts.summary.ss_missing_count">明确缺社保 <b>{{ personnelAlerts.summary.ss_missing_count }}</b> 人</span>
        </div>
        <button
          type="button"
          class="btn btn-ghost btn-sm"
          @click="quickJumpCategory('personnel_social_security'); showPersonnelAlertsDetail = true; showHealthDrawer = false"
        >
          查看人员预警明细 →
        </button>
      </div>
    </div>

    <div class="tabs">
      <button
        type="button"
        class="tab-btn"
        :class="{ active: activeTab === 'materials' }"
        @click="activeTab = 'materials'"
      >
        公共资料库
      </button>
      <button
        type="button"
        class="tab-btn"
        :class="{ active: activeTab === 'profile' }"
        @click="activeTab = 'profile'"
      >
        公司基础档案（v{{ profile.revision }}）
      </button>
    </div>

    <!-- Tab 1: Materials -->
    <div v-if="activeTab === 'materials'" class="card">
      <div class="archive-toolbar">
        <div class="archive-toolbar-row">
          <div class="chip-row">
            <button
              type="button"
              class="chip"
              :class="{ active: filterCategory === 'all' }"
              @click="filterCategory = 'all'"
            >
              全部 {{ viewMode === 'grouped' ? totalPackCount : statusScopedMaterials.length }}
            </button>
            <button
              v-for="cat in MATERIAL_CATEGORIES"
              :key="cat.value"
              type="button"
              class="chip"
              :class="{ active: filterCategory === cat.value }"
              @click="filterCategory = cat.value"
            >
              {{ shortCategoryLabel(cat.value) }} {{ categoryDisplayCount(cat.value) }}
            </button>
          </div>
        </div>

        <div class="archive-toolbar-row">
          <div class="archive-filter-controls">
            <Input
              v-model:value="searchText"
              allow-clear
              style="width: 260px; max-width: 100%"
              placeholder="搜名称、业主、人名、证书、专业…"
            />
            <template v-if="showPersonnelFilters">
              <Select
                v-model:value="personnelFilters.employment_status"
                :options="employmentFilterOptions"
                style="width: 132px"
                aria-label="在职状态筛选"
              />
              <Select
                v-model:value="personnelFilters.dispatch_status"
                :options="dispatchFilterOptions"
                style="width: 132px"
                aria-label="可派状态筛选"
              />
            </template>
            <Select
              v-model:value="filterStatus"
              :options="statusFilterOptions"
              style="width: 116px"
              aria-label="状态筛选"
            />
          </div>

          <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap; flex-shrink: 0">
            <button
              v-if="viewMode === 'grouped' && groupedViewData.groups.length"
              type="button"
              class="btn btn-ghost btn-sm"
              @click="toggleExpandAll"
            >
              {{ allExpanded ? '全部收起' : '展开全部' }}
            </button>
            <button
              v-if="isSuperadmin && filteredMaterials.length"
              type="button"
              class="btn btn-sm"
              :class="showBatchBar ? 'btn-secondary' : 'btn-ghost'"
              @click="showBatchBar ? exitBatchMode() : (batchMode = true)"
            >
              {{ showBatchBar ? '退出批量' : '批量管理' }}
            </button>
            <Segmented
              :value="viewMode"
              :options="viewModeOptions"
              size="small"
              aria-label="视图切换"
              @update:value="(val) => switchViewMode(val as 'grouped' | 'table' | 'entities')"
            />
          </div>
        </div>
      </div>

      <!-- On-demand batch bar (hidden until user enters batch mode or checks items) -->
      <div v-if="showBatchBar && filteredMaterials.length" class="batch-bar">
        <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
          <label style="display: inline-flex; align-items: center; gap: 6px; font-size: 12.5px; cursor: pointer">
            <input type="checkbox" :checked="allFilteredSelected" @change="toggleSelectAllFiltered" />
            <span>全选当前（{{ filteredMaterials.length }} 件）</span>
          </label>
          <button
            v-if="filteredMaterials.some((m) => m.status === 'pending_review')"
            type="button"
            class="btn btn-secondary btn-sm"
            @click="selectAllPendingFiltered"
          >
            仅选待核（{{ filteredMaterials.filter((m) => m.status === 'pending_review').length }}）
          </button>
          <span v-if="selectedItems.length" class="badge badge-brand">已选 {{ selectedItems.length }} 件</span>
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
          <button type="button" class="btn btn-secondary btn-sm" :disabled="batchUpdating" @click="handleBatchStatus('inactive')">
            批量停用
          </button>
          <button type="button" class="btn btn-secondary btn-sm" :disabled="batchUpdating" @click="handleBatchStatus('pending_review')">
            置为待核
          </button>
          <button type="button" class="btn btn-ghost btn-sm" @click="selectedIds = []">清空</button>
        </div>
      </div>

      <div v-if="loading || (viewMode === 'entities' && entityLoading)" class="empty-state">
        <span class="spinner" /> 正在加载公司档案…
      </div>

      <!-- Server-side Paginated Entity View (scales to 10k+ contracts / lazy page expansion) -->
      <div v-else-if="viewMode === 'entities'">
        <div v-if="!entityItems.length" class="empty-state">
          暂无匹配的档案主档。
        </div>
        <div v-else class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th>套包/主档名称</th>
                <th style="width: 145px">类别 / 子类</th>
                <th style="width: 185px">核心事实</th>
                <th style="width: 165px">可检索度 / 缺件</th>
                <th style="width: 82px; text-align: right">页数</th>
              </tr>
            </thead>
            <tbody>
              <template v-for="ent in entityItems" :key="ent.entity_id">
                <tr class="archive-roster-row" @click="toggleEntityExpand(ent.entity_id)">
                  <td>
                    <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                      <span style="font-weight: 600">{{ ent.title }}</span>
                      <span v-if="ent.contract_code" class="badge badge-muted mono">{{ ent.contract_code }}</span>
                      <span v-if="ent.status !== 'active'" class="badge badge-warning">
                        {{ MATERIAL_STATUS_META[ent.status]?.label || ent.status }}
                      </span>
                    </div>
                    <div v-if="ent.summary_text" class="subtle" style="font-size: 12px; margin-top: 2px">
                      {{ ent.summary_text.slice(0, 140) }}
                    </div>
                  </td>
                  <td>
                    <div style="font-size: 12.5px; font-weight: 500">{{ categoryLabel(ent.category) }}</div>
                    <div v-if="ent.sub_type_label" class="subtle" style="font-size: 11.5px">{{ ent.sub_type_label }}</div>
                  </td>
                  <td style="font-size: 12.5px">
                    <div v-if="ent.client_name">{{ ent.client_name }}</div>
                    <div v-if="ent.sign_year || ent.amount_wan != null" class="subtle">
                      <span v-if="ent.sign_year">{{ ent.sign_year }}年</span>
                      <span v-if="ent.sign_year && ent.amount_wan != null"> · </span>
                      <span v-if="ent.amount_wan != null">{{ ent.amount_wan }}万元</span>
                    </div>
                    <div v-if="ent.person_name" class="subtle">{{ ent.person_name }}</div>
                  </td>
                  <td>
                    <div v-if="!ent.missing_flags.length" class="badge badge-success">关键字段完整</div>
                    <div v-else style="display: flex; gap: 4px; flex-wrap: wrap">
                      <span v-for="mf in ent.missing_flags.slice(0, 4)" :key="mf" class="badge badge-warning">
                        {{ MISSING_FLAG_LABELS[mf] || mf }}
                      </span>
                    </div>
                  </td>
                  <td style="text-align: right" class="mono">
                    {{ ent.page_count }} 页
                  </td>
                </tr>
                <tr v-if="entityExpanded[ent.entity_id]">
                  <td colspan="5" style="background: var(--surface-subtle, #fafbfc); padding: 10px 14px">
                    <div v-if="entityPagesLoading[ent.entity_id]" class="subtle">
                      <span class="spinner" /> 正在按需加载页明细…
                    </div>
                    <div v-else-if="entityPagesCache[ent.entity_id]">
                      <div
                        v-if="entityPagesCache[ent.entity_id]!.sub_items.length || (isSuperadmin && ent.category === 'performance_contract')"
                        style="margin-bottom: 8px"
                      >
                        <div style="display: flex; align-items: center; justify-content: space-between; gap: 8px">
                          <strong style="font-size: 12px">
                            综合合同分项（{{ entityPagesCache[ent.entity_id]!.sub_items.length }}）：
                          </strong>
                          <button
                            v-if="isSuperadmin && ent.category === 'performance_contract'"
                            type="button"
                            class="btn btn-ghost btn-sm"
                            @click.stop="openSubItemsModal(ent.entity_id, ent.title)"
                          >
                            {{ entityPagesCache[ent.entity_id]!.sub_items.length ? '编辑分项' : '+ 新增分项' }}
                          </button>
                        </div>
                        <ul v-if="entityPagesCache[ent.entity_id]!.sub_items.length" style="margin: 4px 0 0 16px; padding: 0; font-size: 12px">
                          <li v-for="si in entityPagesCache[ent.entity_id]!.sub_items" :key="si.sub_item_id">
                            <span v-if="si.discipline_tag" class="badge badge-brand" style="margin-right: 4px">{{ si.discipline_tag }}</span>
                            {{ si.title_or_summary }}
                            <span v-if="si.amount_wan != null" class="subtle">（{{ si.amount_wan }}万元）</span>
                            <span v-if="si.source_pages?.length" class="subtle mono"> [p{{ si.source_pages.join(',') }}]</span>
                          </li>
                        </ul>
                        <div v-else class="subtle" style="font-size: 12px; margin-top: 2px">
                          暂未拆分分项；若为综合合同，可维护子项明细以提升冷门专业检索命中率。
                        </div>
                      </div>
                      <div style="display: flex; flex-wrap: wrap; gap: 6px">
                        <span
                          v-for="pg in entityPagesCache[ent.entity_id]!.items"
                          :key="pg.page_id"
                          class="badge badge-muted"
                          style="cursor: pointer"
                          @click.stop="pg.material_id && openDetail(pg.material_id)"
                        >
                          p{{ pg.page_no }} · {{ pg.page_role || pg.original_filename }}
                          <template v-if="pg.has_native_text"> [原文]</template>
                          <template v-if="pg.has_ocr_text"> [OCR]</template>
                        </span>
                      </div>
                    </div>
                  </td>
                </tr>
              </template>
            </tbody>
          </table>
          <div style="display: flex; justify-content: space-between; align-items: center; padding: 10px 12px; font-size: 12.5px">
            <span class="subtle">共 {{ entityTotal }} 个主档 · 第 {{ entityPage }} 页</span>
            <div style="display: flex; gap: 8px">
              <button type="button" class="btn btn-ghost btn-sm" :disabled="entityPage <= 1" @click="loadEntities(entityPage - 1)">
                上一页
              </button>
              <button
                type="button"
                class="btn btn-ghost btn-sm"
                :disabled="entityPage * entityPageSize >= entityTotal"
                @click="loadEntities(entityPage + 1)"
              >
                下一页
              </button>
            </div>
          </div>
        </div>
      </div>

      <div v-else-if="!filteredMaterials.length" class="empty-state">
        暂无匹配的资料。{{ isSuperadmin ? '可点击右上角「上传资料」或通过「档案智能助手」批量查重入库。' : '' }}
      </div>

      <!-- Dedicated View A: Personnel Roster -->
      <div v-else-if="viewMode === 'grouped' && filterCategory === 'personnel_social_security' && groupedViewData.groups.length" class="table-wrap">
        <div
          v-if="personnelAlerts && (personnelAlertUrgentCount > 0 || personnelAlerts.summary.ss_unrecorded_count > 0)"
          data-testid="personnel-compliance-banner"
          style="padding: 10px 14px; border-bottom: 1px solid var(--border); background: var(--surface-subtle, #fafbfc)"
        >
          <div style="display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap">
            <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap; font-size: 12.5px">
              <strong>证照与社保合规提醒</strong>
              <span class="subtle">（在职/返聘/外部共 {{ personnelAlerts.summary.total_personnel }} 人，截至 {{ personnelAlerts.as_of }}）</span>
              <span v-if="personnelAlerts.summary.expired_certs" class="badge badge-danger">
                证照已过期 {{ personnelAlerts.summary.expired_certs }}
              </span>
              <span v-if="personnelAlerts.summary.expiring_30" class="badge badge-warning">
                30天内到期 {{ personnelAlerts.summary.expiring_30 }}
              </span>
              <span v-if="personnelAlerts.summary.expiring_60" class="badge badge-warning">
                60天内到期 {{ personnelAlerts.summary.expiring_60 }}
              </span>
              <span v-if="personnelAlerts.summary.expiring_90" class="badge badge-info">
                90天内到期 {{ personnelAlerts.summary.expiring_90 }}
              </span>
              <span v-if="personnelAlerts.summary.ss_gap_count" class="badge badge-danger">
                社保断档 {{ personnelAlerts.summary.ss_gap_count }}
              </span>
              <span v-if="personnelAlerts.summary.ss_missing_count" class="badge badge-danger">
                缺社保 {{ personnelAlerts.summary.ss_missing_count }}
              </span>
              <span v-if="personnelAlerts.summary.ss_stale_count" class="badge badge-warning">
                社保超期未更新 {{ personnelAlerts.summary.ss_stale_count }}
              </span>
              <span v-if="personnelAlerts.summary.ss_unrecorded_count" class="badge badge-muted">
                未登记时段 {{ personnelAlerts.summary.ss_unrecorded_count }}
              </span>
            </div>
            <button
              type="button"
              class="btn btn-ghost btn-sm"
              @click="showPersonnelAlertsDetail = !showPersonnelAlertsDetail"
            >
              {{ showPersonnelAlertsDetail ? '收起明细 ▴' : '展开明细 ▾' }}
            </button>
          </div>
          <div v-if="showPersonnelAlertsDetail" style="margin-top: 8px; display: grid; gap: 8px; font-size: 12px">
            <div v-if="personnelAlerts.cert_alerts.length">
              <div style="font-weight: 600; margin-bottom: 4px">证照过期 / 临期（90天内）</div>
              <div style="display: flex; flex-wrap: wrap; gap: 6px">
                <button
                  v-for="ca in personnelAlerts.cert_alerts.slice(0, 20)"
                  :key="`${ca.entity_id}-${ca.cert_id || ca.valid_through}`"
                  type="button"
                  class="badge"
                  :class="ca.severity === 'expired' ? 'badge-danger' : ca.severity === 'expiring_90' ? 'badge-info' : 'badge-warning'"
                  style="cursor: pointer; border: 0"
                  @click="focusPersonFromAlert(ca.person_name, ca.source_material_id)"
                >
                  {{ ca.person_name }} · {{ ca.cert_name }}（{{ ca.days_remaining < 0 ? `过期 ${Math.abs(ca.days_remaining)} 天` : `剩 ${ca.days_remaining} 天` }}，至 {{ ca.valid_through }}）
                </button>
              </div>
            </div>
            <div v-if="personnelAlerts.social_security_alerts.length">
              <div style="font-weight: 600; margin-bottom: 4px">社保连续性与缺口</div>
              <div style="display: flex; flex-wrap: wrap; gap: 6px">
                <button
                  v-for="(sa, idx) in personnelAlerts.social_security_alerts.slice(0, 24)"
                  :key="`${sa.entity_id}-${sa.kind}-${idx}`"
                  type="button"
                  class="badge"
                  :class="sa.severity === 'high' ? 'badge-danger' : sa.severity === 'warning' ? 'badge-warning' : 'badge-muted'"
                  style="cursor: pointer; border: 0"
                  @click="focusPersonFromAlert(sa.person_name, sa.source_material_id)"
                >
                  {{ sa.person_name }} · {{ sa.detail }}
                </button>
              </div>
            </div>
          </div>
        </div>
        <table class="table">
          <thead>
            <tr>
              <th>人员姓名</th>
              <th style="width: 150px">在职 / 可派</th>
              <th>核心证书与专业</th>
              <th style="width: 184px">社保 / 合同</th>
              <th style="text-align: right; width: 205px">操作</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="bucket in visibleGroups" :key="bucket.compositeKey">
              <tr class="archive-roster-row" @click="toggleExpand(bucket.compositeKey)">
                <td>
                  <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                    <span style="font-weight: 600">{{ bucket.mergedFacts.person_name || bucket.group_title }}</span>
                    <span v-if="bucket.pendingCount" class="badge badge-warning">待核 {{ bucket.pendingCount }}</span>
                    <span v-else-if="bucket.activeCount === 0" class="badge badge-muted">已停用</span>
                  </div>
                  <div v-if="bucket.mergedFacts.role_title || bucket.mergedFacts.birth_month" class="subtle" style="font-size: 12px">
                    <span v-if="bucket.mergedFacts.role_title">{{ bucket.mergedFacts.role_title }}</span>
                    <span v-if="bucket.mergedFacts.role_title && bucket.mergedFacts.birth_month"> · </span>
                    <span v-if="bucket.mergedFacts.birth_month">{{ bucket.mergedFacts.birth_month }}</span>
                  </div>
                </td>
                <td>
                  <span class="badge" :class="`badge-${personnelStatusTag(bucket.mergedFacts).tone}`">
                    {{ personnelStatusTag(bucket.mergedFacts).label }}
                  </span>
                  <div v-if="bucket.mergedFacts.current_project" class="subtle" style="font-size: 11.5px; margin-top: 3px">
                    {{ bucket.mergedFacts.current_project }}
                  </div>
                  <div v-if="bucket.mergedFacts.available_after" class="subtle mono" style="font-size: 11px">
                    释放 {{ bucket.mergedFacts.available_after }}
                  </div>
                </td>
                <td>
                  <div style="font-size: 13px">{{ bucket.certSummary }}</div>
                  <div v-if="bucket.earliestValidThrough && validityBadge(bucket.earliestValidThrough)" style="margin-top: 3px">
                    <span class="badge" :class="`badge-${validityBadge(bucket.earliestValidThrough)!.tone}`">
                      {{ validityBadge(bucket.earliestValidThrough)!.label }}
                    </span>
                  </div>
                </td>
                <td title="据档案标注与页角色显示，定稿前请核对原件">
                  <div class="archive-dot-row">
                    <span class="archive-check-pill" :class="{ ok: bucket.flags.social }">
                      {{ bucket.flags.social ? '✓ 社保' : '社保待补' }}
                    </span>
                    <span class="archive-check-pill" :class="{ ok: bucket.flags.labor }">
                      {{ bucket.flags.labor ? '✓ 合同' : '合同待补' }}
                    </span>
                  </div>
                </td>
                <td style="text-align: right; white-space: nowrap" @click.stop>
                  <div class="archive-pack-actions">
                    <button
                      v-if="isSuperadmin"
                      type="button"
                      class="btn btn-secondary btn-sm"
                      data-testid="edit-personnel-group-status-btn"
                      @click="openPersonnelStatusModal(bucket)"
                    >
                      维护状态
                    </button>
                    <button type="button" class="btn btn-ghost btn-sm" @click="toggleExpand(bucket.compositeKey)">
                      {{ bucket.items.length }} 件 {{ expandedGroups[bucket.compositeKey] ? '▴' : '▾' }}
                    </button>
                    <Dropdown v-if="isSuperadmin" :trigger="['click']" placement="bottomRight">
                      <button type="button" class="archive-more-trigger" aria-label="更多操作">···</button>
                      <template #overlay>
                        <Menu>
                          <MenuItem key="upload" @click="openUploadModal(bucket.category, bucket)">补传原件到此套</MenuItem>
                          <MenuItem key="rename" @click="openRenameModal(bucket)">重命名套包</MenuItem>
                          <MenuItem
                            v-if="bucket.activeCount < bucket.items.length"
                            key="enable"
                            :disabled="batchUpdating"
                            @click="handleBatchStatus('active', bucket.items)"
                          >
                            {{ bucket.pendingCount ? `整套核对启用（${bucket.pendingCount} 件待核）` : '整套启用' }}
                          </MenuItem>
                          <MenuItem
                            v-if="bucket.activeCount > 0"
                            key="disable"
                            :disabled="batchUpdating"
                            @click="handleBatchStatus('inactive', bucket.items)"
                          >
                            整套停用
                          </MenuItem>
                        </Menu>
                      </template>
                    </Dropdown>
                  </div>
                </td>
              </tr>
              <tr v-if="expandedGroups[bucket.compositeKey]" class="archive-table-expand">
                <td colspan="5">
                  <div class="archive-pack-items">
                    <div v-for="item in bucket.items" :key="item.material_id" class="archive-page-row">
                      <input
                        v-if="showBatchBar"
                        type="checkbox"
                        :checked="selectedIds.includes(item.material_id)"
                        @change="toggleSelection(item.material_id)"
                      />
                      <button type="button" class="archive-thumb-sm" :title="`预览 ${item.name}`" @click="openPreview(item)">
                        <img v-if="isImageFormat(item.format)" :src="thumbUrl(item)" :alt="item.name" loading="lazy" decoding="async" />
                        <span v-else class="mono" style="font-size: 10px; font-weight: 700">{{ item.format.toUpperCase() }}</span>
                      </button>
                      <div class="archive-page-info">
                        <span class="archive-page-name">{{ item.name }}</span>
                        <span v-if="item.structured_facts?.page_role" class="archive-page-role">{{ item.structured_facts.page_role }}</span>
                        <span v-if="item.structured_facts?.certificate_no" class="subtle mono" style="font-size: 11.5px">{{ item.structured_facts.certificate_no }}</span>
                      </div>
                      <div class="archive-page-right">
                        <span v-if="item.valid_through" class="subtle mono">至 {{ item.valid_through }}</span>
                        <span v-if="item.status !== 'active'" class="badge" :class="`badge-${MATERIAL_STATUS_META[item.status].tone}`">
                          {{ MATERIAL_STATUS_META[item.status].label }}
                        </span>
                        <button type="button" class="btn btn-ghost btn-sm" @click="openPreview(item)">预览</button>
                        <button type="button" class="btn btn-ghost btn-sm" @click="openDetail(item.material_id)">详情</button>
                        <button
                          v-if="isSuperadmin"
                          type="button"
                          class="btn btn-sm"
                          :class="item.status === 'pending_review' ? 'btn-primary' : 'btn-ghost'"
                          :disabled="togglingId === item.material_id"
                          @click="handleQuickToggleStatus(item)"
                        >
                          {{ quickStatusLabel(item.status) }}
                        </button>
                      </div>
                    </div>
                  </div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>

      <!-- Dedicated View B: Performance Ledger -->
      <div v-else-if="viewMode === 'grouped' && filterCategory === 'performance_contract' && groupedViewData.groups.length" class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <th>项目名称 / 业主</th>
              <th style="width: 130px; text-align: right">年份 / 金额</th>
              <th style="width: 215px">证明齐备度</th>
              <th style="width: 88px">状态</th>
              <th style="text-align: right; width: 130px">操作</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="bucket in visibleGroups" :key="bucket.compositeKey">
              <tr class="archive-roster-row" @click="toggleExpand(bucket.compositeKey)">
                <td>
                  <div style="font-weight: 600">{{ bucket.group_title }}</div>
                  <div class="subtle" style="font-size: 12px">
                    <span v-if="bucket.mergedFacts.client_name">{{ bucket.mergedFacts.client_name }}</span>
                    <span v-else>业主待补充</span>
                    <span v-if="bucket.mergedFacts.project_manager_name"> · PM：{{ bucket.mergedFacts.project_manager_name }}</span>
                    <span v-if="bucket.mergedFacts.service_start_date || bucket.mergedFacts.service_end_date" class="mono">
                      · {{ bucket.mergedFacts.service_start_date || '?' }} ~ {{ bucket.mergedFacts.service_end_date || '?' }}
                    </span>
                  </div>
                </td>
                <td style="text-align: right; white-space: nowrap" class="mono">
                  <div style="font-size: 13px; font-weight: 600">
                    {{ bucket.mergedFacts.contract_amount_wan != null && bucket.mergedFacts.contract_amount_wan !== '' ? `${bucket.mergedFacts.contract_amount_wan} 万` : '—' }}
                  </div>
                  <div class="subtle" style="font-size: 11.5px">
                    {{ bucket.mergedFacts.signed_year ? `${bucket.mergedFacts.signed_year} 年` : '年份待补' }}
                  </div>
                </td>
                <td title="据档案标注与页角色显示，定稿前请核对原件">
                  <div class="archive-dot-row">
                    <span class="archive-check-pill" :class="{ ok: bucket.flags.stamp }">{{ bucket.flags.stamp ? '✓ 签章' : '签章' }}</span>
                    <span class="archive-check-pill" :class="{ ok: bucket.flags.invoice }">{{ bucket.flags.invoice ? '✓ 发票' : '发票' }}</span>
                    <span class="archive-check-pill" :class="{ ok: bucket.flags.acceptance }">{{ bucket.flags.acceptance ? '✓ 验收' : '验收' }}</span>
                  </div>
                </td>
                <td>
                  <span v-if="bucket.pendingCount" class="badge badge-warning">待核 {{ bucket.pendingCount }}</span>
                  <span v-else-if="bucket.activeCount === 0" class="badge badge-muted">已停用</span>
                  <span v-else class="subtle" style="font-size: 12.5px">已启用</span>
                </td>
                <td style="text-align: right; white-space: nowrap" @click.stop>
                  <div class="archive-pack-actions">
                    <button
                      type="button"
                      class="btn btn-ghost btn-sm"
                      title="查看或维护综合合同子项明细（提升多粒度语义检索命中率）"
                      @click="openSubItemsModal(entityIdForPerformanceBucket(bucket), bucket.group_title)"
                    >
                      分项
                    </button>
                    <button type="button" class="btn btn-ghost btn-sm" @click="toggleExpand(bucket.compositeKey)">
                      {{ bucket.items.length }} 件 {{ expandedGroups[bucket.compositeKey] ? '▴' : '▾' }}
                    </button>
                    <Dropdown v-if="isSuperadmin" :trigger="['click']" placement="bottomRight">
                      <button type="button" class="archive-more-trigger" aria-label="更多操作">···</button>
                      <template #overlay>
                        <Menu>
                          <MenuItem key="upload" @click="openUploadModal(bucket.category, bucket)">补传原件到此套</MenuItem>
                          <MenuItem key="rename" @click="openRenameModal(bucket)">重命名套包</MenuItem>
                          <MenuItem
                            v-if="bucket.activeCount < bucket.items.length"
                            key="enable"
                            :disabled="batchUpdating"
                            @click="handleBatchStatus('active', bucket.items)"
                          >
                            {{ bucket.pendingCount ? `整套核对启用（${bucket.pendingCount} 件待核）` : '整套启用' }}
                          </MenuItem>
                          <MenuItem
                            v-if="bucket.activeCount > 0"
                            key="disable"
                            :disabled="batchUpdating"
                            @click="handleBatchStatus('inactive', bucket.items)"
                          >
                            整套停用
                          </MenuItem>
                        </Menu>
                      </template>
                    </Dropdown>
                  </div>
                </td>
              </tr>
              <tr v-if="expandedGroups[bucket.compositeKey]" class="archive-table-expand">
                <td colspan="5">
                  <div class="archive-pack-items">
                    <div v-for="item in bucket.items" :key="item.material_id" class="archive-page-row">
                      <input
                        v-if="showBatchBar"
                        type="checkbox"
                        :checked="selectedIds.includes(item.material_id)"
                        @change="toggleSelection(item.material_id)"
                      />
                      <button type="button" class="archive-thumb-sm" :title="`预览 ${item.name}`" @click="openPreview(item)">
                        <img v-if="isImageFormat(item.format)" :src="thumbUrl(item)" :alt="item.name" loading="lazy" decoding="async" />
                        <span v-else class="mono" style="font-size: 10px; font-weight: 700">{{ item.format.toUpperCase() }}</span>
                      </button>
                      <div class="archive-page-info">
                        <span class="archive-page-name">{{ item.name }}</span>
                        <span v-if="item.structured_facts?.page_role" class="archive-page-role">{{ item.structured_facts.page_role }}</span>
                      </div>
                      <div class="archive-page-right">
                        <span v-if="item.status !== 'active'" class="badge" :class="`badge-${MATERIAL_STATUS_META[item.status].tone}`">
                          {{ MATERIAL_STATUS_META[item.status].label }}
                        </span>
                        <button type="button" class="btn btn-ghost btn-sm" @click="openPreview(item)">预览</button>
                        <button type="button" class="btn btn-ghost btn-sm" @click="openDetail(item.material_id)">详情</button>
                        <button
                          v-if="isSuperadmin"
                          type="button"
                          class="btn btn-sm"
                          :class="item.status === 'pending_review' ? 'btn-primary' : 'btn-ghost'"
                          :disabled="togglingId === item.material_id"
                          @click="handleQuickToggleStatus(item)"
                        >
                          {{ quickStatusLabel(item.status) }}
                        </button>
                      </div>
                    </div>
                  </div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>

      <!-- Default Grouped View: Clean collapsible 2-line pack list -->
      <div v-else-if="viewMode === 'grouped'" class="archive-pack-list">
        <div v-for="bucket in visibleGroups" :key="bucket.compositeKey" class="archive-pack-row">
          <div class="archive-pack-head" @click="toggleExpand(bucket.compositeKey)">
            <div class="archive-pack-main">
              <div class="archive-pack-title-line">
                <span v-if="filterCategory === 'all'" class="archive-cat-tag">{{ shortCategoryLabel(bucket.category) }}</span>
                <span class="archive-pack-title">{{ bucket.group_title }}</span>
                <span
                  v-if="bucket.category === 'personnel_social_security'"
                  class="badge"
                  :class="`badge-${personnelStatusTag(bucket.mergedFacts).tone}`"
                >
                  {{ personnelStatusTag(bucket.mergedFacts).label }}
                </span>
                <span v-if="bucket.expiringCount" class="badge badge-danger">效期预警</span>
                <span v-else-if="bucket.pendingCount" class="badge badge-warning">待核 {{ bucket.pendingCount }}</span>
                <span v-else-if="bucket.activeCount === 0" class="badge badge-muted">已停用</span>
              </div>
              <div class="archive-pack-meta">
                <span class="mono">{{ bucket.items.length }} 件</span>
                <span
                  v-for="(seg, idx) in concisePackFacts(bucket)"
                  :key="idx"
                  class="archive-pack-meta-dot"
                >
                  {{ seg }}
                </span>
                <span v-if="bucket.earliestValidThrough && bucket.category !== 'performance_contract'" class="archive-pack-meta-dot mono">
                  效期至 {{ bucket.earliestValidThrough }}
                </span>
              </div>
            </div>

            <div class="archive-pack-actions" @click.stop>
              <button
                v-if="isSuperadmin && bucket.category === 'personnel_social_security'"
                type="button"
                class="btn btn-secondary btn-sm"
                data-testid="edit-personnel-group-status-btn"
                @click="openPersonnelStatusModal(bucket)"
              >
                维护状态
              </button>
              <button type="button" class="btn btn-ghost btn-sm" @click="toggleExpand(bucket.compositeKey)">
                {{ expandedGroups[bucket.compositeKey] ? '收起 ▴' : '查看 ▾' }}
              </button>
              <Dropdown v-if="isSuperadmin" :trigger="['click']" placement="bottomRight">
                <button type="button" class="archive-more-trigger" aria-label="更多操作">···</button>
                <template #overlay>
                  <Menu>
                    <MenuItem key="upload" @click="openUploadModal(bucket.category, bucket)">补传原件到此套</MenuItem>
                    <MenuItem key="rename" @click="openRenameModal(bucket)">重命名套包</MenuItem>
                    <MenuItem
                      v-if="bucket.activeCount < bucket.items.length"
                      key="enable"
                      :disabled="batchUpdating"
                      @click="handleBatchStatus('active', bucket.items)"
                    >
                      {{ bucket.pendingCount ? `整套核对启用（${bucket.pendingCount} 件待核）` : '整套启用' }}
                    </MenuItem>
                    <MenuItem
                      v-if="bucket.activeCount > 0"
                      key="disable"
                      :disabled="batchUpdating"
                      @click="handleBatchStatus('inactive', bucket.items)"
                    >
                      整套停用
                    </MenuItem>
                  </Menu>
                </template>
              </Dropdown>
            </div>
          </div>

          <div v-if="expandedGroups[bucket.compositeKey]" class="archive-pack-items">
            <div v-for="item in bucket.items" :key="item.material_id" class="archive-page-row">
              <input
                v-if="showBatchBar"
                type="checkbox"
                :checked="selectedIds.includes(item.material_id)"
                @change="toggleSelection(item.material_id)"
              />
              <button type="button" class="archive-thumb-sm" :title="`预览 ${item.name}`" @click="openPreview(item)">
                <img v-if="isImageFormat(item.format)" :src="thumbUrl(item)" :alt="item.name" loading="lazy" />
                <span v-else class="mono" style="font-size: 10px; font-weight: 700">{{ item.format.toUpperCase() }}</span>
              </button>
              <div class="archive-page-info">
                <span class="archive-page-name">{{ item.name }}</span>
                <span v-if="item.structured_facts?.page_role" class="archive-page-role">{{ item.structured_facts.page_role }}</span>
              </div>
              <div class="archive-page-right">
                <span v-if="item.valid_through" class="subtle mono">至 {{ item.valid_through }}</span>
                <span v-if="validityBadge(item.valid_through)" class="badge" :class="`badge-${validityBadge(item.valid_through)!.tone}`">
                  {{ validityBadge(item.valid_through)!.label }}
                </span>
                <span v-if="item.status !== 'active'" class="badge" :class="`badge-${MATERIAL_STATUS_META[item.status].tone}`">
                  {{ MATERIAL_STATUS_META[item.status].label }}
                </span>
                <button type="button" class="btn btn-ghost btn-sm" @click="openPreview(item)">预览</button>
                <button type="button" class="btn btn-ghost btn-sm" @click="openDetail(item.material_id)">详情</button>
                <button
                  v-if="isSuperadmin"
                  type="button"
                  class="btn btn-sm"
                  :class="item.status === 'pending_review' ? 'btn-primary' : 'btn-ghost'"
                  :disabled="togglingId === item.material_id"
                  @click="handleQuickToggleStatus(item)"
                >
                  {{ quickStatusLabel(item.status) }}
                </button>
              </div>
            </div>
          </div>
        </div>

        <!-- Standalone ungrouped materials (shown cleanly inline, same low density) -->
        <div v-for="item in groupedViewData.standalone" :key="item.material_id" class="archive-pack-row">
          <div class="archive-pack-head" @click="openPreview(item)">
            <div style="display: flex; align-items: center; gap: 12px; flex: 1; min-width: 0">
              <input
                v-if="showBatchBar"
                type="checkbox"
                :checked="selectedIds.includes(item.material_id)"
                @click.stop
                @change="toggleSelection(item.material_id)"
              />
              <button type="button" class="archive-thumb-sm" :title="`预览 ${item.name}`" @click.stop="openPreview(item)">
                <img v-if="isImageFormat(item.format)" :src="thumbUrl(item)" :alt="item.name" loading="lazy" />
                <span v-else class="mono" style="font-size: 10px; font-weight: 700">{{ item.format.toUpperCase() }}</span>
              </button>
              <div class="archive-pack-main">
                <div class="archive-pack-title-line">
                  <span v-if="filterCategory === 'all'" class="archive-cat-tag">{{ shortCategoryLabel(item.category) }}</span>
                  <span class="archive-pack-title">{{ item.name }}</span>
                  <span v-if="validityBadge(item.valid_through)" class="badge" :class="`badge-${validityBadge(item.valid_through)!.tone}`">
                    {{ validityBadge(item.valid_through)!.label }}
                  </span>
                  <span v-if="item.status !== 'active'" class="badge" :class="`badge-${MATERIAL_STATUS_META[item.status].tone}`">
                    {{ MATERIAL_STATUS_META[item.status].label }}
                  </span>
                </div>
                <div class="archive-pack-meta">
                  <span>单件原件</span>
                  <span v-if="item.valid_through" class="archive-pack-meta-dot mono">效期至 {{ item.valid_through }}</span>
                  <span v-for="pill in formatStructuredFactPills(materialDisplayFacts(item)).slice(0, 2)" :key="pill.key" class="archive-pack-meta-dot">
                    {{ pill.text }}
                  </span>
                </div>
              </div>
            </div>
            <div class="archive-pack-actions" @click.stop>
              <button type="button" class="btn btn-ghost btn-sm" @click="openPreview(item)">预览</button>
              <button type="button" class="btn btn-ghost btn-sm" @click="openDetail(item.material_id)">详情</button>
              <button
                v-if="isSuperadmin"
                type="button"
                class="btn btn-sm"
                :class="item.status === 'pending_review' ? 'btn-primary' : 'btn-ghost'"
                :disabled="togglingId === item.material_id"
                @click="handleQuickToggleStatus(item)"
              >
                {{ quickStatusLabel(item.status) }}
              </button>
            </div>
          </div>
        </div>
      </div>

      <!-- Flat Single-Page Table View (calm, 5 columns, technical fields inside Detail modal) -->
      <div v-else class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <th v-if="showBatchBar" style="width: 34px" />
              <th>资料名称与所属套包</th>
              <th style="width: 108px">分类</th>
              <th style="width: 130px">有效期</th>
              <th style="width: 82px">状态</th>
              <th style="text-align: right; width: 196px">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in visibleTableMaterials" :key="item.material_id">
              <td v-if="showBatchBar" style="padding-right: 4px">
                <input type="checkbox" :checked="selectedIdSet.has(item.material_id)" @change="toggleSelection(item.material_id)" />
              </td>
              <td>
                <div style="display: flex; align-items: center; gap: 10px">
                  <button type="button" class="archive-thumb-sm" :title="`预览 ${item.name}`" @click="openPreview(item)">
                    <img v-if="isImageFormat(item.format)" :src="thumbUrl(item)" :alt="item.name" loading="lazy" decoding="async" />
                    <span v-else class="mono" style="font-size: 10px; font-weight: 700">{{ item.format.toUpperCase() }}</span>
                  </button>
                  <div style="min-width: 0">
                    <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                      <span style="font-weight: 600">{{ item.name }}</span>
                      <span v-if="item.structured_facts?.page_role" class="archive-page-role">{{ item.structured_facts.page_role }}</span>
                    </div>
                    <div v-if="item.group_title || item.group_key" class="subtle" style="font-size: 12px">
                      {{ item.group_title || item.group_key }}
                    </div>
                  </div>
                </div>
              </td>
              <td><span class="archive-cat-tag">{{ shortCategoryLabel(item.category) }}</span></td>
              <td class="mono" style="font-size: 12px">
                <span v-if="item.valid_through" class="subtle">至 {{ item.valid_through }}</span>
                <span v-else class="subtle">—</span>
                <div v-if="validityBadge(item.valid_through)" style="margin-top: 2px">
                  <span class="badge" :class="`badge-${validityBadge(item.valid_through)!.tone}`">
                    {{ validityBadge(item.valid_through)!.label }}
                  </span>
                </div>
              </td>
              <td>
                <span v-if="item.status !== 'active'" class="badge" :class="`badge-${MATERIAL_STATUS_META[item.status].tone}`">
                  {{ MATERIAL_STATUS_META[item.status].label }}
                </span>
                <span v-else class="subtle" style="font-size: 12.5px">已启用</span>
              </td>
              <td style="text-align: right; white-space: nowrap">
                <button type="button" class="btn btn-ghost btn-sm" @click="openPreview(item)">预览</button>
                <button type="button" class="btn btn-ghost btn-sm" @click="openDetail(item.material_id)">详情</button>
                <button
                  v-if="isSuperadmin"
                  type="button"
                  class="btn btn-sm"
                  :class="item.status === 'pending_review' ? 'btn-primary' : 'btn-ghost'"
                  :disabled="togglingId === item.material_id"
                  @click="handleQuickToggleStatus(item)"
                >
                  {{ quickStatusLabel(item.status) }}
                </button>
              </td>
            </tr>
          </tbody>
        </table>
        <div
          v-if="remainingTableMaterials > 0"
          style="display: flex; justify-content: center; gap: 8px; padding: 12px; border-top: 1px solid var(--border-hairline)"
        >
          <button type="button" class="btn btn-secondary btn-sm" @click="visibleTableCount += TABLE_PAGE_SIZE">
            加载更多（剩余 {{ remainingTableMaterials }} 件）
          </button>
          <button type="button" class="btn btn-ghost btn-sm" @click="visibleTableCount = filteredMaterials.length">
            显示全部 {{ filteredMaterials.length }} 件
          </button>
        </div>
      </div>

      <div
        v-if="viewMode === 'grouped' && remainingGroups > 0"
        style="display: flex; justify-content: center; gap: 8px; padding: 12px; border-top: 1px solid var(--border-hairline)"
      >
        <button type="button" class="btn btn-secondary btn-sm" @click="visibleGroupCount += GROUP_PAGE_SIZE">
          加载更多套包（剩余 {{ remainingGroups }} 套）
        </button>
        <button type="button" class="btn btn-ghost btn-sm" @click="visibleGroupCount = groupedViewData.groups.length">
          显示全部 {{ groupedViewData.groups.length }} 套
        </button>
      </div>

      <!-- Standalone ungrouped items appended below Roster/Ledger when in specialized category view -->
      <div
        v-if="viewMode === 'grouped' && (filterCategory === 'personnel_social_security' || filterCategory === 'performance_contract') && groupedViewData.groups.length && groupedViewData.standalone.length"
        class="archive-pack-list"
        style="border-top: 1px solid var(--border-hairline)"
      >
        <div style="padding: 8px 18px; font-size: 12px; color: var(--ink-muted); background: var(--bg-subtle)">
          未归套单件（{{ groupedViewData.standalone.length }}）
        </div>
        <div v-for="item in groupedViewData.standalone" :key="item.material_id" class="archive-pack-row">
          <div class="archive-pack-head" @click="openPreview(item)">
            <div style="display: flex; align-items: center; gap: 10px">
              <button type="button" class="archive-thumb-sm" @click.stop="openPreview(item)">
                <img v-if="isImageFormat(item.format)" :src="thumbUrl(item)" :alt="item.name" loading="lazy" />
                <span v-else class="mono" style="font-size: 10px; font-weight: 700">{{ item.format.toUpperCase() }}</span>
              </button>
              <span class="archive-page-name">{{ item.name }}</span>
            </div>
            <div class="archive-pack-actions" @click.stop>
              <span v-if="item.status !== 'active'" class="badge" :class="`badge-${MATERIAL_STATUS_META[item.status].tone}`">
                {{ MATERIAL_STATUS_META[item.status].label }}
              </span>
              <button type="button" class="btn btn-ghost btn-sm" @click="openPreview(item)">预览</button>
              <button type="button" class="btn btn-ghost btn-sm" @click="openDetail(item.material_id)">详情</button>
              <button
                v-if="isSuperadmin"
                type="button"
                class="btn btn-sm"
                :class="item.status === 'pending_review' ? 'btn-primary' : 'btn-ghost'"
                :disabled="togglingId === item.material_id"
                @click="handleQuickToggleStatus(item)"
              >
                {{ quickStatusLabel(item.status) }}
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Tab 2: Fixed Company Profile -->
    <div v-else class="card">
      <div class="card-header">
        <div>
          <h2 class="card-title">公司基础档案</h2>
          <div class="subtle" style="font-size: 12.5px; margin-top: 2px">
            已填字段自动回填到标书基本情况表与落款，每次修改保留版本与来源记录。
          </div>
        </div>
        <span class="badge badge-muted mono">
          v{{ profile.revision }}<template v-if="health"> · 已填 {{ health.profile.filled_count }}/{{ health.profile.total_count }}</template>
        </span>
      </div>

      <div class="card-body stack-md">
        <div v-if="!isSuperadmin" class="banner banner-info">
          <Icon name="shield" :size="16" />
          <span>当前为只读视图；如需修改公司基础档案，请联系管理员。</span>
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
                  <span v-if="field.core && !profileDraft[field.key]" style="color: var(--warning); font-weight: 500">（建议填写）</span>
                </label>
                <input
                  :id="`prof-${field.key}`"
                  v-model="profileDraft[field.key]"
                  class="input"
                  type="text"
                  :placeholder="field.placeholder"
                />
                <span v-if="profile.sources?.[field.key]" class="field-hint">来源：{{ profile.sources[field.key] }}</span>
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
              placeholder="例如：核对 2026 年营业执照副本及开户许可证原件"
            />
          </div>

          <div style="display: flex; justify-content: flex-end; gap: 10px">
            <button type="button" class="btn btn-secondary" @click="syncProfileDraft(profile)">还原修改</button>
            <button type="submit" class="btn btn-primary" :disabled="savingProfile">
              <span v-if="savingProfile" class="spinner" />
              <span>保存为 v{{ profile.revision + 1 }}</span>
            </button>
          </div>
        </form>

        <div v-else class="grid-2">
          <div class="kpi-tile">
            <div class="kpi-label">公司名称</div>
            <div style="font-size: 16px; font-weight: 600; margin-top: 6px">{{ profile.fields.company_name || '尚未维护' }}</div>
          </div>
          <div class="kpi-tile">
            <div class="kpi-label">统一社会信用代码</div>
            <div class="mono" style="font-size: 16px; font-weight: 600; margin-top: 6px">{{ profile.fields.unified_social_credit_code || '尚未维护' }}</div>
          </div>
        </div>
      </div>
    </div>

    <!-- Simplified Upload Modal (advanced facts & technical options folded cleanly) -->
    <div v-if="showUploadModal" class="modal-backdrop" @click.self="showUploadModal = false">
      <div class="modal-panel wide" role="dialog" aria-modal="true" aria-label="上传公司资料">
        <div class="modal-header">
          <div>
            <h3 class="card-title">上传公司资料</h3>
            <div class="subtle" style="font-size: 12px; margin-top: 2px">
              多页扫描 PDF 或 ZIP 需自动拆页与 OCR 识别时，推荐直接拖入
              <RouterLink to="/company/assistant" @click="showUploadModal = false">档案智能助手</RouterLink>
            </div>
          </div>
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
            <Icon name="upload" :size="22" />
            <div style="font-weight: 600; margin-top: 6px">
              {{
                uploadFiles.length === 0
                  ? '点击或拖拽原件文件（支持多选归入同一套包）'
                  : uploadFiles.length === 1
                    ? uploadFiles[0].name
                    : `已选 ${uploadFiles.length} 个文件`
              }}
            </div>
            <div class="subtle" style="font-size: 12px; margin-top: 3px">
              {{
                uploadFiles.length > 1
                  ? uploadFiles.slice(0, 4).map((f) => f.name).join('、') + (uploadFiles.length > 4 ? ' 等' : '')
                  : '支持 PDF、DOCX、XLSX、PNG、JPG'
              }}
            </div>
          </div>

          <div class="grid-2">
            <div class="field">
              <label class="field-label">资料分类 *</label>
              <select v-model="uploadForm.category" class="select">
                <option v-for="c in MATERIAL_CATEGORIES" :key="c.value" :value="c.value">{{ c.label }}</option>
              </select>
            </div>
            <div class="field">
              <label class="field-label">{{ uploadFiles.length > 1 ? '单件命名' : '资料名称 *' }}</label>
              <input v-if="uploadFiles.length <= 1" v-model="uploadForm.name" class="input" placeholder="例如：营业执照副本（2026）" />
              <input v-else class="input" disabled value="自动采用各原件文件名" />
            </div>
          </div>

          <div class="grid-2">
            <div class="field">
              <label class="field-label">归入已有套包（可选）</label>
              <select v-model="uploadGroupPreset" class="select">
                <option value="__new__">不选 / 新建成套资料</option>
                <option v-for="g in matchingCategoryGroups" :key="g.group_key" :value="g.group_key">
                  {{ g.group_title }}（{{ g.count }} 件）
                </option>
              </select>
            </div>
            <div class="field">
              <label class="field-label">套包名称（留空为单件）</label>
              <input v-model="uploadForm.group_title" class="input" placeholder="例如：2026 酒泉阴保合同 / 张胜国" />
            </div>
          </div>

          <details class="fold-section">
            <summary>{{ shortCategoryLabel(uploadForm.category) }} · 关键筛选信息（选填）</summary>
            <div class="grid-2">
              <div v-for="spec in STRUCTURED_FACT_SCHEMAS[uploadForm.category]" :key="spec.key" class="field">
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
          </details>

          <details class="fold-section">
            <summary>有效期、初始状态与高级选项（选填）</summary>
            <div class="stack-sm">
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
                  <label class="field-label">初始状态</label>
                  <select v-model="uploadForm.status" class="select">
                    <option value="pending_review">待核对（推荐）</option>
                    <option value="active">立即启用</option>
                    <option value="inactive">暂不启用</option>
                  </select>
                </div>
              </div>
              <div class="grid-2">
                <div class="field">
                  <label class="field-label">检索标签（逗号分隔）</label>
                  <input v-model="uploadForm.tagsText" class="input" placeholder="例如：阴保, 国家管网" />
                </div>
                <div class="field">
                  <label class="field-label">来源备注</label>
                  <input v-model="uploadForm.source_note" class="input" placeholder="说明原件来源" />
                </div>
              </div>
              <div class="grid-2">
                <div class="field">
                  <label class="field-label">分组编号（留空自动生成）</label>
                  <input v-model="uploadForm.group_key" class="input mono" placeholder="小写字母/数字/短横线" />
                </div>
                <div v-if="uploadFiles.length <= 1" class="field">
                  <label class="field-label">PDF 选定物理页</label>
                  <input v-model="uploadForm.pagesText" class="input" placeholder="如：1,2,3" />
                </div>
              </div>
            </div>
          </details>
        </div>
        <div class="modal-footer">
          <span v-if="uploadProgressText" class="subtle" style="margin-right: auto; font-size: 12.5px">{{ uploadProgressText }}</span>
          <button type="button" class="btn btn-secondary" @click="showUploadModal = false">取消</button>
          <button type="button" class="btn btn-primary" :disabled="uploading" @click="handleUploadMaterial">
            <span v-if="uploading" class="spinner" />
            <span>{{ uploading ? '上传中…' : uploadFiles.length > 1 ? `批量上传（${uploadFiles.length} 份）` : '确认上传' }}</span>
          </button>
        </div>
      </div>
    </div>

    <!-- Rename Group Modal -->
    <div v-if="renameTarget" class="modal-backdrop" @click.self="renameTarget = null">
      <div class="modal-panel" style="max-width: 460px" role="dialog" aria-modal="true" aria-label="重命名套包">
        <div class="modal-header">
          <div>
            <h3 class="card-title">重命名套包</h3>
            <div class="subtle" style="font-size: 12px; margin-top: 2px">
              将同步更新该套包内全部 {{ renameTarget.items.length }} 件资料的名称
            </div>
          </div>
          <button type="button" class="btn btn-ghost btn-sm" @click="renameTarget = null">
            <Icon name="x" :size="16" />
          </button>
        </div>
        <div class="modal-body stack-sm">
          <div v-if="renameError" class="banner banner-danger" role="alert">{{ renameError }}</div>
          <div class="field">
            <label class="field-label" for="rename-group-input">套包名称</label>
            <input
              id="rename-group-input"
              v-model="renameTitle"
              class="input"
              maxlength="200"
              @keydown.enter.prevent="handleSaveRename"
            />
          </div>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn btn-secondary" @click="renameTarget = null">取消</button>
          <button type="button" class="btn btn-primary" :disabled="renamingGroup" @click="handleSaveRename">
            <span v-if="renamingGroup" class="spinner" />
            <span>保存</span>
          </button>
        </div>
      </div>
    </div>

    <!-- Personnel Package Status Modal -->
    <div v-if="personnelStatusTarget" class="modal-backdrop" @click.self="personnelStatusTarget = null">
      <div class="modal-panel" style="max-width: 500px" role="dialog" aria-modal="true" aria-label="维护人员状态">
        <div class="modal-header">
          <div>
            <h3 class="card-title">维护人员状态 · {{ personnelStatusTarget.group_title }}</h3>
            <div class="subtle" style="font-size: 12px; margin-top: 2px">
              同步到该人员整套 {{ personnelStatusTarget.items.length }} 件资料并刷新检索索引
            </div>
          </div>
          <button type="button" class="btn btn-ghost btn-sm" @click="personnelStatusTarget = null">
            <Icon name="x" :size="16" />
          </button>
        </div>
        <div class="modal-body stack-md">
          <div v-if="personnelStatusError" class="banner banner-danger" role="alert">{{ personnelStatusError }}</div>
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
                placeholder="在建占用时填写，清空则清除"
              />
            </div>
            <div class="field">
              <label class="field-label" for="group-avail-after">预计释放日期</label>
              <input id="group-avail-after" v-model="personnelStatusForm.available_after" class="input" type="date" />
            </div>
          </div>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn btn-secondary" @click="personnelStatusTarget = null">取消</button>
          <button type="button" class="btn btn-primary" :disabled="savingPersonnelStatus" @click="handleSavePersonnelGroupStatus">
            <span v-if="savingPersonnelStatus" class="spinner" />
            <span>{{ savingPersonnelStatus ? '正在同步…' : '保存并同步' }}</span>
          </button>
        </div>
      </div>
    </div>

    <!-- Contract Sub-Items Modal (view for all users, CRUD for superadmin) -->
    <div v-if="subItemsModal.open" class="modal-backdrop" @click.self="!subItemsModal.saving && (subItemsModal.open = false)">
      <div
        class="modal-panel wide"
        role="dialog"
        aria-modal="true"
        aria-label="综合合同分项明细"
        style="max-width: 780px"
        data-testid="contract-sub-items-modal"
      >
        <div class="modal-header">
          <div>
            <h3 class="card-title">综合合同分项明细</h3>
            <div class="subtle" style="font-size: 12px; margin-top: 2px">{{ subItemsModal.title }}</div>
          </div>
          <button type="button" class="btn btn-ghost btn-sm" :disabled="subItemsModal.saving" @click="subItemsModal.open = false">
            <Icon name="x" :size="16" />
          </button>
        </div>
        <div class="modal-body stack-sm" style="max-height: 64vh; overflow-y: auto">
          <div v-if="subItemsModal.loading" class="empty-state">
            <span class="spinner" /> 正在加载分项…
          </div>
          <template v-else>
            <div class="subtle" style="font-size: 12px; margin-bottom: 6px">
              每个分项会生成独立短向量（MaxSim 精确归并），只写“实际实施的内容”（避免写“不含某某服务”）。保存后保留历史版本快照，不改动旧标书运行。
            </div>
            <div v-if="!subItemsModal.rows.length" class="empty-state" style="padding: 20px">
              暂未录入综合合同分项。
            </div>
            <div
              v-for="(row, idx) in subItemsModal.rows"
              :key="idx"
              style="border: 1px solid var(--border); background: var(--surface-subtle, #fafbfc); border-radius: 8px; padding: 10px 12px; margin-bottom: 8px"
            >
              <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 6px">
                <strong style="font-size: 12.5px">分项 #{{ idx + 1 }}</strong>
                <button
                  v-if="isSuperadmin"
                  type="button"
                  class="btn btn-ghost btn-sm"
                  style="color: var(--danger)"
                  @click="removeSubItemRow(idx)"
                >
                  删除
                </button>
              </div>
              <div class="grid-2" style="gap: 8px; margin-bottom: 8px">
                <div>
                  <div class="subtle" style="font-size: 11px; margin-bottom: 3px">专业标签</div>
                  <input
                    v-model="row.discipline_tag"
                    class="input"
                    type="text"
                    :disabled="!isSuperadmin"
                    placeholder="如：交流排流 / 深井阳极 / 外检测"
                  />
                </div>
                <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px">
                  <div>
                    <div class="subtle" style="font-size: 11px; margin-bottom: 3px">分项金额（万元）</div>
                    <input
                      v-model="row.amount_wan"
                      class="input"
                      type="text"
                      :disabled="!isSuperadmin"
                      placeholder="选填"
                    />
                  </div>
                  <div>
                    <div class="subtle" style="font-size: 11px; margin-bottom: 3px">来源页码</div>
                    <input
                      v-model="row.source_pages_text"
                      class="input"
                      type="text"
                      :disabled="!isSuperadmin"
                      placeholder="如 12,13"
                    />
                  </div>
                </div>
              </div>
              <div class="subtle" style="font-size: 11px; margin-bottom: 3px">分项内容摘要</div>
              <textarea
                v-model="row.title_or_summary"
                class="input"
                rows="2"
                :disabled="!isSuperadmin"
                placeholder="分项内容摘要（必填，例如：500kV高压输电走廊并行段固态去耦合器安装调试与锌带接地极施工）"
              />
            </div>
            <div>
              <button v-if="isSuperadmin" type="button" class="btn btn-secondary btn-sm" @click="addSubItemRow">
                + 新增分项
              </button>
            </div>
          </template>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn btn-secondary" :disabled="subItemsModal.saving" @click="subItemsModal.open = false">
            {{ isSuperadmin ? '取消' : '关闭' }}
          </button>
          <button v-if="isSuperadmin" type="button" class="btn btn-primary" :disabled="subItemsModal.loading || subItemsModal.saving" @click="handleSaveSubItems">
            <span v-if="subItemsModal.saving" class="spinner" />
            <span>{{ subItemsModal.saving ? '正在保存并同步向量…' : '保存分项' }}</span>
          </button>
        </div>
      </div>
    </div>

    <!-- Detail & Preview Modals -->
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
      :can-approve="Boolean(isSuperadmin && previewMaterial?.status === 'pending_review')"
      :approving="Boolean(previewMaterial && togglingId === previewMaterial.material_id)"
      @close="previewTarget = null"
      @detail="openDetailFromPreview"
      @approve="handleApproveFromPreview"
    />
  </div>
</template>
