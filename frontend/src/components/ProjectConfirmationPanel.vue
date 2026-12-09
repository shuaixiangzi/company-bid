<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue';
import { Alert, Button, Checkbox, Empty, Input, Select, Space, Spin, Tabs, Tag, Tooltip } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type {
  ArchiveSearchMatch,
  MaterialSummary,
  ProjectBidParams,
  ProjectConfirmationPayload,
  ProjectConfirmationWarning,
  ProjectPersonnelAssignment,
} from '@/api/types';
import Icon from '@/components/Icon.vue';
import ProjectAssistantDrawer from '@/components/ProjectAssistantDrawer.vue';
import { useToast } from '@/stores/toast';

const CORE_ROLES = [
  '项目负责人（项目经理）',
  '技术负责人',
  '安全负责人（安全员）',
  '授权委托人',
];

const EXTRA_ROLE_PRESETS = [
  '质量负责人',
  '现场施工/检测员',
  '造价/商务负责人',
  '资料员',
];

const props = withDefaults(
  defineProps<{
    projectId: string;
    projectName?: string;
    mode: 'pre_run' | 'post_run';
    canEdit: boolean;
    canApplyRepublish?: boolean;
    supportsAiRevise?: boolean;
    republishing?: boolean;
    defaultExpanded?: boolean;
    embedded?: boolean;
  }>(),
  {
    projectName: '',
    canApplyRepublish: false,
    supportsAiRevise: false,
    republishing: false,
    defaultExpanded: false,
    embedded: false,
  },
);

const emit = defineEmits<{
  saved: [summary: { revision: number; personnelCount: number; performanceCount: number; paramCount: number }];
  summaryChange: [summary: { revision: number; personnelCount: number; performanceCount: number; paramCount: number; highWarnCount: number }];
  applyRepublish: [mode: 'fast' | 'ai_revise'];
}>();

const toast = useToast();

const expanded = ref(props.defaultExpanded || props.embedded);
const activeTab = ref<'personnel' | 'performances' | 'params'>('personnel');
const assistantOpen = ref(false);
const assistantMounted = ref(false);

const loading = ref(false);
const saving = ref(false);
const loadError = ref('');
const revision = ref(0);
const updatedAt = ref<string | null>(null);
const rolePresets = ref<string[]>([...CORE_ROLES, ...EXTRA_ROLE_PRESETS]);

const allMaterials = ref<MaterialSummary[]>([]);
const materialsLoaded = ref(false);

// Editable local state
interface RoleRow {
  id: string;
  role: string;
  group_key: string;
  note: string;
  isCore: boolean;
}

const roleRows = ref<RoleRow[]>([]);
const selectedPerfKeys = ref<string[]>([]);
const bidParams = ref<Record<keyof ProjectBidParams, string>>({
  package_no: '',
  package_name: '',
  authorized_rep: '',
  contact_phone: '',
  contact_email: '',
  postal_code: '',
  service_period_note: '',
  extra_note: '',
});
const savedFingerprint = ref('');

// Filters
const onlyAvailableStaff = ref(false);
const showResignedStaff = ref(false);
const customRoleInput = ref('');
const perfQuery = ref('');
const perfFilterStamp = ref(false);
const perfFilterInvoice = ref(false);
const perfFilterAcceptance = ref(false);
const perfFilterRecent3y = ref(false);

interface PersonnelPack {
  group_key: string;
  title: string;
  activeCount: number;
  employmentStatus: string;
  dispatchStatus: string;
  currentProject: string;
  availableAfter: string;
  certs: string[];
  majors: string[];
  levels: string[];
  hasSS: boolean;
  hasLC: boolean;
  expiredNames: string[];
  expiringNames: string[];
  searchBlob: string;
}

interface PerformancePack {
  group_key: string;
  title: string;
  activeCount: number;
  clientName: string;
  signedYear: string;
  yearNum: number | null;
  amountWan: number | null;
  pmName: string;
  hasStamp: boolean;
  hasInvoice: boolean;
  hasAcceptance: boolean;
  searchBlob: string;
}

function parseLooseDate(raw: unknown): Date | null {
  if (typeof raw !== 'string') return null;
  const s = raw.trim();
  if (/^\d{4}-\d{2}-\d{2}$/.test(s)) {
    const d = new Date(`${s}T00:00:00`);
    return Number.isNaN(d.getTime()) ? null : d;
  }
  if (/^\d{4}-\d{2}$/.test(s)) {
    const [y, m] = s.split('-').map(Number);
    return new Date(y, m, 0);
  }
  return null;
}

function hasProofFlag(rows: MaterialSummary[], key: string, keywords: string[]): boolean {
  return rows.some((row) => {
    const sf = (row.structured_facts || {}) as Record<string, unknown>;
    if (sf[key] === true) return true;
    const role = String(sf.page_role || '');
    const name = String(row.name || '');
    return keywords.some((kw) => role.includes(kw) || name.includes(kw));
  });
}

function uniqueFacts(rows: MaterialSummary[], key: string): string[] {
  const out: string[] = [];
  for (const row of rows) {
    const sf = (row.structured_facts || {}) as Record<string, unknown>;
    const val = sf[key];
    if (Array.isArray(val)) {
      for (const item of val) {
        const s = String(item || '').trim();
        if (s && !out.includes(s)) out.push(s);
      }
    } else if (val !== null && val !== undefined && String(val).trim()) {
      const s = String(val).trim();
      if (!out.includes(s)) out.push(s);
    }
  }
  return out;
}

function firstFact(rows: MaterialSummary[], key: string): unknown {
  for (const row of rows) {
    const sf = (row.structured_facts || {}) as Record<string, unknown>;
    const val = sf[key];
    if (val !== null && val !== undefined && val !== '') return val;
  }
  return null;
}

const todayMidnight = computed(() => {
  const now = new Date();
  return new Date(now.getFullYear(), now.getMonth(), now.getDate());
});

const personnelPacks = computed<PersonnelPack[]>(() => {
  const grouped = new Map<string, MaterialSummary[]>();
  for (const row of allMaterials.value) {
    if (row.category !== 'personnel_social_security' || !row.group_key) continue;
    const arr = grouped.get(row.group_key) || [];
    arr.push(row);
    grouped.set(row.group_key, arr);
  }
  const list: PersonnelPack[] = [];
  for (const [gk, rows] of grouped.entries()) {
    const active = rows.filter((r) => r.status === 'active');
    const target = active.length ? active : rows;
    const title = target[0]?.group_title || String(firstFact(target, 'person_name') || gk);
    const ps = (target.find((r) => r.personnel_status)?.personnel_status || {}) as Record<string, string>;
    const emp = ps.employment_status || String(firstFact(target, 'employment_status') || 'unknown');
    const disp = ps.dispatch_status || String(firstFact(target, 'dispatch_status') || 'unknown');
    const curProj = ps.current_project || String(firstFact(target, 'current_project') || '');
    const avail = ps.available_after || String(firstFact(target, 'available_after') || '');
    const certs = uniqueFacts(target, 'certificate_name');
    const majors = uniqueFacts(target, 'registered_major');
    const levels = uniqueFacts(target, 'certificate_level');
    const expiredNames: string[] = [];
    const expiringNames: string[] = [];
    for (const r of active) {
      const vt = parseLooseDate(r.valid_through);
      if (!vt) continue;
      const days = Math.floor((vt.getTime() - todayMidnight.value.getTime()) / 86_400_000);
      if (days < 0) expiredNames.push(`${r.name}（${r.valid_through}）`);
      else if (days <= 60) expiringNames.push(`${r.name}（${r.valid_through}）`);
    }
    list.push({
      group_key: gk,
      title,
      activeCount: active.length,
      employmentStatus: emp,
      dispatchStatus: disp,
      currentProject: curProj,
      availableAfter: avail,
      certs,
      majors,
      levels,
      hasSS: hasProofFlag(active, 'has_social_security', ['社保']),
      hasLC: hasProofFlag(active, 'has_labor_contract', ['劳动合同']),
      expiredNames,
      expiringNames,
      searchBlob: [title, gk, ...certs, ...majors, ...levels, curProj].join(' ').toLowerCase(),
    });
  }
  const dispRank: Record<string, number> = { available: 0, unknown: 1, assigned: 2, restricted: 3 };
  return list.sort((a, b) => {
    const aRes = a.employmentStatus === 'resigned' ? 1 : 0;
    const bRes = b.employmentStatus === 'resigned' ? 1 : 0;
    if (aRes !== bRes) return aRes - bRes;
    const aAct = a.activeCount > 0 ? 0 : 1;
    const bAct = b.activeCount > 0 ? 0 : 1;
    if (aAct !== bAct) return aAct - bAct;
    const dr = (dispRank[a.dispatchStatus] ?? 9) - (dispRank[b.dispatchStatus] ?? 9);
    if (dr !== 0) return dr;
    return a.title.localeCompare(b.title, 'zh-CN');
  });
});

const personnelByKey = computed(() => new Map(personnelPacks.value.map((p) => [p.group_key, p])));

const performancePacks = computed<PerformancePack[]>(() => {
  const grouped = new Map<string, MaterialSummary[]>();
  for (const row of allMaterials.value) {
    if (row.category !== 'performance_contract' || !row.group_key) continue;
    const arr = grouped.get(row.group_key) || [];
    arr.push(row);
    grouped.set(row.group_key, arr);
  }
  const list: PerformancePack[] = [];
  for (const [gk, rows] of grouped.entries()) {
    const active = rows.filter((r) => r.status === 'active');
    if (!active.length && !selectedPerfKeys.value.includes(gk)) continue;
    const target = active.length ? active : rows;
    const title = target[0]?.group_title || gk;
    const clientName = String(firstFact(target, 'client_name') || '');
    const rawYear = firstFact(target, 'signed_year');
    const signedYear = rawYear !== null && rawYear !== undefined ? String(rawYear) : '';
    const yearMatch = signedYear.match(/20\d{2}/);
    const yearNum = yearMatch ? Number(yearMatch[0]) : null;
    const rawAmt = firstFact(target, 'contract_amount_wan');
    const amountNum = rawAmt !== null && rawAmt !== undefined && rawAmt !== '' ? Number(rawAmt) : NaN;
    const amountWan = Number.isFinite(amountNum) ? amountNum : null;
    const pmName = String(firstFact(target, 'project_manager_name') || '');
    list.push({
      group_key: gk,
      title,
      activeCount: active.length,
      clientName,
      signedYear,
      yearNum,
      amountWan,
      pmName,
      hasStamp: hasProofFlag(active, 'has_contract_stamp', ['签章', '盖章', '签署页']),
      hasInvoice: hasProofFlag(active, 'has_invoice', ['发票']),
      hasAcceptance: hasProofFlag(active, 'has_acceptance', ['验收']),
      searchBlob: [title, gk, clientName, signedYear, pmName].join(' ').toLowerCase(),
    });
  }
  return list.sort((a, b) => (b.yearNum ?? 0) - (a.yearNum ?? 0) || (b.amountWan ?? -1) - (a.amountWan ?? -1) || a.title.localeCompare(b.title, 'zh-CN'));
});

const performanceByKey = computed(() => new Map(performancePacks.value.map((p) => [p.group_key, p])));

const PERF_PAGE_SIZE = 30;
const visiblePerfCount = ref(PERF_PAGE_SIZE);
const selectedPerfKeySet = computed(() => new Set(selectedPerfKeys.value));

const filteredPerformancePacks = computed(() => {
  const q = perfQuery.value.trim().toLowerCase();
  const minYear = new Date().getFullYear() - 3;
  return performancePacks.value.filter((p) => {
    if (q && !p.searchBlob.includes(q)) return false;
    if (perfFilterStamp.value && !p.hasStamp) return false;
    if (perfFilterInvoice.value && !p.hasInvoice) return false;
    if (perfFilterAcceptance.value && !p.hasAcceptance) return false;
    if (perfFilterRecent3y.value && (p.yearNum === null || p.yearNum < minYear)) return false;
    return true;
  });
});

watch([perfQuery, perfFilterStamp, perfFilterInvoice, perfFilterAcceptance, perfFilterRecent3y], () => {
  visiblePerfCount.value = PERF_PAGE_SIZE;
});

const visiblePerformancePacks = computed(() => filteredPerformancePacks.value.slice(0, visiblePerfCount.value));
const remainingPerformancePacks = computed(() => Math.max(0, filteredPerformancePacks.value.length - visiblePerfCount.value));

const baseStaffOptions = computed(() =>
  personnelPacks.value
    .filter((p) => {
      if (p.activeCount === 0) return false;
      if (!showResignedStaff.value && p.employmentStatus === 'resigned') return false;
      if (onlyAvailableStaff.value && p.dispatchStatus !== 'available') return false;
      return true;
    })
    .map((p) => ({
      value: p.group_key,
      label: p.title,
      pack: p,
    })),
);

const baseStaffOptionSet = computed(() => new Set(baseStaffOptions.value.map((o) => o.value)));

function staffOptionsFor(currentKey: string) {
  if (!currentKey || baseStaffOptionSet.value.has(currentKey)) {
    return baseStaffOptions.value;
  }
  const current = personnelByKey.value.get(currentKey);
  if (!current) return baseStaffOptions.value;
  return [{ value: current.group_key, label: current.title, pack: current }, ...baseStaffOptions.value];
}

function dispatchBadge(pack: PersonnelPack): { color: string; text: string } {
  if (pack.employmentStatus === 'resigned') return { color: 'error', text: '已离职' };
  if (pack.dispatchStatus === 'available') return { color: 'success', text: '可拟派' };
  if (pack.dispatchStatus === 'assigned') return { color: 'warning', text: '在建占用' };
  if (pack.dispatchStatus === 'restricted') return { color: 'orange', text: '暂不可派' };
  return { color: 'default', text: '待维护' };
}

function rowWarnings(row: RoleRow): ProjectConfirmationWarning[] {
  if (!row.group_key || !materialsLoaded.value) return [];
  const p = personnelByKey.value.get(row.group_key);
  const targetLabel = `${row.role} · ${p?.title || row.group_key}`;
  const out: ProjectConfirmationWarning[] = [];
  if (!p) {
    out.push({ severity: 'high', scope: 'personnel', target_key: row.group_key, target_label: targetLabel, code: 'missing', message: '未在档案库中找到该人员套包' });
    return out;
  }
  if (p.activeCount === 0) {
    out.push({ severity: 'high', scope: 'personnel', target_key: row.group_key, target_label: targetLabel, code: 'inactive', message: '套包已停用，无已启用资料' });
    return out;
  }
  if (p.employmentStatus === 'resigned') {
    out.push({ severity: 'high', scope: 'personnel', target_key: row.group_key, target_label: targetLabel, code: 'resigned', message: '已标记离职，禁止拟派' });
  } else if (p.dispatchStatus === 'assigned') {
    const info = [p.currentProject ? `项目：${p.currentProject}` : '', p.availableAfter ? `预计释放：${p.availableAfter}` : ''].filter(Boolean).join('，');
    const dt = parseLooseDate(p.availableAfter);
    const overdue = dt && dt < todayMidnight.value ? '（已超预计释放日期）' : '';
    out.push({ severity: 'warning', scope: 'personnel', target_key: row.group_key, target_label: targetLabel, code: 'assigned', message: `当前在建占用${info ? `（${info}）` : ''}${overdue}` });
  } else if (p.dispatchStatus === 'restricted') {
    out.push({ severity: 'warning', scope: 'personnel', target_key: row.group_key, target_label: targetLabel, code: 'restricted', message: '当前标记暂不可派' });
  }
  for (const name of p.expiredNames) {
    out.push({ severity: 'high', scope: 'personnel', target_key: row.group_key, target_label: targetLabel, code: 'expired', message: `证件已过期：${name}` });
  }
  for (const name of p.expiringNames) {
    out.push({ severity: 'warning', scope: 'personnel', target_key: row.group_key, target_label: targetLabel, code: 'expiring', message: `证件 60 天内到期：${name}` });
  }
  const missingDocs = [!p.hasSS ? '社保证明' : '', !p.hasLC ? '劳动合同' : ''].filter(Boolean);
  if (missingDocs.length) {
    out.push({ severity: 'info', scope: 'personnel', target_key: row.group_key, target_label: targetLabel, code: 'docs', message: `档案未标注${missingDocs.join('、')}，请核对原件` });
  }
  return out;
}

const serverWarnings = ref<ProjectConfirmationWarning[]>([]);

const liveWarnings = computed<ProjectConfirmationWarning[]>(() => {
  if (!materialsLoaded.value) return serverWarnings.value;
  const list: ProjectConfirmationWarning[] = [];
  const roleCount = new Map<string, string[]>();
  for (const row of roleRows.value) {
    if (!row.group_key) continue;
    list.push(...rowWarnings(row));
    const arr = roleCount.get(row.group_key) || [];
    arr.push(row.role);
    roleCount.set(row.group_key, arr);
  }
  for (const [gk, roles] of roleCount.entries()) {
    if (roles.length > 1) {
      const title = personnelByKey.value.get(gk)?.title || gk;
      list.push({ severity: 'info', scope: 'personnel', target_key: gk, target_label: title, code: 'multi_role', message: `「${title}」兼任 ${roles.join('、')}，请核对招标是否允许` });
    }
  }
  for (const gk of selectedPerfKeys.value) {
    const f = performanceByKey.value.get(gk);
    if (!f || f.activeCount === 0) {
      list.push({ severity: 'high', scope: 'performance', target_key: gk, target_label: f?.title || gk, code: 'perf_inactive', message: '业绩套包不存在或已停用' });
      continue;
    }
    const missing = [!f.hasStamp ? '签章' : '', !f.hasInvoice ? '发票' : '', !f.hasAcceptance ? '验收' : ''].filter(Boolean);
    if (missing.length) {
      list.push({ severity: 'info', scope: 'performance', target_key: gk, target_label: f.title, code: 'perf_proofs', message: `业绩「${f.title}」未标注${missing.join('、')}` });
    }
  }
  return list;
});

const highWarnCount = computed(() => liveWarnings.value.filter((w) => w.severity === 'high').length);
const midWarnCount = computed(() => liveWarnings.value.filter((w) => w.severity === 'warning').length);
const infoWarnCount = computed(() => liveWarnings.value.filter((w) => w.severity === 'info').length);

function buildPayload(): ProjectConfirmationPayload {
  const assignments: ProjectPersonnelAssignment[] = [];
  for (const row of roleRows.value) {
    const role = row.role.trim();
    const gk = row.group_key.trim();
    if (!role || !gk) continue;
    assignments.push({
      role,
      group_key: gk,
      ...(row.note.trim() ? { note: row.note.trim() } : {}),
    });
  }
  const cleanParams: ProjectBidParams = {};
  for (const key of ['package_no', 'package_name', 'authorized_rep', 'contact_phone', 'contact_email', 'postal_code', 'service_period_note', 'extra_note'] as const) {
    const val = (bidParams.value[key] || '').trim();
    if (val) cleanParams[key] = val;
  }
  return {
    personnel_assignments: assignments,
    selected_performance_keys: [...selectedPerfKeys.value],
    bid_params: cleanParams,
  };
}

const currentFingerprint = computed(() => JSON.stringify(buildPayload()));
const isDirty = computed(() => savedFingerprint.value !== '' && currentFingerprint.value !== savedFingerprint.value);

const assignedPersonnelCount = computed(() => roleRows.value.filter((r) => r.role.trim() && r.group_key.trim()).length);
const filledParamCount = computed(() =>
  Object.values(bidParams.value).filter((v) => typeof v === 'string' && v.trim().length > 0).length,
);
const isEmptySelection = computed(
  () => assignedPersonnelCount.value === 0 && selectedPerfKeys.value.length === 0 && filledParamCount.value === 0,
);

const adoptedPersonnelRoles = computed(() => {
  const map: Record<string, string[]> = {};
  for (const row of roleRows.value) {
    if (!row.group_key) continue;
    const arr = map[row.group_key] || [];
    if (!arr.includes(row.role)) arr.push(row.role);
    map[row.group_key] = arr;
  }
  return map;
});

function hydrateRows(payload: ProjectConfirmationPayload) {
  const used = new Set<number>();
  const rows: RoleRow[] = CORE_ROLES.map((coreRole, idx) => {
    const matchIdx = payload.personnel_assignments.findIndex((a, i) => !used.has(i) && a.role === coreRole);
    if (matchIdx >= 0) {
      used.add(matchIdx);
      const item = payload.personnel_assignments[matchIdx];
      return { id: `core-${idx}`, role: coreRole, group_key: item.group_key, note: item.note || '', isCore: true };
    }
    return { id: `core-${idx}`, role: coreRole, group_key: '', note: '', isCore: true };
  });
  payload.personnel_assignments.forEach((item, idx) => {
    if (!used.has(idx)) {
      rows.push({
        id: `extra-${Date.now()}-${idx}`,
        role: item.role,
        group_key: item.group_key,
        note: item.note || '',
        isCore: false,
      });
    }
  });
  roleRows.value = rows;
  selectedPerfKeys.value = [...(payload.selected_performance_keys || [])];
  const srcParams = payload.bid_params || {};
  bidParams.value = {
    package_no: srcParams.package_no || '',
    package_name: srcParams.package_name || '',
    authorized_rep: srcParams.authorized_rep || '',
    contact_phone: srcParams.contact_phone || '',
    contact_email: srcParams.contact_email || '',
    postal_code: srcParams.postal_code || '',
    service_period_note: srcParams.service_period_note || '',
    extra_note: srcParams.extra_note || '',
  };
  savedFingerprint.value = JSON.stringify(buildPayload());
}

async function ensureMaterials() {
  if (materialsLoaded.value) return;
  try {
    allMaterials.value = await api.listMaterials();
    materialsLoaded.value = true;
  } catch {
    // Non-fatal: warnings fall back to server snapshot.
  }
}

async function loadConfirmation() {
  if (!props.projectId) return;
  loading.value = true;
  loadError.value = '';
  try {
    const data = await api.getProjectConfirmation(props.projectId);
    revision.value = data.revision;
    updatedAt.value = data.updated_at;
    if (data.role_presets?.length) rolePresets.value = data.role_presets;
    serverWarnings.value = data.warnings || [];
    hydrateRows(data.payload);
    emit('summaryChange', {
      revision: data.revision,
      personnelCount: assignedPersonnelCount.value,
      performanceCount: selectedPerfKeys.value.length,
      paramCount: filledParamCount.value,
      highWarnCount: highWarnCount.value,
    });
    if (expanded.value) await ensureMaterials();
  } catch (err) {
    loadError.value = err instanceof ApiError ? err.message : '加载项目确认清单失败。';
  } finally {
    loading.value = false;
  }
}

function toggleExpand() {
  if (props.embedded) return;
  expanded.value = !expanded.value;
  if (expanded.value) void ensureMaterials();
}

function openAssistantDrawer() {
  expanded.value = true;
  void ensureMaterials();
  assistantMounted.value = true;
  assistantOpen.value = true;
}

function addRoleRow(presetRole?: string) {
  const name = (presetRole || customRoleInput.value).trim();
  if (!name) return;
  roleRows.value.push({
    id: `extra-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
    role: name,
    group_key: '',
    note: '',
    isCore: false,
  });
  if (!presetRole) customRoleInput.value = '';
}

function removeRoleRow(id: string) {
  roleRows.value = roleRows.value.filter((r) => r.id !== id);
}

function togglePerformance(groupKey: string) {
  const idx = selectedPerfKeys.value.indexOf(groupKey);
  if (idx >= 0) {
    selectedPerfKeys.value.splice(idx, 1);
  } else {
    if (selectedPerfKeys.value.length >= 50) {
      toast.error('最多选择 50 项业绩');
      return;
    }
    selectedPerfKeys.value.push(groupKey);
  }
}

function movePerformance(index: number, delta: -1 | 1) {
  const next = index + delta;
  if (next < 0 || next >= selectedPerfKeys.value.length) return;
  const copy = [...selectedPerfKeys.value];
  const [moved] = copy.splice(index, 1);
  copy.splice(next, 0, moved);
  selectedPerfKeys.value = copy;
}

async function fillFromCompanyProfile() {
  try {
    const profile = await api.getCompanyProfile();
    const fields = profile.fields || {};
    let filled = 0;
    if (!bidParams.value.contact_phone && fields.contact_phone) {
      bidParams.value.contact_phone = fields.contact_phone;
      filled++;
    }
    if (!bidParams.value.contact_email && fields.contact_email) {
      bidParams.value.contact_email = fields.contact_email;
      filled++;
    }
    if (!bidParams.value.postal_code && fields.postal_code) {
      bidParams.value.postal_code = fields.postal_code;
      filled++;
    }
    if (filled > 0) toast.success(`已从公司基础档案带入 ${filled} 项联系方式`);
    else toast.info('当前联系方式均已填写，或基础档案尚未维护对应项');
  } catch {
    toast.error('读取公司基础档案失败');
  }
}

function handleAdoptFromAssistant({ item, role }: { item: ArchiveSearchMatch; role?: string }) {
  if (!props.canEdit) {
    toast.info('当前为只读模式，仅项目所有者可修改确认清单');
    return;
  }
  void ensureMaterials();
  if (item.category === 'performance_contract') {
    const existed = selectedPerfKeys.value.includes(item.group_key);
    togglePerformance(item.group_key);
    toast.success(existed ? `已移出业绩：${item.title}` : `已采纳业绩：${item.title}`);
    return;
  }
  if (item.category === 'personnel_social_security') {
    const targetRole = role || CORE_ROLES[0];
    const existingRow = roleRows.value.find((r) => r.role === targetRole);
    if (existingRow) {
      existingRow.group_key = item.group_key;
    } else {
      roleRows.value.push({
        id: `adopt-${Date.now()}`,
        role: targetRole,
        group_key: item.group_key,
        note: '',
        isCore: false,
      });
    }
    toast.success(`已采纳「${item.title}」为【${targetRole}】`, '别忘了保存清单或直接生成新版 Word');
    return;
  }
  toast.info('当前仅支持将人员或业绩套包一键采纳到项目确认清单');
}

async function handleAdoptBasketKeys(groupKeys: string[]) {
  if (!props.canEdit) return;
  await ensureMaterials();
  let perfAdded = 0;
  let staffAdded = 0;
  for (const gk of groupKeys) {
    if (performanceByKey.value.has(gk)) {
      if (!selectedPerfKeys.value.includes(gk) && selectedPerfKeys.value.length < 50) {
        selectedPerfKeys.value.push(gk);
        perfAdded++;
      }
    } else if (personnelByKey.value.has(gk)) {
      const already = roleRows.value.some((r) => r.group_key === gk);
      if (already) continue;
      const emptyCore = roleRows.value.find((r) => !r.group_key);
      if (emptyCore) {
        emptyCore.group_key = gk;
      } else {
        roleRows.value.push({
          id: `adopt-${Date.now()}-${staffAdded}`,
          role: '现场施工/检测员',
          group_key: gk,
          note: '',
          isCore: false,
        });
      }
      staffAdded++;
    }
  }
  if (perfAdded || staffAdded) {
    toast.success(`已从工作篮采纳 ${staffAdded} 位人员、${perfAdded} 项业绩`);
    assistantOpen.value = false;
  } else {
    toast.info('工作篮中的人员/业绩均已在当前清单中（或为其他分类资料）');
  }
}

async function save(silent = false): Promise<boolean> {
  if (!props.canEdit || saving.value) return false;
  saving.value = true;
  try {
    const payload = buildPayload();
    const res = await api.saveProjectConfirmation(props.projectId, {
      ...payload,
      expected_revision: revision.value,
    });
    revision.value = res.revision;
    updatedAt.value = res.updated_at;
    serverWarnings.value = res.warnings || [];
    hydrateRows(res.payload);
    emit('saved', {
      revision: res.revision,
      personnelCount: res.payload.personnel_assignments.length,
      performanceCount: res.payload.selected_performance_keys.length,
      paramCount: filledParamCount.value,
    });
    emit('summaryChange', {
      revision: res.revision,
      personnelCount: res.payload.personnel_assignments.length,
      performanceCount: res.payload.selected_performance_keys.length,
      paramCount: filledParamCount.value,
      highWarnCount: highWarnCount.value,
    });
    if (!silent) toast.success('项目确认清单已保存', `修订 v${res.revision}`);
    return true;
  } catch (err) {
    toast.error('保存失败', err instanceof ApiError ? err.message : '请刷新重试');
    return false;
  } finally {
    saving.value = false;
  }
}

const preferAiRevise = computed(
  () => props.supportsAiRevise && (assignedPersonnelCount.value > 0 || selectedPerfKeys.value.length > 0),
);

async function saveAndRepublish(mode: 'fast' | 'ai_revise' = 'fast') {
  if (isEmptySelection.value) {
    toast.info('请先至少选择 1 项人员、业绩或填写基础参数');
    return;
  }
  if (isDirty.value || revision.value === 0) {
    const ok = await save(true);
    if (!ok) return;
  }
  emit('applyRepublish', mode);
}

function filterStaffOption(input: string, option?: Record<string, unknown>) {
  const q = input.trim().toLowerCase();
  if (!q) return true;
  const pack = option?.pack as PersonnelPack | undefined;
  return Boolean(pack?.searchBlob.includes(q));
}

watch(() => props.projectId, loadConfirmation);
onMounted(loadConfirmation);
</script>

<template>
  <section class="pcp-card card" :class="{ 'is-embedded': embedded }" data-testid="project-confirmation-panel">
    <div class="pcp-head" :class="{ 'is-static': embedded }" @click="toggleExpand">
      <div class="pcp-head-left">
        <span v-if="!embedded" class="pcp-chevron" :class="{ open: expanded }">
          <Icon name="chevron-right" :size="15" />
        </span>
        <div>
          <div class="pcp-title-row">
            <h2 class="card-title" style="margin: 0">
              {{ mode === 'pre_run' ? '开跑前预选人选、业绩与基础参数' : '人选 / 业绩 / 参数局部修订' }}
            </h2>
            <Tag :bordered="false" style="margin: 0; font-size: 11.5px">系统直选 + 助手采纳</Tag>
            <Tag v-if="isDirty" color="orange" :bordered="false" style="margin: 0; font-size: 11.5px">未保存</Tag>
          </div>
          <div class="pcp-summary-line">
            <span>拟派 <strong>{{ assignedPersonnelCount }}</strong> 人</span>
            <span>·</span>
            <span>选定业绩 <strong>{{ selectedPerfKeys.length }}</strong> 项</span>
            <span>·</span>
            <span>基础参数 <strong>{{ filledParamCount }}</strong> 项</span>
            <template v-if="revision > 0">
              <span>·</span>
              <span>已存 v{{ revision }}</span>
            </template>
            <template v-if="highWarnCount > 0">
              <span>·</span>
              <Tag color="error" :bordered="false" style="margin: 0; font-size: 11px">{{ highWarnCount }} 项高危</Tag>
            </template>
            <template v-if="midWarnCount > 0">
              <span>·</span>
              <Tag color="warning" :bordered="false" style="margin: 0; font-size: 11px">{{ midWarnCount }} 项在建/临期</Tag>
            </template>
          </div>
        </div>
      </div>

      <Space :size="8" wrap @click.stop>
        <Button v-if="canEdit" size="small" data-testid="open-project-assistant-btn" @click="openAssistantDrawer">
          <template #icon><Icon name="message" :size="13" /></template>
          档案助手辅助挑选
        </Button>
        <Button v-if="!embedded" size="small" type="text" @click="toggleExpand">
          {{ expanded ? '收起' : '展开配置' }}
        </Button>
      </Space>
    </div>

    <div v-if="expanded" class="pcp-body">
      <Alert v-if="loadError" type="error" show-icon :message="loadError" />
      <div v-else-if="loading" class="pcp-loading"><Spin size="small" /> <span>正在加载项目确认清单…</span></div>
      <template v-else>
        <p class="pcp-mode-hint">
          <template v-if="mode === 'pre_run'">
            若你对拟派人选、业绩或包号已有数，可直接下方筛选（<strong>¥0 秒选</strong>），或点右上角让档案助手帮你挑并一键采纳；开跑时将自动作为经办预选写入冻结清单。留空也可直接开始制作。
          </template>
          <template v-else>
            变更人员或业绩后，推荐使用<strong>「AI 精准修订并出稿」</strong>：复用现有草稿与已解析招标文件（无需整本重跑），DeepSeek 仅核看变更人员的原图证号并联动修订复杂简历表、正文叙述与 P0/P1/P2 待办（常规高峰约 ¥0.15–¥0.40，空闲时段 5 折约半价，单次上限 ¥1.33）。若仅微调基础参数或简单汇总表，也可选<strong>「快速同步（¥0）」</strong>。
          </template>
        </p>

        <Tabs v-model:activeKey="activeTab" size="small" class="pcp-tabs">
          <!-- Tab 1: Personnel -->
          <Tabs.TabPane key="personnel" :tab="`拟派人员 (${assignedPersonnelCount})`">
            <div class="pcp-toolbar">
              <Space :size="14" wrap>
                <Checkbox v-model:checked="onlyAvailableStaff">仅看可拟派</Checkbox>
                <Checkbox v-model:checked="showResignedStaff">显示已离职档案</Checkbox>
              </Space>
              <span class="subtle" style="font-size: 12px">
                共 {{ personnelPacks.filter((p) => p.activeCount > 0 && p.employmentStatus !== 'resigned').length }} 位在册人员
              </span>
            </div>

            <div class="pcp-role-list">
              <div v-for="row in roleRows" :key="row.id" class="pcp-role-item">
                <div class="pcp-role-row">
                  <div class="pcp-role-label">
                    <span v-if="row.isCore" class="pcp-role-name">{{ row.role }}</span>
                    <Input
                      v-else
                      v-model:value="row.role"
                      size="small"
                      placeholder="岗位名称"
                      :disabled="!canEdit"
                    />
                  </div>
                  <div class="pcp-role-select">
                    <Select
                      :value="row.group_key || undefined"
                      show-search
                      allow-clear
                      placeholder="从公司档案选择人员（可搜姓名/证书/专业）"
                      style="width: 100%"
                      :disabled="!canEdit"
                      :options="staffOptionsFor(row.group_key)"
                      :filter-option="filterStaffOption"
                      @change="(val) => { row.group_key = typeof val === 'string' ? val : ''; }"
                    >
                      <template #option="{ pack }">
                        <div class="pcp-staff-opt">
                          <div class="pcp-staff-opt-top">
                            <strong>{{ pack.title }}</strong>
                            <Tag :color="dispatchBadge(pack).color" :bordered="false" style="margin: 0; font-size: 11px">
                              {{ dispatchBadge(pack).text }}
                            </Tag>
                            <span v-if="pack.currentProject && pack.dispatchStatus === 'assigned'" class="pcp-opt-proj">
                              {{ pack.currentProject }}
                            </span>
                          </div>
                          <div v-if="pack.certs.length || pack.majors.length" class="pcp-staff-opt-sub">
                            {{ [...pack.certs.slice(0, 2), ...pack.majors.map((m: string) => `专业:${m}`)].join(' · ') }}
                          </div>
                        </div>
                      </template>
                    </Select>
                  </div>
                  <div class="pcp-role-note">
                    <Input
                      v-model:value="row.note"
                      placeholder="备注（选填）"
                      :maxlength="120"
                      :disabled="!canEdit"
                    />
                  </div>
                  <Button
                    v-if="!row.isCore && canEdit"
                    type="text"
                    size="small"
                    danger
                    title="移除该岗位"
                    @click="removeRoleRow(row.id)"
                  >
                    <template #icon><Icon name="x" :size="13" /></template>
                  </Button>
                </div>

                <div v-if="row.group_key && rowWarnings(row).length" class="pcp-row-warnings">
                  <Tag
                    v-for="(w, wi) in rowWarnings(row)"
                    :key="wi"
                    :color="w.severity === 'high' ? 'error' : w.severity === 'warning' ? 'warning' : 'default'"
                    :bordered="false"
                    style="margin: 0; font-size: 11.5px; white-space: normal; height: auto; padding-block: 2px"
                  >
                    {{ w.message }}
                  </Tag>
                </div>
              </div>
            </div>

            <div v-if="canEdit" class="pcp-add-role">
              <Space :size="6" wrap>
                <span class="subtle" style="font-size: 12px">添加岗位：</span>
                <Button
                  v-for="preset in EXTRA_ROLE_PRESETS"
                  :key="preset"
                  size="small"
                  @click="addRoleRow(preset)"
                >
                  + {{ preset }}
                </Button>
                <Input
                  v-model:value="customRoleInput"
                  size="small"
                  placeholder="自定义岗位名"
                  style="width: 140px"
                  @pressEnter="addRoleRow()"
                />
                <Button size="small" :disabled="!customRoleInput.trim()" @click="addRoleRow()">添加</Button>
              </Space>
            </div>
          </Tabs.TabPane>

          <!-- Tab 2: Performances -->
          <Tabs.TabPane key="performances" :tab="`选定业绩 (${selectedPerfKeys.length})`">
            <div v-if="selectedPerfKeys.length" class="pcp-selected-perfs">
              <div class="pcp-selected-head">
                <span>已选顺序（共 {{ selectedPerfKeys.length }} 项）：</span>
                <Button v-if="canEdit" type="link" size="small" danger @click="selectedPerfKeys = []">清空业绩</Button>
              </div>
              <div class="pcp-chip-list">
                <span v-for="(gk, idx) in selectedPerfKeys" :key="gk" class="pcp-perf-chip">
                  <em>{{ idx + 1 }}</em>
                  <span class="pcp-perf-chip-title" :title="performanceByKey.get(gk)?.title || gk">
                    {{ performanceByKey.get(gk)?.title || gk }}
                  </span>
                  <template v-if="canEdit">
                    <button type="button" :disabled="idx === 0" title="前移" @click="movePerformance(idx, -1)">↑</button>
                    <button type="button" :disabled="idx === selectedPerfKeys.length - 1" title="后移" @click="movePerformance(idx, 1)">↓</button>
                    <button type="button" title="移除" @click="togglePerformance(gk)">×</button>
                  </template>
                </span>
              </div>
            </div>

            <div class="pcp-toolbar">
              <Input
                v-model:value="perfQuery"
                placeholder="搜业绩名称、业主、年份、项目经理…"
                allow-clear
                style="width: 260px"
              />
              <Space :size="12" wrap>
                <Checkbox v-model:checked="perfFilterStamp">含签章</Checkbox>
                <Checkbox v-model:checked="perfFilterInvoice">含发票</Checkbox>
                <Checkbox v-model:checked="perfFilterAcceptance">含验收</Checkbox>
                <Checkbox v-model:checked="perfFilterRecent3y">仅近 3 年</Checkbox>
              </Space>
            </div>

            <div v-if="!filteredPerformancePacks.length" style="padding: 20px 0">
              <Empty :image="Empty.PRESENTED_IMAGE_SIMPLE" description="没有符合当前筛选条件的业绩套包" />
            </div>
            <div v-else class="pcp-perf-list">
              <label
                v-for="item in visiblePerformancePacks"
                :key="item.group_key"
                class="pcp-perf-row"
                :class="{ checked: selectedPerfKeySet.has(item.group_key) }"
              >
                <Checkbox
                  :checked="selectedPerfKeySet.has(item.group_key)"
                  :disabled="!canEdit"
                  @change="togglePerformance(item.group_key)"
                />
                <div class="pcp-perf-main">
                  <div class="pcp-perf-title">{{ item.title }}</div>
                  <div class="pcp-perf-meta">
                    <span v-if="item.clientName">{{ item.clientName }}</span>
                    <span v-if="item.signedYear">{{ item.signedYear }} 年</span>
                    <span v-if="item.amountWan !== null"><strong>{{ item.amountWan }}</strong> 万元</span>
                    <span v-if="item.pmName">项目经理：{{ item.pmName }}</span>
                    <span>{{ item.activeCount }} 件原件</span>
                  </div>
                </div>
                <Space :size="4" wrap class="pcp-perf-proofs">
                  <Tag :color="item.hasStamp ? 'success' : 'default'" :bordered="false" style="margin: 0; font-size: 11px">
                    {{ item.hasStamp ? '✓ 签章' : '签章待核' }}
                  </Tag>
                  <Tag :color="item.hasInvoice ? 'success' : 'default'" :bordered="false" style="margin: 0; font-size: 11px">
                    {{ item.hasInvoice ? '✓ 发票' : '发票待核' }}
                  </Tag>
                  <Tag :color="item.hasAcceptance ? 'success' : 'default'" :bordered="false" style="margin: 0; font-size: 11px">
                    {{ item.hasAcceptance ? '✓ 验收' : '验收待核' }}
                  </Tag>
                </Space>
              </label>
              <div
                v-if="remainingPerformancePacks > 0"
                style="display: flex; justify-content: center; gap: 8px; padding: 10px 0 4px"
              >
                <Button size="small" @click="visiblePerfCount += PERF_PAGE_SIZE">
                  加载更多业绩（剩余 {{ remainingPerformancePacks }} 项）
                </Button>
                <Button size="small" type="text" @click="visiblePerfCount = filteredPerformancePacks.length">
                  显示全部 {{ filteredPerformancePacks.length }} 项
                </Button>
              </div>
            </div>
          </Tabs.TabPane>

          <!-- Tab 3: Bid Params -->
          <Tabs.TabPane key="params" :tab="`投标基础参数 (${filledParamCount})`">
            <div class="pcp-toolbar">
              <span class="subtle" style="font-size: 12px">
                仅填明确已知项；涉及报价、承诺日期或签章的栏位仍保持线下核签。
              </span>
              <Button v-if="canEdit" size="small" @click="fillFromCompanyProfile">
                从公司基础档案带入联系方式
              </Button>
            </div>

            <div class="pcp-param-grid">
              <div class="pcp-field">
                <label>标段 / 包号</label>
                <Input v-model:value="bidParams.package_no" placeholder="例如：01包 / 标段一" :maxlength="120" :disabled="!canEdit" />
              </div>
              <div class="pcp-field">
                <label>标段 / 包名称</label>
                <Input v-model:value="bidParams.package_name" placeholder="选填，多标包招标时填写" :maxlength="180" :disabled="!canEdit" />
              </div>
              <div class="pcp-field">
                <label>授权代表姓名</label>
                <Input v-model:value="bidParams.authorized_rep" placeholder="未填时若已指定授权委托人将自动带入" :maxlength="80" :disabled="!canEdit" />
              </div>
              <div class="pcp-field">
                <label>联系电话</label>
                <Input v-model:value="bidParams.contact_phone" placeholder="固定电话或手机号" :maxlength="80" :disabled="!canEdit" />
              </div>
              <div class="pcp-field">
                <label>电子邮箱</label>
                <Input v-model:value="bidParams.contact_email" placeholder="接收澄清或通知的邮箱" :maxlength="120" :disabled="!canEdit" />
              </div>
              <div class="pcp-field">
                <label>邮政编码</label>
                <Input v-model:value="bidParams.postal_code" placeholder="6 位邮编" :maxlength="20" :disabled="!canEdit" />
              </div>
              <div class="pcp-field pcp-span-2">
                <label>工期 / 服务期备注</label>
                <Input v-model:value="bidParams.service_period_note" placeholder="选填，例如：按招标要求自合同签订起 180 日历天" :maxlength="180" :disabled="!canEdit" />
              </div>
              <div class="pcp-field pcp-span-2">
                <label>其他项目确认说明</label>
                <Input.TextArea
                  v-model:value="bidParams.extra_note"
                  :rows="2"
                  placeholder="选填，仅记录经办人明确决定的项目口径说明"
                  :maxlength="500"
                  :disabled="!canEdit"
                />
              </div>
            </div>
          </Tabs.TabPane>
        </Tabs>

        <Alert
          v-if="highWarnCount > 0 || midWarnCount > 0"
          :type="highWarnCount > 0 ? 'error' : 'warning'"
          show-icon
          class="pcp-warn-alert"
          :message="`档案风险提醒：${highWarnCount ? `${highWarnCount} 项高危（离职/过期/停用）` : ''}${highWarnCount && midWarnCount ? '，' : ''}${midWarnCount ? `${midWarnCount} 项在建占用或临期` : ''}${infoWarnCount ? `，另 ${infoWarnCount} 项原件标注待核` : ''}。系统仅作提示，不阻止保存或出稿。`"
        />

        <footer v-if="canEdit" class="pcp-footer">
          <span class="subtle" style="font-size: 12px">
            <template v-if="mode === 'pre_run'">
              保存后发起「开始制作新版标书」将自动携带本次预选清单。
            </template>
            <template v-else>
              均会创建不可变子版本，保留当前父版本与历史费用记录；AI 精准修订无需整本重跑（DeepSeek 计费，单次预算上限 ¥1.33）。
            </template>
          </span>
          <Space :size="8" wrap>
            <Button
              :disabled="!isDirty || saving || republishing"
              :loading="saving"
              data-testid="save-confirmation-btn"
              @click="save(false)"
            >
              {{ isDirty ? '保存清单' : '已保存' }}
            </Button>
            <template v-if="mode === 'post_run' && canApplyRepublish">
              <Tooltip title="不调用 AI，确定性原地替换汇总表、原件挂载块与空白参数槽（约 30～40 秒）">
                <Button
                  :type="preferAiRevise ? 'default' : 'primary'"
                  :disabled="isEmptySelection || saving || republishing"
                  :loading="republishing"
                  data-testid="apply-confirmation-republish-btn"
                  @click="saveAndRepublish('fast')"
                >
                  <template #icon><Icon name="refresh" :size="14" /></template>
                  快速同步（¥0）
                </Button>
              </Tooltip>
              <Tooltip
                v-if="supportsAiRevise"
                title="复用现有草稿与已解析招标文件，仅核看变更人员/业绩原图并精准修订受影响章节、复杂简历表、正文叙述与待办清单（DeepSeek 计费，高峰约 ¥0.15–¥0.40，空闲5折约半价，上限 ¥1.33）"
              >
                <Button
                  :type="preferAiRevise ? 'primary' : 'default'"
                  :disabled="isEmptySelection || saving || republishing"
                  :loading="republishing"
                  data-testid="apply-confirmation-ai-revise-btn"
                  @click="saveAndRepublish('ai_revise')"
                >
                  <template #icon><Icon name="edit" :size="14" /></template>
                  AI 精准修订并出稿（推荐）
                </Button>
              </Tooltip>
            </template>
          </Space>
        </footer>
      </template>
    </div>

    <ProjectAssistantDrawer
      v-if="assistantMounted"
      :open="assistantOpen"
      :project-name="projectName"
      :adopted-performance-keys="selectedPerfKeys"
      :adopted-personnel-roles="adoptedPersonnelRoles"
      :role-presets="rolePresets"
      @close="assistantOpen = false"
      @adopt="handleAdoptFromAssistant"
      @adopt-keys="handleAdoptBasketKeys"
    />
  </section>
</template>

<style scoped>
.pcp-card {
  overflow: hidden;
}
.pcp-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 18px;
  cursor: pointer;
  flex-wrap: wrap;
  background: #fffdf9;
  transition: background 0.14s ease;
}
.pcp-head:hover {
  background: #fcf8f2;
}
.pcp-head.is-static {
  cursor: default;
}
.pcp-head.is-static:hover {
  background: #fffdf9;
}
.pcp-head-left {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  min-width: 0;
}
.pcp-chevron {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  margin-top: 3px;
  color: #84796e;
  transition: transform 0.16s ease;
}
.pcp-chevron.open {
  transform: rotate(90deg);
  color: #c2532d;
}
.pcp-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.pcp-summary-line {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-top: 4px;
  font-size: 12.5px;
  color: #6e6358;
}
.pcp-body {
  border-top: 1px solid var(--border-hairline, #e8e0d5);
  padding: 14px 18px 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  background: #fffdf9;
}
.pcp-mode-hint {
  margin: 0;
  font-size: 12.5px;
  color: #6a5f54;
  line-height: 1.5;
}
.pcp-loading {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 28px 0;
  color: #7c7166;
  font-size: 13px;
}
.pcp-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}
.pcp-role-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.pcp-role-item {
  padding: 10px 12px;
  border-radius: 9px;
  border: 1px solid #ebe3d8;
  background: #fcfaf6;
}
.pcp-role-row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.pcp-role-label {
  width: 175px;
  flex-shrink: 0;
}
.pcp-role-name {
  font-size: 13px;
  font-weight: 600;
  color: #2b251f;
}
.pcp-role-select {
  flex: 1;
  min-width: 240px;
}
.pcp-role-note {
  width: 180px;
  flex-shrink: 0;
}
.pcp-staff-opt {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 2px 0;
}
.pcp-staff-opt-top {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.pcp-opt-proj {
  font-size: 11px;
  color: #9e6518;
}
.pcp-staff-opt-sub {
  font-size: 11.5px;
  color: #7a7066;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.pcp-row-warnings {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
  padding-left: 185px;
}
.pcp-add-role {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px dashed #e6ddd1;
}
.pcp-selected-perfs {
  padding: 10px 12px;
  margin-bottom: 10px;
  border-radius: 9px;
  background: #fdf6f1;
  border: 1px solid #ecd1c4;
}
.pcp-selected-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
  font-weight: 500;
  color: #6b4333;
  margin-bottom: 6px;
}
.pcp-chip-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.pcp-perf-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 8px;
  border-radius: 6px;
  background: #fffdf9;
  border: 1px solid #e4c6b7;
  font-size: 12px;
  max-width: 100%;
}
.pcp-perf-chip em {
  font-style: normal;
  font-weight: 600;
  color: #c2532d;
}
.pcp-perf-chip-title {
  max-width: 240px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.pcp-perf-chip button {
  border: 0;
  background: transparent;
  padding: 0 2px;
  cursor: pointer;
  color: #7c7166;
  font-size: 12px;
}
.pcp-perf-chip button:hover:not(:disabled) {
  color: #c2532d;
}
.pcp-perf-chip button:disabled {
  opacity: 0.3;
  cursor: default;
}
.pcp-perf-list {
  max-height: 300px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.pcp-perf-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 9px 11px;
  border-radius: 8px;
  border: 1px solid #ebe3d8;
  background: #fcfaf6;
  cursor: pointer;
  transition: border-color 0.14s ease, background 0.14s ease;
}
.pcp-perf-row:hover {
  border-color: #d6c5b3;
}
.pcp-perf-row.checked {
  border-color: #d89b82;
  background: #fdf6f1;
}
.pcp-perf-main {
  flex: 1;
  min-width: 0;
}
.pcp-perf-title {
  font-size: 13px;
  font-weight: 500;
  color: #241e19;
  line-height: 1.35;
}
.pcp-perf-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 3px;
  font-size: 12px;
  color: #75695d;
}
.pcp-perf-proofs {
  flex-shrink: 0;
}
.pcp-param-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}
.pcp-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.pcp-field label {
  font-size: 12.5px;
  font-weight: 500;
  color: #4f463e;
}
.pcp-span-2 {
  grid-column: span 2;
}
.pcp-warn-alert {
  font-size: 12.5px;
}
.pcp-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding-top: 10px;
  border-top: 1px solid #ebe3d8;
}
@media (max-width: 780px) {
  .pcp-row-warnings {
    padding-left: 0;
  }
  .pcp-role-label,
  .pcp-role-note {
    width: 100%;
  }
  .pcp-param-grid {
    grid-template-columns: 1fr;
  }
  .pcp-span-2 {
    grid-column: span 1;
  }
}
</style>
