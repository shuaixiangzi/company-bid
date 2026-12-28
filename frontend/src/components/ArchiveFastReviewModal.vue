<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue';
import { Checkbox, DatePicker, Select, SelectOption } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type {
  ArchiveEntityPageItem,
  ArchiveEntitySummary,
  AvailablePersonnelChoice,
  ContractPersonnelRoleCategory,
  ContractPersonnelRoleInput,
  MaterialCategory,
  MaterialStatus,
  PersonnelBindingStatus,
  PersonnelEvidenceSource,
  StructuredFactValue,
} from '@/api/types';
import Icon from '@/components/Icon.vue';
import { useToast } from '@/stores/toast';
import {
  categoryLabel,
  extractArchiveReviewReason,
  resolveArchiveFourStatus,
  stripAutoReviewRemarks,
} from '@/utils/format';

export interface FastReviewQueueItem {
  entity_id: string;
  category: MaterialCategory;
  title: string;
  status: MaterialStatus;
  verification_status: string;
  contract_code?: string | null;
  client_name?: string | null;
  sign_year?: number | null;
  amount_wan?: number | null;
  structured_facts?: Record<string, StructuredFactValue>;
  review_reason?: string;
}

const props = defineProps<{
  open: boolean;
  queue: FastReviewQueueItem[];
  initialIndex?: number;
}>();

const emit = defineEmits<{
  close: [];
  updated: [entity: ArchiveEntitySummary | null];
}>();

const toast = useToast();

const currentIndex = ref(0);
const verifiedInSession = reactive<Record<string, boolean>>({});
const loadingPages = ref(false);
const pageError = ref('');
const allPages = ref<ArchiveEntityPageItem[]>([]);
const selectedDocId = ref('');
const activePageNo = ref(1);
const zoomExpanded = ref(false);
const imgLoading = ref(false);
const saving = ref(false);
const saveError = ref('');

interface FastReviewRoleRow {
  localKey: string;
  person_entity_id: string;
  person_name: string;
  role_category: ContractPersonnelRoleCategory;
  role_name: string;
  binding_status: PersonnelBindingStatus;
  evidence_source: PersonnelEvidenceSource;
  source_pages: number[];
  source_quote: string | null;
  candidate_people: AvailablePersonnelChoice[];
}

const frRoles = ref<FastReviewRoleRow[]>([]);
const frAvailablePeople = ref<AvailablePersonnelChoice[]>([]);
const frRolesDirty = ref(false);
let frRoleSeq = 0;

function formatFrPerson(p: AvailablePersonnelChoice): string {
  const meta = [p.highest_title, p.cp_level, p.employment_status === 'resigned' ? '已离职' : '在职'].filter(Boolean);
  return meta.length ? `${p.person_name}（${meta.join('·')}）` : p.person_name;
}

async function loadRolesForActive() {
  const item = activeItem.value;
  frRoles.value = [];
  frRolesDirty.value = false;
  if (!item || item.category !== 'performance_contract') return;
  try {
    const resp = await api.getArchiveEntityPersonnelRoles(item.entity_id);
    if (activeItem.value?.entity_id !== item.entity_id) return;
    frAvailablePeople.value = resp.available_people || [];
    frRoles.value = (resp.roles || []).map((r) => ({
      localKey: `fr-r-${++frRoleSeq}`,
      person_entity_id: r.person_entity_id || '',
      person_name: r.person_name || '',
      role_category: r.role_category || 'project_manager',
      role_name: r.role_name || '项目经理',
      binding_status: r.binding_status || 'unlinked',
      evidence_source: r.evidence_source || 'document_attested',
      source_pages: r.source_pages || [],
      source_quote: r.source_quote || null,
      candidate_people: r.candidate_people || [],
    }));
  } catch {
    // Graceful skip if backend doesn't have roles yet
  }
}

function bindFrRolePerson(row: FastReviewRoleRow, personEntityId: string) {
  frRolesDirty.value = true;
  row.person_entity_id = personEntityId;
  const hit = frAvailablePeople.value.find((p) => p.entity_id === personEntityId);
  if (hit) {
    row.person_name = hit.person_name;
    row.binding_status = 'confirmed';
    row.candidate_people = [];
    if (row.role_category === 'project_manager') {
      form.project_manager_name = hit.person_name;
    }
  } else if (row.binding_status === 'confirmed') {
    row.binding_status = 'unlinked';
  }
}

function ignoreFrRole(row: FastReviewRoleRow) {
  frRolesDirty.value = true;
  row.person_entity_id = '';
  row.binding_status = 'external_ignored';
  row.candidate_people = [];
}

function addFrManualRole() {
  frRolesDirty.value = true;
  frRoles.value.push({
    localKey: `fr-r-${++frRoleSeq}`,
    person_entity_id: '',
    person_name: '',
    role_category: 'project_manager',
    role_name: '项目经理',
    binding_status: 'unlinked',
    evidence_source: 'manual_claimed',
    source_pages: [],
    source_quote: null,
    candidate_people: [],
  });
}

function removeFrRole(idx: number) {
  frRolesDirty.value = true;
  frRoles.value.splice(idx, 1);
}

const AUX_ROLE_SET = new Set(['目录页', '技术规范/附件', '通用/专用条款', '空白/无字页']);

const form = reactive({
  title: '',
  contract_code: '',
  client_name: '',
  client_contact_name: '',
  client_contact_phone: '',
  contract_amount_wan: '',
  signed_year: '',
  project_manager_name: '',
  service_start_date: '',
  service_end_date: '',
  service_scope: '',
  project_overview: '',
  has_contract_stamp: false,
  has_invoice: false,
  has_acceptance: false,
  has_award_notice: false,
  remarks: '',
});

const activeItem = computed<FastReviewQueueItem | null>(() => {
  if (!props.open || !props.queue.length) return null;
  const idx = Math.max(0, Math.min(currentIndex.value, props.queue.length - 1));
  return props.queue[idx] || null;
});

const verifiedCount = computed(() =>
  props.queue.filter((item) => verifiedInSession[item.entity_id] || item.verification_status === 'human_verified').length,
);

const activeReviewReason = computed(() => {
  const item = activeItem.value;
  if (!item) return '';
  if (verifiedInSession[item.entity_id]) return '';
  return (
    item.review_reason ||
    extractArchiveReviewReason(item.structured_facts, item.verification_status, item.category, {
      client_name: item.client_name,
      amount_wan: item.amount_wan,
      sign_year: item.sign_year,
    })
  );
});

const activeStatusBadge = computed(() => {
  const item = activeItem.value;
  if (!item) return { key: 'unrecognized', label: '未识别', tone: 'muted' };
  if (verifiedInSession[item.entity_id]) {
    return { key: 'human_verified', label: '已核定', tone: 'success' };
  }
  return resolveArchiveFourStatus(item.verification_status, activeReviewReason.value);
});

const flaggedPageNumbers = computed<number[]>(() => {
  const txt = `${activeReviewReason.value} ${String(activeItem.value?.structured_facts?.remarks || '')}`;
  const found: number[] = [];
  const re = /第\s*(\d+)\s*页/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(txt)) !== null) {
    const n = Number(m[1]);
    if (Number.isInteger(n) && n >= 1 && !found.includes(n)) found.push(n);
  }
  return found;
});

interface DocOption {
  document_id: string;
  filename: string;
  file_format: string;
  page_count: number;
}

const docOptions = computed<DocOption[]>(() => {
  const map = new Map<string, DocOption>();
  for (const p of allPages.value) {
    if (!map.has(p.document_id)) {
      map.set(p.document_id, {
        document_id: p.document_id,
        filename: p.original_filename,
        file_format: p.file_format,
        page_count: p.document_page_count || 1,
      });
    }
  }
  return Array.from(map.values()).sort(
    (a, b) => b.page_count - a.page_count || a.filename.localeCompare(b.filename, 'zh-CN'),
  );
});

const activeDocPages = computed(() =>
  allPages.value
    .filter((p) => p.document_id === selectedDocId.value)
    .sort((a, b) => a.page_no - b.page_no),
);

const coreJumpChips = computed(() => {
  const chips: Array<{ document_id: string; page_no: number; label: string; isProblem: boolean }> = [];
  const seen = new Set<string>();
  const problemSet = new Set(flaggedPageNumbers.value);

  // 1. Problem pages first (in main doc or any doc that has that page_no)
  const mainDocId = docOptions.value[0]?.document_id || '';
  for (const pno of flaggedPageNumbers.value) {
    const hit =
      allPages.value.find((p) => p.document_id === mainDocId && p.page_no === pno) ||
      allPages.value.find((p) => p.page_no === pno);
    if (hit) {
      const k = `${hit.document_id}:${hit.page_no}`;
      if (!seen.has(k)) {
        seen.add(k);
        chips.push({
          document_id: hit.document_id,
          page_no: hit.page_no,
          label: `p${hit.page_no} 问题页`,
          isProblem: true,
        });
      }
    }
  }

  // 2. Core tagged pages across all files in this contract package
  const priorityOrder = ['合同金额', '合同封面', '合同首页', '合同签章页', '合同范围', '发票', '验收报告', '中标通知书', '结算书'];
  const corePages = allPages.value
    .filter((p) => p.page_role && !AUX_ROLE_SET.has(p.page_role.trim()))
    .sort((a, b) => {
      const ia = priorityOrder.indexOf(a.page_role);
      const ib = priorityOrder.indexOf(b.page_role);
      const pa = ia === -1 ? 99 : ia;
      const pb = ib === -1 ? 99 : ib;
      if (pa !== pb) return pa - pb;
      return a.page_no - b.page_no;
    });

  for (const p of corePages) {
    if (chips.length >= 10) break;
    const k = `${p.document_id}:${p.page_no}`;
    if (seen.has(k)) continue;
    seen.add(k);
    chips.push({
      document_id: p.document_id,
      page_no: p.page_no,
      label: `p${p.page_no} ${p.page_role}`,
      isProblem: problemSet.has(p.page_no) && p.document_id === mainDocId,
    });
  }
  return chips;
});

const previewUrl = computed(() => {
  const item = activeItem.value;
  if (!item || !selectedDocId.value) return '';
  return api.entityDocumentPagePreviewUrl(item.entity_id, selectedDocId.value, activePageNo.value, zoomExpanded.value ? 1800 : 1200);
});

const activePageObj = computed(() =>
  activeDocPages.value.find((p) => p.page_no === activePageNo.value) || null,
);

const missingFieldSet = computed(() => {
  const s = new Set<string>();
  if (activeItem.value?.category === 'performance_contract') {
    if (!form.client_name.trim()) s.add('client_name');
    if (!form.contract_amount_wan.trim()) s.add('contract_amount_wan');
    if (!form.signed_year.trim()) s.add('signed_year');
  }
  return s;
});

function populateForm(item: FastReviewQueueItem | null) {
  saveError.value = '';
  if (!item) return;
  const f = item.structured_facts || {};
  form.title = item.title || '';
  form.contract_code = String(f.contract_code ?? item.contract_code ?? '');
  form.client_name = String(f.client_name ?? item.client_name ?? '');
  form.client_contact_name = String(f.client_contact_name ?? '');
  form.client_contact_phone = String(f.client_contact_phone ?? '');
  const rawAmt = f.contract_amount_wan ?? item.amount_wan;
  form.contract_amount_wan = rawAmt !== null && rawAmt !== undefined && rawAmt !== '' ? String(rawAmt) : '';
  const rawYr = f.signed_year ?? item.sign_year;
  form.signed_year = rawYr !== null && rawYr !== undefined && rawYr !== '' ? String(rawYr) : '';
  form.project_manager_name = String(f.project_manager_name ?? '');
  form.service_start_date = String(f.service_start_date ?? '');
  form.service_end_date = String(f.service_end_date ?? '');
  form.service_scope = String(f.service_scope ?? '');
  form.project_overview = String(f.project_overview ?? '');
  form.has_contract_stamp = f.has_contract_stamp === true;
  form.has_invoice = f.has_invoice === true;
  form.has_acceptance = f.has_acceptance === true;
  form.has_award_notice = f.has_award_notice === true;
  form.remarks = stripAutoReviewRemarks(f.remarks);
}

async function loadPagesForActive() {
  const item = activeItem.value;
  if (!item) return;
  loadingPages.value = true;
  pageError.value = '';
  allPages.value = [];
  selectedDocId.value = '';
  activePageNo.value = 1;
  zoomExpanded.value = false;
  try {
    const resp = await api.getArchiveEntityPages(item.entity_id, { page: 1, page_size: 200 });
    allPages.value = resp.items;
    const docs = docOptions.value;
    if (!docs.length) return;

    // Auto-jump priority: 1) flagged problem page, 2) 合同金额/合同封面/合同首页 core page, 3) main doc p1
    const firstChip = coreJumpChips.value[0];
    if (firstChip) {
      selectedDocId.value = firstChip.document_id;
      activePageNo.value = firstChip.page_no;
    } else {
      selectedDocId.value = docs[0].document_id;
      activePageNo.value = 1;
    }
    imgLoading.value = true;
  } catch (err) {
    pageError.value = err instanceof ApiError ? err.message : '加载原件页面失败。';
  } finally {
    loadingPages.value = false;
  }
}

watch(
  () => [props.open, props.initialIndex, props.queue.length] as const,
  ([isOpen, initIdx]) => {
    if (!isOpen) return;
    for (const k of Object.keys(verifiedInSession)) delete verifiedInSession[k];
    currentIndex.value = Math.max(0, Math.min(initIdx || 0, Math.max(0, props.queue.length - 1)));
    populateForm(activeItem.value);
    void loadPagesForActive();
    void loadRolesForActive();
  },
  { immediate: true },
);

watch(
  () => activeItem.value?.entity_id,
  (newId, oldId) => {
    if (!props.open || !newId || newId === oldId) return;
    populateForm(activeItem.value);
    void loadPagesForActive();
    void loadRolesForActive();
  },
);

watch(previewUrl, () => {
  if (previewUrl.value) imgLoading.value = true;
});

function jumpToChip(docId: string, pageNo: number) {
  selectedDocId.value = docId;
  activePageNo.value = pageNo;
}

function stepDocPage(delta: number) {
  const pages = activeDocPages.value;
  if (!pages.length) return;
  const idx = pages.findIndex((p) => p.page_no === activePageNo.value);
  const nextIdx = Math.max(0, Math.min(pages.length - 1, (idx === -1 ? 0 : idx) + delta));
  activePageNo.value = pages[nextIdx].page_no;
}

function goQueue(delta: number) {
  if (!props.queue.length || saving.value) return;
  const next = currentIndex.value + delta;
  if (next >= 0 && next < props.queue.length) {
    currentIndex.value = next;
  }
}

async function saveCurrent(verifyAndNext: boolean) {
  const item = activeItem.value;
  if (!item || saving.value) return;

  const title = form.title.trim();
  if (!title) {
    saveError.value = '项目 / 合同名称不能为空。';
    return;
  }

  let amtVal: number | null = null;
  const amtRaw = form.contract_amount_wan.trim();
  if (amtRaw) {
    const num = Number(amtRaw);
    if (!Number.isFinite(num) || num < 0) {
      saveError.value = '合同金额（万元）必须为非负数字。';
      return;
    }
    amtVal = num;
  }

  const yrRaw = form.signed_year.trim();
  if (yrRaw && !/^(?:19|20)\d{2}$/.test(yrRaw)) {
    saveError.value = '签订年份请填 4 位年份，例如 2026。';
    return;
  }

  const factPayload: Record<string, StructuredFactValue | null> = {
    contract_code: form.contract_code.trim() || null,
    client_name: form.client_name.trim() || null,
    client_contact_name: form.client_contact_name.trim() || null,
    client_contact_phone: form.client_contact_phone.trim() || null,
    contract_amount_wan: amtVal,
    signed_year: yrRaw || null,
    project_manager_name: form.project_manager_name.trim() || null,
    service_start_date: form.service_start_date.trim() || null,
    service_end_date: form.service_end_date.trim() || null,
    service_scope: form.service_scope.trim() || null,
    project_overview: form.project_overview.trim() || null,
    has_contract_stamp: form.has_contract_stamp,
    has_invoice: form.has_invoice,
    has_acceptance: form.has_acceptance,
    has_award_notice: form.has_award_notice,
    remarks: form.remarks.trim() ? stripAutoReviewRemarks(form.remarks) || form.remarks.trim() : null,
  };

  saving.value = true;
  saveError.value = '';
  try {
    const res = await api.updateArchiveEntityCard(item.entity_id, {
      title,
      verification_status: verifyAndNext ? 'human_verified' : (item.verification_status as 'scanned_raw' | 'auto_indexed' | 'ai_extracted' | 'human_verified' | 'pending_review'),
      ...(verifyAndNext ? { review_note: '快速核对弹窗对照原件确认核定' } : {}),
      structured_facts: factPayload,
    });
    if (frRolesDirty.value && item.category === 'performance_contract') {
      const payloadRoles: ContractPersonnelRoleInput[] = frRoles.value
        .filter((r) => r.person_name.trim() || r.person_entity_id)
        .map((r) => ({
          person_entity_id: r.person_entity_id || null,
          person_name: r.person_name.trim(),
          role_category: r.role_category,
          role_name: r.role_name.trim() || '项目经理',
          binding_status: r.binding_status,
          evidence_source: r.evidence_source,
          source_pages: r.source_pages,
          source_quote: r.source_quote,
        }));
      await api.replaceArchiveEntityPersonnelRoles(item.entity_id, payloadRoles);
      frRolesDirty.value = false;
    }
    emit('updated', res.entity);

    if (verifyAndNext) {
      verifiedInSession[item.entity_id] = true;
      // Advance to next unverified item in queue
      let nextIdx = -1;
      for (let i = currentIndex.value + 1; i < props.queue.length; i += 1) {
        if (!verifiedInSession[props.queue[i].entity_id]) {
          nextIdx = i;
          break;
        }
      }
      if (nextIdx === -1) {
        for (let i = 0; i < currentIndex.value; i += 1) {
          if (!verifiedInSession[props.queue[i].entity_id]) {
            nextIdx = i;
            break;
          }
        }
      }
      if (nextIdx !== -1) {
        toast.success('已核定锁定', `${item.contract_code || title.slice(0, 16)} 已锁定，自动切到下一份`);
        currentIndex.value = nextIdx;
      } else {
        toast.success('本批全部核定完成', `已核定锁定 ${verifiedCount.value} 份合同档案`);
        emit('close');
      }
    } else {
      toast.success('已保存修改', '如需防覆盖请点击「确认无误 · 核定并看下一份」');
    }
  } catch (err) {
    saveError.value = err instanceof ApiError ? err.message : '保存核定失败，请稍后重试。';
  } finally {
    saving.value = false;
  }
}

function handleKeydown(ev: KeyboardEvent) {
  if (!props.open) return;
  if (ev.key === 'Escape' && !saving.value) {
    emit('close');
  } else if ((ev.ctrlKey || ev.metaKey) && ev.key === 'Enter' && !saving.value) {
    ev.preventDefault();
    void saveCurrent(true);
  } else if (ev.altKey && ev.key === 'ArrowLeft') {
    ev.preventDefault();
    stepDocPage(-1);
  } else if (ev.altKey && ev.key === 'ArrowRight') {
    ev.preventDefault();
    stepDocPage(1);
  }
}

onMounted(() => window.addEventListener('keydown', handleKeydown));
onBeforeUnmount(() => window.removeEventListener('keydown', handleKeydown));
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open && activeItem"
      class="modal-backdrop fast-review-backdrop"
      @click.self="!saving && emit('close')"
    >
      <section
        class="modal-panel fast-review-panel"
        role="dialog"
        aria-modal="true"
        aria-label="左图右表快速核对"
        data-testid="fast-review-modal"
      >
        <header class="fast-review-header">
          <div style="display: flex; align-items: center; gap: 10px; min-width: 0; flex: 1">
            <span class="fast-review-counter">
              第 {{ currentIndex + 1 }} / {{ queue.length }} 份
            </span>
            <h3 class="card-title" style="white-space: nowrap; overflow: hidden; text-overflow: ellipsis">
              {{ activeItem.title }}
            </h3>
            <span class="badge" :class="`badge-${activeStatusBadge.tone}`" style="flex-shrink: 0">
              {{ activeStatusBadge.label }}
            </span>
            <span v-if="verifiedCount > 0" class="badge badge-success" style="flex-shrink: 0">
              本轮已核定 {{ verifiedCount }} 份
            </span>
          </div>
          <button type="button" class="btn btn-ghost btn-sm" :disabled="saving" @click="emit('close')">
            <Icon name="x" :size="16" />
          </button>
        </header>

        <div v-if="activeReviewReason" class="fast-review-alert">
          <Icon name="alert" :size="15" />
          <span><strong>需重点核对：</strong>{{ activeReviewReason }}</span>
        </div>

        <div class="fast-review-body">
          <!-- Left Pane: Original Page Preview -->
          <div class="fast-review-left">
            <div class="fast-review-docbar">
              <Select
                v-if="docOptions.length > 1"
                v-model:value="selectedDocId"
                size="small"
                class="fast-review-docselect"
                style="width: 280px"
                aria-label="切换套包内文件"
                @change="activePageNo = activeDocPages[0]?.page_no || 1"
              >
                <SelectOption v-for="d in docOptions" :key="d.document_id" :value="d.document_id">
                  {{ d.filename }}（{{ d.page_count }} 页）
                </SelectOption>
              </Select>
              <div v-else-if="docOptions.length === 1" class="subtle" style="font-size: 12px; font-weight: 500; truncate: ellipsis">
                {{ docOptions[0].filename }}（共 {{ docOptions[0].page_count }} 页）
              </div>

              <div style="display: flex; align-items: center; gap: 6px; margin-left: auto">
                <button
                  type="button"
                  class="btn btn-secondary btn-sm"
                  :disabled="!activeDocPages.length || activePageNo <= (activeDocPages[0]?.page_no || 1)"
                  title="上一页 (Alt+←)"
                  @click="stepDocPage(-1)"
                >
                  <Icon name="chevron-left" :size="13" />
                </button>
                <span style="font-size: 12px; font-variant-numeric: tabular-nums; min-width: 58px; text-align: center">
                  第 {{ activePageNo }} / {{ activeDocPages.length || 1 }} 页
                </span>
                <button
                  type="button"
                  class="btn btn-secondary btn-sm"
                  :disabled="!activeDocPages.length || activePageNo >= (activeDocPages[activeDocPages.length - 1]?.page_no || 1)"
                  title="下一页 (Alt+→)"
                  @click="stepDocPage(1)"
                >
                  <Icon name="chevron-right" :size="13" />
                </button>
                <button
                  type="button"
                  class="btn btn-ghost btn-sm"
                  @click="zoomExpanded = !zoomExpanded"
                >
                  {{ zoomExpanded ? '适应窗口' : '放大看细节' }}
                </button>
              </div>
            </div>

            <!-- Core / Problem page quick jump chips -->
            <div v-if="coreJumpChips.length" class="fast-review-chips">
              <button
                v-for="chip in coreJumpChips"
                :key="`${chip.document_id}:${chip.page_no}`"
                type="button"
                class="fast-review-chip"
                :class="{
                  active: chip.document_id === selectedDocId && chip.page_no === activePageNo,
                  problem: chip.isProblem,
                }"
                @click="jumpToChip(chip.document_id, chip.page_no)"
              >
                {{ chip.label }}
              </button>
            </div>

            <!-- Image Canvas -->
            <div class="fast-review-canvas">
              <div v-if="loadingPages" class="fast-review-empty">
                <span class="spinner" />
                <span>正在加载原件页面…</span>
              </div>
              <div v-else-if="pageError" class="fast-review-empty" style="color: var(--danger)">
                {{ pageError }}
              </div>
              <div v-else-if="!previewUrl" class="fast-review-empty">
                该档案暂无可预览的原件页面。
              </div>
              <div v-else class="fast-review-img-wrap" :class="{ zoomed: zoomExpanded }">
                <div v-if="imgLoading" class="fast-review-img-spinner">
                  <span class="spinner" />
                </div>
                <img
                  :src="previewUrl"
                  :alt="`${activeItem.title} 第 ${activePageNo} 页`"
                  class="fast-review-img"
                  @load="imgLoading = false"
                  @error="imgLoading = false"
                />
                <div v-if="activePageObj?.page_role" class="fast-review-role-pill">
                  {{ activePageObj.page_role }}
                </div>
              </div>
            </div>
          </div>

          <!-- Right Pane: Compact High-Speed Card Editor -->
          <div class="fast-review-right">
            <div v-if="saveError" class="banner banner-danger" role="alert" style="margin-bottom: 10px">
              <Icon name="alert" :size="15" />
              <span>{{ saveError }}</span>
            </div>

            <div class="stack-sm">
              <div class="field">
                <label class="field-label" for="fr-title">项目 / 合同名称 *</label>
                <input id="fr-title" v-model="form.title" class="input" maxlength="200" />
              </div>

              <div class="grid-2">
                <div class="field">
                  <label class="field-label" for="fr-code">合同编号</label>
                  <input id="fr-code" v-model="form.contract_code" class="input" maxlength="80" placeholder="例如 HT-26-03" />
                </div>
                <div class="field">
                  <label class="field-label" for="fr-year">
                    签订年份
                    <span v-if="missingFieldSet.has('signed_year')" class="fr-missing-tag">缺</span>
                  </label>
                  <input
                    id="fr-year"
                    v-model="form.signed_year"
                    class="input"
                    :class="{ 'input-warn': missingFieldSet.has('signed_year') }"
                    maxlength="4"
                    placeholder="例如 2026"
                  />
                </div>
              </div>

              <div class="field">
                <label class="field-label" for="fr-client">
                  业主 / 采购单位
                  <span v-if="missingFieldSet.has('client_name')" class="fr-missing-tag">缺</span>
                </label>
                <input
                  id="fr-client"
                  v-model="form.client_name"
                  class="input"
                  :class="{ 'input-warn': missingFieldSet.has('client_name') }"
                  maxlength="190"
                  placeholder="对照左侧合同封面或签章页填写"
                />
              </div>

              <div class="grid-2">
                <div class="field">
                  <label class="field-label" for="fr-amount">
                    合同金额（万元）
                    <span v-if="missingFieldSet.has('contract_amount_wan')" class="fr-missing-tag">缺</span>
                  </label>
                  <input
                    id="fr-amount"
                    v-model="form.contract_amount_wan"
                    class="input"
                    :class="{ 'input-warn': missingFieldSet.has('contract_amount_wan') }"
                    type="number"
                    step="any"
                    min="0"
                    placeholder="含税总价，单位万元"
                  />
                </div>
                <div class="field">
                  <label class="field-label" for="fr-pm">项目经理 / 负责人</label>
                  <input id="fr-pm" v-model="form.project_manager_name" class="input" maxlength="60" placeholder="合同未写可留空" />
                </div>
              </div>

              <!-- Compact Inline Personnel Role Binding / Disambiguation -->
              <div
                v-if="activeItem.category === 'performance_contract' && (frRoles.length || frAvailablePeople.length)"
                style="padding: 8px 10px; border: 1px solid var(--border-hairline); border-radius: 6px; background: var(--bg-subtle)"
              >
                <div style="display: flex; align-items: center; justify-content: space-between; gap: 6px; margin-bottom: 4px">
                  <span style="font-size: 12px; font-weight: 600">
                    人员角色绑定
                    <span
                      v-if="frRoles.some((r) => r.binding_status === 'ambiguous' || r.binding_status === 'unlinked')"
                      class="badge badge-warning"
                      style="margin-left: 4px; font-size: 10.5px"
                    >
                      待确认
                    </span>
                  </span>
                  <button type="button" class="btn btn-ghost btn-sm" style="font-size: 11.5px; padding: 1px 6px" @click="addFrManualRole">
                    + 认领人员
                  </button>
                </div>
                <div v-if="!frRoles.length" class="subtle" style="font-size: 11.5px">
                  原件未登记实施人员（物资合同可留空；如需挂到具体员工可点「+ 认领人员」）。
                </div>
                <div v-else class="stack-xs">
                  <div v-for="(r, rIdx) in frRoles" :key="r.localKey" style="display: grid; gap: 4px; font-size: 12px">
                    <div style="display: flex; align-items: center; gap: 4px; flex-wrap: wrap">
                      <Select
                        :value="r.person_entity_id"
                        size="small"
                        style="flex: 1.3; min-width: 130px"
                        @update:value="(v) => bindFrRolePerson(r, String(v ?? ''))"
                      >
                        <SelectOption value="">{{ r.person_name ? `未绑定（${r.person_name}）` : '选择员工…' }}</SelectOption>
                        <SelectOption v-for="p in frAvailablePeople" :key="p.entity_id" :value="p.entity_id">
                          {{ formatFrPerson(p) }}
                        </SelectOption>
                      </Select>
                      <Select
                        v-model:value="r.role_category"
                        size="small"
                        style="width: 106px"
                        @change="frRolesDirty = true"
                      >
                        <SelectOption value="project_manager">项目负责人</SelectOption>
                        <SelectOption value="technical_lead">技术负责人</SelectOption>
                        <SelectOption value="specialist">专项岗位</SelectOption>
                        <SelectOption value="participant">项目参与人</SelectOption>
                      </Select>
                      <span class="badge" :class="r.evidence_source === 'document_attested' ? 'badge-info' : 'badge-muted'" style="font-size: 10.5px">
                        {{ r.evidence_source === 'document_attested' ? '原件' : '认领' }}
                      </span>
                      <button
                        v-if="r.binding_status === 'ambiguous' || r.binding_status === 'unlinked'"
                        type="button"
                        class="btn btn-ghost btn-sm"
                        style="font-size: 11px; padding: 1px 5px"
                        @click="ignoreFrRole(r)"
                      >
                        忽略
                      </button>
                      <button
                        type="button"
                        class="btn btn-ghost btn-sm"
                        style="font-size: 11px; padding: 1px 5px; color: var(--danger, #c62828)"
                        @click="removeFrRole(rIdx)"
                      >
                        ×
                      </button>
                    </div>
                    <div
                      v-if="r.binding_status === 'ambiguous' && r.candidate_people.length"
                      style="display: flex; gap: 4px; flex-wrap: wrap; align-items: center; font-size: 11px"
                    >
                      <span style="color: var(--warning-text, #92400e)">重名点选：</span>
                      <button
                        v-for="c in r.candidate_people"
                        :key="c.entity_id"
                        type="button"
                        class="btn btn-secondary btn-sm"
                        style="font-size: 11px; padding: 1px 6px"
                        @click="bindFrRolePerson(r, c.entity_id)"
                      >
                        {{ formatFrPerson(c) }}
                      </button>
                    </div>
                  </div>
                </div>
              </div>

              <div class="grid-2">
                <div class="field">
                  <label class="field-label" for="fr-start">服务 / 工期开始</label>
                  <DatePicker
                    id="fr-start"
                    :value="form.service_start_date || undefined"
                    value-format="YYYY-MM-DD"
                    placeholder="选择开始日期"
                    style="width: 100%"
                    @update:value="(v) => (form.service_start_date = typeof v === 'string' ? v : '')"
                  />
                </div>
                <div class="field">
                  <label class="field-label" for="fr-end">服务 / 工期结束</label>
                  <DatePicker
                    id="fr-end"
                    :value="form.service_end_date || undefined"
                    value-format="YYYY-MM-DD"
                    placeholder="选择结束日期"
                    style="width: 100%"
                    @update:value="(v) => (form.service_end_date = typeof v === 'string' ? v : '')"
                  />
                </div>
              </div>

              <div class="grid-2">
                <div class="field">
                  <label class="field-label" for="fr-contact-name">发包人联系人（选填）</label>
                  <input
                    id="fr-contact-name"
                    v-model="form.client_contact_name"
                    class="input"
                    maxlength="60"
                    placeholder="甲方经办人/负责人姓名"
                  />
                </div>
                <div class="field">
                  <label class="field-label" for="fr-contact-phone">发包人联系电话（选填）</label>
                  <input
                    id="fr-contact-phone"
                    v-model="form.client_contact_phone"
                    class="input"
                    maxlength="40"
                    placeholder="简历表发包人栏自动带出"
                  />
                </div>
              </div>

              <div class="field">
                <label class="field-label" for="fr-scope">专业 / 工程范围</label>
                <input
                  id="fr-scope"
                  v-model="form.service_scope"
                  class="input"
                  maxlength="200"
                  placeholder="例如：阴极保护材料采购、交流排流器施工"
                />
              </div>

              <div class="field">
                <label class="field-label" for="fr-overview">工程概况说明（选填）</label>
                <input
                  id="fr-overview"
                  v-model="form.project_overview"
                  class="input"
                  maxlength="200"
                  placeholder="简明概括规模与内容，供人员简历表自动引用"
                />
              </div>

              <div class="field">
                <label class="field-label">证明材料齐备度（按实际已归档文件勾选）</label>
                <div class="fast-review-checks">
                  <Checkbox v-model:checked="form.has_contract_stamp">含合同签章</Checkbox>
                  <Checkbox v-model:checked="form.has_invoice">含发票</Checkbox>
                  <Checkbox v-model:checked="form.has_acceptance">含验收报告</Checkbox>
                  <Checkbox v-model:checked="form.has_award_notice">含中标通知书</Checkbox>
                </div>
              </div>

              <div class="field">
                <label class="field-label" for="fr-remarks">人工备注（选填，核定后自动清除系统提示）</label>
                <input
                  id="fr-remarks"
                  v-model="form.remarks"
                  class="input"
                  maxlength="180"
                  placeholder="例如：框架协议无固定总价，以实际订单结算为准"
                />
              </div>
            </div>

            <div class="subtle" style="font-size: 11px; margin-top: 12px; display: flex; justify-content: space-between; gap: 8px">
              <span>类型：{{ categoryLabel(activeItem.category) }}</span>
              <span>快捷键：Ctrl+Enter 核定下一份 · Alt+←/→ 翻页</span>
            </div>
          </div>
        </div>

        <footer class="fast-review-footer">
          <div style="display: flex; align-items: center; gap: 8px">
            <button
              type="button"
              class="btn btn-secondary btn-sm"
              :disabled="saving || currentIndex <= 0"
              @click="goQueue(-1)"
            >
              ← 上一份
            </button>
            <button
              type="button"
              class="btn btn-secondary btn-sm"
              :disabled="saving || currentIndex >= queue.length - 1"
              @click="goQueue(1)"
            >
              跳过看下一份 →
            </button>
          </div>

          <div style="display: flex; align-items: center; gap: 8px">
            <button type="button" class="btn btn-secondary" :disabled="saving" @click="saveCurrent(false)">
              仅保存修改
            </button>
            <button
              type="button"
              class="btn btn-primary"
              :disabled="saving"
              data-testid="fast-review-verify-next-btn"
              @click="saveCurrent(true)"
            >
              <span v-if="saving" class="spinner" />
              <Icon v-else name="check" :size="15" />
              <span>{{ currentIndex >= queue.length - 1 ? '确认无误 · 核定锁定并完成' : '确认无误 · 核定并看下一份 →' }}</span>
            </button>
          </div>
        </footer>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.fast-review-backdrop {
  z-index: 1110;
  padding: 18px;
}

.fast-review-panel {
  width: min(1320px, 96vw);
  height: min(860px, 92vh);
  max-width: none;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  padding: 0;
}

.fast-review-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 18px;
  border-bottom: 1px solid var(--border-hairline);
  background: var(--bg-surface);
  flex-shrink: 0;
}

.fast-review-counter {
  font-size: 12px;
  font-weight: 700;
  color: var(--brand-ink);
  background: var(--brand-soft);
  padding: 3px 10px;
  border-radius: 999px;
  flex-shrink: 0;
  font-variant-numeric: tabular-nums;
}

.fast-review-alert {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 18px;
  background: #fffbeb;
  border-bottom: 1px solid #fde68a;
  color: #92400e;
  font-size: 13px;
  flex-shrink: 0;
}

.fast-review-body {
  display: grid;
  grid-template-columns: minmax(0, 1.25fr) minmax(360px, 0.95fr);
  flex: 1;
  min-height: 0;
  overflow: hidden;
}

.fast-review-left {
  display: flex;
  flex-direction: column;
  min-height: 0;
  background: #f5f2ec;
  border-right: 1px solid var(--border-hairline);
}

.fast-review-docbar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border-hairline);
  flex-shrink: 0;
}

.fast-review-docselect {
  max-width: 280px;
  height: 30px;
  font-size: 12px;
  padding: 0 8px;
}

.fast-review-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  padding: 8px 12px;
  background: #faf8f4;
  border-bottom: 1px solid var(--border-hairline);
  flex-shrink: 0;
}

.fast-review-chip {
  font-size: 12px;
  padding: 3px 9px;
  border-radius: 999px;
  border: 1px solid var(--border-strong);
  background: var(--bg-surface);
  color: var(--ink-secondary);
  cursor: pointer;
  transition: all 0.14s ease;
}

.fast-review-chip:hover {
  border-color: var(--brand);
  color: var(--brand-ink);
}

.fast-review-chip.problem {
  border-color: #f59e0b;
  background: #fffbeb;
  color: #b45309;
  font-weight: 600;
}

.fast-review-chip.active {
  background: var(--brand);
  border-color: var(--brand);
  color: #fff;
  font-weight: 600;
}

.fast-review-canvas {
  flex: 1;
  min-height: 0;
  overflow: auto;
  display: flex;
  align-items: flex-start;
  justify-content: center;
  padding: 14px;
}

.fast-review-empty {
  margin: auto;
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: var(--ink-muted);
}

.fast-review-img-wrap {
  position: relative;
  width: 100%;
  display: flex;
  justify-content: center;
}

.fast-review-img-wrap.zoomed .fast-review-img {
  max-width: none;
  width: 145%;
}

.fast-review-img {
  max-width: 100%;
  height: auto;
  border-radius: 6px;
  box-shadow: 0 6px 22px rgba(24, 24, 27, 0.12);
  background: #fff;
}

.fast-review-img-spinner {
  position: absolute;
  top: 24px;
  left: 50%;
  transform: translateX(-50%);
  background: rgba(255, 255, 255, 0.9);
  padding: 6px 12px;
  border-radius: 999px;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.1);
}

.fast-review-role-pill {
  position: absolute;
  top: 10px;
  right: 10px;
  font-size: 11px;
  font-weight: 600;
  padding: 3px 9px;
  border-radius: 999px;
  background: rgba(24, 24, 27, 0.72);
  color: #fff;
}

.fast-review-right {
  padding: 16px 20px;
  overflow-y: auto;
  background: var(--bg-surface);
}

.fast-review-checks {
  display: flex;
  flex-wrap: wrap;
  gap: 10px 18px;
  padding: 8px 10px;
  border: 1px solid var(--border-hairline);
  border-radius: 8px;
  background: var(--bg-subtle);
}

.fr-missing-tag {
  display: inline-block;
  margin-left: 5px;
  padding: 0 5px;
  font-size: 11px;
  border-radius: 4px;
  background: #fef3c7;
  color: #b45309;
  font-weight: 600;
}

.input-warn {
  border-color: #f59e0b !important;
  background: #fffdf5;
}

.fast-review-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 18px;
  border-top: 1px solid var(--border-hairline);
  background: var(--bg-surface);
  flex-shrink: 0;
}

@media (max-width: 960px) {
  .fast-review-body {
    grid-template-columns: 1fr;
    grid-template-rows: 46% 54%;
  }
  .fast-review-left {
    border-right: none;
    border-bottom: 1px solid var(--border-hairline);
  }
}
</style>
