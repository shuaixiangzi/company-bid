<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue';
import { Checkbox, DatePicker, Dropdown, Input, Menu, MenuItem, Segmented, Select, SelectOption } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type {
  ArchiveEntityFacetsResponse,
  ArchiveEntityPageItem,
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
  extractArchiveReviewReason,
  formatStructuredFactPills,
  resolveArchiveFourStatus,
  validityBadge,
} from '@/utils/format';
import Icon from '@/components/Icon.vue';
import CompanyMaterialDetailModal from '@/components/CompanyMaterialDetailModal.vue';
import CompanyMaterialPreviewModal from '@/components/CompanyMaterialPreviewModal.vue';
import CompanyWritingHabitsPanel from '@/components/CompanyWritingHabitsPanel.vue';
import CompanyLetterTemplatesPanel from '@/components/CompanyLetterTemplatesPanel.vue';
import ArchivePackageCardModal from '@/components/ArchivePackageCardModal.vue';
import ArchivePdfPageTaggerModal from '@/components/ArchivePdfPageTaggerModal.vue';
import MonthlySocialSecurityModal from '@/components/MonthlySocialSecurityModal.vue';
import ArchiveDriveSyncModal from '@/components/ArchiveDriveSyncModal.vue';
import ArchiveBatchEnrichModal from '@/components/ArchiveBatchEnrichModal.vue';
import ArchiveFastReviewModal, { type FastReviewQueueItem } from '@/components/ArchiveFastReviewModal.vue';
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

const activeTab = ref<'materials' | 'profile' | 'habits' | 'letters'>('materials');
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
const HOT_SINCE_YEAR = 2023;
const facets = ref<ArchiveEntityFacetsResponse | null>(null);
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
const showDriveSyncModal = ref(false);
const showBatchEnrichModal = ref(false);
const batchEnrichPreset = ref<{ entityIds: string[] | null; title: string }>({ entityIds: null, title: '' });
const selectedContractIds = ref<string[]>([]);
const batchVerifying = ref(false);
const filterVerificationStatus = ref<string>('all');
const groupedSortBy = ref<'default' | 'amount_desc' | 'year_desc' | 'needs_review_first'>('default');
const fastReviewModal = reactive<{
  open: boolean;
  queue: FastReviewQueueItem[];
  initialIndex: number;
}>({
  open: false,
  queue: [],
  initialIndex: 0,
});
const cardModalEntity = ref<ArchiveEntitySummary | null>(null);
const pdfTaggerTarget = ref<{ entity_id: string; title: string } | null>(null);
const monthlySsTarget = ref<{ group_key: string; person_name: string; group_title: string } | null>(null);
const entityFilters = reactive({
  tier: 'all' as 'all' | 'hot' | 'cold',
  year_from: '',
  year_to: '',
  amount_min: '',
  amount_max: '',
  discipline_tag: 'all',
  missing_flag: 'all',
  verification_status: 'all',
  personnel_binding: 'all' as 'all' | 'pending' | 'bound' | 'unassigned',
  sort_by: 'updated_desc',
});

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
  status: 'active' as MaterialStatus,
  group_key: '',
  group_title: '',
  tagsText: '',
  valid_from: '',
  valid_through: '',
  pagesText: '',
  source_note: '',
  autoEnrichAfterUpload: false,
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
  { value: 'grouped', label: '按套包' },
  { value: 'table', label: '按单文件' },
  { value: 'entities', label: '台账清单' },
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
  verificationStatus: string;
  reviewReason: string;
  fourStatus: { key: 'human_verified' | 'needs_review' | 'ai_extracted' | 'unrecognized'; label: string; tone: string };
  needsReview: boolean;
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
        verificationStatus: 'scanned_raw',
        reviewReason: '',
        fourStatus: { key: 'unrecognized', label: '未识别', tone: 'muted' },
        needsReview: false,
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
    const verSet = new Set(bucket.items.map((it) => it.verification_status).filter(Boolean));
    if (verSet.has('human_verified')) bucket.verificationStatus = 'human_verified';
    else if (verSet.has('ai_extracted')) bucket.verificationStatus = 'ai_extracted';
    else if (verSet.has('auto_indexed')) bucket.verificationStatus = 'auto_indexed';
    else if (verSet.has('pending_review')) bucket.verificationStatus = 'pending_review';
    else bucket.verificationStatus = 'scanned_raw';
    bucket.reviewReason = extractArchiveReviewReason(
      bucket.mergedFacts,
      bucket.verificationStatus,
      bucket.category,
    );
    bucket.needsReview = Boolean(bucket.reviewReason);
    bucket.fourStatus = resolveArchiveFourStatus(bucket.verificationStatus, bucket.reviewReason);

    if (bucket.category === 'personnel_social_security') {
      const facts = materialDisplayFacts(bucket.items.find((item) => item.status === 'active') ?? bucket.items[0]);
      for (const key of PERSONNEL_FACT_KEYS) {
        delete bucket.mergedFacts[key];
        if (facts[key] != null) bucket.mergedFacts[key] = facts[key];
      }
      bucket.certSummary = computeCertSummary(bucket.items, bucket.mergedFacts);
    }
  }
  const allGroups = Array.from(groupMap.values());
  let groups = allGroups;
  if (filterVerificationStatus.value !== 'all') {
    groups = groups.filter((g) => g.fourStatus.key === filterVerificationStatus.value);
  }
  const numAmount = (g: MaterialGroupBucket) => {
    const raw = g.mergedFacts.contract_amount_wan;
    const n = raw === null || raw === undefined || raw === '' ? -1 : Number(raw);
    return Number.isFinite(n) ? n : -1;
  };
  const numYear = (g: MaterialGroupBucket) => {
    const raw = g.mergedFacts.signed_year;
    const n = raw === null || raw === undefined || raw === '' ? -1 : Number(raw);
    return Number.isFinite(n) ? n : -1;
  };
  if (groupedSortBy.value === 'amount_desc') {
    groups = [...groups].sort((a, b) => numAmount(b) - numAmount(a) || a.group_title.localeCompare(b.group_title, 'zh-CN'));
  } else if (groupedSortBy.value === 'year_desc') {
    groups = [...groups].sort((a, b) => numYear(b) - numYear(a) || numAmount(b) - numAmount(a));
  } else if (groupedSortBy.value === 'needs_review_first') {
    groups = [...groups].sort(
      (a, b) => Number(b.needsReview) - Number(a.needsReview) || numAmount(b) - numAmount(a),
    );
  }
  return {
    allGroups,
    groups,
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

const activePackCount = computed(() => {
  if (facets.value && (viewMode.value === 'entities' || !materials.value.length)) {
    return facets.value.totals.active;
  }
  return countPacks(materials.value.filter((m) => m.status === 'active'));
});

function facetCountForBucket(
  bucket: { total: number; active: number; pending_review: number; inactive: number } | undefined,
): number {
  if (!bucket) return 0;
  if (filterStatus.value === 'active') return bucket.active;
  if (filterStatus.value === 'pending_review') return bucket.pending_review;
  if (filterStatus.value === 'inactive') return bucket.inactive;
  return bucket.total;
}

const categoryPackCounts = computed(() => {
  const counts: Record<string, number> = {};
  if (facets.value && (viewMode.value === 'entities' || !materials.value.length)) {
    for (const cat of MATERIAL_CATEGORIES) {
      counts[cat.value] = facetCountForBucket(facets.value.by_category[cat.value]);
    }
    return counts;
  }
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
  if (viewMode.value === 'grouped' || viewMode.value === 'entities') return categoryPackCounts.value;
  const counts: Record<string, number> = {};
  for (const m of statusScopedMaterials.value) {
    counts[m.category] = (counts[m.category] || 0) + 1;
  }
  return counts;
});

function categoryDisplayCount(category: MaterialCategory): number {
  return categoryDisplayCounts.value[category] || 0;
}

const totalPackCount = computed(() => {
  if (facets.value && (viewMode.value === 'entities' || !materials.value.length)) {
    return facetCountForBucket(facets.value.totals);
  }
  return countPacks(statusScopedMaterials.value);
});
const visibleGroups = computed(() => groupedViewData.value.groups.slice(0, visibleGroupCount.value));
const remainingGroups = computed(() => Math.max(0, groupedViewData.value.groups.length - visibleGroupCount.value));
const selectedIdSet = computed(() => new Set(selectedIds.value));

const verificationFilterOptions = [
  { value: 'all', label: '全部识别状态' },
  { value: 'scanned_raw', label: '未识别' },
  { value: 'ai_extracted', label: 'AI 已识别' },
  { value: 'pending_review', label: '需核对' },
  { value: 'human_verified', label: '已核定' },
];
const groupedVerificationFilterOptions = [
  { value: 'all', label: '全部识别状态' },
  { value: 'unrecognized', label: '未识别' },
  { value: 'ai_extracted', label: 'AI 已识别' },
  { value: 'needs_review', label: '需核对' },
  { value: 'human_verified', label: '已核定' },
];
const groupedSortOptions = [
  { value: 'default', label: '默认排序' },
  { value: 'amount_desc', label: '金额从高到低' },
  { value: 'year_desc', label: '年份最新' },
  { value: 'needs_review_first', label: '需核对优先' },
];

const selectedContractIdSet = computed(() => new Set(selectedContractIds.value));

const visibleContractChoices = computed<Array<{ entityId: string; verificationStatus: string }>>(() => {
  if (viewMode.value === 'entities') {
    return entityItems.value
      .filter((e) => e.category === 'performance_contract')
      .map((e) => ({ entityId: e.entity_id, verificationStatus: e.verification_status }));
  }
  if (viewMode.value === 'grouped') {
    return visibleGroups.value
      .filter((g) => g.category === 'performance_contract')
      .map((g) => ({ entityId: entityIdForPerformanceBucket(g), verificationStatus: g.verificationStatus }));
  }
  return [];
});

const unrecognizedVisibleContractIds = computed(() =>
  visibleContractChoices.value
    .filter((c) => c.verificationStatus !== 'ai_extracted' && c.verificationStatus !== 'human_verified')
    .map((c) => c.entityId),
);

const allVisibleContractsSelected = computed(() => {
  const list = visibleContractChoices.value;
  return list.length > 0 && list.every((c) => selectedContractIdSet.value.has(c.entityId));
});

function toggleContractSelect(entityId: string) {
  if (selectedContractIdSet.value.has(entityId)) {
    selectedContractIds.value = selectedContractIds.value.filter((id) => id !== entityId);
  } else {
    selectedContractIds.value = [...selectedContractIds.value, entityId];
  }
}

function toggleSelectAllVisibleContracts() {
  const visibleIds = visibleContractChoices.value.map((c) => c.entityId);
  if (!visibleIds.length) return;
  if (allVisibleContractsSelected.value) {
    const drop = new Set(visibleIds);
    selectedContractIds.value = selectedContractIds.value.filter((id) => !drop.has(id));
  } else {
    const merged = new Set(selectedContractIds.value);
    for (const id of visibleIds) merged.add(id);
    selectedContractIds.value = Array.from(merged);
  }
}

function selectUnrecognizedContracts() {
  selectedContractIds.value = [...unrecognizedVisibleContractIds.value];
}

function openBatchEnrichSelected() {
  if (!selectedContractIds.value.length) return;
  batchEnrichPreset.value = {
    entityIds: [...selectedContractIds.value],
    title: `已选 ${selectedContractIds.value.length} 份合同`,
  };
  showBatchEnrichModal.value = true;
}

function entityReviewReason(ent: ArchiveEntitySummary): string {
  return extractArchiveReviewReason(ent.structured_facts, ent.verification_status, ent.category, {
    client_name: ent.client_name,
    amount_wan: ent.amount_wan,
    sign_year: ent.sign_year,
  });
}

function entityFourStatus(ent: ArchiveEntitySummary) {
  return resolveArchiveFourStatus(ent.verification_status, entityReviewReason(ent));
}

function entityNeedsReview(ent: ArchiveEntitySummary): boolean {
  return Boolean(entityReviewReason(ent));
}

function toFastReviewItemFromBucket(bucket: MaterialGroupBucket): FastReviewQueueItem {
  const rawAmt = bucket.mergedFacts.contract_amount_wan;
  const rawYr = bucket.mergedFacts.signed_year;
  return {
    entity_id: entityIdForPerformanceBucket(bucket),
    category: bucket.category,
    title: bucket.group_title,
    status: bucket.activeCount > 0 ? 'active' : bucket.pendingCount > 0 ? 'pending_review' : 'inactive',
    verification_status: bucket.verificationStatus,
    contract_code: typeof bucket.mergedFacts.contract_code === 'string' ? bucket.mergedFacts.contract_code : null,
    client_name: typeof bucket.mergedFacts.client_name === 'string' ? bucket.mergedFacts.client_name : null,
    sign_year: rawYr != null && rawYr !== '' ? Number(rawYr) : null,
    amount_wan: rawAmt != null && rawAmt !== '' ? Number(rawAmt) : null,
    structured_facts: bucket.mergedFacts,
    review_reason: bucket.reviewReason,
  };
}

function toFastReviewItemFromEntity(ent: ArchiveEntitySummary): FastReviewQueueItem {
  return {
    entity_id: ent.entity_id,
    category: ent.category,
    title: ent.title,
    status: ent.status,
    verification_status: ent.verification_status,
    contract_code: ent.contract_code,
    client_name: ent.client_name,
    sign_year: ent.sign_year,
    amount_wan: ent.amount_wan,
    structured_facts: ent.structured_facts,
    review_reason: entityReviewReason(ent),
  };
}

const needsReviewContracts = computed<FastReviewQueueItem[]>(() => {
  const list: FastReviewQueueItem[] =
    viewMode.value === 'entities'
      ? entityItems.value
          .filter((e) => e.category === 'performance_contract' && entityNeedsReview(e))
          .map(toFastReviewItemFromEntity)
      : groupedViewData.value.allGroups
          .filter((g) => g.category === 'performance_contract' && g.needsReview)
          .map(toFastReviewItemFromBucket);
  return list.sort((a, b) => (b.amount_wan ?? -1) - (a.amount_wan ?? -1));
});

function openFastReviewQueue(items: FastReviewQueueItem[], initialIndex = 0) {
  if (!items.length) return;
  fastReviewModal.queue = items;
  fastReviewModal.initialIndex = Math.max(0, Math.min(initialIndex, items.length - 1));
  fastReviewModal.open = true;
}

function openFastReviewForNeedsReview() {
  openFastReviewQueue(needsReviewContracts.value, 0);
}

function openFastReviewForSingleBucket(bucket: MaterialGroupBucket) {
  const targetId = entityIdForPerformanceBucket(bucket);
  if (bucket.needsReview && needsReviewContracts.value.some((x) => x.entity_id === targetId)) {
    const idx = needsReviewContracts.value.findIndex((x) => x.entity_id === targetId);
    openFastReviewQueue(needsReviewContracts.value, idx);
    return;
  }
  const allContracts = visibleGroups.value
    .filter((g) => g.category === 'performance_contract')
    .map(toFastReviewItemFromBucket);
  const idx = allContracts.findIndex((x) => x.entity_id === targetId);
  openFastReviewQueue(allContracts.length ? allContracts : [toFastReviewItemFromBucket(bucket)], Math.max(0, idx));
}

function openFastReviewForSingleEntity(ent: ArchiveEntitySummary) {
  if (entityNeedsReview(ent) && needsReviewContracts.value.some((x) => x.entity_id === ent.entity_id)) {
    const idx = needsReviewContracts.value.findIndex((x) => x.entity_id === ent.entity_id);
    openFastReviewQueue(needsReviewContracts.value, idx);
    return;
  }
  const allContracts = entityItems.value
    .filter((e) => e.category === 'performance_contract')
    .map(toFastReviewItemFromEntity);
  const idx = allContracts.findIndex((x) => x.entity_id === ent.entity_id);
  openFastReviewQueue(allContracts.length ? allContracts : [toFastReviewItemFromEntity(ent)], Math.max(0, idx));
}

function openFastReviewForSelected() {
  const idSet = selectedContractIdSet.value;
  if (!idSet.size) return;
  const items: FastReviewQueueItem[] =
    viewMode.value === 'entities'
      ? entityItems.value.filter((e) => idSet.has(e.entity_id)).map(toFastReviewItemFromEntity)
      : groupedViewData.value.allGroups
          .filter((g) => g.category === 'performance_contract' && idSet.has(entityIdForPerformanceBucket(g)))
          .map(toFastReviewItemFromBucket);
  items.sort((a, b) => (b.amount_wan ?? -1) - (a.amount_wan ?? -1));
  openFastReviewQueue(items, 0);
}

function openFastReviewForEntityIds(ids: string[]) {
  showBatchEnrichModal.value = false;
  const idSet = new Set(ids);
  if (!idSet.size) return;
  const items: FastReviewQueueItem[] =
    viewMode.value === 'entities'
      ? entityItems.value.filter((e) => idSet.has(e.entity_id)).map(toFastReviewItemFromEntity)
      : groupedViewData.value.allGroups
          .filter((g) => g.category === 'performance_contract' && idSet.has(entityIdForPerformanceBucket(g)))
          .map(toFastReviewItemFromBucket);
  items.sort((a, b) => (b.amount_wan ?? -1) - (a.amount_wan ?? -1));
  if (items.length) openFastReviewQueue(items, 0);
}

async function handleBatchVerifySelected() {
  if (!selectedContractIds.value.length || batchVerifying.value) return;
  batchVerifying.value = true;
  try {
    const res = await api.batchVerifyArchiveEntities({
      entity_ids: [...selectedContractIds.value],
      verification_status: 'human_verified',
    });
    toast.success(
      `已批量核定锁定 ${res.updated_entities} 份合同`,
      '已锁定防覆盖，后续同步和 AI 批量识别不再改写这些合同',
    );
    selectedContractIds.value = [];
    await loadAll();
  } catch (err) {
    toast.error(err instanceof ApiError ? err.message : '批量核定锁定失败。');
  } finally {
    batchVerifying.value = false;
  }
}

async function handleFastReviewUpdated(updated: ArchiveEntitySummary | null) {
  if (updated) {
    delete entityPagesCache[updated.entity_id];
  }
  await loadAll();
}

async function handleBatchEnrichCompleted() {
  selectedContractIds.value = [];
  await loadAll();
}

const missingFlagFilterOptions = computed(() => {
  if (filterCategory.value === 'personnel_social_security') {
    return [
      { value: 'all', label: '全部齐备度' },
      { value: '__any__', label: '仅看有缺件' },
      { value: 'social_security', label: '缺社保' },
      { value: 'labor_contract', label: '缺劳动合同' },
      { value: 'expired', label: '证照已过期' },
    ];
  }
  return [
    { value: 'all', label: '全部齐备度' },
    { value: '__any__', label: '仅看有缺件' },
    { value: 'contract_stamp', label: '缺签章' },
    { value: 'invoice', label: '缺发票' },
    { value: 'acceptance', label: '缺验收' },
    { value: 'amount_wan', label: '缺金额' },
    { value: 'client_name', label: '缺业主' },
    { value: 'expired', label: '已过期' },
  ];
});

const sortByOptions = [
  { value: 'updated_desc', label: '最近更新' },
  { value: 'year_desc', label: '年份最新' },
  { value: 'year_asc', label: '年份最早' },
  { value: 'amount_desc', label: '金额从高到低' },
  { value: 'amount_asc', label: '金额从低到高' },
  { value: 'title_asc', label: '名称排序' },
];

function applyTierFilter(tier: 'all' | 'hot' | 'cold') {
  entityFilters.tier = tier;
  if (tier === 'hot') {
    entityFilters.year_from = String(HOT_SINCE_YEAR);
    entityFilters.year_to = '';
  } else if (tier === 'cold') {
    entityFilters.year_from = '';
    entityFilters.year_to = String(HOT_SINCE_YEAR - 1);
  } else {
    entityFilters.year_from = '';
    entityFilters.year_to = '';
  }
}

function resetEntityFilters() {
  entityFilters.tier = 'all';
  entityFilters.year_from = '';
  entityFilters.year_to = '';
  entityFilters.amount_min = '';
  entityFilters.amount_max = '';
  entityFilters.discipline_tag = 'all';
  entityFilters.missing_flag = 'all';
  entityFilters.verification_status = 'all';
  entityFilters.personnel_binding = 'all';
  entityFilters.sort_by = 'updated_desc';
  searchText.value = '';
  debouncedSearch.value = '';
  filterStatus.value = 'all';
  personnelFilters.employment_status = 'all';
  personnelFilters.dispatch_status = 'all';
}

interface GroupedEntityDoc {
  document_id: string;
  material_id: string | null;
  filename: string;
  file_format: string;
  page_count: number;
  tagged_pages: Array<{ page_no: number; page_role: string }>;
  pages: ArchiveEntityPageItem[];
}

const AUXILIARY_PAGE_ROLE_SET = new Set(['目录页', '技术规范/附件', '通用/专用条款', '空白/无字页']);

function groupedEntityDocs(entityId: string): Array<GroupedEntityDoc & { aux_count: number }> {
  const resp = entityPagesCache[entityId];
  if (!resp) return [];
  const map = new Map<string, GroupedEntityDoc & { aux_count: number }>();
  for (const p of resp.items) {
    let doc = map.get(p.document_id);
    if (!doc) {
      doc = {
        document_id: p.document_id,
        material_id: p.material_id,
        filename: p.original_filename,
        file_format: p.file_format,
        page_count: p.document_page_count || 1,
        tagged_pages: [],
        aux_count: 0,
        pages: [],
      };
      map.set(p.document_id, doc);
    }
    doc.pages.push(p);
    if (p.page_role) {
      if (AUXILIARY_PAGE_ROLE_SET.has(p.page_role)) {
        doc.aux_count += 1;
      } else {
        doc.tagged_pages.push({ page_no: p.page_no, page_role: p.page_role });
      }
    }
  }
  return Array.from(map.values()).sort((a, b) => b.page_count - a.page_count || a.filename.localeCompare(b.filename, 'zh-CN'));
}

function entityHasFlag(ent: ArchiveEntitySummary, bit: number): boolean {
  return Boolean((ent.evidence_flags_mask || 0) & bit);
}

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
    const parseIntOpt = (s: string) => {
      const n = Number.parseInt(s.trim(), 10);
      return Number.isInteger(n) ? n : undefined;
    };
    const parseNumOpt = (s: string) => {
      const t = s.trim();
      if (!t) return undefined;
      const n = Number(t);
      return Number.isFinite(n) && n >= 0 ? n : undefined;
    };
    const resp = await api.listArchiveEntities({
      category: filterCategory.value === 'all' ? undefined : filterCategory.value,
      status: filterStatus.value === 'all' ? undefined : filterStatus.value,
      verification_status: entityFilters.verification_status === 'all' ? undefined : entityFilters.verification_status,
      missing_flag:
        entityFilters.missing_flag !== 'all' && entityFilters.missing_flag !== '__any__'
          ? entityFilters.missing_flag
          : undefined,
      has_missing: entityFilters.missing_flag === '__any__' ? true : undefined,
      year_from: parseIntOpt(entityFilters.year_from),
      year_to: parseIntOpt(entityFilters.year_to),
      amount_min: parseNumOpt(entityFilters.amount_min),
      amount_max: parseNumOpt(entityFilters.amount_max),
      discipline_tag: entityFilters.discipline_tag === 'all' ? undefined : entityFilters.discipline_tag,
      keyword: debouncedSearch.value.trim() || undefined,
      employment_status:
        filterCategory.value === 'personnel_social_security' && personnelFilters.employment_status !== 'all'
          ? personnelFilters.employment_status
          : undefined,
      dispatch_status:
        filterCategory.value === 'personnel_social_security' && personnelFilters.dispatch_status !== 'all'
          ? personnelFilters.dispatch_status
          : undefined,
      personnel_binding: entityFilters.personnel_binding === 'all' ? undefined : entityFilters.personnel_binding,
      include_resigned: personnelFilters.employment_status === 'resigned',
      sort_by: entityFilters.sort_by,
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
      entityPagesCache[entityId] = await api.getArchiveEntityPages(entityId, { page: 1, page_size: 200 });
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : '加载套包页明细失败。');
    } finally {
      entityPagesLoading[entityId] = false;
    }
  }
}

function openBatchEnrichAll() {
  batchEnrichPreset.value = { entityIds: null, title: '' };
  showBatchEnrichModal.value = true;
}

function openBatchEnrichSingle(entityId: string, title: string) {
  batchEnrichPreset.value = { entityIds: [entityId], title };
  showBatchEnrichModal.value = true;
}

function openCardModalForEntity(ent: ArchiveEntitySummary) {
  cardModalEntity.value = ent;
}

async function openCardModalForBucket(bucket: MaterialGroupBucket) {
  const eid = `library-group-${bucket.category}-${bucket.group_key}`;
  try {
    const resp = await api.listArchiveEntities({ category: bucket.category, keyword: bucket.group_title, page: 1, page_size: 20 });
    const match = resp.items.find((e) => e.entity_id === eid || e.group_key === bucket.group_key);
    if (match) {
      cardModalEntity.value = match;
      return;
    }
  } catch {
    // Fallback to synthetic summary from bucket below
  }
  cardModalEntity.value = {
    entity_id: eid,
    group_key: bucket.group_key,
    category: bucket.category,
    sub_type: null,
    sub_type_label: '',
    title: bucket.group_title,
    status: bucket.activeCount > 0 ? 'active' : bucket.pendingCount > 0 ? 'pending_review' : 'inactive',
    verification_status: bucket.verificationStatus || 'auto_indexed',
    summary_text: '',
    contract_code: typeof bucket.mergedFacts.contract_code === 'string' ? bucket.mergedFacts.contract_code : null,
    client_name: typeof bucket.mergedFacts.client_name === 'string' ? bucket.mergedFacts.client_name : null,
    sign_year: bucket.mergedFacts.signed_year ? Number(bucket.mergedFacts.signed_year) : null,
    amount_wan: bucket.mergedFacts.contract_amount_wan != null ? Number(bucket.mergedFacts.contract_amount_wan) : null,
    person_name: typeof bucket.mergedFacts.person_name === 'string' ? bucket.mergedFacts.person_name : null,
    employment_status: typeof bucket.mergedFacts.employment_status === 'string' ? bucket.mergedFacts.employment_status : null,
    dispatch_status: typeof bucket.mergedFacts.dispatch_status === 'string' ? bucket.mergedFacts.dispatch_status : null,
    discipline_tags: [],
    structured_facts: bucket.mergedFacts,
    evidence_flags_mask: 0,
    missing_flags: [],
    page_count: bucket.items.length,
    valid_from: null,
    valid_through: bucket.earliestValidThrough,
    from_rev: 0,
    to_rev: null,
    updated_at: null,
  };
}

function openPdfTagger(entityId: string, title: string) {
  pdfTaggerTarget.value = { entity_id: entityId, title };
}

function openMonthlySsModal(groupKey: string | null, personName: string, groupTitle: string) {
  if (!groupKey) return;
  monthlySsTarget.value = { group_key: groupKey, person_name: personName || groupTitle, group_title: groupTitle };
}

function openUploadForEntity(ent: ArchiveEntitySummary) {
  openUploadModal(ent.category, ent.group_key ? {
    compositeKey: `${ent.category}::${ent.group_key}`,
    category: ent.category,
    group_key: ent.group_key,
    group_title: ent.title,
    items: [],
    mergedFacts: ent.structured_facts || {},
    activeCount: 0,
    pendingCount: 0,
    inactiveCount: 0,
    expiringCount: 0,
    certSummary: '',
    earliestValidThrough: ent.valid_through,
    verificationStatus: ent.verification_status,
    reviewReason: entityReviewReason(ent),
    fourStatus: entityFourStatus(ent),
    needsReview: entityNeedsReview(ent),
    flags: { stamp: false, invoice: false, acceptance: false, social: false, labor: false },
  } : undefined);
}

function openRenameForEntity(ent: ArchiveEntitySummary) {
  if (!ent.group_key) {
    openCardModalForEntity(ent);
    return;
  }
  openRenameModal({
    compositeKey: `${ent.category}::${ent.group_key}`,
    category: ent.category,
    group_key: ent.group_key,
    group_title: ent.title,
    items: new Array(ent.page_count),
    mergedFacts: ent.structured_facts || {},
    activeCount: 0,
    pendingCount: 0,
    inactiveCount: 0,
    expiringCount: 0,
    certSummary: '',
    earliestValidThrough: ent.valid_through,
    verificationStatus: ent.verification_status,
    reviewReason: entityReviewReason(ent),
    fourStatus: entityFourStatus(ent),
    needsReview: entityNeedsReview(ent),
    flags: { stamp: false, invoice: false, acceptance: false, social: false, labor: false },
  });
}

function openPersonnelStatusForEntity(ent: ArchiveEntitySummary) {
  if (!ent.group_key) return;
  openPersonnelStatusModal({
    compositeKey: `${ent.category}::${ent.group_key}`,
    category: ent.category,
    group_key: ent.group_key,
    group_title: ent.title,
    items: new Array(ent.page_count),
    mergedFacts: {
      ...(ent.structured_facts || {}),
      employment_status: ent.employment_status || 'unknown',
      dispatch_status: ent.dispatch_status || 'unknown',
    },
    activeCount: 0,
    pendingCount: 0,
    inactiveCount: 0,
    expiringCount: 0,
    certSummary: '',
    earliestValidThrough: ent.valid_through,
    verificationStatus: ent.verification_status,
    reviewReason: entityReviewReason(ent),
    fourStatus: entityFourStatus(ent),
    needsReview: entityNeedsReview(ent),
    flags: { stamp: false, invoice: false, acceptance: false, social: false, labor: false },
  });
}

async function handleEntityQuickStatus(ent: ArchiveEntitySummary, nextStatus: MaterialStatus) {
  if (!isSuperadmin.value) return;
  try {
    await api.updateArchiveEntityCard(ent.entity_id, { status: nextStatus });
    toast.success(`已${nextStatus === 'active' ? '启用' : '停用'}整套「${ent.title}」`);
    delete entityPagesCache[ent.entity_id];
    await loadAll();
  } catch (err) {
    toast.error(err instanceof ApiError ? err.message : '更新套包状态失败。');
  }
}

async function handleEntityModalSaved(updated: ArchiveEntitySummary | null) {
  if (updated) {
    delete entityPagesCache[updated.entity_id];
  }
  cardModalEntity.value = null;
  await loadAll();
}

async function handlePdfTagsSaved(updated: ArchiveEntitySummary | null) {
  if (updated) {
    delete entityPagesCache[updated.entity_id];
  }
  await loadAll();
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
  [
    filterCategory,
    filterStatus,
    debouncedSearch,
    () => personnelFilters.employment_status,
    () => personnelFilters.dispatch_status,
    () => entityFilters.year_from,
    () => entityFilters.year_to,
    () => entityFilters.amount_min,
    () => entityFilters.amount_max,
    () => entityFilters.discipline_tag,
    () => entityFilters.missing_flag,
    () => entityFilters.verification_status,
    () => entityFilters.personnel_binding,
    () => entityFilters.sort_by,
  ],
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
    const [prof, libHealth, archive, pAlerts, entFacets] = await Promise.all([
      api.getCompanyProfile(),
      api.getLibraryHealth(),
      api.getCompanyArchiveSummary().catch(() => null),
      api.getPersonnelComplianceAlerts({ window_days: 90, ss_stale_days: 60 }).catch(() => null),
      api.getArchiveEntityFacets(HOT_SINCE_YEAR).catch(() => null),
    ]);
    profile.value = prof;
    syncProfileDraft(prof);
    health.value = libHealth;
    archiveSummary.value = archive;
    personnelAlerts.value = pAlerts;
    facets.value = entFacets;
    if ((libHealth.counts.total || 0) > LARGE_ARCHIVE_THRESHOLD) {
      viewMode.value = 'entities';
      materials.value = [];
      selectedIds.value = [];
      await loadEntities(entityPage.value);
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
  uploadForm.status = 'active';
  uploadForm.group_key = presetGroup?.group_key || '';
  uploadForm.group_title = presetGroup?.group_title || '';
  uploadGroupPreset.value = presetGroup?.group_key || '__new__';
  uploadForm.tagsText = '';
  uploadForm.valid_from = '';
  uploadForm.valid_through = '';
  uploadForm.pagesText = '';
  uploadForm.source_note = '';
  uploadForm.autoEnrichAfterUpload = targetCat === 'performance_contract';
  resetFactsObject(uploadFacts, targetCat);
  showUploadModal.value = true;
}

function pickUploadFiles(list: FileList | null) {
  if (!list || !list.length) return;
  const picked = Array.from(list);
  uploadFiles.value = picked;
  uploadError.value = '';
  if (picked.length === 1) {
    const baseName = picked[0].name.replace(/\.[^.]+$/, '');
    if (!uploadForm.name.trim()) {
      uploadForm.name = baseName;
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
    // Auto-fill package title for single-file contracts/personnel so they never fall into ungrouped orphan limbo
    if (!uploadForm.group_title.trim() && !uploadForm.group_key.trim()) {
      if (uploadForm.category === 'personnel_social_security') {
        uploadForm.group_title = hints.person_name ? `${hints.person_name} · 人员资质` : baseName;
      } else if (uploadForm.category === 'performance_contract') {
        uploadForm.group_title = baseName;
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
    let groupTitle = uploadForm.group_title.trim();
    if (!groupTitle && !groupKey && (uploadForm.category === 'performance_contract' || uploadForm.category === 'personnel_social_security')) {
      groupTitle = uploadForm.name.trim() || uploadFiles.value[0].name.replace(/\.[^.]+$/, '') || '新建套包';
    }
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
    const shouldEnrichContract =
      uploadForm.autoEnrichAfterUpload && uploadForm.category === 'performance_contract' && Boolean(groupKey);
    toast.success(
      isBatch ? `批量上传完成（${successCount} 份）` : '资料已上传入库',
      groupTitle ? `已归入「${groupTitle}」` : undefined,
    );
    await loadAll();
    if (shouldEnrichContract) {
      openBatchEnrichSingle(`library-group-performance_contract-${groupKey}`, groupTitle || groupKey);
    }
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

function jumpToPendingPersonnelBinding() {
  activeTab.value = 'materials';
  filterCategory.value = 'performance_contract';
  filterStatus.value = 'all';
  entityFilters.personnel_binding = 'pending';
  viewMode.value = 'entities';
  entityPage.value = 1;
  showHealthDrawer.value = false;
  void loadEntities(1);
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
        <RouterLink
          to="/company/assistant"
          class="btn btn-primary"
          title="适合把零散扫描图、多页证照或新员工证书打包拖进来，由 AI 自动拆页归档建档"
        >
          <Icon name="message" :size="15" />
          <span>档案智能助手</span>
        </RouterLink>
        <button
          v-if="isSuperadmin"
          type="button"
          class="btn btn-secondary"
          data-testid="open-drive-sync-btn"
          title="适合从公司盘/共享目录按年批量导入几十到上千份历史合同文件夹"
          @click="showDriveSyncModal = true"
        >
          <Icon name="folder" :size="15" />
          <span>目录同步导入</span>
        </button>
        <button
          v-if="isSuperadmin"
          type="button"
          class="btn btn-secondary"
          data-testid="open-batch-enrich-btn"
          title="调用内网 OCR 与 AI 批量识别合同原件，自动填档案信息、标关键页与拆专业分项"
          @click="openBatchEnrichAll"
        >
          <Icon name="play" :size="15" />
          <span>AI 批量识别</span>
        </button>
        <button
          v-if="isSuperadmin"
          type="button"
          class="btn btn-secondary"
          data-testid="upload-material-btn"
          title="适合直接上传单份清晰资料：营业执照、资质证、审计报告、或单份新签合同"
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
          v-if="(facets?.pending_personnel_binding_contracts ?? 0) > 0"
          type="button"
          class="archive-health-toggle has-alert"
          title="查看原件识别到人名但系统重名或暂未关联到员工档案的合同"
          @click="jumpToPendingPersonnelBinding"
        >
          <span class="status-dot warning" />
          <span>{{ facets?.pending_personnel_binding_contracts }} 份人员待绑定 →</span>
        </button>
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
      <button
        type="button"
        class="tab-btn"
        :class="{ active: activeTab === 'habits' }"
        @click="activeTab = 'habits'"
      >
        写标习惯手册
      </button>
      <button
        type="button"
        class="tab-btn"
        :class="{ active: activeTab === 'letters' }"
        @click="activeTab = 'letters'"
      >
        常用函件模板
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
              全部 {{ viewMode === 'grouped' || viewMode === 'entities' ? totalPackCount : statusScopedMaterials.length }}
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
            <Select
              v-if="viewMode === 'grouped' && (filterCategory === 'all' || filterCategory === 'performance_contract')"
              v-model:value="filterVerificationStatus"
              :options="groupedVerificationFilterOptions"
              style="width: 132px"
              aria-label="识别状态筛选"
            />
            <Select
              v-if="viewMode === 'grouped' && (filterCategory === 'all' || filterCategory === 'performance_contract')"
              v-model:value="groupedSortBy"
              :options="groupedSortOptions"
              style="width: 124px"
              aria-label="合同排序"
            />
          </div>

          <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap; flex-shrink: 0">
            <button
              v-if="isSuperadmin && needsReviewContracts.length > 0"
              type="button"
              class="btn btn-sm fast-review-toolbar-btn"
              data-testid="fast-review-toolbar-btn"
              title="左图右表连续核对所有需确认合同（按金额从高到低排序）"
              @click="openFastReviewForNeedsReview"
            >
              <Icon name="eye" :size="13" />
              <span>快速核对（{{ needsReviewContracts.length }} 份）</span>
            </button>
            <button
              v-if="isSuperadmin && unrecognizedVisibleContractIds.length > 0"
              type="button"
              class="btn btn-secondary btn-sm"
              @click="selectUnrecognizedContracts"
            >
              勾选未识别（{{ unrecognizedVisibleContractIds.length }}）
            </button>
            <button
              v-if="viewMode === 'grouped' && groupedViewData.groups.length"
              type="button"
              class="btn btn-ghost btn-sm"
              @click="toggleExpandAll"
            >
              {{ allExpanded ? '全部收起' : '展开全部' }}
            </button>
            <button
              v-if="isSuperadmin && viewMode !== 'entities' && filteredMaterials.length"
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

        <!-- Large-archive server-side filter bar for Paginated Entities Workbench -->
        <div v-if="viewMode === 'entities'" class="archive-toolbar-row" style="padding-top: 6px; border-top: 1px dashed var(--border-hairline); gap: 8px; flex-wrap: wrap">
          <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
            <template v-if="filterCategory === 'all' || filterCategory === 'performance_contract'">
              <button
                type="button"
                class="chip"
                :class="{ active: entityFilters.tier === 'all' && !entityFilters.year_from && !entityFilters.year_to }"
                @click="applyTierFilter('all')"
              >
                全部年份
              </button>
              <button
                type="button"
                class="chip"
                :class="{ active: entityFilters.tier === 'hot' }"
                @click="applyTierFilter('hot')"
              >
                热区 ≥{{ HOT_SINCE_YEAR }}（{{ facets?.performance_tiers.hot ?? '—' }}）
              </button>
              <button
                type="button"
                class="chip"
                :class="{ active: entityFilters.tier === 'cold' }"
                @click="applyTierFilter('cold')"
              >
                历史冷档 ≤{{ HOT_SINCE_YEAR - 1 }}（{{ facets?.performance_tiers.cold ?? '—' }}）
              </button>
              <button
                v-if="(facets?.pending_personnel_binding_contracts ?? 0) > 0 || entityFilters.personnel_binding === 'pending'"
                type="button"
                class="chip"
                :class="{ active: entityFilters.personnel_binding === 'pending' }"
                title="仅显示原件提取到人名但系统内重名或暂未关联到员工档案的合同"
                @click="entityFilters.personnel_binding = entityFilters.personnel_binding === 'pending' ? 'all' : 'pending'"
              >
                人员待绑定（{{ facets?.pending_personnel_binding_contracts ?? 0 }}）
              </button>
            </template>

            <Select
              v-model:value="entityFilters.verification_status"
              :options="verificationFilterOptions"
              style="width: 130px"
              aria-label="核验状态筛选"
            />
            <Select
              v-model:value="entityFilters.missing_flag"
              :options="missingFlagFilterOptions"
              style="width: 126px"
              aria-label="缺件项筛选"
            />
            <Select
              v-if="(filterCategory === 'all' || filterCategory === 'performance_contract') && facets?.discipline_counts?.length"
              v-model:value="entityFilters.discipline_tag"
              style="width: 138px"
              aria-label="专业标签筛选"
            >
              <SelectOption value="all">全部专业</SelectOption>
              <SelectOption v-for="d in facets.discipline_counts" :key="d.tag" :value="d.tag">
                {{ d.tag }}（{{ d.count }}）
              </SelectOption>
            </Select>
            <template v-if="filterCategory === 'all' || filterCategory === 'performance_contract'">
              <input
                v-model="entityFilters.amount_min"
                class="input mono"
                style="width: 88px; height: 32px; font-size: 12px"
                placeholder="金额起(万)"
              />
              <span class="subtle">-</span>
              <input
                v-model="entityFilters.amount_max"
                class="input mono"
                style="width: 88px; height: 32px; font-size: 12px"
                placeholder="金额止(万)"
              />
            </template>
            <Select
              v-model:value="entityFilters.sort_by"
              :options="sortByOptions"
              style="width: 126px"
              aria-label="排序方式"
            />
            <button type="button" class="btn btn-ghost btn-sm" @click="resetEntityFilters">重置</button>
          </div>
        </div>
      </div>

      <!-- Contract-level Batch AI Recognition Bar -->
      <div
        v-if="isSuperadmin && selectedContractIds.length > 0"
        class="batch-bar"
        style="background: rgba(37, 99, 235, 0.06); border-bottom: 1px solid rgba(37, 99, 235, 0.18)"
        data-testid="contract-batch-ai-bar"
      >
        <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
          <Checkbox :checked="allVisibleContractsSelected" @change="toggleSelectAllVisibleContracts">
            全选当前页（{{ visibleContractChoices.length }} 份合同）
          </Checkbox>
          <span class="badge badge-brand">已选 {{ selectedContractIds.length }} 份合同</span>
          <button
            v-if="unrecognizedVisibleContractIds.length > 0"
            type="button"
            class="btn btn-ghost btn-sm"
            @click="selectUnrecognizedContracts"
          >
            仅选未识别（{{ unrecognizedVisibleContractIds.length }}）
          </button>
        </div>
        <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
          <button
            type="button"
            class="btn btn-primary btn-sm"
            :disabled="batchVerifying"
            data-testid="batch-verify-selected-btn"
            title="一键将所选合同锁定为「已核定」，后续同步与 AI 批量识别不再覆盖"
            @click="handleBatchVerifySelected"
          >
            <span v-if="batchVerifying" class="spinner" />
            <Icon v-else name="check" :size="13" />
            <span>批量核定锁定（{{ selectedContractIds.length }} 份）</span>
          </button>
          <button
            type="button"
            class="btn btn-secondary btn-sm"
            :disabled="batchVerifying"
            data-testid="batch-fast-review-selected-btn"
            @click="openFastReviewForSelected"
          >
            <Icon name="eye" :size="13" />
            <span>逐份快速核对</span>
          </button>
          <button
            type="button"
            class="btn btn-secondary btn-sm"
            :disabled="batchVerifying"
            data-testid="batch-ai-selected-btn"
            @click="openBatchEnrichSelected"
          >
            <Icon name="play" :size="13" />
            <span>AI 批量识别</span>
          </button>
          <button type="button" class="btn btn-ghost btn-sm" :disabled="batchVerifying" @click="selectedContractIds = []">清空选择</button>
        </div>
      </div>

      <!-- On-demand batch bar (hidden until user enters batch mode or checks items) -->
      <div v-if="showBatchBar && filteredMaterials.length" class="batch-bar">
        <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
          <Checkbox :checked="allFilteredSelected" @change="toggleSelectAllFiltered">
            全选当前（{{ filteredMaterials.length }} 件）
          </Checkbox>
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
        <div
          v-if="filterCategory === 'personnel_social_security' && personnelAlerts && (personnelAlertUrgentCount > 0 || personnelAlerts.summary.ss_unrecorded_count > 0)"
          data-testid="personnel-compliance-banner"
          style="padding: 10px 14px; border-bottom: 1px solid var(--border); background: var(--surface-subtle, #fafbfc)"
        >
          <div style="display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap">
            <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap; font-size: 12.5px">
              <strong>证照与社保合规提醒</strong>
              <span class="subtle">（在职/返聘共 {{ personnelAlerts.summary.total_personnel }} 人，截至 {{ personnelAlerts.as_of }}）</span>
              <span v-if="personnelAlerts.summary.expired_certs" class="badge badge-danger">证照已过期 {{ personnelAlerts.summary.expired_certs }}</span>
              <span v-if="personnelAlerts.summary.expiring_30" class="badge badge-warning">30天内到期 {{ personnelAlerts.summary.expiring_30 }}</span>
              <span v-if="personnelAlerts.summary.expiring_60" class="badge badge-warning">60天内到期 {{ personnelAlerts.summary.expiring_60 }}</span>
              <span v-if="personnelAlerts.summary.expiring_90" class="badge badge-info">90天内到期 {{ personnelAlerts.summary.expiring_90 }}</span>
              <span v-if="personnelAlerts.summary.ss_gap_count" class="badge badge-danger">社保断档 {{ personnelAlerts.summary.ss_gap_count }}</span>
              <span v-if="personnelAlerts.summary.ss_missing_count" class="badge badge-danger">缺社保 {{ personnelAlerts.summary.ss_missing_count }}</span>
              <span v-if="personnelAlerts.summary.ss_stale_count" class="badge badge-warning">社保超期 {{ personnelAlerts.summary.ss_stale_count }}</span>
            </div>
            <button type="button" class="btn btn-ghost btn-sm" @click="showPersonnelAlertsDetail = !showPersonnelAlertsDetail">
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
                  {{ ca.person_name }} · {{ ca.cert_name }}（{{ ca.days_remaining < 0 ? `过期 ${Math.abs(ca.days_remaining)} 天` : `剩 ${ca.days_remaining} 天` }}）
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
        <div v-if="!entityItems.length" class="empty-state">
          暂无匹配的档案主档。可点击「重置」放宽筛选，或通过「目录同步导入 / 上传资料」入库。
        </div>
        <div v-else class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th v-if="isSuperadmin" style="width: 38px; text-align: center">
                  <Checkbox
                    v-if="visibleContractChoices.length"
                    :checked="allVisibleContractsSelected"
                    title="全选当前页业绩合同"
                    @change="toggleSelectAllVisibleContracts"
                  />
                </th>
                <th>套包 / 项目名称</th>
                <th style="width: 195px">核心事实</th>
                <th style="width: 195px">齐备度 / 缺件</th>
                <th style="width: 68px; text-align: right">原件</th>
                <th style="width: 300px; text-align: right">维护操作</th>
              </tr>
            </thead>
            <tbody>
              <template v-for="ent in entityItems" :key="ent.entity_id">
                <tr class="archive-roster-row" @click="toggleEntityExpand(ent.entity_id)">
                  <td v-if="isSuperadmin" style="text-align: center" @click.stop>
                    <Checkbox
                      v-if="ent.category === 'performance_contract'"
                      :checked="selectedContractIdSet.has(ent.entity_id)"
                      aria-label="勾选参与批量 AI 识别"
                      @change="() => toggleContractSelect(ent.entity_id)"
                    />
                  </td>
                  <td>
                    <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                      <span v-if="filterCategory === 'all'" class="archive-cat-tag">{{ shortCategoryLabel(ent.category) }}</span>
                      <span v-if="ent.contract_code" class="badge badge-muted mono">{{ ent.contract_code }}</span>
                      <span style="font-weight: 600">{{ ent.title }}</span>
                      <button
                        v-if="ent.category === 'performance_contract' && entityFourStatus(ent).key === 'needs_review'"
                        type="button"
                        class="badge badge-warning review-pill-btn"
                        :title="`${entityReviewReason(ent)}（点击左图右表快速核对）`"
                        @click.stop="openFastReviewForSingleEntity(ent)"
                      >
                        需核对 ↗
                      </button>
                      <span
                        v-else
                        class="badge"
                        :class="`badge-${entityFourStatus(ent).tone}`"
                      >
                        {{ entityFourStatus(ent).key === 'human_verified' ? '✓ 已核定' : entityFourStatus(ent).label }}
                      </span>
                      <span v-if="ent.status === 'inactive'" class="badge badge-muted">已停用</span>
                      <button
                        v-if="ent.category === 'performance_contract' && (ent.pending_personnel_binding_count ?? 0) > 0"
                        type="button"
                        class="badge badge-warning review-pill-btn"
                        title="合同原件识别到人名，但系统内重名或未建档，点击确认具体绑定员工"
                        @click.stop="openCardModalForEntity(ent)"
                      >
                        人员待绑定 ({{ ent.pending_personnel_binding_count }})
                      </button>
                    </div>
                    <button
                      v-if="ent.category === 'performance_contract' && entityReviewReason(ent)"
                      type="button"
                      class="review-reason-line"
                      :title="entityReviewReason(ent)"
                      @click.stop="openFastReviewForSingleEntity(ent)"
                    >
                      需核对：{{ entityReviewReason(ent) }}
                    </button>
                    <div v-if="ent.discipline_tags?.length || ent.sub_type_label" class="subtle" style="font-size: 11.5px; margin-top: 3px">
                      <span v-if="ent.sub_type_label">{{ ent.sub_type_label }}</span>
                      <span v-if="ent.discipline_tags?.length"> · {{ ent.discipline_tags.slice(0, 4).join(' / ') }}</span>
                    </div>
                  </td>
                  <td style="font-size: 12.5px">
                    <template v-if="ent.category === 'performance_contract'">
                      <div v-if="ent.client_name">{{ ent.client_name }}</div>
                      <div v-else class="subtle">业主待补</div>
                      <div class="subtle mono" style="font-size: 12px">
                        <span>{{ ent.sign_year ? `${ent.sign_year}年` : '年份待补' }}</span>
                        <span> · </span>
                        <span>{{ ent.amount_wan != null ? `${ent.amount_wan} 万元` : '金额待补' }}</span>
                      </div>
                      <div
                        v-if="ent.personnel_roles?.filter((r) => r.binding_status !== 'external_ignored').length"
                        class="subtle"
                        style="font-size: 11.5px; margin-top: 2px"
                      >
                        {{
                          ent.personnel_roles
                            .filter((r) => r.binding_status !== 'external_ignored')
                            .slice(0, 2)
                            .map((r) => `${r.role_name}：${r.person_name}`)
                            .join(' · ')
                        }}<template v-if="ent.personnel_roles.filter((r) => r.binding_status !== 'external_ignored').length > 2">
                          等 {{ ent.personnel_roles.filter((r) => r.binding_status !== 'external_ignored').length }} 人
                        </template>
                      </div>
                    </template>
                    <template v-else-if="ent.category === 'personnel_social_security'">
                      <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                        <span class="badge" :class="`badge-${personnelStatusTag({ employment_status: ent.employment_status || 'unknown', dispatch_status: ent.dispatch_status || 'unknown' }).tone}`">
                          {{ personnelStatusTag({ employment_status: ent.employment_status || 'unknown', dispatch_status: ent.dispatch_status || 'unknown' }).label }}
                        </span>
                        <span v-if="(ent.related_contracts_count ?? 0) > 0" class="badge badge-info">
                          关联业绩 {{ ent.related_contracts_count }} 份
                        </span>
                      </div>
                      <div v-if="ent.structured_facts?.current_project" class="subtle" style="font-size: 11.5px; margin-top: 2px">
                        {{ ent.structured_facts.current_project }}
                      </div>
                    </template>
                    <template v-else>
                      <div v-if="ent.valid_through" class="mono">效期至 {{ ent.valid_through }}</div>
                      <div v-if="validityBadge(ent.valid_through)" style="margin-top: 2px">
                        <span class="badge" :class="`badge-${validityBadge(ent.valid_through)!.tone}`">
                          {{ validityBadge(ent.valid_through)!.label }}
                        </span>
                      </div>
                    </template>
                  </td>
                  <td>
                    <template v-if="ent.category === 'performance_contract'">
                      <div class="archive-dot-row">
                        <span class="archive-check-pill" :class="{ ok: entityHasFlag(ent, 1 << 3) }">{{ entityHasFlag(ent, 1 << 3) ? '✓ 签章' : '签章' }}</span>
                        <span class="archive-check-pill" :class="{ ok: entityHasFlag(ent, 1 << 5) }">{{ entityHasFlag(ent, 1 << 5) ? '✓ 发票' : '发票' }}</span>
                        <span class="archive-check-pill" :class="{ ok: entityHasFlag(ent, 1 << 4) }">{{ entityHasFlag(ent, 1 << 4) ? '✓ 验收' : '验收' }}</span>
                      </div>
                    </template>
                    <template v-else-if="ent.category === 'personnel_social_security'">
                      <div class="archive-dot-row">
                        <span class="archive-check-pill" :class="{ ok: entityHasFlag(ent, 1 << 6) }">{{ entityHasFlag(ent, 1 << 6) ? '✓ 社保' : '缺社保' }}</span>
                        <span class="archive-check-pill" :class="{ ok: entityHasFlag(ent, 1 << 7) }">{{ entityHasFlag(ent, 1 << 7) ? '✓ 合同' : '缺合同' }}</span>
                      </div>
                    </template>
                    <template v-else>
                      <div v-if="!ent.missing_flags.length" class="badge badge-success">关键字段完整</div>
                      <div v-else style="display: flex; gap: 4px; flex-wrap: wrap">
                        <span v-for="mf in ent.missing_flags.slice(0, 3)" :key="mf" class="badge badge-warning">
                          {{ MISSING_FLAG_LABELS[mf] || mf }}
                        </span>
                      </div>
                    </template>
                  </td>
                  <td style="text-align: right" class="mono">
                    {{ ent.page_count }} 件
                  </td>
                  <td style="text-align: right; white-space: nowrap" @click.stop>
                    <div class="archive-pack-actions">
                      <button
                        v-if="isSuperadmin"
                        type="button"
                        class="btn btn-secondary btn-sm"
                        data-testid="edit-entity-card-btn"
                        @click="openCardModalForEntity(ent)"
                      >
                        档案信息
                      </button>
                      <button
                        v-if="isSuperadmin && ent.category === 'performance_contract'"
                        type="button"
                        class="btn btn-ghost btn-sm"
                        title="翻看原件每页分类并调整投标关键页"
                        @click="openPdfTagger(ent.entity_id, ent.title)"
                      >
                        关键页
                      </button>
                      <button
                        v-if="isSuperadmin && ent.category === 'performance_contract'"
                        type="button"
                        class="btn btn-ghost btn-sm"
                        title="调用内网 OCR 与 AI 识别原件，自动填写档案信息、标关键页与拆专业分项"
                        @click="openBatchEnrichSingle(ent.entity_id, ent.title)"
                      >
                        AI 识别
                      </button>
                      <button
                        v-if="isSuperadmin && ent.category === 'personnel_social_security' && ent.group_key"
                        type="button"
                        class="btn btn-ghost btn-sm"
                        title="一步上传最新月度社保证明并可选停用旧页"
                        @click="openMonthlySsModal(ent.group_key, ent.person_name || ent.title, ent.title)"
                      >
                        更社保
                      </button>
                      <Dropdown v-if="isSuperadmin" :trigger="['click']" placement="bottomRight">
                        <button type="button" class="archive-more-trigger" aria-label="更多操作">···</button>
                        <template #overlay>
                          <Menu>
                            <MenuItem v-if="ent.category === 'performance_contract'" key="subitems" @click="openSubItemsModal(ent.entity_id, ent.title)">维护综合合同分项</MenuItem>
                            <MenuItem v-if="ent.category === 'personnel_social_security' && ent.group_key" key="pstatus" @click="openPersonnelStatusForEntity(ent)">维护在职 / 可派状态</MenuItem>
                            <MenuItem key="upload" @click="openUploadForEntity(ent)">补传原件到此套</MenuItem>
                            <MenuItem key="rename" @click="openRenameForEntity(ent)">重命名套包</MenuItem>
                            <MenuItem v-if="ent.status !== 'active'" key="enable" @click="handleEntityQuickStatus(ent, 'active')">整套启用</MenuItem>
                            <MenuItem v-if="ent.status === 'active'" key="disable" @click="handleEntityQuickStatus(ent, 'inactive')">整套停用</MenuItem>
                          </Menu>
                        </template>
                      </Dropdown>
                    </div>
                  </td>
                </tr>
                <tr v-if="entityExpanded[ent.entity_id]">
                  <td :colspan="isSuperadmin ? 6 : 5" style="background: var(--surface-subtle, #fafbfc); padding: 12px 16px">
                    <div v-if="entityPagesLoading[ent.entity_id]" class="subtle">
                      <span class="spinner" /> 正在按需加载原件明细…
                    </div>
                    <div v-else-if="entityPagesCache[ent.entity_id]" class="stack-sm">
                      <div
                        v-if="entityPagesCache[ent.entity_id]!.sub_items.length || (isSuperadmin && ent.category === 'performance_contract')"
                        style="margin-bottom: 4px"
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
                      </div>
                      <div class="archive-pack-items">
                        <div v-for="doc in groupedEntityDocs(ent.entity_id)" :key="doc.document_id" class="archive-page-row">
                          <span class="badge badge-muted mono">{{ doc.file_format.toUpperCase() }}</span>
                          <div class="archive-page-info">
                            <span class="archive-page-name">{{ doc.filename }}</span>
                            <span class="subtle mono" style="font-size: 11.5px">{{ doc.page_count }} 页</span>
                            <span
                              v-for="tp in doc.tagged_pages.slice(0, 8)"
                              :key="`${doc.document_id}-${tp.page_no}`"
                              class="badge badge-brand"
                              style="font-size: 11px"
                            >
                              p{{ tp.page_no }} {{ tp.page_role }}
                            </span>
                            <span v-if="doc.aux_count > 0" class="subtle" style="font-size: 11px">
                              （另含 {{ doc.aux_count }} 页归档辅助页）
                            </span>
                          </div>
                          <div class="archive-page-right">
                            <button
                              v-if="isSuperadmin && doc.file_format === 'pdf'"
                              type="button"
                              class="btn btn-secondary btn-sm"
                              @click.stop="openPdfTagger(ent.entity_id, ent.title)"
                            >
                              翻页标关键页
                            </button>
                            <button
                              v-if="doc.material_id"
                              type="button"
                              class="btn btn-ghost btn-sm"
                              @click.stop="openDetail(doc.material_id)"
                            >
                              单件详情
                            </button>
                          </div>
                        </div>
                      </div>
                    </div>
                  </td>
                </tr>
              </template>
            </tbody>
          </table>
          <div style="display: flex; justify-content: space-between; align-items: center; padding: 10px 12px; font-size: 12.5px">
            <span class="subtle">共 {{ entityTotal }} 个主档 · 第 {{ entityPage }} / {{ Math.max(1, Math.ceil(entityTotal / entityPageSize)) }} 页</span>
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
                      title="查看或维护该员工档案信息与名下关联业绩合同"
                      @click="openCardModalForBucket(bucket)"
                    >
                      档案/业绩
                    </button>
                    <button
                      v-if="isSuperadmin"
                      type="button"
                      class="btn btn-ghost btn-sm"
                      data-testid="edit-personnel-group-status-btn"
                      @click="openPersonnelStatusModal(bucket)"
                    >
                      维护状态
                    </button>
                    <button
                      v-if="isSuperadmin"
                      type="button"
                      class="btn btn-ghost btn-sm"
                      @click="openMonthlySsModal(bucket.group_key, String(bucket.mergedFacts.person_name || bucket.group_title), bucket.group_title)"
                    >
                      更社保
                    </button>
                    <button type="button" class="btn btn-ghost btn-sm" @click="toggleExpand(bucket.compositeKey)">
                      {{ bucket.items.length }} 件 {{ expandedGroups[bucket.compositeKey] ? '▴' : '▾' }}
                    </button>
                    <Dropdown v-if="isSuperadmin" :trigger="['click']" placement="bottomRight">
                      <button type="button" class="archive-more-trigger" aria-label="更多操作">···</button>
                      <template #overlay>
                        <Menu>
                          <MenuItem key="upload" @click="openUploadModal(bucket.category, bucket)">补传原件到此人</MenuItem>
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
                <td :colspan="isSuperadmin ? 6 : 5">
                  <div class="archive-pack-items">
                    <div v-for="item in bucket.items" :key="item.material_id" class="archive-page-row">
                      <Checkbox
                        v-if="showBatchBar"
                        :checked="selectedIds.includes(item.material_id)"
                        @change="() => toggleSelection(item.material_id)"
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
                <th v-if="isSuperadmin" style="width: 38px; text-align: center">
                  <Checkbox
                    :checked="allVisibleContractsSelected"
                    title="全选当前页合同"
                    @change="toggleSelectAllVisibleContracts"
                  />
                </th>
                <th>项目名称 / 业主</th>
                <th style="width: 130px; text-align: right">年份 / 金额</th>
                <th style="width: 215px">证明齐备度</th>
                <th style="width: 128px">识别状态</th>
                <th style="text-align: right; width: 290px">操作</th>
              </tr>
            </thead>
            <tbody>
              <template v-for="bucket in visibleGroups" :key="bucket.compositeKey">
                <tr class="archive-roster-row" @click="toggleExpand(bucket.compositeKey)">
                  <td v-if="isSuperadmin" style="text-align: center" @click.stop>
                    <Checkbox
                      :checked="selectedContractIdSet.has(entityIdForPerformanceBucket(bucket))"
                      aria-label="勾选参与批量 AI 识别"
                      @change="() => toggleContractSelect(entityIdForPerformanceBucket(bucket))"
                    />
                  </td>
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
                    <button
                      v-if="bucket.reviewReason"
                      type="button"
                      class="review-reason-line"
                      :title="`${bucket.reviewReason}（点击打开左图右表快速核对）`"
                      @click.stop="openFastReviewForSingleBucket(bucket)"
                    >
                      需核对：{{ bucket.reviewReason }}
                    </button>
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
                  <div style="display: flex; align-items: center; gap: 4px; flex-wrap: wrap">
                    <button
                      v-if="bucket.fourStatus.key === 'needs_review'"
                      type="button"
                      class="badge badge-warning review-pill-btn"
                      :title="`${bucket.reviewReason}（点击打开左图右表快速核对）`"
                      @click.stop="openFastReviewForSingleBucket(bucket)"
                    >
                      需核对 ↗
                    </button>
                    <span
                      v-else
                      class="badge"
                      :class="`badge-${bucket.fourStatus.tone}`"
                    >
                      {{ bucket.fourStatus.key === 'human_verified' ? '✓ 已核定' : bucket.fourStatus.label }}
                    </span>
                    <span v-if="bucket.activeCount === 0" class="badge badge-muted">已停用</span>
                  </div>
                </td>
                <td style="text-align: right; white-space: nowrap" @click.stop>
                  <div class="archive-pack-actions">
                    <button
                      v-if="isSuperadmin"
                      type="button"
                      class="btn btn-secondary btn-sm"
                      @click="openCardModalForBucket(bucket)"
                    >
                      档案信息
                    </button>
                    <button
                      v-if="isSuperadmin"
                      type="button"
                      class="btn btn-ghost btn-sm"
                      title="翻看原件每页分类并调整投标关键页"
                      @click="openPdfTagger(entityIdForPerformanceBucket(bucket), bucket.group_title)"
                    >
                      关键页
                    </button>
                    <button
                      type="button"
                      class="btn btn-ghost btn-sm"
                      title="查看或维护综合合同专业分项明细"
                      @click="openSubItemsModal(entityIdForPerformanceBucket(bucket), bucket.group_title)"
                    >
                      专业分项
                    </button>
                    <button
                      v-if="isSuperadmin"
                      type="button"
                      class="btn btn-ghost btn-sm"
                      title="调用内网 OCR 与 AI 识别原件，自动填写档案信息、标关键页与拆专业分项"
                      @click="openBatchEnrichSingle(entityIdForPerformanceBucket(bucket), bucket.group_title)"
                    >
                      AI 识别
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
                <td :colspan="isSuperadmin ? 6 : 5">
                  <div class="archive-pack-items">
                    <div v-for="item in bucket.items" :key="item.material_id" class="archive-page-row">
                      <Checkbox
                        v-if="showBatchBar"
                        :checked="selectedIds.includes(item.material_id)"
                        @change="() => toggleSelection(item.material_id)"
                      />
                      <button type="button" class="archive-thumb-sm" :title="`预览 ${item.name}`" @click="openPreview(item)">
                        <img v-if="isImageFormat(item.format)" :src="thumbUrl(item)" :alt="item.name" loading="lazy" decoding="async" />
                        <span v-else class="mono" style="font-size: 10px; font-weight: 700">{{ item.format.toUpperCase() }}</span>
                      </button>
                      <div class="archive-page-info">
                        <span class="archive-page-name">{{ item.name }}</span>
                        <span v-if="item.structured_facts?.page_role" class="archive-page-role">{{ item.structured_facts.page_role }}</span>
                        <span v-if="item.selection?.pages?.length" class="badge badge-brand mono" style="font-size: 11px">
                          核心页 p{{ item.selection.pages.slice(0, 8).join(',') }}{{ item.selection.pages.length > 8 ? '…' : '' }}
                        </span>
                      </div>
                      <div class="archive-page-right">
                        <span v-if="item.status !== 'active'" class="badge" :class="`badge-${MATERIAL_STATUS_META[item.status].tone}`">
                          {{ MATERIAL_STATUS_META[item.status].label }}
                        </span>
                        <button
                          v-if="isSuperadmin && item.format === 'pdf'"
                          type="button"
                          class="btn btn-secondary btn-sm"
                          @click="openPdfTagger(entityIdForPerformanceBucket(bucket), bucket.group_title)"
                        >
                          翻页/标页
                        </button>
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
            <div style="display: flex; align-items: flex-start; gap: 10px; flex: 1; min-width: 0">
              <Checkbox
                v-if="isSuperadmin && bucket.category === 'performance_contract'"
                style="margin-top: 2px; flex-shrink: 0"
                :checked="selectedContractIdSet.has(entityIdForPerformanceBucket(bucket))"
                aria-label="勾选参与批量 AI 识别"
                @click.stop
                @change="() => toggleContractSelect(entityIdForPerformanceBucket(bucket))"
              />
              <div class="archive-pack-main">
                <div class="archive-pack-title-line">
                  <span v-if="filterCategory === 'all'" class="archive-cat-tag">{{ shortCategoryLabel(bucket.category) }}</span>
                  <span class="archive-pack-title">{{ bucket.group_title }}</span>
                  <template v-if="bucket.category === 'performance_contract'">
                    <button
                      v-if="bucket.fourStatus.key === 'needs_review'"
                      type="button"
                      class="badge badge-warning review-pill-btn"
                      :title="`${bucket.reviewReason}（点击打开左图右表快速核对）`"
                      @click.stop="openFastReviewForSingleBucket(bucket)"
                    >
                      需核对 ↗
                    </button>
                    <span
                      v-else
                      class="badge"
                      :class="`badge-${bucket.fourStatus.tone}`"
                    >
                      {{ bucket.fourStatus.key === 'human_verified' ? '✓ 已核定' : bucket.fourStatus.label }}
                    </span>
                  </template>
                  <span
                    v-if="bucket.category === 'personnel_social_security'"
                    class="badge"
                    :class="`badge-${personnelStatusTag(bucket.mergedFacts).tone}`"
                  >
                    {{ personnelStatusTag(bucket.mergedFacts).label }}
                  </span>
                  <span v-if="bucket.expiringCount" class="badge badge-danger">效期预警</span>
                  <span v-else-if="bucket.category !== 'performance_contract' && bucket.pendingCount" class="badge badge-warning">待核 {{ bucket.pendingCount }}</span>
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
                <button
                  v-if="bucket.category === 'performance_contract' && bucket.reviewReason"
                  type="button"
                  class="review-reason-line"
                  :title="`${bucket.reviewReason}（点击打开左图右表快速核对）`"
                  @click.stop="openFastReviewForSingleBucket(bucket)"
                >
                  需核对：{{ bucket.reviewReason }}
                </button>
              </div>
            </div>

            <div class="archive-pack-actions" @click.stop>
              <button
                v-if="isSuperadmin && bucket.category === 'performance_contract'"
                type="button"
                class="btn btn-secondary btn-sm"
                @click="openCardModalForBucket(bucket)"
              >
                档案信息
              </button>
              <button
                v-if="isSuperadmin && bucket.category === 'performance_contract'"
                type="button"
                class="btn btn-ghost btn-sm"
                title="翻看原件每页分类并调整投标关键页"
                @click="openPdfTagger(entityIdForPerformanceBucket(bucket), bucket.group_title)"
              >
                关键页
              </button>
              <button
                v-if="bucket.category === 'performance_contract'"
                type="button"
                class="btn btn-ghost btn-sm"
                title="查看或维护综合合同专业分项明细"
                @click="openSubItemsModal(entityIdForPerformanceBucket(bucket), bucket.group_title)"
              >
                专业分项
              </button>
              <button
                v-if="isSuperadmin && bucket.category === 'performance_contract'"
                type="button"
                class="btn btn-ghost btn-sm"
                title="调用内网 OCR 与 AI 识别原件，自动填写档案信息、标关键页与拆专业分项"
                @click="openBatchEnrichSingle(entityIdForPerformanceBucket(bucket), bucket.group_title)"
              >
                AI 识别
              </button>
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
              <Checkbox
                v-if="showBatchBar"
                :checked="selectedIds.includes(item.material_id)"
                @change="() => toggleSelection(item.material_id)"
              />
              <button type="button" class="archive-thumb-sm" :title="`预览 ${item.name}`" @click="openPreview(item)">
                <img v-if="isImageFormat(item.format)" :src="thumbUrl(item)" :alt="item.name" loading="lazy" />
                <span v-else class="mono" style="font-size: 10px; font-weight: 700">{{ item.format.toUpperCase() }}</span>
              </button>
              <div class="archive-page-info">
                <span class="archive-page-name">{{ item.name }}</span>
                <span v-if="item.structured_facts?.page_role" class="archive-page-role">{{ item.structured_facts.page_role }}</span>
                <span v-if="item.selection?.pages?.length" class="badge badge-brand mono" style="font-size: 11px">
                  核心页 p{{ item.selection.pages.slice(0, 8).join(',') }}{{ item.selection.pages.length > 8 ? '…' : '' }}
                </span>
              </div>
              <div class="archive-page-right">
                <span v-if="item.valid_through" class="subtle mono">至 {{ item.valid_through }}</span>
                <span v-if="validityBadge(item.valid_through)" class="badge" :class="`badge-${validityBadge(item.valid_through)!.tone}`">
                  {{ validityBadge(item.valid_through)!.label }}
                </span>
                <span v-if="item.status !== 'active'" class="badge" :class="`badge-${MATERIAL_STATUS_META[item.status].tone}`">
                  {{ MATERIAL_STATUS_META[item.status].label }}
                </span>
                <button
                  v-if="isSuperadmin && bucket.category === 'performance_contract' && item.format === 'pdf'"
                  type="button"
                  class="btn btn-secondary btn-sm"
                  @click="openPdfTagger(entityIdForPerformanceBucket(bucket), bucket.group_title)"
                >
                  翻页/标页
                </button>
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
              <Checkbox
                v-if="showBatchBar"
                :checked="selectedIds.includes(item.material_id)"
                @click.stop
                @change="() => toggleSelection(item.material_id)"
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
                <Checkbox :checked="selectedIdSet.has(item.material_id)" @change="() => toggleSelection(item.material_id)" />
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
    <div v-else-if="activeTab === 'profile'" class="card">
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

    <!-- Tab 3: Company Writing Habits Playbook -->
    <CompanyWritingHabitsPanel v-else-if="activeTab === 'habits'" />

    <!-- Tab 4: Company Standard Letter / Commitment Templates -->
    <CompanyLetterTemplatesPanel v-else-if="activeTab === 'letters'" />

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
              <Select v-model:value="uploadForm.category" style="width: 100%">
                <SelectOption v-for="c in MATERIAL_CATEGORIES" :key="c.value" :value="c.value">{{ c.label }}</SelectOption>
              </Select>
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
              <Select v-model:value="uploadGroupPreset" style="width: 100%">
                <SelectOption value="__new__">不选 / 新建成套资料</SelectOption>
                <SelectOption v-for="g in matchingCategoryGroups" :key="g.group_key" :value="g.group_key">
                  {{ g.group_title }}（{{ g.count }} 件）
                </SelectOption>
              </Select>
            </div>
            <div class="field">
              <label class="field-label">
                {{
                  uploadForm.category === 'performance_contract'
                    ? '合同套包名称 *（自动归套便于 AI 识别与补传附件）'
                    : uploadForm.category === 'personnel_social_security'
                      ? '人员档案名称 *（例如：王力志 · 人员资质）'
                      : '套包名称（留空为单件）'
                }}
              </label>
              <input v-model="uploadForm.group_title" class="input" placeholder="例如：2026 酒泉阴保合同 / 王力志 · 人员资质" />
            </div>
          </div>

          <div class="grid-2" style="align-items: end">
            <div class="field">
              <label class="field-label">上传后生效状态</label>
              <Select v-model:value="uploadForm.status" style="width: 100%">
                <SelectOption value="active">立即启用（写标可直接检索引用，推荐）</SelectOption>
                <SelectOption value="pending_review">暂存待核对（核验通过后再启用）</SelectOption>
                <SelectOption value="inactive">暂不启用</SelectOption>
              </Select>
            </div>
            <div v-if="uploadForm.category === 'performance_contract'" class="field" style="padding-bottom: 6px">
              <Checkbox v-model:checked="uploadForm.autoEnrichAfterUpload">
                上传完成后立刻打开「AI 识别原件」（自动填字段/标关键页/拆分项）
              </Checkbox>
            </div>
            <div v-else class="field">
              <label class="field-label">有效期至（证照/资质建议填写，用于到期预警）</label>
              <DatePicker
                :value="uploadForm.valid_through || undefined"
                value-format="YYYY-MM-DD"
                placeholder="选择日期"
                style="width: 100%"
                @update:value="(v) => (uploadForm.valid_through = typeof v === 'string' ? v : '')"
              />
            </div>
          </div>

          <details class="fold-section">
            <summary>{{ shortCategoryLabel(uploadForm.category) }} · 关键筛选信息（选填）</summary>
            <div class="grid-2">
              <div v-for="spec in STRUCTURED_FACT_SCHEMAS[uploadForm.category]" :key="spec.key" class="field">
                <div v-if="spec.kind === 'boolean'" style="margin-top: 22px">
                  <Checkbox
                    :checked="Boolean(uploadFacts[spec.key])"
                    @update:checked="(v) => (uploadFacts[spec.key] = Boolean(v))"
                  >
                    {{ spec.label }}
                  </Checkbox>
                </div>
                <template v-else>
                  <label class="field-label" :for="`upload-fact-${spec.key}`">{{ spec.label }}</label>
                  <Select
                    v-if="spec.kind === 'select'"
                    :id="`upload-fact-${spec.key}`"
                    :value="uploadFacts[spec.key] == null ? '' : String(uploadFacts[spec.key])"
                    style="width: 100%"
                    @update:value="(v) => (uploadFacts[spec.key] = String(v ?? ''))"
                  >
                    <SelectOption v-for="option in spec.options" :key="option.value" :value="option.value">{{ option.label }}</SelectOption>
                  </Select>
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
            <summary>更多高级选项（起止有效期、检索标签、PDF 选页、自定义分组号）</summary>
            <div class="stack-sm">
              <div class="grid-2">
                <div class="field">
                  <label class="field-label">有效期起</label>
                  <DatePicker
                    :value="uploadForm.valid_from || undefined"
                    value-format="YYYY-MM-DD"
                    placeholder="选择开始日期"
                    style="width: 100%"
                    @update:value="(v) => (uploadForm.valid_from = typeof v === 'string' ? v : '')"
                  />
                </div>
                <div class="field">
                  <label class="field-label">有效期至</label>
                  <DatePicker
                    :value="uploadForm.valid_through || undefined"
                    value-format="YYYY-MM-DD"
                    placeholder="选择截止日期"
                    style="width: 100%"
                    @update:value="(v) => (uploadForm.valid_through = typeof v === 'string' ? v : '')"
                  />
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
              <Select id="group-emp-status" v-model:value="personnelStatusForm.employment_status" style="width: 100%">
                <SelectOption v-for="opt in PERSONNEL_STATUS_OPTIONS.employment_status" :key="opt.value" :value="opt.value">
                  {{ opt.label }}
                </SelectOption>
              </Select>
            </div>
            <div class="field">
              <label class="field-label" for="group-disp-status">当前可派状态</label>
              <Select id="group-disp-status" v-model:value="personnelStatusForm.dispatch_status" style="width: 100%">
                <SelectOption v-for="opt in PERSONNEL_STATUS_OPTIONS.dispatch_status" :key="opt.value" :value="opt.value">
                  {{ opt.label }}
                </SelectOption>
              </Select>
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
              <DatePicker
                id="group-avail-after"
                :value="personnelStatusForm.available_after || undefined"
                value-format="YYYY-MM-DD"
                placeholder="选择释放日期"
                style="width: 100%"
                @update:value="(v) => (personnelStatusForm.available_after = typeof v === 'string' ? v : '')"
              />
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
              style="border: 1px solid var(--border-hairline); background: var(--bg-subtle); border-radius: 8px; padding: 10px 12px; margin-bottom: 8px"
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

    <!-- Archive Maintenance Modals -->
    <ArchivePackageCardModal
      :entity="cardModalEntity"
      @close="cardModalEntity = null"
      @saved="handleEntityModalSaved"
    />
    <MonthlySocialSecurityModal
      :target="monthlySsTarget"
      @close="monthlySsTarget = null"
      @updated="loadAll"
    />
    <ArchiveDriveSyncModal
      :open="showDriveSyncModal"
      @close="showDriveSyncModal = false"
      @applied="loadAll"
      @open-batch-enrich="showDriveSyncModal = false; openBatchEnrichAll()"
    />
    <ArchiveBatchEnrichModal
      :open="showBatchEnrichModal"
      :preset-entity-ids="batchEnrichPreset.entityIds"
      :preset-title="batchEnrichPreset.title"
      @close="showBatchEnrichModal = false"
      @completed="handleBatchEnrichCompleted"
      @open-pdf-tagger="openPdfTagger($event.entity_id, $event.title)"
      @open-fast-review="openFastReviewForEntityIds($event)"
    />
    <ArchiveFastReviewModal
      :open="fastReviewModal.open"
      :queue="fastReviewModal.queue"
      :initial-index="fastReviewModal.initialIndex"
      @close="fastReviewModal.open = false"
      @updated="handleFastReviewUpdated"
    />
    <ArchivePdfPageTaggerModal
      :entity-id="pdfTaggerTarget?.entity_id || null"
      :entity-title="pdfTaggerTarget?.title || ''"
      @close="pdfTaggerTarget = null"
      @saved="handlePdfTagsSaved"
    />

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

<style scoped>
.fast-review-toolbar-btn {
  background: #fffbeb;
  border: 1px solid #f59e0b;
  color: #b45309;
  font-weight: 600;
}
.fast-review-toolbar-btn:hover {
  background: #fef3c7;
  border-color: #d97706;
  color: #92400e;
}
.review-pill-btn {
  border: 1px solid rgba(217, 119, 6, 0.35);
  cursor: pointer;
  font-weight: 600;
  transition: transform 0.12s ease, background-color 0.12s ease;
}
.review-pill-btn:hover {
  background: #fde68a;
  color: #92400e;
  transform: translateY(-0.5px);
}
.review-reason-line {
  display: block;
  margin-top: 3px;
  padding: 0;
  border: 0;
  background: transparent;
  color: #b45309;
  font-size: 11.5px;
  text-align: left;
  max-width: 520px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  cursor: pointer;
}
.review-reason-line:hover {
  text-decoration: underline;
  color: #92400e;
}
</style>
