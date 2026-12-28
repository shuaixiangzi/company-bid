<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue';
import { useRouter } from 'vue-router';
import {
  Checkbox,
  Collapse,
  CollapsePanel,
  DatePicker,
  Dropdown,
  Input,
  InputNumber,
  Menu,
  MenuDivider,
  MenuItem,
  Segmented,
  Select,
  SelectOption,
} from 'ant-design-vue';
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
  PERSONNEL_STATUS_OPTIONS,
  PROFILE_FIELD_LIST,
  STRUCTURED_FACT_SCHEMAS,
  categoryLabel,
  extractArchiveReviewReason,
  formatBytes,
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

const router = useRouter();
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

// Library health & summary
const health = ref<LibraryHealth | null>(null);
const archiveSummary = ref<CompanyArchiveSummary | null>(null);
const facets = ref<ArchiveEntityFacetsResponse | null>(null);
const personnelAlerts = ref<PersonnelComplianceAlertsResponse | null>(null);
const showPersonnelAlertsDetail = ref(false);

// Unified 2-view mode: packages (server-paginated canonical view) vs files (flat single-file table)
const viewMode = ref<'packages' | 'files'>('packages');
const HOT_SINCE_YEAR = 2023;
const TABLE_PAGE_SIZE = 50;

// Filters
const filterCategory = ref<string>('all');
const filterStatus = ref<string>('all');
const personnelFilters = reactive({ employment_status: 'all', dispatch_status: 'all' });
const searchText = ref('');
const debouncedSearch = ref('');
let searchDebounceTimer: ReturnType<typeof setTimeout> | undefined;

watch(searchText, (val) => {
  clearTimeout(searchDebounceTimer);
  searchDebounceTimer = setTimeout(() => {
    debouncedSearch.value = val;
  }, 180);
});

onBeforeUnmount(() => {
  clearTimeout(searchDebounceTimer);
});

// Contract / advanced filters (only active inside performance_contract category)
const showAdvancedFilters = ref(false);
const entityFilters = reactive({
  tier: 'all' as 'all' | 'hot' | 'cold',
  year_from: '',
  year_to: '',
  amount_min: undefined as number | undefined,
  amount_max: undefined as number | undefined,
  discipline_tag: 'all',
  missing_flag: 'all',
  verification_status: 'all',
  personnel_binding: 'all' as 'all' | 'pending' | 'bound' | 'unassigned',
  sort_by: 'updated_desc',
});

const isPersonnelCategory = computed(() => filterCategory.value === 'personnel_social_security');
const isContractCategory = computed(() => filterCategory.value === 'performance_contract');

const activeAdvancedFilterCount = computed(() => {
  if (!isContractCategory.value) return 0;
  let count = 0;
  if (entityFilters.tier !== 'all' || entityFilters.year_from || entityFilters.year_to) count += 1;
  if (entityFilters.amount_min != null || entityFilters.amount_max != null) count += 1;
  if (entityFilters.discipline_tag !== 'all') count += 1;
  if (entityFilters.missing_flag !== 'all') count += 1;
  if (entityFilters.personnel_binding !== 'all') count += 1;
  return count;
});

// Server-paginated entities (canonical package list)
const entityItems = ref<ArchiveEntitySummary[]>([]);
const entityTotal = ref(0);
const entityPage = ref(1);
const entityPageSize = ref(50);
const entityLoading = ref(false);
const entityExpanded = reactive<Record<string, boolean>>({});
const entityPagesCache = reactive<Record<string, ArchiveEntityPagesResponse | undefined>>({});
const entityPagesLoading = reactive<Record<string, boolean>>({});
const directPreviewLoadingId = ref<string | null>(null);

// Flat single-file materials (lazy-loaded on demand for files view & upload group selector)
const materials = ref<MaterialSummary[]>([]);
const materialsLoaded = ref(false);
const materialsLoading = ref(false);
const visibleTableCount = ref(TABLE_PAGE_SIZE);

// Unified Batch Selection (hidden by default until user clicks "批量管理")
const batchMode = ref(false);
const selectedEntityIds = ref<string[]>([]);
const selectedMaterialIds = ref<string[]>([]);
const batchBusy = ref(false);

// Modals
const showDriveSyncModal = ref(false);
const showBatchEnrichModal = ref(false);
const batchEnrichPreset = ref<{ entityIds: string[] | null; title: string }>({ entityIds: null, title: '' });
const fastReviewModal = reactive<{
  open: boolean;
  queue: FastReviewQueueItem[];
  initialIndex: number;
}>({
  open: false,
  queue: [],
  initialIndex: 0,
});
const cardModalState = reactive<{
  entity: ArchiveEntitySummary | null;
  initialTab: 'info' | 'pages' | 'subitems';
}>({
  entity: null,
  initialTab: 'info',
});
const pdfTaggerTarget = ref<{ entity_id: string; title: string } | null>(null);
const monthlySsTarget = ref<{ group_key: string; person_name: string; group_title: string } | null>(null);
const previewTarget = ref<MaterialPreview | null>(null);
const detailId = ref<string | null>(null);

// Rename group modal
const renameTarget = ref<{ category: MaterialCategory; group_key: string; title: string; page_count: number } | null>(null);
const renameTitle = ref('');
const renameError = ref('');
const renamingGroup = ref(false);

// Personnel package status modal
const personnelStatusTarget = ref<{ group_key: string; title: string; page_count: number } | null>(null);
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
const uploadCollapseKeys = ref<string[]>([]);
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

const verificationFilterOptions = [
  { value: 'all', label: '全部识别状态' },
  { value: 'unrecognized', label: '未识别' },
  { value: 'needs_review', label: '需核对' },
  { value: 'ai_extracted_clean', label: 'AI 已识别' },
  { value: 'human_verified', label: '已核定' },
];

const sortByOptions = [
  { value: 'updated_desc', label: '最近更新' },
  { value: 'needs_review_first', label: '需核对优先' },
  { value: 'amount_desc', label: '金额从高到低' },
  { value: 'year_desc', label: '年份最新' },
  { value: 'year_asc', label: '年份最早' },
  { value: 'title_asc', label: '名称排序' },
];

const missingFlagFilterOptions = [
  { value: 'all', label: '全部齐备度' },
  { value: '__any__', label: '仅看有缺件' },
  { value: 'contract_stamp', label: '缺签章' },
  { value: 'invoice', label: '缺发票' },
  { value: 'acceptance', label: '缺验收' },
  { value: 'amount_wan', label: '缺金额' },
  { value: 'client_name', label: '缺业主' },
  { value: 'expired', label: '已过期' },
];

const viewModeOptions = [
  { value: 'packages', label: '按套包' },
  { value: 'files', label: '按单文件' },
];

const PROFILE_SECTIONS: Array<{ key: 'identity' | 'contact' | 'banking'; title: string }> = [
  { key: 'identity', title: '主体证照与企业属性' },
  { key: 'contact', title: '投标常用联系信息' },
  { key: 'banking', title: '基本存款账户与开票信息' },
];

const AUXILIARY_PAGE_ROLE_SET = new Set(['目录页', '技术规范/附件', '通用/专用条款', '空白/无字页']);

function shortCategoryLabel(cat: MaterialCategory): string {
  return SHORT_CATEGORY_LABELS[cat] || categoryLabel(cat);
}

function isImageFormat(fmt: string): boolean {
  const f = (fmt || '').toLowerCase();
  return f === 'png' || f === 'jpeg' || f === 'jpg';
}

function isExpiringOrExpired(item: MaterialSummary): boolean {
  return Boolean(item.valid_through && validityBadge(item.valid_through));
}

function thumbUrl(item: MaterialSummary): string {
  return api.materialFileUrl(item.material_id, { version: item.version, thumb: true });
}

function entityHasFlag(ent: ArchiveEntitySummary, bit: number): boolean {
  return Boolean((ent.evidence_flags_mask || 0) & bit);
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

function personnelCertSummary(ent: ArchiveEntitySummary): string {
  const f = ent.structured_facts || {};
  const tokens: string[] = [];
  const pushUnique = (val: unknown) => {
    const t = typeof val === 'string' ? val.trim() : '';
    if (t && !tokens.includes(t)) tokens.push(t);
  };
  const regName = typeof f.registered_cert_name === 'string' ? f.registered_cert_name.trim() : '';
  const regMajor = typeof f.registered_major === 'string' ? f.registered_major.trim() : '';
  if (regName) pushUnique(regMajor ? `${regName}（${regMajor}）` : regName);
  const titleLevel = typeof f.title_level === 'string' ? f.title_level.trim() : '';
  const titleMajor = typeof f.title_major === 'string' ? f.title_major.trim() : '';
  if (titleLevel) pushUnique(titleMajor ? `${titleLevel}·${titleMajor}` : titleLevel);
  pushUnique(f.cp_level);
  const certName = typeof f.certificate_name === 'string' ? f.certificate_name.trim() : '';
  const certLevel = typeof f.certificate_level === 'string' ? f.certificate_level.trim() : '';
  if (certName) pushUnique(certLevel ? `${certName}（${certLevel}）` : certName);
  if (!tokens.length) pushUnique(f.role_title);
  if (!tokens.length && ent.discipline_tags?.length) {
    for (const tag of ent.discipline_tags.slice(0, 2)) pushUnique(tag);
  }
  return tokens.slice(0, 3).join(' · ') || '待补证书信息';
}

function conciseEntityMeta(ent: ArchiveEntitySummary): string[] {
  const f = ent.structured_facts || {};
  const titleNorm = (ent.title || '').replace(/\s+/g, '').toLowerCase();
  const isRedundant = (text: string): boolean => {
    const t = text.replace(/\s+/g, '').toLowerCase();
    if (!t) return true;
    return titleNorm === t || (t.length >= 4 && titleNorm.includes(t));
  };
  const out: string[] = [];
  const pushClean = (val: unknown, prefix = '') => {
    if (val === null || val === undefined || val === '' || typeof val === 'boolean') return;
    const raw = Array.isArray(val) ? val.join('、') : String(val).trim();
    if (!raw || isRedundant(raw)) return;
    const full = prefix ? `${prefix}${raw}` : raw;
    if (!out.includes(full)) out.push(full);
  };

  if (ent.category === 'performance_contract') {
    if (ent.client_name) out.push(ent.client_name);
    if (ent.sign_year) out.push(`${ent.sign_year} 年`);
    if (ent.amount_wan != null) out.push(`${ent.amount_wan} 万元`);
    const pm = typeof f.project_manager_name === 'string' ? f.project_manager_name.trim() : '';
    if (pm) out.push(`PM：${pm}`);
    return out.slice(0, 4);
  }
  if (ent.category === 'personnel_social_security') {
    const cert = personnelCertSummary(ent);
    if (cert && cert !== '待补证书信息') out.push(cert);
    if (f.current_project) out.push(`占用：${f.current_project}`);
    if (f.available_after) out.push(`预计释放 ${f.available_after}`);
    return out.slice(0, 3);
  }
  if (ent.category === 'financial_audit') {
    if (f.audit_year && !titleNorm.includes(String(f.audit_year))) out.push(`${f.audit_year} 年度`);
    pushClean(f.audit_firm);
    return out.slice(0, 3);
  }
  if (ent.category === 'business_license') {
    pushClean(f.certificate_no, '信用代码：');
    pushClean(f.issuing_authority);
    if (ent.valid_through) out.push(`效期至 ${ent.valid_through}`);
    return out.slice(0, 3);
  }
  if (ent.category === 'qualification_certificate') {
    pushClean(f.certificate_level);
    pushClean(f.certificate_no, '证号：');
    pushClean(f.issuing_authority);
    if (ent.valid_through) out.push(`效期至 ${ent.valid_through}`);
    return out.slice(0, 3);
  }
  const hidden = new Set([
    'source_bid_label',
    'certificate_name',
    'page_role',
    'remarks',
    'employment_status',
    'dispatch_status',
    'has_contract_stamp',
    'has_invoice',
    'has_award_notice',
    'has_acceptance',
    'has_social_security',
    'has_labor_contract',
  ]);
  for (const pill of formatStructuredFactPills(f)) {
    if (hidden.has(pill.key)) continue;
    const rawVal = f[pill.key];
    if (typeof rawVal === 'string' && isRedundant(rawVal)) continue;
    out.push(pill.text);
    if (out.length >= 2) break;
  }
  if (ent.valid_through) out.push(`效期至 ${ent.valid_through}`);
  return out.slice(0, 3);
}

// Health & counters
const statusStats = computed(() => {
  if (health.value) return health.value.counts;
  return {
    total: materials.value.length,
    active: materials.value.filter((m) => m.status === 'active').length,
    pending_review: materials.value.filter((m) => m.status === 'pending_review').length,
    inactive: materials.value.filter((m) => m.status === 'inactive').length,
    groups: facets.value?.totals.total ?? 0,
    expired_active: 0,
    expiring_30d_active: 0,
  };
});

const activePackCount = computed(() => facets.value?.totals.active ?? statusStats.value.groups);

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

const personnelAlertUrgentCount = computed(() => {
  const s = personnelAlerts.value?.summary;
  if (!s) return 0;
  return s.expired_certs + s.expiring_30 + s.expiring_60 + s.expiring_90 + s.ss_gap_count + s.ss_stale_count + s.ss_missing_count;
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

const statusScopedMaterials = computed(() =>
  materials.value.filter((item) => {
    if (filterStatus.value === 'expiring') return isExpiringOrExpired(item);
    if (filterStatus.value !== 'all') return item.status === filterStatus.value;
    return true;
  }),
);

const totalDisplayCount = computed(() => {
  if (viewMode.value === 'files' && materialsLoaded.value) {
    return statusScopedMaterials.value.length;
  }
  return facetCountForBucket(facets.value?.totals);
});

const categoryDisplayCounts = computed(() => {
  const counts: Record<string, number> = {};
  if (viewMode.value === 'files' && materialsLoaded.value) {
    for (const m of statusScopedMaterials.value) {
      counts[m.category] = (counts[m.category] || 0) + 1;
    }
    return counts;
  }
  for (const cat of MATERIAL_CATEGORIES) {
    counts[cat.value] = facetCountForBucket(facets.value?.by_category[cat.value]);
  }
  return counts;
});

function categoryDisplayCount(category: MaterialCategory): number {
  return categoryDisplayCounts.value[category] || 0;
}

// Flat single-file filtering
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
      isPersonnelCategory.value &&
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

const visibleTableMaterials = computed(() => filteredMaterials.value.slice(0, visibleTableCount.value));
const remainingTableMaterials = computed(() => Math.max(0, filteredMaterials.value.length - visibleTableCount.value));

// Existing groups for Upload Modal dropdown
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
  for (const ent of entityItems.value) {
    if (!ent.group_key || ent.status === 'inactive') continue;
    const composite = `${ent.category}::${ent.group_key}`;
    if (!map.has(composite)) {
      map.set(composite, {
        category: ent.category,
        group_key: ent.group_key,
        group_title: ent.title || ent.group_key,
        count: ent.page_count,
      });
    }
  }
  return Array.from(map.values()).sort((a, b) => a.group_title.localeCompare(b.group_title, 'zh-CN'));
});

const matchingCategoryGroups = computed(() =>
  existingGroups.value.filter((g) => g.category === uploadForm.category),
);

// Fast review queue & mutually-exclusive contract status lists (current page)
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

const needsReviewContracts = computed<FastReviewQueueItem[]>(() =>
  entityItems.value
    .filter((e) => e.category === 'performance_contract' && entityFourStatus(e).key === 'needs_review')
    .map(toFastReviewItemFromEntity)
    .sort((a, b) => (b.amount_wan ?? -1) - (a.amount_wan ?? -1)),
);

const strictlyUnrecognizedContractIds = computed(() =>
  entityItems.value
    .filter((e) => e.category === 'performance_contract' && entityFourStatus(e).key === 'unrecognized')
    .map((e) => e.entity_id),
);

const needsReviewContractIds = computed(() => needsReviewContracts.value.map((x) => x.entity_id));

// Unified batch selection computed helpers
const selectedEntityIdSet = computed(() => new Set(selectedEntityIds.value));
const selectedEntities = computed(() => entityItems.value.filter((e) => selectedEntityIdSet.value.has(e.entity_id)));
const selectedContractEntityIds = computed(() =>
  selectedEntities.value.filter((e) => e.category === 'performance_contract').map((e) => e.entity_id),
);
const allPageEntitiesSelected = computed(
  () => entityItems.value.length > 0 && entityItems.value.every((e) => selectedEntityIdSet.value.has(e.entity_id)),
);

const selectedMaterialIdSet = computed(() => new Set(selectedMaterialIds.value));
const selectedMaterials = computed(() => materials.value.filter((m) => selectedMaterialIdSet.value.has(m.material_id)));
const allFilteredMaterialsSelected = computed(
  () => filteredMaterials.value.length > 0 && filteredMaterials.value.every((m) => selectedMaterialIdSet.value.has(m.material_id)),
);

function enterBatchMode() {
  batchMode.value = true;
}

function exitBatchMode() {
  batchMode.value = false;
  selectedEntityIds.value = [];
  selectedMaterialIds.value = [];
}

function toggleEntitySelect(entityId: string) {
  if (selectedEntityIdSet.value.has(entityId)) {
    selectedEntityIds.value = selectedEntityIds.value.filter((id) => id !== entityId);
  } else {
    selectedEntityIds.value = [...selectedEntityIds.value, entityId];
  }
}

function toggleSelectAllPageEntities() {
  const ids = entityItems.value.map((e) => e.entity_id);
  if (!ids.length) return;
  if (allPageEntitiesSelected.value) {
    const drop = new Set(ids);
    selectedEntityIds.value = selectedEntityIds.value.filter((id) => !drop.has(id));
  } else {
    const merged = new Set(selectedEntityIds.value);
    for (const id of ids) merged.add(id);
    selectedEntityIds.value = Array.from(merged);
  }
}

function toggleMaterialSelect(materialId: string) {
  if (selectedMaterialIdSet.value.has(materialId)) {
    selectedMaterialIds.value = selectedMaterialIds.value.filter((id) => id !== materialId);
  } else {
    selectedMaterialIds.value = [...selectedMaterialIds.value, materialId];
  }
}

function toggleSelectAllFilteredMaterials() {
  if (allFilteredMaterialsSelected.value) {
    const drop = new Set(filteredMaterials.value.map((m) => m.material_id));
    selectedMaterialIds.value = selectedMaterialIds.value.filter((id) => !drop.has(id));
  } else {
    const merged = new Set(selectedMaterialIds.value);
    for (const m of filteredMaterials.value) merged.add(m.material_id);
    selectedMaterialIds.value = Array.from(merged);
  }
}

function selectAllPendingMaterials() {
  selectedMaterialIds.value = filteredMaterials.value
    .filter((m) => m.status === 'pending_review')
    .map((m) => m.material_id);
}

// Unified batch actions
async function handleBatchVerifySelectedContracts() {
  const ids = selectedContractEntityIds.value;
  if (!ids.length || batchBusy.value) return;
  batchBusy.value = true;
  try {
    const res = await api.batchVerifyArchiveEntities({
      entity_ids: ids,
      verification_status: 'human_verified',
    });
    toast.success(
      `已批量核定锁定 ${res.updated_entities} 份合同`,
      '后续目录同步与 AI 批量识别不再覆盖已核定合同',
    );
    selectedEntityIds.value = [];
    await loadAll();
  } catch (err) {
    toast.error(err instanceof ApiError ? err.message : '批量核定锁定失败。');
  } finally {
    batchBusy.value = false;
  }
}

async function handleBatchEntityStatus(nextStatus: MaterialStatus) {
  if (!isSuperadmin.value || !selectedEntityIds.value.length || batchBusy.value) return;
  batchBusy.value = true;
  let updated = 0;
  try {
    for (const eid of selectedEntityIds.value) {
      await api.updateArchiveEntityCard(eid, { status: nextStatus });
      delete entityPagesCache[eid];
      updated += 1;
    }
    const label = MATERIAL_STATUS_META[nextStatus].label;
    toast.success(`已批量更新 ${updated} 套档案`, `当前状态：${label}`);
    selectedEntityIds.value = [];
    await loadAll();
  } catch (err) {
    toast.error('批量更新套包状态失败', err instanceof ApiError ? err.message : '请刷新重试。');
    if (updated > 0) await loadAll();
  } finally {
    batchBusy.value = false;
  }
}

async function handleBatchMaterialStatus(targetStatus: MaterialStatus) {
  if (!isSuperadmin.value || !selectedMaterials.value.length || batchBusy.value) return;
  batchBusy.value = true;
  try {
    const res = await api.batchUpdateMaterialStatus({
      items: selectedMaterials.value.map((m) => ({ material_id: m.material_id, expected_version: m.version })),
      status: targetStatus,
    });
    const label = MATERIAL_STATUS_META[targetStatus].label;
    toast.success(`已更新 ${res.updated_count} 份资料`, `当前状态：${label}`);
    selectedMaterialIds.value = [];
    await loadAll();
  } catch (err) {
    toast.error('批量更新状态失败', err instanceof ApiError ? err.message : '部分资料版本已变动，请刷新重试。');
  } finally {
    batchBusy.value = false;
  }
}

// Grouped docs inside expanded package row
interface GroupedEntityDoc {
  document_id: string;
  material_id: string | null;
  material_version: number | null;
  filename: string;
  file_format: string;
  size_bytes: number;
  page_count: number;
  tagged_pages: Array<{ page_no: number; page_role: string }>;
  aux_count: number;
  pages: ArchiveEntityPageItem[];
}

function groupedEntityDocs(entityId: string): GroupedEntityDoc[] {
  const resp = entityPagesCache[entityId];
  if (!resp) return [];
  const map = new Map<string, GroupedEntityDoc>();
  for (const p of resp.items) {
    let doc = map.get(p.document_id);
    if (!doc) {
      doc = {
        document_id: p.document_id,
        material_id: p.material_id,
        material_version: p.material_version,
        filename: p.original_filename,
        file_format: p.file_format,
        size_bytes: p.size_bytes,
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

async function ensureEntityPages(entityId: string): Promise<ArchiveEntityPagesResponse | null> {
  if (entityPagesCache[entityId]) return entityPagesCache[entityId]!;
  if (entityPagesLoading[entityId]) return null;
  entityPagesLoading[entityId] = true;
  try {
    const resp = await api.getArchiveEntityPages(entityId, { page: 1, page_size: 200 });
    entityPagesCache[entityId] = resp;
    return resp;
  } catch (err) {
    toast.error(err instanceof ApiError ? err.message : '加载套包原件明细失败。');
    return null;
  } finally {
    entityPagesLoading[entityId] = false;
  }
}

async function toggleEntityExpand(entityId: string) {
  const next = !entityExpanded[entityId];
  entityExpanded[entityId] = next;
  if (next) {
    await ensureEntityPages(entityId);
  }
}

async function openDirectPreviewForEntity(ent: ArchiveEntitySummary) {
  if (directPreviewLoadingId.value) return;
  directPreviewLoadingId.value = ent.entity_id;
  try {
    const resp = await ensureEntityPages(ent.entity_id);
    const first = resp?.items?.[0];
    if (!first) {
      toast.info('该套包暂无可预览原件');
      return;
    }
    if (first.material_id) {
      previewTarget.value = {
        name: ent.title || first.original_filename,
        format: first.file_format,
        materialId: first.material_id,
        sourceUrl: api.materialFileUrl(first.material_id, { version: first.material_version ?? undefined }),
        downloadUrl: api.materialFileUrl(first.material_id, { version: first.material_version ?? undefined, download: true }),
        description: `${first.original_filename} · ${formatBytes(first.size_bytes)}`,
      };
      return;
    }
    previewTarget.value = {
      name: ent.title || first.original_filename,
      format: 'png',
      sourceUrl: api.entityDocumentPagePreviewUrl(ent.entity_id, first.document_id, first.page_no || 1, 1600),
      description: first.original_filename,
    };
  } finally {
    directPreviewLoadingId.value = null;
  }
}

async function openDirectDetailForEntity(ent: ArchiveEntitySummary) {
  const resp = await ensureEntityPages(ent.entity_id);
  const first = resp?.items?.[0];
  if (first?.material_id) {
    openDetail(first.material_id);
    return;
  }
  openCardModalForEntity(ent, 'info');
}

function handlePackRowClick(ent: ArchiveEntitySummary) {
  if (batchMode.value) {
    toggleEntitySelect(ent.entity_id);
    return;
  }
  if (ent.category !== 'performance_contract' && ent.category !== 'personnel_social_security' && ent.page_count <= 1) {
    void openDirectPreviewForEntity(ent);
    return;
  }
  void toggleEntityExpand(ent.entity_id);
}

// Data loaders
async function loadEntities(targetPage = entityPage.value) {
  entityLoading.value = true;
  try {
    const parseIntOpt = (s: string) => {
      const n = Number.parseInt(s.trim(), 10);
      return Number.isInteger(n) ? n : undefined;
    };
    const isContract = filterCategory.value === 'performance_contract';
    const resp = await api.listArchiveEntities({
      category: filterCategory.value === 'all' ? undefined : filterCategory.value,
      status: filterStatus.value === 'all' ? undefined : filterStatus.value,
      verification_status:
        isContract && entityFilters.verification_status !== 'all'
          ? entityFilters.verification_status
          : undefined,
      missing_flag:
        isContract && entityFilters.missing_flag !== 'all' && entityFilters.missing_flag !== '__any__'
          ? entityFilters.missing_flag
          : undefined,
      has_missing: isContract && entityFilters.missing_flag === '__any__' ? true : undefined,
      year_from: isContract ? parseIntOpt(entityFilters.year_from) : undefined,
      year_to: isContract ? parseIntOpt(entityFilters.year_to) : undefined,
      amount_min: isContract && entityFilters.amount_min != null ? entityFilters.amount_min : undefined,
      amount_max: isContract && entityFilters.amount_max != null ? entityFilters.amount_max : undefined,
      discipline_tag: isContract && entityFilters.discipline_tag !== 'all' ? entityFilters.discipline_tag : undefined,
      personnel_binding:
        isContract && entityFilters.personnel_binding !== 'all' ? entityFilters.personnel_binding : undefined,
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
      sort_by: isContract ? entityFilters.sort_by : 'updated_desc',
      page: targetPage,
      page_size: entityPageSize.value,
    });
    entityItems.value = resp.items;
    entityTotal.value = resp.total;
    entityPage.value = resp.page;
    const validIds = new Set(resp.items.map((e) => e.entity_id));
    selectedEntityIds.value = selectedEntityIds.value.filter((id) => validIds.has(id));
  } catch (err) {
    toast.error(err instanceof ApiError ? err.message : '加载公司档案列表失败。');
  } finally {
    entityLoading.value = false;
  }
}

async function ensureMaterialsLoaded(force = false) {
  if (materialsLoaded.value && !force) return;
  materialsLoading.value = true;
  try {
    const mats = await api.listMaterials();
    materials.value = mats;
    materialsLoaded.value = true;
    const validIds = new Set(mats.map((m) => m.material_id));
    selectedMaterialIds.value = selectedMaterialIds.value.filter((id) => validIds.has(id));
  } catch (err) {
    toast.error(err instanceof ApiError ? err.message : '加载单文件列表失败。');
  } finally {
    materialsLoading.value = false;
  }
}

function syncProfileDraft(data: CompanyProfile) {
  for (const field of PROFILE_FIELD_LIST) {
    profileDraft[field.key] = data.fields[field.key] || '';
  }
}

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

    if (viewMode.value === 'files') {
      await ensureMaterialsLoaded(true);
    } else {
      await loadEntities(entityPage.value);
      if (materialsLoaded.value) {
        void ensureMaterialsLoaded(true);
      }
    }
  } catch (err) {
    loadError.value = err instanceof ApiError ? err.message : '加载公司资料库失败。';
  } finally {
    loading.value = false;
  }
}

function switchViewMode(next: 'packages' | 'files') {
  if (viewMode.value === next) return;
  exitBatchMode();
  viewMode.value = next;
  if (next === 'files') {
    visibleTableCount.value = TABLE_PAGE_SIZE;
    void ensureMaterialsLoaded(!materialsLoaded.value);
  } else {
    entityPage.value = 1;
    void loadEntities(1);
  }
}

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

function resetContractFilters() {
  entityFilters.tier = 'all';
  entityFilters.year_from = '';
  entityFilters.year_to = '';
  entityFilters.amount_min = undefined;
  entityFilters.amount_max = undefined;
  entityFilters.discipline_tag = 'all';
  entityFilters.missing_flag = 'all';
  entityFilters.verification_status = 'all';
  entityFilters.personnel_binding = 'all';
  entityFilters.sort_by = 'updated_desc';
}

function quickJumpCategory(cat: string) {
  activeTab.value = 'materials';
  filterCategory.value = cat;
  filterStatus.value = 'all';
  if (cat !== 'personnel_social_security') {
    personnelFilters.employment_status = 'all';
    personnelFilters.dispatch_status = 'all';
  }
  if (cat !== 'performance_contract') {
    showAdvancedFilters.value = false;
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

function jumpToPendingReview() {
  activeTab.value = 'materials';
  filterCategory.value = 'all';
  filterStatus.value = 'pending_review';
  showHealthDrawer.value = false;
  switchViewMode('files');
}

function jumpToPendingPersonnelBinding() {
  activeTab.value = 'materials';
  filterCategory.value = 'performance_contract';
  filterStatus.value = 'all';
  entityFilters.personnel_binding = 'pending';
  showAdvancedFilters.value = true;
  showHealthDrawer.value = false;
  if (viewMode.value !== 'packages') {
    switchViewMode('packages');
  } else {
    entityPage.value = 1;
    void loadEntities(1);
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

// Modal launchers
function openCardModalForEntity(ent: ArchiveEntitySummary, tab: 'info' | 'pages' | 'subitems' = 'info') {
  cardModalState.entity = ent;
  cardModalState.initialTab = ent.category === 'performance_contract' ? tab : 'info';
}

function openBatchEnrichAll() {
  batchEnrichPreset.value = { entityIds: null, title: '' };
  showBatchEnrichModal.value = true;
}

function openBatchEnrichSingle(entityId: string, title: string) {
  batchEnrichPreset.value = { entityIds: [entityId], title };
  showBatchEnrichModal.value = true;
}

function openBatchEnrichSelected() {
  const ids = selectedContractEntityIds.value;
  if (!ids.length) return;
  batchEnrichPreset.value = { entityIds: [...ids], title: `已选 ${ids.length} 份合同` };
  showBatchEnrichModal.value = true;
}

function openFastReviewQueue(items: FastReviewQueueItem[], initialIndex = 0) {
  if (!items.length) return;
  fastReviewModal.queue = items;
  fastReviewModal.initialIndex = Math.max(0, Math.min(initialIndex, items.length - 1));
  fastReviewModal.open = true;
}

function openFastReviewForNeedsReview() {
  openFastReviewQueue(needsReviewContracts.value, 0);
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
  const ids = new Set(selectedContractEntityIds.value);
  if (!ids.size) return;
  const items = entityItems.value
    .filter((e) => ids.has(e.entity_id))
    .map(toFastReviewItemFromEntity)
    .sort((a, b) => (b.amount_wan ?? -1) - (a.amount_wan ?? -1));
  openFastReviewQueue(items, 0);
}

function openFastReviewForEntityIds(ids: string[]) {
  showBatchEnrichModal.value = false;
  const idSet = new Set(ids);
  if (!idSet.size) return;
  const items = entityItems.value
    .filter((e) => idSet.has(e.entity_id))
    .map(toFastReviewItemFromEntity)
    .sort((a, b) => (b.amount_wan ?? -1) - (a.amount_wan ?? -1));
  if (items.length) openFastReviewQueue(items, 0);
}

function openPdfTagger(entityId: string, title: string) {
  pdfTaggerTarget.value = { entity_id: entityId, title };
}

function openMonthlySsModal(groupKey: string | null, personName: string, groupTitle: string) {
  if (!groupKey) return;
  monthlySsTarget.value = { group_key: groupKey, person_name: personName || groupTitle, group_title: groupTitle };
}

function openRenameForEntity(ent: ArchiveEntitySummary) {
  if (!ent.group_key) {
    openCardModalForEntity(ent, 'info');
    return;
  }
  renameTarget.value = {
    category: ent.category,
    group_key: ent.group_key,
    title: ent.title,
    page_count: ent.page_count,
  };
  renameTitle.value = ent.title;
  renameError.value = '';
}

function openPersonnelStatusForEntity(ent: ArchiveEntitySummary) {
  if (!ent.group_key) return;
  personnelStatusTarget.value = {
    group_key: ent.group_key,
    title: ent.title,
    page_count: ent.page_count,
  };
  personnelStatusError.value = '';
  const f = ent.structured_facts || {};
  personnelStatusForm.employment_status = ent.employment_status || String(f.employment_status || 'unknown');
  personnelStatusForm.dispatch_status = ent.dispatch_status || String(f.dispatch_status || 'unknown');
  personnelStatusForm.current_project = f.current_project ? String(f.current_project) : '';
  personnelStatusForm.available_after = f.available_after ? String(f.available_after) : '';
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

async function handleSaveRename() {
  const target = renameTarget.value;
  if (!target || !isSuperadmin.value) return;
  const next = renameTitle.value.trim();
  if (!next) {
    renameError.value = '请填写新的套包名称。';
    return;
  }
  if (next === target.title) {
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
    toast.success(`已更新「${target.title}」状态`, `已同步到整套 ${res.total_count} 件资料`);
    await loadAll();
  } catch (err) {
    personnelStatusError.value = err instanceof ApiError ? err.message : '更新人员状态失败。';
  } finally {
    savingPersonnelStatus.value = false;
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

// Upload modal handlers
function openUploadModal(presetCategory?: MaterialCategory, presetEntity?: { category: MaterialCategory; group_key: string | null; title: string }) {
  uploadFiles.value = [];
  uploadError.value = '';
  uploadProgressText.value = '';
  uploadCollapseKeys.value = [];
  const targetCat =
    presetEntity?.category ||
    presetCategory ||
    (filterCategory.value !== 'all' ? (filterCategory.value as MaterialCategory) : 'business_license');
  uploadForm.category = targetCat;
  uploadForm.name = '';
  uploadForm.status = 'active';
  uploadForm.group_key = presetEntity?.group_key || '';
  uploadForm.group_title = presetEntity?.title || '';
  uploadGroupPreset.value = presetEntity?.group_key || '__new__';
  uploadForm.tagsText = '';
  uploadForm.valid_from = '';
  uploadForm.valid_through = '';
  uploadForm.pagesText = '';
  uploadForm.source_note = '';
  uploadForm.autoEnrichAfterUpload = targetCat === 'performance_contract';
  resetFactsObject(uploadFacts, targetCat);
  showUploadModal.value = true;
}

function openUploadForEntity(ent: ArchiveEntitySummary) {
  openUploadModal(ent.category, {
    category: ent.category,
    group_key: ent.group_key,
    title: ent.title,
  });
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

// Single-file preview & status toggle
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
    toast.success(wasPending ? '已核对并启用资料' : nextStatus === 'active' ? '已启用资料' : '已停用资料');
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

async function handleEntityModalSaved(updated: ArchiveEntitySummary | null) {
  if (updated) {
    delete entityPagesCache[updated.entity_id];
  } else if (cardModalState.entity) {
    delete entityPagesCache[cardModalState.entity.entity_id];
  }
  await loadAll();
}

async function handleFastReviewUpdated(updated: ArchiveEntitySummary | null) {
  if (updated) delete entityPagesCache[updated.entity_id];
  await loadAll();
}

async function handleBatchEnrichCompleted() {
  selectedEntityIds.value = [];
  await loadAll();
}

async function handlePdfTagsSaved(updated: ArchiveEntitySummary | null) {
  if (updated) delete entityPagesCache[updated.entity_id];
  await loadAll();
}

// Watchers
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
  if (next !== 'performance_contract') {
    showAdvancedFilters.value = false;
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
    visibleTableCount.value = TABLE_PAGE_SIZE;
    if (viewMode.value === 'packages') {
      entityPage.value = 1;
      void loadEntities(1);
    }
  },
);

onMounted(loadAll);
</script>

<template>
  <div class="stack-md">
    <!-- Compact Header: Eliminates redundant KPI strip & duplicate Assistant primary button -->
    <div class="page-header" style="margin-bottom: 6px">
      <div>
        <div class="breadcrumb">标书制作工作台 / 公司档案中心</div>
        <h1 class="page-title">公司档案中心</h1>
        <p class="page-subtitle">
          {{ profile.fields.company_name || '全员共用公共资料库' }} · 在用 {{ activePackCount }} 套（{{ statusStats.active }} 件已启用<template v-if="statusStats.pending_review > 0"> · {{ statusStats.pending_review }} 件待核</template><template v-if="statusStats.inactive > 0"> · {{ statusStats.inactive }} 件已停用</template>）
        </p>
      </div>

      <div class="header-actions">
        <!-- Inline Health & Compliance Pills -->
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

        <!-- Library Actions (contextual to Tab 1 only) -->
        <template v-if="activeTab === 'materials' && isSuperadmin">
          <button
            type="button"
            class="btn btn-secondary"
            data-testid="open-batch-enrich-btn"
            title="调用 OCR 与 AI 批量识别合同原件，自动填档案信息、标关键页与拆专业分项"
            @click="openBatchEnrichAll"
          >
            <Icon name="play" :size="14" />
            <span>AI 批量识别</span>
          </button>

          <Dropdown :trigger="['click']" placement="bottomRight">
            <button type="button" class="btn btn-primary" data-testid="add-material-menu-btn">
              <Icon name="upload" :size="14" />
              <span>添加资料 ▾</span>
            </button>
            <template #overlay>
              <Menu>
                <MenuItem key="upload" data-testid="upload-material-btn" @click="openUploadModal()">
                  上传单份 / 成套资料
                </MenuItem>
                <MenuItem key="drive-sync" data-testid="open-drive-sync-btn" @click="showDriveSyncModal = true">
                  目录同步导入（历史合同盘）
                </MenuItem>
                <MenuDivider />
                <MenuItem key="assistant" @click="router.push('/company/assistant')">
                  档案智能助手（扫描件拆页建档） →
                </MenuItem>
              </Menu>
            </template>
          </Dropdown>
        </template>
      </div>
    </div>

    <div v-if="loadError" class="banner banner-danger">
      <Icon name="alert" :size="16" />
      <span>{{ loadError }}</span>
    </div>

    <!-- Collapsible Readiness & Expiry Drawer (collapsed by default) -->
    <div v-if="health && showHealthDrawer" class="archive-health-drawer stack-sm">
      <div style="display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap">
        <span style="font-size: 13px; font-weight: 600">投标资料齐备度体检</span>
        <div style="display: flex; gap: 8px; align-items: center; flex-wrap: wrap">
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
        style="padding: 8px 12px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px"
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

    <!-- Primary Section Tabs -->
    <div class="tabs" style="margin-bottom: 4px">
      <button type="button" class="tab-btn" :class="{ active: activeTab === 'materials' }" @click="activeTab = 'materials'">
        公共资料库
      </button>
      <button type="button" class="tab-btn" :class="{ active: activeTab === 'profile' }" @click="activeTab = 'profile'">
        公司基础档案
      </button>
      <button type="button" class="tab-btn" :class="{ active: activeTab === 'habits' }" @click="activeTab = 'habits'">
        写标习惯手册
      </button>
      <button type="button" class="tab-btn" :class="{ active: activeTab === 'letters' }" @click="activeTab = 'letters'">
        常用函件模板
      </button>
    </div>

    <!-- Tab 1: Unified Public Materials Archive -->
    <div v-if="activeTab === 'materials'" class="card">
      <div class="archive-toolbar">
        <!-- Category Chips -->
        <div class="archive-toolbar-row">
          <div class="chip-row">
            <button
              type="button"
              class="chip"
              :class="{ active: filterCategory === 'all' }"
              @click="filterCategory = 'all'"
            >
              全部 {{ totalDisplayCount }}
            </button>
            <button
              v-for="cat in MATERIAL_CATEGORIES"
              :key="cat.value"
              type="button"
              class="chip"
              :class="{
                active: filterCategory === cat.value,
                'is-empty': categoryDisplayCount(cat.value) === 0 && filterCategory !== cat.value,
              }"
              @click="filterCategory = cat.value"
            >
              {{ shortCategoryLabel(cat.value) }} {{ categoryDisplayCount(cat.value) }}
            </button>
          </div>
        </div>

        <!-- Clean Context-Aware Controls Row -->
        <div class="archive-toolbar-row">
          <div class="archive-filter-controls">
            <Input
              v-model:value="searchText"
              allow-clear
              style="width: 260px; max-width: 100%"
              placeholder="搜名称、业主、人名、证书、专业…"
            />
            <Select
              v-model:value="filterStatus"
              :options="statusFilterOptions"
              style="width: 112px"
              aria-label="状态筛选"
            />
            <template v-if="isPersonnelCategory">
              <Select
                v-model:value="personnelFilters.employment_status"
                :options="employmentFilterOptions"
                style="width: 128px"
                aria-label="在职状态筛选"
              />
              <Select
                v-model:value="personnelFilters.dispatch_status"
                :options="dispatchFilterOptions"
                style="width: 128px"
                aria-label="可派状态筛选"
              />
            </template>
            <template v-if="viewMode === 'packages' && isContractCategory">
              <Select
                v-model:value="entityFilters.verification_status"
                :options="verificationFilterOptions"
                style="width: 130px"
                aria-label="识别状态筛选"
              />
              <Select
                v-model:value="entityFilters.sort_by"
                :options="sortByOptions"
                style="width: 126px"
                aria-label="合同排序"
              />
              <button
                type="button"
                class="btn btn-sm"
                :class="showAdvancedFilters || activeAdvancedFilterCount > 0 ? 'btn-soft' : 'btn-ghost'"
                @click="showAdvancedFilters = !showAdvancedFilters"
              >
                <span>更多筛选</span>
                <span v-if="activeAdvancedFilterCount > 0" class="badge badge-brand" style="padding: 0 5px; font-size: 11px">
                  {{ activeAdvancedFilterCount }}
                </span>
                <span style="opacity: 0.7">{{ showAdvancedFilters ? '▴' : '▾' }}</span>
              </button>
            </template>
          </div>

          <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap; flex-shrink: 0">
            <button
              v-if="viewMode === 'packages' && isContractCategory && isSuperadmin && needsReviewContracts.length > 0"
              type="button"
              class="btn btn-sm fast-review-toolbar-btn"
              data-testid="fast-review-toolbar-btn"
              title="左图右表连续核对需确认合同（按金额从高到低排序）"
              @click="openFastReviewForNeedsReview"
            >
              <Icon name="eye" :size="13" />
              <span>快速核对（{{ needsReviewContracts.length }} 份）</span>
            </button>
            <button
              v-if="isSuperadmin"
              type="button"
              class="btn btn-sm"
              :class="batchMode ? 'btn-soft' : 'btn-ghost'"
              @click="batchMode ? exitBatchMode() : enterBatchMode()"
            >
              {{ batchMode ? '退出批量' : '批量管理' }}
            </button>
            <Segmented
              :value="viewMode"
              :options="viewModeOptions"
              size="small"
              aria-label="视图切换"
              @update:value="(val) => switchViewMode(val as 'packages' | 'files')"
            />
          </div>
        </div>

        <!-- Collapsible Advanced Filters Tray (Performance Contracts) -->
        <div v-if="viewMode === 'packages' && isContractCategory && showAdvancedFilters" class="archive-adv-filters">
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
            冷档 ≤{{ HOT_SINCE_YEAR - 1 }}（{{ facets?.performance_tiers.cold ?? '—' }}）
          </button>
          <button
            v-if="(facets?.pending_personnel_binding_contracts ?? 0) > 0 || entityFilters.personnel_binding === 'pending'"
            type="button"
            class="chip"
            :class="{ active: entityFilters.personnel_binding === 'pending' }"
            @click="entityFilters.personnel_binding = entityFilters.personnel_binding === 'pending' ? 'all' : 'pending'"
          >
            人员待绑定（{{ facets?.pending_personnel_binding_contracts ?? 0 }}）
          </button>
          <Select
            v-model:value="entityFilters.missing_flag"
            :options="missingFlagFilterOptions"
            style="width: 122px"
            aria-label="缺件项筛选"
          />
          <Select
            v-if="facets?.discipline_counts?.length"
            v-model:value="entityFilters.discipline_tag"
            style="width: 138px"
            aria-label="专业标签筛选"
          >
            <SelectOption value="all">全部专业</SelectOption>
            <SelectOption v-for="d in facets.discipline_counts" :key="d.tag" :value="d.tag">
              {{ d.tag }}（{{ d.count }}）
            </SelectOption>
          </Select>
          <div style="display: inline-flex; align-items: center; gap: 5px">
            <InputNumber
              v-model:value="entityFilters.amount_min"
              :min="0"
              style="width: 96px"
              placeholder="金额起(万)"
            />
            <span class="subtle">-</span>
            <InputNumber
              v-model:value="entityFilters.amount_max"
              :min="0"
              style="width: 96px"
              placeholder="金额止(万)"
            />
          </div>
          <button type="button" class="btn btn-ghost btn-sm" style="margin-left: auto" @click="resetContractFilters">
            重置筛选
          </button>
        </div>
      </div>

      <!-- Single Unified Batch Bar (Warm Terracotta, shown ONLY when batchMode is active) -->
      <div
        v-if="isSuperadmin && batchMode"
        class="archive-unified-batch-bar"
        data-testid="contract-batch-ai-bar"
      >
        <template v-if="viewMode === 'packages'">
          <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
            <Checkbox :checked="allPageEntitiesSelected" @change="toggleSelectAllPageEntities">
              全选本页（{{ entityItems.length }} 套）
            </Checkbox>
            <button
              v-if="needsReviewContractIds.length > 0"
              type="button"
              class="btn btn-secondary btn-sm"
              @click="selectedEntityIds = [...needsReviewContractIds]"
            >
              仅选需核对（{{ needsReviewContractIds.length }}）
            </button>
            <button
              v-if="strictlyUnrecognizedContractIds.length > 0"
              type="button"
              class="btn btn-secondary btn-sm"
              @click="selectedEntityIds = [...strictlyUnrecognizedContractIds]"
            >
              仅选未识别（{{ strictlyUnrecognizedContractIds.length }}）
            </button>
            <span v-if="selectedEntityIds.length" class="badge badge-brand">已选 {{ selectedEntityIds.length }} 套</span>
          </div>
          <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
            <template v-if="selectedContractEntityIds.length > 0">
              <button
                type="button"
                class="btn btn-primary btn-sm"
                :disabled="batchBusy"
                data-testid="batch-verify-selected-btn"
                title="一键将所选合同锁定为「已核定」，后续同步与 AI 批量识别不再覆盖"
                @click="handleBatchVerifySelectedContracts"
              >
                <span v-if="batchBusy" class="spinner" />
                <Icon v-else name="check" :size="13" />
                <span>批量核定锁定（{{ selectedContractEntityIds.length }}）</span>
              </button>
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                :disabled="batchBusy"
                data-testid="batch-fast-review-selected-btn"
                @click="openFastReviewForSelected"
              >
                <Icon name="eye" :size="13" />
                <span>逐份快速核对</span>
              </button>
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                :disabled="batchBusy"
                data-testid="batch-ai-selected-btn"
                @click="openBatchEnrichSelected"
              >
                <Icon name="play" :size="13" />
                <span>AI 批量识别</span>
              </button>
            </template>
            <template v-if="selectedEntityIds.length > 0">
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                :disabled="batchBusy"
                data-testid="batch-activate-btn"
                @click="handleBatchEntityStatus('active')"
              >
                批量启用
              </button>
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                :disabled="batchBusy"
                @click="handleBatchEntityStatus('inactive')"
              >
                批量停用
              </button>
              <button type="button" class="btn btn-ghost btn-sm" :disabled="batchBusy" @click="selectedEntityIds = []">
                清空
              </button>
            </template>
          </div>
        </template>

        <template v-else>
          <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
            <Checkbox :checked="allFilteredMaterialsSelected" @change="toggleSelectAllFilteredMaterials">
              全选当前（{{ filteredMaterials.length }} 件）
            </Checkbox>
            <button
              v-if="filteredMaterials.some((m) => m.status === 'pending_review')"
              type="button"
              class="btn btn-secondary btn-sm"
              @click="selectAllPendingMaterials"
            >
              仅选待核（{{ filteredMaterials.filter((m) => m.status === 'pending_review').length }}）
            </button>
            <span v-if="selectedMaterials.length" class="badge badge-brand">已选 {{ selectedMaterials.length }} 件</span>
          </div>
          <div v-if="selectedMaterials.length" style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
            <button
              type="button"
              class="btn btn-primary btn-sm"
              :disabled="batchBusy"
              data-testid="batch-activate-btn"
              @click="handleBatchMaterialStatus('active')"
            >
              <Icon name="check" :size="13" />
              <span>批量启用</span>
            </button>
            <button type="button" class="btn btn-secondary btn-sm" :disabled="batchBusy" @click="handleBatchMaterialStatus('inactive')">
              批量停用
            </button>
            <button type="button" class="btn btn-secondary btn-sm" :disabled="batchBusy" @click="handleBatchMaterialStatus('pending_review')">
              置为待核
            </button>
            <button type="button" class="btn btn-ghost btn-sm" :disabled="batchBusy" @click="selectedMaterialIds = []">
              清空
            </button>
          </div>
        </template>
      </div>

      <!-- Loading State -->
      <div v-if="loading || (viewMode === 'packages' && entityLoading) || (viewMode === 'files' && materialsLoading)" class="empty-state">
        <span class="spinner" /> 正在加载公司档案…
      </div>

      <!-- VIEW 1: Unified Packages View (Auto-adapts to Personnel Roster / Performance Ledger / Clean Pack List) -->
      <template v-else-if="viewMode === 'packages'">
        <!-- Personnel Compliance Banner (when viewing Personnel category) -->
        <div
          v-if="isPersonnelCategory && personnelAlerts && (personnelAlertUrgentCount > 0 || personnelAlerts.summary.ss_unrecorded_count > 0)"
          data-testid="personnel-compliance-banner"
          style="padding: 10px 16px; border-bottom: 1px solid var(--border-hairline); background: var(--bg-subtle)"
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
          暂无匹配的档案资料。{{ isSuperadmin ? '可放宽筛选条件，或点击右上角「添加资料」入库。' : '' }}
        </div>

        <!-- Dedicated Layout A: Personnel Roster Table -->
        <div v-else-if="isPersonnelCategory" class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th v-if="isSuperadmin && batchMode" style="width: 38px; text-align: center">
                  <Checkbox :checked="allPageEntitiesSelected" @change="toggleSelectAllPageEntities" />
                </th>
                <th>人员姓名</th>
                <th style="width: 165px">在职 / 可派</th>
                <th>核心证书与专业</th>
                <th style="width: 168px">社保 / 合同</th>
                <th style="text-align: right; width: 196px">操作</th>
              </tr>
            </thead>
            <tbody>
              <template v-for="ent in entityItems" :key="ent.entity_id">
                <tr class="archive-roster-row" @click="handlePackRowClick(ent)">
                  <td v-if="isSuperadmin && batchMode" style="text-align: center" @click.stop>
                    <Checkbox :checked="selectedEntityIdSet.has(ent.entity_id)" @change="() => toggleEntitySelect(ent.entity_id)" />
                  </td>
                  <td>
                    <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                      <span style="font-weight: 600">{{ ent.person_name || ent.title }}</span>
                      <span v-if="(ent.related_contracts_count ?? 0) > 0" class="badge badge-info">
                        业绩 {{ ent.related_contracts_count }}
                      </span>
                      <span v-if="ent.status === 'pending_review'" class="badge badge-warning">待核</span>
                      <span v-else-if="ent.status === 'inactive'" class="badge badge-muted">已停用</span>
                    </div>
                    <div v-if="ent.structured_facts?.role_title || ent.structured_facts?.birth_month" class="subtle" style="font-size: 12px">
                      <span v-if="ent.structured_facts.role_title">{{ ent.structured_facts.role_title }}</span>
                      <span v-if="ent.structured_facts.role_title && ent.structured_facts.birth_month"> · </span>
                      <span v-if="ent.structured_facts.birth_month">{{ ent.structured_facts.birth_month }}</span>
                    </div>
                  </td>
                  <td>
                    <span
                      class="badge"
                      :class="`badge-${personnelStatusTag({ employment_status: ent.employment_status || 'unknown', dispatch_status: ent.dispatch_status || 'unknown' }).tone}`"
                    >
                      {{ personnelStatusTag({ employment_status: ent.employment_status || 'unknown', dispatch_status: ent.dispatch_status || 'unknown' }).label }}
                    </span>
                    <div v-if="ent.structured_facts?.current_project" class="subtle" style="font-size: 11.5px; margin-top: 3px">
                      {{ ent.structured_facts.current_project }}
                    </div>
                    <div v-if="ent.structured_facts?.available_after" class="subtle mono" style="font-size: 11px">
                      释放 {{ ent.structured_facts.available_after }}
                    </div>
                  </td>
                  <td>
                    <div style="font-size: 13px">{{ personnelCertSummary(ent) }}</div>
                    <div v-if="ent.valid_through && validityBadge(ent.valid_through)" style="margin-top: 3px">
                      <span class="badge" :class="`badge-${validityBadge(ent.valid_through)!.tone}`">
                        {{ validityBadge(ent.valid_through)!.label }}
                      </span>
                    </div>
                  </td>
                  <td title="据档案标注与页角色显示，定稿前请核对原件">
                    <div class="archive-dot-row">
                      <span class="archive-check-pill" :class="{ ok: entityHasFlag(ent, 1 << 6) }">
                        {{ entityHasFlag(ent, 1 << 6) ? '✓ 社保' : '缺社保' }}
                      </span>
                      <span class="archive-check-pill" :class="{ ok: entityHasFlag(ent, 1 << 7) }">
                        {{ entityHasFlag(ent, 1 << 7) ? '✓ 合同' : '缺合同' }}
                      </span>
                    </div>
                  </td>
                  <td style="text-align: right; white-space: nowrap" @click.stop>
                    <div class="archive-pack-actions">
                      <button
                        v-if="isSuperadmin"
                        type="button"
                        class="btn btn-secondary btn-sm"
                        data-testid="edit-entity-card-btn"
                        @click="openCardModalForEntity(ent, 'info')"
                      >
                        档案/业绩
                      </button>
                      <button type="button" class="btn btn-ghost btn-sm" @click="toggleEntityExpand(ent.entity_id)">
                        {{ ent.page_count }} 件 {{ entityExpanded[ent.entity_id] ? '▴' : '▾' }}
                      </button>
                      <Dropdown v-if="isSuperadmin" :trigger="['click']" placement="bottomRight">
                        <button type="button" class="archive-more-trigger" aria-label="更多操作">···</button>
                        <template #overlay>
                          <Menu>
                            <MenuItem v-if="ent.group_key" key="pstatus" data-testid="edit-personnel-group-status-btn" @click="openPersonnelStatusForEntity(ent)">
                              维护在职 / 可派状态
                            </MenuItem>
                            <MenuItem v-if="ent.group_key" key="ss" @click="openMonthlySsModal(ent.group_key, ent.person_name || ent.title, ent.title)">
                              更新月度社保
                            </MenuItem>
                            <MenuItem key="upload" @click="openUploadForEntity(ent)">补传原件到此人</MenuItem>
                            <MenuItem key="rename" @click="openRenameForEntity(ent)">重命名套包</MenuItem>
                            <MenuDivider />
                            <MenuItem v-if="ent.status !== 'active'" key="enable" @click="handleEntityQuickStatus(ent, 'active')">整套启用</MenuItem>
                            <MenuItem v-if="ent.status === 'active'" key="disable" @click="handleEntityQuickStatus(ent, 'inactive')">整套停用</MenuItem>
                          </Menu>
                        </template>
                      </Dropdown>
                    </div>
                  </td>
                </tr>
                <tr v-if="entityExpanded[ent.entity_id]" class="archive-table-expand">
                  <td :colspan="isSuperadmin && batchMode ? 6 : 5" style="padding: 10px 16px !important">
                    <div v-if="entityPagesLoading[ent.entity_id]" class="subtle">
                      <span class="spinner" /> 正在按需加载原件明细…
                    </div>
                    <div v-else class="archive-pack-items" style="padding: 0; border-top: none; background: transparent">
                      <div v-for="doc in groupedEntityDocs(ent.entity_id)" :key="doc.document_id" class="archive-page-row">
                        <span class="badge badge-muted mono">{{ doc.file_format.toUpperCase() }}</span>
                        <div class="archive-page-info">
                          <span class="archive-page-name">{{ doc.filename }}</span>
                          <span class="subtle mono" style="font-size: 11.5px">{{ doc.page_count }} 页</span>
                          <span
                            v-for="tp in doc.tagged_pages.slice(0, 6)"
                            :key="`${doc.document_id}-${tp.page_no}`"
                            class="badge badge-brand"
                            style="font-size: 11px"
                          >
                            p{{ tp.page_no }} {{ tp.page_role }}
                          </span>
                        </div>
                        <div class="archive-page-right">
                          <button
                            v-if="doc.material_id"
                            type="button"
                            class="btn btn-ghost btn-sm"
                            @click.stop="openDetail(doc.material_id)"
                          >
                            详情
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

        <!-- Dedicated Layout B: Performance Contracts Ledger Table -->
        <div v-else-if="isContractCategory" class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th v-if="isSuperadmin && batchMode" style="width: 38px; text-align: center">
                  <Checkbox :checked="allPageEntitiesSelected" @change="toggleSelectAllPageEntities" />
                </th>
                <th>项目名称 / 业主</th>
                <th style="width: 122px; text-align: right">年份 / 金额</th>
                <th style="width: 196px">证明齐备度</th>
                <th style="width: 120px">识别状态</th>
                <th style="text-align: right; width: 204px">操作</th>
              </tr>
            </thead>
            <tbody>
              <template v-for="ent in entityItems" :key="ent.entity_id">
                <tr class="archive-roster-row" @click="handlePackRowClick(ent)">
                  <td v-if="isSuperadmin && batchMode" style="text-align: center" @click.stop>
                    <Checkbox :checked="selectedEntityIdSet.has(ent.entity_id)" @change="() => toggleEntitySelect(ent.entity_id)" />
                  </td>
                  <td>
                    <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                      <span v-if="ent.contract_code" class="badge badge-muted mono">{{ ent.contract_code }}</span>
                      <span style="font-weight: 600">{{ ent.title }}</span>
                      <button
                        v-if="(ent.pending_personnel_binding_count ?? 0) > 0"
                        type="button"
                        class="badge badge-warning review-pill-btn"
                        title="合同原件识别到人名，但系统内重名或未建档，点击确认具体绑定员工"
                        @click.stop="openCardModalForEntity(ent, 'info')"
                      >
                        人员待绑定 ({{ ent.pending_personnel_binding_count }})
                      </button>
                      <span v-if="ent.status === 'inactive'" class="badge badge-muted">已停用</span>
                    </div>
                    <div class="subtle" style="font-size: 12px; margin-top: 2px">
                      <span v-if="ent.client_name">{{ ent.client_name }}</span>
                      <span v-else>业主待补充</span>
                      <template v-if="ent.personnel_roles?.filter((r) => r.binding_status !== 'external_ignored').length">
                        <span> · </span>
                        <span>
                          {{
                            ent.personnel_roles
                              .filter((r) => r.binding_status !== 'external_ignored')
                              .slice(0, 2)
                              .map((r) => `${r.role_name}：${r.person_name}`)
                              .join(' · ')
                          }}
                        </span>
                      </template>
                      <span v-else-if="ent.structured_facts?.project_manager_name"> · PM：{{ ent.structured_facts.project_manager_name }}</span>
                      <span v-if="ent.discipline_tags?.length"> · {{ ent.discipline_tags.slice(0, 3).join(' / ') }}</span>
                    </div>
                    <button
                      v-if="entityReviewReason(ent)"
                      type="button"
                      class="review-reason-line"
                      :title="`${entityReviewReason(ent)}（点击打开左图右表快速核对）`"
                      @click.stop="openFastReviewForSingleEntity(ent)"
                    >
                      需核对：{{ entityReviewReason(ent) }}
                    </button>
                  </td>
                  <td style="text-align: right; white-space: nowrap" class="mono">
                    <div style="font-size: 13px; font-weight: 600">
                      {{ ent.amount_wan != null ? `${ent.amount_wan} 万` : '—' }}
                    </div>
                    <div class="subtle" style="font-size: 11.5px">
                      {{ ent.sign_year ? `${ent.sign_year} 年` : '年份待补' }}
                    </div>
                  </td>
                  <td>
                    <div class="archive-dot-row">
                      <span class="archive-check-pill" :class="{ ok: entityHasFlag(ent, 1 << 3) }">{{ entityHasFlag(ent, 1 << 3) ? '✓ 签章' : '签章' }}</span>
                      <span class="archive-check-pill" :class="{ ok: entityHasFlag(ent, 1 << 5) }">{{ entityHasFlag(ent, 1 << 5) ? '✓ 发票' : '发票' }}</span>
                      <span class="archive-check-pill" :class="{ ok: entityHasFlag(ent, 1 << 4) }">{{ entityHasFlag(ent, 1 << 4) ? '✓ 验收' : '验收' }}</span>
                    </div>
                  </td>
                  <td>
                    <button
                      v-if="entityFourStatus(ent).key === 'needs_review'"
                      type="button"
                      class="badge badge-warning review-pill-btn"
                      :title="`${entityReviewReason(ent)}（点击左图右表快速核对）`"
                      @click.stop="openFastReviewForSingleEntity(ent)"
                    >
                      需核对 ↗
                    </button>
                    <span v-else class="badge" :class="`badge-${entityFourStatus(ent).tone}`">
                      {{ entityFourStatus(ent).key === 'human_verified' ? '✓ 已核定' : entityFourStatus(ent).label }}
                    </span>
                  </td>
                  <td style="text-align: right; white-space: nowrap" @click.stop>
                    <div class="archive-pack-actions">
                      <!-- Single contextual primary action per contract row -->
                      <button
                        v-if="isSuperadmin && entityFourStatus(ent).key === 'needs_review'"
                        type="button"
                        class="btn btn-secondary btn-sm"
                        @click="openFastReviewForSingleEntity(ent)"
                      >
                        去核对
                      </button>
                      <button
                        v-else-if="isSuperadmin && entityFourStatus(ent).key === 'unrecognized'"
                        type="button"
                        class="btn btn-secondary btn-sm"
                        @click="openBatchEnrichSingle(ent.entity_id, ent.title)"
                      >
                        AI 识别
                      </button>
                      <button
                        v-else
                        type="button"
                        class="btn btn-secondary btn-sm"
                        data-testid="edit-entity-card-btn"
                        @click="openCardModalForEntity(ent, 'info')"
                      >
                        档案详情
                      </button>

                      <button type="button" class="btn btn-ghost btn-sm" @click="toggleEntityExpand(ent.entity_id)">
                        {{ ent.page_count }} 件 {{ entityExpanded[ent.entity_id] ? '▴' : '▾' }}
                      </button>

                      <Dropdown :trigger="['click']" placement="bottomRight">
                        <button type="button" class="archive-more-trigger" aria-label="更多操作">···</button>
                        <template #overlay>
                          <Menu>
                            <MenuItem key="info" @click="openCardModalForEntity(ent, 'info')">档案信息与人员绑定</MenuItem>
                            <MenuItem key="pages" @click="openCardModalForEntity(ent, 'pages')">关键页标注</MenuItem>
                            <MenuItem key="subitems" @click="openCardModalForEntity(ent, 'subitems')">专业分项明细</MenuItem>
                            <template v-if="isSuperadmin">
                              <MenuDivider />
                              <MenuItem key="ai" @click="openBatchEnrichSingle(ent.entity_id, ent.title)">AI 识别原件</MenuItem>
                              <MenuItem key="upload" @click="openUploadForEntity(ent)">补传原件到此套</MenuItem>
                              <MenuItem key="rename" @click="openRenameForEntity(ent)">重命名套包</MenuItem>
                              <MenuDivider />
                              <MenuItem v-if="ent.status !== 'active'" key="enable" @click="handleEntityQuickStatus(ent, 'active')">整套启用</MenuItem>
                              <MenuItem v-if="ent.status === 'active'" key="disable" @click="handleEntityQuickStatus(ent, 'inactive')">整套停用</MenuItem>
                            </template>
                          </Menu>
                        </template>
                      </Dropdown>
                    </div>
                  </td>
                </tr>
                <tr v-if="entityExpanded[ent.entity_id]" class="archive-table-expand">
                  <td :colspan="isSuperadmin && batchMode ? 6 : 5" style="padding: 12px 16px !important">
                    <div v-if="entityPagesLoading[ent.entity_id]" class="subtle">
                      <span class="spinner" /> 正在按需加载原件明细…
                    </div>
                    <div v-else-if="entityPagesCache[ent.entity_id]" class="stack-sm">
                      <div
                        v-if="entityPagesCache[ent.entity_id]!.sub_items.length"
                        style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap; font-size: 12px"
                      >
                        <strong>专业分项：</strong>
                        <span
                          v-for="si in entityPagesCache[ent.entity_id]!.sub_items"
                          :key="si.sub_item_id"
                          class="badge badge-muted"
                        >
                          {{ si.discipline_tag ? `${si.discipline_tag} · ` : '' }}{{ si.title_or_summary.slice(0, 28) }}{{ si.amount_wan != null ? `（${si.amount_wan}万）` : '' }}
                        </span>
                        <button type="button" class="btn btn-ghost btn-sm" @click.stop="openCardModalForEntity(ent, 'subitems')">
                          管理分项
                        </button>
                      </div>
                      <div class="archive-pack-items" style="padding: 0; border-top: none; background: transparent">
                        <div v-for="doc in groupedEntityDocs(ent.entity_id)" :key="doc.document_id" class="archive-page-row">
                          <span class="badge badge-muted mono">{{ doc.file_format.toUpperCase() }}</span>
                          <div class="archive-page-info">
                            <span class="archive-page-name">{{ doc.filename }}</span>
                            <span class="subtle mono" style="font-size: 11.5px">{{ doc.page_count }} 页</span>
                            <span
                              v-for="tp in doc.tagged_pages.slice(0, 6)"
                              :key="`${doc.document_id}-${tp.page_no}`"
                              class="badge badge-brand"
                              style="font-size: 11px"
                            >
                              p{{ tp.page_no }} {{ tp.page_role }}
                            </span>
                            <span v-if="doc.aux_count > 0" class="subtle" style="font-size: 11px">
                              （另含 {{ doc.aux_count }} 页辅助页）
                            </span>
                          </div>
                          <div class="archive-page-right">
                            <button
                              v-if="doc.file_format === 'pdf'"
                              type="button"
                              class="btn btn-ghost btn-sm"
                              @click.stop="openCardModalForEntity(ent, 'pages')"
                            >
                              关键页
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
        </div>

        <!-- Default Layout C: Clean 2-Line Pack List (All / Licenses / Certs / Audits / Other) -->
        <div v-else class="archive-pack-list">
          <div v-for="ent in entityItems" :key="ent.entity_id" class="archive-pack-row">
            <div class="archive-pack-head" @click="handlePackRowClick(ent)">
              <div style="display: flex; align-items: flex-start; gap: 10px; flex: 1; min-width: 0">
                <Checkbox
                  v-if="isSuperadmin && batchMode"
                  style="margin-top: 2px; flex-shrink: 0"
                  :checked="selectedEntityIdSet.has(ent.entity_id)"
                  @click.stop
                  @change="() => toggleEntitySelect(ent.entity_id)"
                />
                <div class="archive-pack-main">
                  <div class="archive-pack-title-line">
                    <span v-if="filterCategory === 'all'" class="archive-cat-tag">{{ shortCategoryLabel(ent.category) }}</span>
                    <span class="archive-pack-title">{{ ent.title }}</span>
                    <template v-if="ent.category === 'performance_contract'">
                      <button
                        v-if="entityFourStatus(ent).key === 'needs_review'"
                        type="button"
                        class="badge badge-warning review-pill-btn"
                        :title="`${entityReviewReason(ent)}（点击打开左图右表快速核对）`"
                        @click.stop="openFastReviewForSingleEntity(ent)"
                      >
                        需核对 ↗
                      </button>
                      <span v-else class="badge" :class="`badge-${entityFourStatus(ent).tone}`">
                        {{ entityFourStatus(ent).key === 'human_verified' ? '✓ 已核定' : entityFourStatus(ent).label }}
                      </span>
                    </template>
                    <span
                      v-else-if="ent.category === 'personnel_social_security'"
                      class="badge"
                      :class="`badge-${personnelStatusTag({ employment_status: ent.employment_status || 'unknown', dispatch_status: ent.dispatch_status || 'unknown' }).tone}`"
                    >
                      {{ personnelStatusTag({ employment_status: ent.employment_status || 'unknown', dispatch_status: ent.dispatch_status || 'unknown' }).label }}
                    </span>
                    <span v-if="validityBadge(ent.valid_through)" class="badge" :class="`badge-${validityBadge(ent.valid_through)!.tone}`">
                      {{ validityBadge(ent.valid_through)!.label }}
                    </span>
                    <span v-else-if="ent.category !== 'performance_contract' && ent.status === 'pending_review'" class="badge badge-warning">待核</span>
                    <span v-else-if="ent.status === 'inactive'" class="badge badge-muted">已停用</span>
                  </div>
                  <div class="archive-pack-meta">
                    <span class="mono">{{ ent.page_count }} 件</span>
                    <span v-for="(seg, idx) in conciseEntityMeta(ent)" :key="idx" class="archive-pack-meta-dot">
                      {{ seg }}
                    </span>
                  </div>
                  <button
                    v-if="ent.category === 'performance_contract' && entityReviewReason(ent)"
                    type="button"
                    class="review-reason-line"
                    :title="`${entityReviewReason(ent)}（点击打开左图右表快速核对）`"
                    @click.stop="openFastReviewForSingleEntity(ent)"
                  >
                    需核对：{{ entityReviewReason(ent) }}
                  </button>
                </div>
              </div>

              <!-- Compressed Row Actions: Max 2-3 controls per row -->
              <div class="archive-pack-actions" @click.stop>
                <template v-if="ent.category === 'performance_contract'">
                  <button
                    v-if="isSuperadmin && entityFourStatus(ent).key === 'needs_review'"
                    type="button"
                    class="btn btn-secondary btn-sm"
                    @click="openFastReviewForSingleEntity(ent)"
                  >
                    去核对
                  </button>
                  <button
                    v-else-if="isSuperadmin && entityFourStatus(ent).key === 'unrecognized'"
                    type="button"
                    class="btn btn-secondary btn-sm"
                    @click="openBatchEnrichSingle(ent.entity_id, ent.title)"
                  >
                    AI 识别
                  </button>
                  <button
                    v-else
                    type="button"
                    class="btn btn-secondary btn-sm"
                    @click="openCardModalForEntity(ent, 'info')"
                  >
                    档案详情
                  </button>
                  <button type="button" class="btn btn-ghost btn-sm" @click="toggleEntityExpand(ent.entity_id)">
                    {{ entityExpanded[ent.entity_id] ? '收起 ▴' : '查看 ▾' }}
                  </button>
                </template>

                <template v-else-if="ent.category === 'personnel_social_security'">
                  <button
                    v-if="isSuperadmin"
                    type="button"
                    class="btn btn-secondary btn-sm"
                    @click="openCardModalForEntity(ent, 'info')"
                  >
                    档案/业绩
                  </button>
                  <button type="button" class="btn btn-ghost btn-sm" @click="toggleEntityExpand(ent.entity_id)">
                    {{ entityExpanded[ent.entity_id] ? '收起 ▴' : '查看 ▾' }}
                  </button>
                </template>

                <!-- 1-item non-contract/non-personnel pack: Direct Preview (eliminates useless 1-row expand) -->
                <template v-else-if="ent.page_count <= 1">
                  <button
                    type="button"
                    class="btn btn-ghost btn-sm"
                    :disabled="directPreviewLoadingId === ent.entity_id"
                    @click="openDirectPreviewForEntity(ent)"
                  >
                    <span v-if="directPreviewLoadingId === ent.entity_id" class="spinner" />
                    <span v-else>预览</span>
                  </button>
                </template>

                <!-- Multi-item non-contract pack -->
                <template v-else>
                  <button type="button" class="btn btn-ghost btn-sm" @click="toggleEntityExpand(ent.entity_id)">
                    {{ entityExpanded[ent.entity_id] ? '收起 ▴' : `${ent.page_count} 件 ▾` }}
                  </button>
                </template>

                <Dropdown :trigger="['click']" placement="bottomRight">
                  <button type="button" class="archive-more-trigger" aria-label="更多操作">···</button>
                  <template #overlay>
                    <Menu>
                      <template v-if="ent.category === 'performance_contract'">
                        <MenuItem key="info" @click="openCardModalForEntity(ent, 'info')">档案信息与人员绑定</MenuItem>
                        <MenuItem key="pages" @click="openCardModalForEntity(ent, 'pages')">关键页标注</MenuItem>
                        <MenuItem key="subitems" @click="openCardModalForEntity(ent, 'subitems')">专业分项明细</MenuItem>
                        <MenuItem v-if="isSuperadmin" key="ai" @click="openBatchEnrichSingle(ent.entity_id, ent.title)">AI 识别原件</MenuItem>
                      </template>
                      <template v-else-if="ent.category === 'personnel_social_security'">
                        <MenuItem v-if="isSuperadmin && ent.group_key" key="pstatus" @click="openPersonnelStatusForEntity(ent)">维护在职 / 可派状态</MenuItem>
                        <MenuItem v-if="isSuperadmin && ent.group_key" key="ss" @click="openMonthlySsModal(ent.group_key, ent.person_name || ent.title, ent.title)">更新月度社保</MenuItem>
                      </template>
                      <template v-else>
                        <MenuItem v-if="ent.page_count <= 1" key="detail" @click="openDirectDetailForEntity(ent)">查看单件详情</MenuItem>
                        <MenuItem key="card" @click="openCardModalForEntity(ent, 'info')">编辑档案信息</MenuItem>
                      </template>
                      <template v-if="isSuperadmin">
                        <MenuDivider />
                        <MenuItem key="upload" @click="openUploadForEntity(ent)">补传原件到此套</MenuItem>
                        <MenuItem key="rename" @click="openRenameForEntity(ent)">重命名套包</MenuItem>
                        <MenuDivider />
                        <MenuItem v-if="ent.status !== 'active'" key="enable" @click="handleEntityQuickStatus(ent, 'active')">整套启用</MenuItem>
                        <MenuItem v-if="ent.status === 'active'" key="disable" @click="handleEntityQuickStatus(ent, 'inactive')">整套停用</MenuItem>
                      </template>
                    </Menu>
                  </template>
                </Dropdown>
              </div>
            </div>

            <!-- Inline Expanded Files -->
            <div v-if="entityExpanded[ent.entity_id]" class="archive-pack-items">
              <div v-if="entityPagesLoading[ent.entity_id]" class="subtle" style="padding: 8px 4px">
                <span class="spinner" /> 正在按需加载原件明细…
              </div>
              <template v-else>
                <div v-for="doc in groupedEntityDocs(ent.entity_id)" :key="doc.document_id" class="archive-page-row">
                  <span class="badge badge-muted mono">{{ doc.file_format.toUpperCase() }}</span>
                  <div class="archive-page-info">
                    <span class="archive-page-name">{{ doc.filename }}</span>
                    <span class="subtle mono" style="font-size: 11.5px">{{ doc.page_count }} 页</span>
                    <span
                      v-for="tp in doc.tagged_pages.slice(0, 6)"
                      :key="`${doc.document_id}-${tp.page_no}`"
                      class="badge badge-brand"
                      style="font-size: 11px"
                    >
                      p{{ tp.page_no }} {{ tp.page_role }}
                    </span>
                  </div>
                  <div class="archive-page-right">
                    <button
                      v-if="ent.category === 'performance_contract' && doc.file_format === 'pdf'"
                      type="button"
                      class="btn btn-ghost btn-sm"
                      @click.stop="openCardModalForEntity(ent, 'pages')"
                    >
                      关键页
                    </button>
                    <button
                      v-if="doc.material_id"
                      type="button"
                      class="btn btn-ghost btn-sm"
                      @click.stop="openDetail(doc.material_id)"
                    >
                      详情
                    </button>
                  </div>
                </div>
              </template>
            </div>
          </div>
        </div>

        <!-- Unified Server-side Pagination Bar -->
        <div
          v-if="entityTotal > entityPageSize"
          style="display: flex; justify-content: space-between; align-items: center; padding: 11px 18px; border-top: 1px solid var(--border-hairline); font-size: 12.5px"
        >
          <span class="subtle">
            共 {{ entityTotal }} 套 · 第 {{ entityPage }} / {{ Math.max(1, Math.ceil(entityTotal / entityPageSize)) }} 页
          </span>
          <div style="display: flex; gap: 8px">
            <button type="button" class="btn btn-secondary btn-sm" :disabled="entityPage <= 1" @click="loadEntities(entityPage - 1)">
              上一页
            </button>
            <button
              type="button"
              class="btn btn-secondary btn-sm"
              :disabled="entityPage * entityPageSize >= entityTotal"
              @click="loadEntities(entityPage + 1)"
            >
              下一页
            </button>
          </div>
        </div>
      </template>

      <!-- VIEW 2: Flat Single-File Table View -->
      <template v-else>
        <div v-if="!filteredMaterials.length" class="empty-state">
          暂无匹配的单件原件。
        </div>
        <div v-else class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th v-if="isSuperadmin && batchMode" style="width: 38px; text-align: center">
                  <Checkbox :checked="allFilteredMaterialsSelected" @change="toggleSelectAllFilteredMaterials" />
                </th>
                <th>资料名称与所属套包</th>
                <th style="width: 108px">分类</th>
                <th style="width: 130px">有效期</th>
                <th style="width: 82px">状态</th>
                <th style="text-align: right; width: 196px">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in visibleTableMaterials" :key="item.material_id">
                <td v-if="isSuperadmin && batchMode" style="text-align: center">
                  <Checkbox :checked="selectedMaterialIdSet.has(item.material_id)" @change="() => toggleMaterialSelect(item.material_id)" />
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
      </template>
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
                <Input
                  :id="`prof-${field.key}`"
                  v-model:value="profileDraft[field.key]"
                  :placeholder="field.placeholder"
                />
                <span v-if="profile.sources?.[field.key]" class="field-hint">来源：{{ profile.sources[field.key] }}</span>
              </div>
            </div>
          </div>

          <div class="field">
            <label class="field-label" for="prof-source-note">本次修订来源说明（新增或修改字段时必填）</label>
            <Input
              id="prof-source-note"
              v-model:value="profileSourceNote"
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

    <!-- Upload Modal (100% Ant Design Form Controls & Collapse) -->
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
              <Input v-if="uploadFiles.length <= 1" v-model:value="uploadForm.name" placeholder="例如：营业执照副本（2026）" />
              <Input v-else disabled value="自动采用各原件文件名" />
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
              <Input v-model:value="uploadForm.group_title" placeholder="例如：2026 酒泉阴保合同 / 王力志 · 人员资质" />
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

          <Collapse v-model:activeKey="uploadCollapseKeys" class="w1-collapse">
            <CollapsePanel key="facts" :header="`${shortCategoryLabel(uploadForm.category)} · 关键筛选信息（选填）`">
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
                    <DatePicker
                      v-else-if="spec.kind === 'date'"
                      :id="`upload-fact-${spec.key}`"
                      :value="uploadFacts[spec.key] ? String(uploadFacts[spec.key]) : undefined"
                      value-format="YYYY-MM-DD"
                      placeholder="选择日期"
                      style="width: 100%"
                      @update:value="(v) => (uploadFacts[spec.key] = typeof v === 'string' ? v : '')"
                    />
                    <InputNumber
                      v-else-if="spec.kind === 'number'"
                      :id="`upload-fact-${spec.key}`"
                      :value="uploadFacts[spec.key] === '' || uploadFacts[spec.key] === undefined || uploadFacts[spec.key] === false ? undefined : Number(uploadFacts[spec.key])"
                      :min="0"
                      style="width: 100%"
                      :placeholder="spec.placeholder"
                      @update:value="(v) => (uploadFacts[spec.key] = v === null || v === undefined ? '' : String(v))"
                    />
                    <Input
                      v-else
                      :id="`upload-fact-${spec.key}`"
                      :value="typeof uploadFacts[spec.key] === 'boolean' ? '' : String(uploadFacts[spec.key] ?? '')"
                      :maxlength="spec.maxLength"
                      :placeholder="spec.placeholder"
                      @update:value="(v) => (uploadFacts[spec.key] = String(v ?? ''))"
                    />
                  </template>
                </div>
              </div>
            </CollapsePanel>

            <CollapsePanel key="advanced" header="更多高级选项（起止有效期、检索标签、PDF 选页、自定义分组号）">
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
                    <Input v-model:value="uploadForm.tagsText" placeholder="例如：阴保, 国家管网" />
                  </div>
                  <div class="field">
                    <label class="field-label">来源备注</label>
                    <Input v-model:value="uploadForm.source_note" placeholder="说明原件来源" />
                  </div>
                </div>
                <div class="grid-2">
                  <div class="field">
                    <label class="field-label">分组编号（留空自动生成）</label>
                    <Input v-model:value="uploadForm.group_key" class="mono" placeholder="小写字母/数字/短横线" />
                  </div>
                  <div v-if="uploadFiles.length <= 1" class="field">
                    <label class="field-label">PDF 选定物理页</label>
                    <Input v-model:value="uploadForm.pagesText" placeholder="如：1,2,3" />
                  </div>
                </div>
              </div>
            </CollapsePanel>
          </Collapse>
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
              将同步更新该套包内全部 {{ renameTarget.page_count }} 件资料的名称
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
            <Input
              id="rename-group-input"
              v-model:value="renameTitle"
              :maxlength="200"
              @pressEnter="handleSaveRename"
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
            <h3 class="card-title">维护人员状态 · {{ personnelStatusTarget.title }}</h3>
            <div class="subtle" style="font-size: 12px; margin-top: 2px">
              同步到该人员整套 {{ personnelStatusTarget.page_count }} 件资料并刷新检索索引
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
              <Input
                id="group-curr-proj"
                v-model:value="personnelStatusForm.current_project"
                :maxlength="200"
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

    <!-- Unified Multi-Tab Package / Contract Detail Modal -->
    <ArchivePackageCardModal
      :entity="cardModalState.entity"
      :initial-tab="cardModalState.initialTab"
      @close="cardModalState.entity = null"
      @saved="handleEntityModalSaved"
    />

    <!-- Other Maintenance Modals -->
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

    <!-- Single-Material Detail & Preview Modals -->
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
  background: var(--warning-soft);
  border: 1px solid var(--warning-border);
  color: var(--warning);
  font-weight: 600;
}
.fast-review-toolbar-btn:hover {
  background: #fcefd6;
  border-color: #e9be72;
  color: #854406;
}
.review-pill-btn {
  border: 1px solid var(--warning-border);
  cursor: pointer;
  font-weight: 600;
  transition: transform 0.12s ease, background-color 0.12s ease;
}
.review-pill-btn:hover {
  background: #fcefd6;
  color: #854406;
  transform: translateY(-0.5px);
}
.review-reason-line {
  display: block;
  margin-top: 3px;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--warning);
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
  color: #854406;
}
</style>
