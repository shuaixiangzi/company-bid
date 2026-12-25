<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { Checkbox, DatePicker } from 'ant-design-vue';
import { api, ApiError, downloadAuthenticatedFile } from '@/api/client';
import type {
  AuditHarvestBatchItem,
  AuditHarvestBatchPreviewResponse,
  AuditHarvestPreviewResponse,
  AuditHandoffPreview,
  FinalBidAuditCheckItem,
  FinalBidAuditFinding,
  StandaloneAuditCapabilities,
  StandaloneAuditCaseDetail,
  StandaloneAuditCaseSummary,
  StandaloneAuditProgress,
  StandaloneAuditVersionDetail,
  TenderUnpackDetail,
} from '@/api/types';
import Icon from '@/components/Icon.vue';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import {
  useStandaloneAuditTasks,
  type StandaloneAuditTask,
} from '@/stores/standaloneAuditTasks';
import { formatBytes, formatTime } from '@/utils/format';

const route = useRoute();
const router = useRouter();
const toast = useToast();
const { user } = useAuth();
const {
  tasks,
  clockTick,
  lastCompletedEvent,
  syncActiveTasks,
  startCreateAudit,
  startRevisionAudit,
  dismissTask,
  formatTaskElapsed,
} = useStandaloneAuditTasks();

// Capabilities & case list
const caps = ref<StandaloneAuditCapabilities | null>(null);
const loadingList = ref(true);
const cases = ref<StandaloneAuditCaseSummary[]>([]);
const caseSearch = ref('');
const statusFilter = ref<'all' | 'fail' | 'warning' | 'pass'>('all');

// Active mode: 'new' (list view), 'task' (in-progress audit detail), or 'detail' (completed report view)
const mode = ref<'new' | 'task' | 'detail'>('new');
const loadingDetail = ref(false);
const activeCase = ref<StandaloneAuditCaseDetail | null>(null);
const activeTab = ref<'checks' | 'proofs' | 'tender'>('checks');
const activeProgressId = ref('');
const loadingTaskDetail = ref(false);
const fetchedTaskDetail = ref<StandaloneAuditTask | null>(null);
let openTaskSeq = 0;
let transitioningProgressId = '';

// Filters inside Report Tabs
const selectedCheckId = ref<string>('all');
const severityFilter = ref<'all' | 'blocker' | 'warning' | 'info'>('all');
const showPassedChecks = ref(false);
const showScopeNotes = ref(false);
const showInfoFindings = ref(false);
const expandedEvidence = ref<Record<string, boolean>>({});

// New case upload form
const bidInputRef = ref<HTMLInputElement | null>(null);
const tenderInputRef = ref<HTMLInputElement | null>(null);
const bidFile = ref<File | null>(null);
const tenderFiles = ref<File[]>([]);
const bidDragOver = ref(false);
const tenderDragOver = ref(false);
const formTitle = ref('');
const formCompanyHint = ref('');
const formCeilingWan = ref('');
const formBidDeadline = ref('');
const formNotes = ref('');
const showAdvanced = ref(false);
const showCreateModal = ref(false);
const submitting = ref(false);

// Optional handoff from Tender Rapid Unpack (?fromUnpack=<id>)
type LinkedUnpackField = 'title' | 'ceilingWan' | 'bidDeadline';
const linkedUnpack = ref<TenderUnpackDetail | null>(null);
const linkedUnpackAuto = ref<Record<LinkedUnpackField, string | null>>({
  title: null,
  ceilingWan: null,
  bidDeadline: null,
});
const linkedUnpackManual = ref<Record<LinkedUnpackField, boolean>>({
  title: false,
  ceilingWan: false,
  bidDeadline: false,
});
let linkedUnpackReqSeq = 0;
let openCaseSeq = 0;

// Optional handoff from AI Write Bid project run or Delivery Tools output
// (?fromProject=<id>&fromRun=<id> or ?fromDeliveryRecord=<id>&fromDeliveryOutput=<id>)
const linkedHandoff = ref<AuditHandoffPreview | null>(null);
const linkedHandoffLoading = ref(false);
let linkedHandoffReqSeq = 0;
let linkedHandoffAutoTitle: string | null = null;

// Audit-to-Library reverse harvest modal ("审标即建库")
const showHarvestModal = ref(false);
const harvestLoading = ref(false);
const harvestSubmitting = ref(false);
const harvestPreview = ref<AuditHarvestPreviewResponse | null>(null);
const harvestSelected = ref<Record<string, boolean>>({});
const harvestCommitErrors = ref<Array<{ harvest_id: string; title: string; error: string }>>([]);

// Batch harvest selection on the case list
const MAX_BATCH_HARVEST_CASES = 20;
const selectedCaseIds = ref<Record<string, boolean>>({});

function isCaseBatchDisabled(item: StandaloneAuditCaseSummary): boolean {
  return !item.latest_audit || item.harvest_status === 'full' || item.harvest_status === 'empty';
}

function caseBatchDisabledTitle(item: StandaloneAuditCaseSummary): string {
  if (item.harvest_status === 'full') {
    return item.harvested_via_same_source
      ? '同源文件标书已沉淀入公司库，无需重复勾选；如需补录其他项请进入报告详情操作'
      : '本标书推荐原件均已沉淀入公司库；如需补录其他项请进入报告详情操作';
  }
  if (item.harvest_status === 'empty') {
    return '本次审标未检出可沉淀的证明原件';
  }
  return '该记录暂无可沉淀的审标结果';
}

function caseFullHarvestTitle(item: StandaloneAuditCaseSummary): string {
  if (item.harvested_via_same_source) {
    return '同源文件标书已沉淀入公司库；如需补录其他项请进入报告详情操作';
  }
  return '本标书推荐原件均已沉淀入公司库；如需补录其他项请进入报告详情操作';
}

const selectableFilteredCases = computed(() => filteredCases.value.filter((c) => !isCaseBatchDisabled(c)));
const selectableAllCaseIds = computed(() => {
  const ids = new Set<string>();
  for (const c of cases.value) {
    if (!isCaseBatchDisabled(c)) ids.add(c.case_id);
  }
  return ids;
});
const selectedCaseCount = computed(() => {
  let count = 0;
  for (const [caseId, checked] of Object.entries(selectedCaseIds.value)) {
    if (checked && selectableAllCaseIds.value.has(caseId)) count += 1;
  }
  return count;
});
const allSelectableSelected = computed(() => {
  const list = selectableFilteredCases.value;
  if (!list.length) return false;
  const selectedInList = list.filter((c) => Boolean(selectedCaseIds.value[c.case_id])).length;
  return selectedInList >= Math.min(list.length, MAX_BATCH_HARVEST_CASES);
});
const someSelectableSelected = computed(() => {
  return selectableFilteredCases.value.some((c) => Boolean(selectedCaseIds.value[c.case_id]));
});

function toggleCaseSelection(caseId: string, checked: boolean) {
  if (!checked) {
    const next = { ...selectedCaseIds.value };
    delete next[caseId];
    selectedCaseIds.value = next;
    return;
  }
  if (selectedCaseIds.value[caseId]) return;
  if (selectedCaseCount.value >= MAX_BATCH_HARVEST_CASES) {
    toast.warning(
      `单次最多批量沉淀 ${MAX_BATCH_HARVEST_CASES} 份标书`,
      `当前已选 ${selectedCaseCount.value} 份，请先取消部分勾选后再选择新记录`,
    );
    return;
  }
  selectedCaseIds.value = { ...selectedCaseIds.value, [caseId]: true };
}

function toggleSelectAllCases(checked: boolean) {
  const list = selectableFilteredCases.value;
  const next = { ...selectedCaseIds.value };
  for (const c of list) delete next[c.case_id];
  if (!checked) {
    selectedCaseIds.value = next;
    return;
  }
  let selectedElsewhere = 0;
  for (const [caseId, value] of Object.entries(next)) {
    if (value && selectableAllCaseIds.value.has(caseId)) selectedElsewhere += 1;
  }
  const slots = Math.max(0, MAX_BATCH_HARVEST_CASES - selectedElsewhere);
  if (slots === 0) {
    selectedCaseIds.value = next;
    toast.info(
      `单次最多批量沉淀 ${MAX_BATCH_HARVEST_CASES} 份标书`,
      `当前已选 ${selectedElsewhere} 份，已达到单次上限，请先取消部分勾选后再选择`,
    );
    return;
  }
  const targets = list.slice(0, slots);
  for (const c of targets) next[c.case_id] = true;
  selectedCaseIds.value = next;
  if (list.length > targets.length) {
    const excluded = list.slice(targets.length);
    const names = excluded
      .slice(0, 3)
      .map((c) => c.title || c.case_id)
      .join('、');
    const more = excluded.length > 3 ? ' 等' : '';
    toast.info(
      `单次最多批量沉淀 ${MAX_BATCH_HARVEST_CASES} 份标书`,
      `当前筛选共 ${list.length} 份可沉淀记录，已勾选 ${targets.length} 份，未勾选 ${excluded.length} 份（如 ${names}${more}）`,
    );
  }
}

function clearSelectedCases() {
  selectedCaseIds.value = {};
}

// Batch harvest preview & sequential commit modal
const showBatchHarvestModal = ref(false);
const batchHarvestLoading = ref(false);
const batchHarvestSubmitting = ref(false);
const batchHarvestPreview = ref<AuditHarvestBatchPreviewResponse | null>(null);
const batchHarvestSelected = ref<Record<string, boolean>>({});
const batchHarvestFilter = ref<'all' | 'new'>('all');
const batchHarvestErrors = ref<
  Array<{ case_id: string; audit_id: string; case_title: string; harvest_id?: string; title: string; error: string }>
>([]);
const batchHarvestProgress = ref<{
  current: number;
  total: number;
  caseTitle: string;
  completed: number;
} | null>(null);

const batchHarvestProgressPercent = computed(() => {
  const p = batchHarvestProgress.value;
  if (!p || p.total <= 0) return 0;
  return Math.max(0, Math.min(100, Math.round((p.completed / p.total) * 100)));
});

const batchHarvestVisibleSkipped = computed(() => (batchHarvestPreview.value?.skipped_items || []).slice(0, 10));

function batchItemSelectable(item: AuditHarvestBatchItem): boolean {
  return !item.already_in_library && !Boolean(item.duplicate_in_batch);
}

function batchItemDefaultRecommended(item: AuditHarvestBatchItem): boolean {
  return (
    item.recommended &&
    !item.already_in_library &&
    !item.duplicate_in_batch &&
    !item.same_logical_in_library &&
    !item.same_logical_in_batch
  );
}

function batchLogicalLabel(item: AuditHarvestBatchItem): string {
  if (item.same_logical_in_library) return '库内已有同名';
  if (item.same_logical_in_batch) return '与较新标书同类重复';
  return '';
}

const batchHarvestNewableCount = computed(
  () => (batchHarvestPreview.value?.items || []).filter((it) => batchItemSelectable(it)).length,
);

const batchHarvestSelectedCount = computed(() => Object.values(batchHarvestSelected.value).filter(Boolean).length);

const batchHarvestVisibleItems = computed(() => {
  const items = batchHarvestPreview.value?.items || [];
  if (batchHarvestFilter.value === 'new') return items.filter((it) => batchItemSelectable(it));
  return items;
});

const batchHarvestCaseGroups = computed(() => {
  const prev = batchHarvestPreview.value;
  if (!prev) return [] as Array<{
    case_id: string;
    audit_id: string;
    case_title: string;
    source_filename: string;
    recommended_count: number;
    items: AuditHarvestBatchItem[];
    error: string;
  }>;
  const visible = batchHarvestVisibleItems.value;
  return prev.cases.map((c) => {
    const caseErr = (prev.case_errors || []).find(
      (e) => e.case_id === c.case_id && e.audit_id === c.audit_id,
    );
    return {
      case_id: c.case_id,
      audit_id: c.audit_id,
      case_title: c.case_title || '未命名标书',
      source_filename: c.source_filename || '',
      recommended_count: c.recommended_count || 0,
      items: visible.filter((it) => it.case_id === c.case_id && it.audit_id === c.audit_id),
      error: c.error || caseErr?.error || '',
    };
  });
});

function selectRecommendedBatchItems() {
  const prev = batchHarvestPreview.value;
  if (!prev) return;
  const sel: Record<string, boolean> = {};
  for (const it of prev.items) {
    if (batchItemDefaultRecommended(it)) sel[it.batch_item_id] = true;
  }
  batchHarvestSelected.value = sel;
}

function clearBatchSelection() {
  batchHarvestSelected.value = {};
}

function closeBatchHarvestModal() {
  if (!batchHarvestSubmitting.value) showBatchHarvestModal.value = false;
}

async function openBatchHarvestModal() {
  if (batchHarvestLoading.value || batchHarvestSubmitting.value) return;
  const picked = cases.value.filter(
    (c) => selectedCaseIds.value[c.case_id] && !isCaseBatchDisabled(c) && c.latest_audit,
  );
  if (!picked.length) {
    toast.warning('请先勾选至少 1 份可批量沉淀的审标记录');
    return;
  }
  if (picked.length > MAX_BATCH_HARVEST_CASES) {
    toast.warning(
      `单次最多批量沉淀 ${MAX_BATCH_HARVEST_CASES} 份标书`,
      `当前已勾选 ${picked.length} 份，请先取消超出上限的 ${picked.length - MAX_BATCH_HARVEST_CASES} 份后再提交`,
    );
    return;
  }
  const targets = picked.map((c) => ({
    case_id: c.case_id,
    audit_id: c.latest_audit!.audit_id,
  }));
  showBatchHarvestModal.value = true;
  batchHarvestLoading.value = true;
  batchHarvestPreview.value = null;
  batchHarvestSelected.value = {};
  batchHarvestErrors.value = [];
  batchHarvestFilter.value = 'all';
  batchHarvestProgress.value = null;
  try {
    const prev = await api.getAuditHarvestBatchPreview(targets);
    batchHarvestPreview.value = prev;
    const sel: Record<string, boolean> = {};
    for (const it of prev.items) {
      if (batchItemDefaultRecommended(it)) sel[it.batch_item_id] = true;
    }
    batchHarvestSelected.value = sel;
  } catch (err) {
    toast.error('解析批量可沉淀原件失败', err instanceof ApiError ? err.message : '请稍后重试');
    showBatchHarvestModal.value = false;
  } finally {
    batchHarvestLoading.value = false;
  }
}

async function submitBatchHarvest() {
  const prev = batchHarvestPreview.value;
  if (!prev || batchHarvestSubmitting.value) return;
  const selectedItems = prev.items.filter((it) => batchHarvestSelected.value[it.batch_item_id]);
  if (!selectedItems.length) {
    toast.warning('请至少勾选 1 项待沉淀资料');
    return;
  }

  type BatchGroup = {
    case_id: string;
    audit_id: string;
    case_title: string;
    items: AuditHarvestBatchItem[];
  };
  const groupMap = new Map<string, BatchGroup>();
  for (const it of selectedItems) {
    const key = `${it.case_id}::${it.audit_id}`;
    let group = groupMap.get(key);
    if (!group) {
      const matchedCase = prev.cases.find((c) => c.case_id === it.case_id && c.audit_id === it.audit_id);
      group = {
        case_id: it.case_id,
        audit_id: it.audit_id,
        case_title: it.case_title || matchedCase?.case_title || '未命名标书',
        items: [],
      };
      groupMap.set(key, group);
    }
    group.items.push(it);
  }
  const orderKeys = prev.cases.map((c) => `${c.case_id}::${c.audit_id}`);
  const groups = Array.from(groupMap.entries())
    .sort(([a], [b]) => {
      const ia = orderKeys.indexOf(a);
      const ib = orderKeys.indexOf(b);
      return (ia < 0 ? Number.MAX_SAFE_INTEGER : ia) - (ib < 0 ? Number.MAX_SAFE_INTEGER : ib);
    })
    .map(([, group]) => group);

  batchHarvestSubmitting.value = true;
  batchHarvestErrors.value = [];
  batchHarvestProgress.value = {
    current: 0,
    total: groups.length,
    caseTitle: groups[0]?.case_title || '',
    completed: 0,
  };
  const completedCaseIds = new Set<string>();
  let totalCreated = 0;
  let totalDedup = 0;

  try {
    for (let i = 0; i < groups.length; i += 1) {
      const group = groups[i];
      batchHarvestProgress.value = {
        current: i + 1,
        total: groups.length,
        caseTitle: group.case_title,
        completed: i,
      };
      try {
        const res = await api.commitAuditHarvest(
          group.case_id,
          group.audit_id,
          group.items.map((it) => it.harvest_id),
        );
        totalCreated += res.created_count || 0;
        totalDedup += res.dedup_skipped_count || 0;
        const doneIds = new Set<string>([
          ...(res.created || []).map((c) => c.harvest_id),
          ...(res.dedup_skipped || []).map((d) => d.harvest_id),
        ]);
        for (const it of prev.items) {
          if (it.case_id === group.case_id && it.audit_id === group.audit_id && doneIds.has(it.harvest_id)) {
            it.already_in_library = true;
            batchHarvestSelected.value[it.batch_item_id] = false;
          }
        }
        if ((res.errors || []).length) {
          for (const e of res.errors) {
            batchHarvestErrors.value.push({
              case_id: group.case_id,
              audit_id: group.audit_id,
              case_title: group.case_title,
              harvest_id: e.harvest_id,
              title: e.title || '未命名资料',
              error: e.error || '写入失败',
            });
          }
        } else if ((res.error_count || 0) > 0) {
          batchHarvestErrors.value.push({
            case_id: group.case_id,
            audit_id: group.audit_id,
            case_title: group.case_title,
            title: '部分资料',
            error: `有 ${res.error_count} 项未能写入公司档案库`,
          });
        }
        if ((res.error_count || 0) === 0) completedCaseIds.add(group.case_id);
      } catch (err) {
        batchHarvestErrors.value.push({
          case_id: group.case_id,
          audit_id: group.audit_id,
          case_title: group.case_title,
          title: '整份标书处理中断',
          error: err instanceof ApiError ? err.message : '请稍后重试',
        });
      }
      batchHarvestProgress.value = {
        current: i + 1,
        total: groups.length,
        caseTitle: group.case_title,
        completed: i + 1,
      };
    }

    if (completedCaseIds.size) {
      const nextSelected = { ...selectedCaseIds.value };
      for (const caseId of completedCaseIds) delete nextSelected[caseId];
      selectedCaseIds.value = nextSelected;
    }
    void loadCases();

    const totalErrors = batchHarvestErrors.value.length;
    if (totalErrors > 0) {
      toast.error(
        '批量沉淀存在失败项',
        totalCreated > 0
          ? `成功写入 ${totalCreated} 项，仍有 ${totalErrors} 项失败，请查看弹窗内原因`
          : `共 ${totalErrors} 项未能写入公司档案库，请查看弹窗内原因`,
      );
    } else if (totalCreated > 0) {
      toast.success(
        `已批量沉淀 ${totalCreated} 项至公司档案库（待核对）`,
        totalDedup > 0
          ? `另自动跳过 ${totalDedup} 项已有重复原件；请到「公司档案」核对无误后一键启用`
          : '请到「公司档案」核对无误后一键启用',
      );
      showBatchHarvestModal.value = false;
    } else {
      toast.info(
        '所选原件均已在公司档案库中',
        totalDedup > 0 ? `已自动跳过 ${totalDedup} 项重复原件` : '本次未新增资料',
      );
      showBatchHarvestModal.value = false;
    }
  } finally {
    batchHarvestSubmitting.value = false;
    batchHarvestProgress.value = null;
  }
}

function harvestStatusLabel(item: { audit_status: string; audit_status_label?: string }): string {
  if (item.audit_status_label) return item.audit_status_label;
  const map: Record<string, string> = {
    pass: '核验通过',
    preliminary_pass: '初筛符合（待核）',
    expired: '已过期',
    fail: '核验未通过',
    likely_unqualified: '可能不符合',
  };
  return map[item.audit_status] || '待人工复核';
}

function harvestStatusBadgeClass(item: { audit_status: string }): string {
  const st = item.audit_status;
  if (st === 'pass' || st === 'preliminary_pass') return 'badge-success';
  if (st === 'expired' || st === 'fail' || st === 'likely_unqualified') return 'badge-danger';
  return 'badge-warning';
}

function closeHarvestModal() {
  if (!harvestSubmitting.value) showHarvestModal.value = false;
}

function harvestFormatInfo(item: { format: string; page_count?: number; pages?: number[] }): string {
  const fmt = (item.format || '').toLowerCase();
  if (fmt === 'pdf') {
    const pages = item.pages || [];
    const count = item.page_count || pages.length || 1;
    let txt = `PDF · ${count} 页`;
    if (pages.length) {
      txt += pages.length === 1 ? `（第 ${pages[0]} 页）` : `（第 ${pages[0]}-${pages[pages.length - 1]} 页）`;
    }
    return txt;
  }
  return `${(item.format || '').toUpperCase()} 图片`;
}

const harvestVisibleSkipped = computed(() => (harvestPreview.value?.skipped_items || []).slice(0, 10));

// Revision modal
const showRevisionModal = ref(false);
const revBidFile = ref<File | null>(null);
const revTenderFiles = ref<File[]>([]);
const revRunWps = ref(true);
const revRunProofOcr = ref(true);
const revCeilingWan = ref('');
const revBidDeadline = ref('');
const revNotes = ref('');
const revSubmitting = ref(false);

// Persistent live audit progress/task cards live in the shared store so they
// survive route switches and browser refreshes.
const taskLlmModuleLabels: Array<[string, string]> = [
  ['qual_and_credit', '证照与信誉'],
  ['personnel', '人员与社保'],
  ['performance', '业绩与合同'],
  ['pricing_audit', '匿名报价与清单'],
  ['body_commercial', '商务与表证'],
  ['body_technical', '技术方案与评分'],
  ['body_semantics', '正文内容与条款'],
  ['final_coordinator', '终审统筹'],
];

function taskLlmModules(task: StandaloneAuditProgress) {
  const mods = task.llm_modules || {};
  const details = task.llm_module_details || {};
  const hasSplitBody = 'body_commercial' in mods || 'body_technical' in mods;
  return taskLlmModuleLabels
    .filter(([key]) => {
      if (key === 'pricing_audit') return key in mods;
      if (key === 'final_coordinator') return key in mods;
      if (key === 'body_commercial' || key === 'body_technical') return hasSplitBody;
      if (key === 'body_semantics') return !hasSplitBody;
      return true;
    })
    .map(([key, name]) => ({
      key,
      name,
      status: mods[key] || 'pending',
      detail: details[key] || '',
    }));
}

function llmChipBadge(mod: { status: string; detail?: string }): string {
  if (mod.status === 'running' && mod.detail) {
    const m = mod.detail.match(/第(\d+)轮查证/);
    if (m) return `第${m[1]}轮查证`;
  }
  return progressStepBadge(mod.status);
}

function formatTaskCard(task: StandaloneAuditTask) {
  return {
    task,
    isRunning: task.status === 'running',
    isCompleted: task.status === 'completed',
    isFailed: task.status === 'failed',
    isUploading: task.phase === 'uploading',
    modeLabel: task.mode === 'revision' ? '修订复审' : '新建审标',
    displayTitle: (task.title || '').trim() || task.bid_filename || '成品标书审核',
    elapsedLabel: formatTaskElapsed(task),
    llmModules: taskLlmModules(task),
    isFresh: lastCompletedEvent.value?.progressId === task.progress_id,
  };
}

const visibleTaskCards = computed(() => {
  // Explicit dependency on the shared clock so elapsed values tick every second.
  void clockTick.value;
  return tasks.value.map(formatTaskCard);
});

const currentTaskCard = computed(() => {
  void clockTick.value;
  const pid = activeProgressId.value;
  if (!pid) return null;
  const live = visibleTaskCards.value.find((card) => card.task.progress_id === pid);
  if (live) return live;
  if (fetchedTaskDetail.value && fetchedTaskDetail.value.progress_id === pid) {
    return formatTaskCard(fetchedTaskDetail.value);
  }
  return null;
});

function progressStepBadge(status: string): string {
  if (status === 'done') return '已完成';
  if (status === 'running') return '进行中';
  if (status === 'warning') return '已降级';
  if (status === 'skipped') return '已跳过';
  if (status === 'failed') return '异常';
  return '待开始';
}

const activeAudit = computed<StandaloneAuditVersionDetail | null>(() => activeCase.value?.active_audit ?? null);

function isStaleCompletedTaskBanner(card: { task: StandaloneAuditTask }): boolean {
  const audit = activeAudit.value;
  const versionNo = card.task.version_no;
  return Boolean(versionNo && audit && versionNo <= audit.version_no);
}

const detailTaskCards = computed(() => {
  const list = visibleTaskCards.value.filter((card) => card.isRunning);
  const currentCaseId = activeCase.value?.case.case_id;
  const currentAuditId = activeAudit.value?.audit_id;
  if (currentCaseId) {
    for (const card of visibleTaskCards.value) {
      if (
        card.isCompleted &&
        card.task.case_id === currentCaseId &&
        card.task.audit_id &&
        card.task.audit_id !== currentAuditId &&
        !isStaleCompletedTaskBanner(card)
      ) {
        list.push(card);
      }
    }
  }
  return list;
});
const activeCaseRevisionRunning = computed(() => {
  const currentCaseId = activeCase.value?.case.case_id;
  if (!currentCaseId) return false;
  return visibleTaskCards.value.some(
    (card) => card.isRunning && card.task.mode === 'revision' && card.task.case_id === currentCaseId,
  );
});
const activeProof = computed(() => activeAudit.value?.proof_audit ?? null);
const activeReport = computed(() => activeAudit.value?.report ?? null);
const activeCriteria = computed(() => activeCase.value?.case.tender_criteria ?? null);
const proofMatchMode = computed(() => activeCriteria.value?.performance_requirements?.proof_match_mode);
const criteriaExtractionAlert = computed(() => {
  const ext = activeCriteria.value?.llm_extraction;
  const status = String(ext?.status || '').trim().toLowerCase();
  if (!status || ['completed', 'offline', 'skipped'].includes(status)) return null;
  const detail = String(ext?.error || ext?.error_code || '').trim();
  return {
    status,
    message: `招标条件智能提取异常，已回退基础规则提取，请人工对照招标原件核对全部条件${detail ? `（${detail}）` : ''}`,
  };
});
const proofDetailTotalCount = computed(() => {
  const proof = activeProof.value;
  const perfCount = proof?.performance?.items?.length ?? activeAudit.value?.perf_total ?? 0;
  return (
    perfCount +
    (proof?.qualifications?.length ?? 0) +
    (proof?.credit_screenshots?.length ?? 0) +
    (proof?.personnel?.length ?? 0)
  );
});

const isDeepseekOcr = computed(() => caps.value?.active_ocr_engine === 'deepseek');
const isDashscopeOcr = computed(() => caps.value?.active_ocr_engine === 'dashscope');
const isOcrReady = computed(() => Boolean(caps.value?.ocr_ready ?? caps.value?.intranet_ocr_ok));
const ocrEnginePillLabel = computed(() => {
  if (isDeepseekOcr.value) return isOcrReady.value ? '智能看图就绪' : '智能看图未配置';
  if (isDashscopeOcr.value) return isOcrReady.value ? '扫描图识别就绪' : '扫描图识别未配置';
  return isOcrReady.value ? '内网识图就绪' : '内网识图未连接';
});
const ocrBannerNote = computed(() => {
  const ocr = activeProof.value?.ocr;
  if (!ocr) return '缺条件：未获取扫描证明识别结果，扫描件未自动核实，需人工对照原件。';
  const st = String(ocr.status || '').toLowerCase();
  const failed = Number(ocr.failed_count || 0);
  const locs = (ocr.failed_locations || []).join('、');
  if (ocr.unreachable || st === 'offline' || st === 'unreachable' || String(ocr.engine || '').toLowerCase() === 'offline') {
    return `离线/不可达：${ocr.message || '识图服务未连接'}${failed ? `，${failed} 张识别失败${locs ? `（${locs}）` : ''}` : ''}；扫描证明未自动核验，需人工对照原件。`;
  }
  if (ocr.enabled === false || st === 'skipped' || st === 'disabled') {
    return `已跳过：${ocr.message || (ocr.enabled === false ? '本次未启用扫描证明识别' : '本次已跳过扫描证明识别')}；需人工对照原件。`;
  }
  if (st === 'failed' || st === 'error' || failed > 0) {
    return `失败：${ocr.message || '扫描证明识别失败'}${failed ? `，${failed} 张识别失败${locs ? `（${locs}）` : ''}` : ''}；未识别部分需人工对照原件。`;
  }
  if (st === 'not_configured' || ocr.endpoint_configured === false) {
    return `缺条件：${ocr.message || '识图服务未配置'}；扫描证明未自动核验，需人工对照原件。`;
  }
  if (!['completed', 'done', 'ok', 'success'].includes(st)) {
    return `未完成：${ocr.message || '扫描证明识别未完成'}；需人工对照原件。`;
  }
  return '';
});

const isCaseOwner = computed(() => {
  if (!activeCase.value || !user.value) return false;
  return activeCase.value.case.owner_user_id === user.value.user_id;
});

const caseStatusCounts = computed(() => {
  const counts = { fail: 0, warning: 0, pass: 0 };
  for (const c of cases.value) {
    const st = c.latest_audit?.overall_status;
    if (st === 'fail') counts.fail += 1;
    else if (st === 'warning') counts.warning += 1;
    else if (st === 'pass') counts.pass += 1;
  }
  return counts;
});

const filteredCases = computed(() => {
  const q = caseSearch.value.trim().toLowerCase();
  return cases.value.filter((c) => {
    if (statusFilter.value !== 'all' && c.latest_audit?.overall_status !== statusFilter.value) {
      return false;
    }
    if (!q) return true;
    return (
      c.title.toLowerCase().includes(q) ||
      (c.tender_filename || '').toLowerCase().includes(q) ||
      (c.tender_code || '').toLowerCase().includes(q) ||
      (c.latest_audit?.original_filename || '').toLowerCase().includes(q)
    );
  });
});

const sortedChecks = computed<FinalBidAuditCheckItem[]>(() => {
  const list = activeReport.value?.checks ?? [];
  const rank = { fail: 0, warning: 1, pass: 2 } as const;
  return [...list].sort((a, b) => (rank[a.status] ?? 9) - (rank[b.status] ?? 9));
});

const issueChecks = computed<FinalBidAuditCheckItem[]>(() =>
  sortedChecks.value.filter((c) => c.blocker_count > 0 || c.warning_count > 0 || c.info_count > 0),
);

const unverifiedCheckIds = computed<Set<string>>(() => {
  const ids = new Set<string>();
  const detail = activeAudit.value;
  const rep = activeReport.value;
  if (!detail || !rep) return ids;
  const pricing = rep.pricing;
  if (!pricing || pricing.canonical_total_wan == null || pricing.ceiling_wan == null || pricing.within_ceiling == null) {
    ids.add('pricing_and_arithmetic');
  }
  const isPdfSource = detail.source_format === 'pdf' || Boolean(detail.original_filename.toLowerCase().endsWith('.pdf'));
  if (isPdfSource) {
    const pm = rep.pdf_metrics;
    if (!pm || pm.is_mostly_scanned || (pm.scanned_pages ?? 0) > 0) {
      ids.add('wps_and_layout');
    }
  } else if (detail.wps_status !== 'refreshed') {
    ids.add('wps_and_layout');
  }
  const ocr = activeProof.value?.ocr;
  let proofUnverified = !ocr;
  if (ocr) {
    const st = String(ocr.status || '').toLowerCase();
    const engine = String(ocr.engine || '').toLowerCase();
    const failedCount = Number(ocr.failed_count || 0);
    const doneSt = ['completed', 'done', 'ok', 'success'].includes(st);
    proofUnverified =
      Boolean(ocr.unreachable) ||
      st === 'offline' ||
      st === 'unreachable' ||
      engine === 'offline' ||
      ocr.enabled === false ||
      st === 'skipped' ||
      st === 'disabled' ||
      st === 'failed' ||
      st === 'error' ||
      failedCount > 0 ||
      st === 'not_configured' ||
      ocr.endpoint_configured === false ||
      !doneSt ||
      (ocr.candidates_total ?? 0) === 0;
  }
  if (proofUnverified) {
    ids.add('proof_performance_suitability');
    ids.add('proof_qual_and_credit');
    ids.add('proof_personnel_consistency');
  }
  const lm = activeProof.value?.llm_audit;
  if (!lm) {
    ids.add('ai_body_semantics');
  } else {
    const lmStatus = String(lm.status || '').toLowerCase();
    const bodyStatus = String(lm.modules?.body_semantics?.status || '').toLowerCase();
    const bodyDone = ['ok', 'done', 'completed', 'success', 'passed'].includes(bodyStatus);
    const anyModuleFailed = Object.values(lm.modules || {}).some((mod) =>
      ['failed', 'transport_error', 'response_invalid'].includes(String(mod?.status || '').toLowerCase()),
    );
    if (
      !lm.enabled ||
      lmStatus === 'offline' ||
      lmStatus === 'unreachable' ||
      lmStatus === 'skipped' ||
      lmStatus === 'disabled' ||
      lmStatus === 'failed' ||
      lmStatus === 'partial' ||
      lmStatus === 'transport_error' ||
      lmStatus === 'response_invalid' ||
      anyModuleFailed ||
      !bodyDone
    ) {
      ids.add('ai_body_semantics');
    }
  }
  for (const c of rep.checks || []) {
    if (checkSummaryNeedsManual(c.summary)) ids.add(c.check_id);
  }
  return ids;
});

const passedChecks = computed<FinalBidAuditCheckItem[]>(() =>
  sortedChecks.value.filter((c) => c.status === 'pass' && c.blocker_count === 0 && c.warning_count === 0),
);

const unverifiedPassedChecks = computed<FinalBidAuditCheckItem[]>(() =>
  passedChecks.value.filter((c) => unverifiedCheckIds.value.has(c.check_id)),
);

const cleanPassedChecks = computed<FinalBidAuditCheckItem[]>(() =>
  passedChecks.value.filter((c) => !unverifiedCheckIds.value.has(c.check_id)),
);

const filteredFindings = computed<FinalBidAuditFinding[]>(() => {
  const list = activeReport.value?.findings ?? [];
  return list.filter((f) => {
    if (selectedCheckId.value !== 'all' && f.check_id !== selectedCheckId.value) return false;
    if (severityFilter.value !== 'all' && f.severity !== severityFilter.value) return false;
    return true;
  });
});

const blockerFindings = computed(() => filteredFindings.value.filter((f) => f.severity === 'blocker'));
const warningFindings = computed(() => filteredFindings.value.filter((f) => f.severity === 'warning'));
const infoFindings = computed(() => filteredFindings.value.filter((f) => f.severity === 'info'));

const llmDegradedNotice = computed(() => {
  const lm = activeProof.value?.llm_audit;
  if (!lm || !lm.enabled) return '';
  const lmStatus = String(lm.status || '').toLowerCase();
  const bodyStatus = String(lm.modules?.body_semantics?.status || '').toLowerCase();
  const bodyDetail = String(lm.modules?.body_semantics?.error || lm.modules?.body_semantics?.error_code || '');
  const bodyDone = ['ok', 'done', 'completed', 'success', 'passed'].includes(bodyStatus);
  const bodySemanticsUnverified = Boolean(bodyStatus && !bodyDone);
  if (lmStatus === 'offline' || lmStatus === 'unreachable') {
    return '提示：本次智能深度核验处于离线/不可达状态，正文内容与条款等智能核验未执行，当前仅保留基础规则核验结果；结果仅作人工辅助，请对照招标原件逐项复核。';
  }
  if (lmStatus === 'skipped' || lmStatus === 'disabled') {
    return '提示：本次智能深度核验已跳过或未启用，正文内容与条款等未自动核验；结果仅作人工辅助，请对照招标原件逐项复核。';
  }
  if (lmStatus === 'failed' || lmStatus === 'transport_error' || lmStatus === 'response_invalid') {
    const bodyNote = bodySemanticsUnverified
      ? `（其中正文内容与条款核验未完成${bodyDetail ? `：${bodyDetail}` : '，例如输出达到上限、离线或接口异常'}，未覆盖项仍需人工对照招标原文复核）`
      : '';
    const statusNote = lmStatus === 'transport_error'
      ? '（接口传输异常）'
      : lmStatus === 'response_invalid'
        ? '（模型返回内容无法解析）'
        : '';
    return `提示：该版本的智能深度核验未能全部完成${statusNote}，当前已保留基础规则核验结果${bodyNote}；结果仅作人工辅助，请对照原件复核。`;
  }
  if (lmStatus === 'partial') {
    const bodyHint = bodySemanticsUnverified
      ? `正文内容与条款核验未完成${bodyDetail ? `（${bodyDetail}）` : '（例如输出达到上限、离线或接口异常）'}，未覆盖项仍需人工对照招标原文复核。`
      : '未完成的核验项已自动保留基础规则核验结果，仍需人工对照原件复核。';
    return `提示：本次智能深度核验完成了 ${lm.modules_ok ?? 0}/${lm.modules_total ?? 4} 项，${bodyHint}`;
  }
  if (bodySemanticsUnverified) {
    return `提示：正文内容与条款核验未完成${bodyDetail ? `：${bodyDetail}` : ''}，未覆盖项需人工对照招标原文复核；结果仅作人工辅助。`;
  }
  return '';
});

function findingBasisLabel(f: FinalBidAuditFinding): string {
  if (f.source === 'ocr_failure') return '原图未能识别';
  if (f.source === 'module_failure') return '该项未完成';
  switch (f.basis) {
    case 'ocr_only':
      return '识别读数待核';
    case 'tender_conflict':
      return '招标口径差异';
    case 'template_note':
      return '原表编制说明';
    case 'unresolved_choice':
      return '选项未明确';
    case 'layout':
      return '图片文字叠放';
    case 'signature_pending':
      return '签章核对';
    case 'merged_cell':
      return '合并栏归属';
    case 'editorial':
      return '文字校对';
    default:
      return '';
  }
}

const priceTermsNote = computed(() => {
  const pt = activeCriteria.value?.price_terms;
  if (!pt) return '';
  const parts: string[] = [];
  if (pt.basis === 'excl') parts.push('不含税');
  else if (pt.basis === 'incl') parts.push('含税');
  if (pt.comparison === 'lt') parts.push('报价须严格低于最高限价');
  else if (pt.comparison === 'lte') parts.push('报价不得超过最高限价');
  return parts.join(' · ');
});

function joinDisplayParts(parts: Array<string | null | undefined>, sep = ' · '): string {
  return parts.map((part) => String(part ?? '').trim()).filter(Boolean).join(sep);
}

function trimFixedDecimal(value: number, digits: number): string {
  if (!Number.isFinite(value)) return '';
  const fixed = value.toFixed(digits);
  if (!fixed.includes('.')) return fixed;
  return fixed.replace(/0+$/, '').replace(/\.$/, '');
}

function formatGroupedYuan(value: number): string {
  if (!Number.isFinite(value)) return '';
  const fixed = Math.max(0, value).toFixed(2);
  const [intPart, fracPart] = fixed.split('.');
  const grouped = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  return `${grouped}.${fracPart ?? '00'}`;
}

function formatCeilingDisplay(wan?: number | null, yuan?: number | null): string {
  const hasYuan = typeof yuan === 'number' && Number.isFinite(yuan) && yuan > 0;
  const hasWan = typeof wan === 'number' && Number.isFinite(wan) && wan > 0;
  if (!hasYuan && !hasWan) return '未识别';
  // Prefer exact ceiling_yuan when present; derive display units without rounding to 4 decimals.
  const exactYuan = hasYuan ? (yuan as number) : (wan as number) * 10000;
  const wanValue = hasYuan ? exactYuan / 10000 : (wan as number);
  const wanText = trimFixedDecimal(wanValue, 6) || '0';
  const yuanText = formatGroupedYuan(exactYuan);
  return `${wanText} 万元（${yuanText} 元）`;
}

type SourceBadgeMeta = { label: string; cls: string };

function resolveSourceBadge(source?: string | null, isManual?: boolean): SourceBadgeMeta | null {
  const raw = String(source ?? '').trim();
  const lower = raw.toLowerCase();
  if (!raw && !isManual) return null;
  if (/inherit|carry|carried|previous|prev[_-]?version|last[_-]?version|revision|reuse|沿用|上版|历史/.test(lower)) {
    return { label: '沿用上版经办填报', cls: 'badge-info' };
  }
  if (isManual || /manual|hand|typed|input|form|user|手填|手工/.test(lower)) {
    return { label: '本次手填', cls: 'badge-brand' };
  }
  return { label: '上传招标文件自动识别', cls: 'badge-success' };
}

const activeCeilingSourceBadge = computed(() => {
  const audit = activeAudit.value;
  const caseItem = activeCase.value?.case;
  return resolveSourceBadge(
    audit?.ceiling_source ?? caseItem?.ceiling_source,
    audit?.ceiling_is_manual ?? caseItem?.ceiling_is_manual,
  );
});

const activeDeadlineSourceBadge = computed(() => {
  const audit = activeAudit.value;
  const caseItem = activeCase.value?.case;
  return resolveSourceBadge(
    audit?.bid_deadline_source ?? caseItem?.bid_deadline_source,
    audit?.bid_deadline_is_manual ?? caseItem?.bid_deadline_is_manual,
  );
});

const tenderDeadlineDisplay = computed(() => {
  const criteria = activeCriteria.value;
  if (criteria?.bid_deadline) {
    return criteria.bid_deadline_time
      ? `${criteria.bid_deadline} ${criteria.bid_deadline_time}`
      : criteria.bid_deadline;
  }
  return activeAudit.value?.bid_deadline_date || activeCase.value?.case.bid_deadline_date || '';
});

const socialSecurityRequirementLabel = computed(() => {
  const req = activeCriteria.value?.personnel_requirements;
  const months = req?.social_security_months;
  if (months == null) return '';
  const mode = String(req?.social_security_mode || '').toLowerCase();
  if (mode === 'any_in_window') return `近 ${months} 个月内任一月`;
  if (mode === 'continuous' || mode === 'consecutive') return `近 ${months} 个月（连续）`;
  return `近 ${months} 个月`;
});

function validateCeilingWanInput(raw: string): string | null {
  const value = raw.trim();
  if (!value) return null;
  if (/[eE]/.test(value)) {
    return '最高限价不支持科学计数法（e/E），请输入普通数字，最多保留 6 位小数';
  }
  if (value.includes(',') || value.includes('，')) {
    return '最高限价不能包含逗号，请输入普通数字（单位：万元），最多保留 6 位小数';
  }
  if (value.startsWith('-')) {
    return '最高限价必须大于 0，不能填写负数';
  }
  if (!/^\d+(?:\.\d+)?$/.test(value)) {
    return '最高限价格式不正确，请输入非负数字（单位：万元），最多保留 6 位小数';
  }
  const decimalPart = value.split('.')[1] || '';
  if (decimalPart.length > 6) {
    return '最高限价最多保留 6 位小数，请核对后重新输入';
  }
  const num = Number(value);
  if (!Number.isFinite(num) || num <= 0) {
    return '最高限价必须大于 0，请重新输入';
  }
  return null;
}

function performanceSourceLine(item: { source_mode: string; locations: string[] }): string {
  const locations = (item.locations || [])
    .slice(0, 2)
    .map(cleanDisplayText)
    .filter(Boolean)
    .join(' / ');
  return joinDisplayParts([sourceModeLabel(item.source_mode), locations]);
}

function cleanDisplayText(raw?: string | null): string {
  if (!raw) return '';
  let s = String(raw);
  // Strip DeepSeek OCR grounding tags (both full-width `｜` and ASCII `|`)
  s = s.replace(/<[|｜]\s*(?:ref|box|det)\s*[|｜]>[\s\S]*?<[|｜]\s*\/\s*(?:ref|box|det)\s*[|｜]>/gi, ' ');
  s = s.replace(/<[|｜][^<>]{1,40}[|｜]>/g, ' ');
  // Convert HTML table cell/row boundaries to clean separators and drop remaining HTML tags
  s = s.replace(/<\/t[dh]>\s*<t[dh][^>]*>/gi, ' · ');
  s = s.replace(/<\/tr>\s*<tr[^>]*>/gi, ' ｜ ');
  s = s.replace(/<(?:br|\/p|\/div|\/li)\b[^>]*>/gi, ' ');
  s = s.replace(/<\/?(?:table|thead|tbody|tfoot|tr|td|th|p|div|span|b|strong|i|em|u|sup|sub|br|hr|ul|ol|li|h[1-6]|img|font|center)\b[^>]*>/gi, ' ');
  s = s.replace(/&nbsp;/gi, ' ').replace(/&amp;/gi, '&').replace(/&lt;/gi, '<').replace(/&gt;/gi, '>');
  // Conservative human-readable rewrites for historical reports that stored raw layout keys.
  s = s.replace(/按\s*pdf_page_map(?:\.sections)?/gi, '按导出PDF实际页码');
  s = s.replace(/pdf_page_map(?:\.sections)?/gi, '导出PDF实际页码');
  s = s.replace(/page_image_layers\.pdf_page\s*=\s*(\d+)/gi, 'PDF第$1页');
  s = s.replace(/page_image_layers/gi, 'PDF页面图层检查显示');
  s = s.replace(/docx_placement\s*=\s*in_front_of_text|\bin_front_of_text\b/gi, '图片浮于文字上方');
  s = s.replace(/docx_placement\s*=\s*behind_text|\bbehind_text\b/gi, '图片衬于文字下方');
  s = s.replace(/docx_placement\s*=\s*floating/gi, '图片为浮动排版');
  s = s.replace(/docx_placement\s*=\s*inline/gi, '嵌入式图片');
  s = s.replace(/\bcoverage\s*[=:]?\s*0\.\d+\b/gi, '几乎覆盖整页');
  s = s.replace(/\btext_ops_before\s*\d+(?:\s*\/\s*(?:text_ops_)?after\s*\d+)?\b/gi, '图片下方存在底层文字');
  s = s.replace(/\bimg_0*(\d+)\b/gi, '第$1张附图');
  s = s.replace(/[（(]\s*段落\s*\d+(?:\s*[-~～]\s*\d+)?\s*[）)]/g, '');
  s = s.replace(/\s*[·•]\s*段落\s*\d+(?:\s*[-~～]\s*\d+)?/g, '');
  s = s.replace(/。；/g, '；').replace(/；；/g, '；');
  return s.replace(/\s+/g, ' ').trim();
}

interface FindingLocationDisplay {
  pageBadge: string;
  pageEstimated: boolean;
  pageTitle: string;
  chapterLabel: string;
  sectionLabel: string;
  hasAny: boolean;
}

function findingLocationInfo(f: FinalBidAuditFinding): FindingLocationDisplay {
  const rawLoc = cleanDisplayText(f.location);
  let pageBadge = '';
  let pageEstimated = Boolean(f.page_estimated);
  if (typeof f.page_no === 'number' && f.page_no > 0) {
    const end = typeof f.page_end === 'number' && f.page_end > f.page_no ? f.page_end : null;
    if (end) {
      pageBadge = pageEstimated ? `约第 ${f.page_no}～${end} 页` : `第 ${f.page_no}～${end} 页`;
    } else {
      pageBadge = pageEstimated ? `约第 ${f.page_no} 页` : `第 ${f.page_no} 页`;
    }
  } else if (rawLoc) {
    const isPdfDoc = (activeAudit.value?.source_format || '').toLowerCase() === 'pdf';
    const m = rawLoc.match(/(PDF\s*|约)?第\s*(\d{1,5})(?:\s*[～~-]\s*(\d{1,5}))?\s*页/);
    if (m && (isPdfDoc || Boolean(m[1]))) {
      pageEstimated = Boolean(m[1] && m[1].includes('约'));
      const p1 = m[2];
      const p2 = m[3];
      if (p2 && Number(p2) > Number(p1)) {
        pageBadge = pageEstimated ? `约第 ${p1}～${p2} 页` : `第 ${p1}～${p2} 页`;
      } else {
        pageBadge = pageEstimated ? `约第 ${p1} 页` : `第 ${p1} 页`;
      }
    }
  }

  const strippedLoc = rawLoc
    .replace(/^(?:PDF\s*|约)?第\s*\d{1,5}(?:\s*[～~-]\s*\d{1,5})?\s*页\s*[·•/：:\s]*/g, '')
    .trim();

  let chapterLabel = cleanDisplayText(f.chapter_label);
  let sectionLabel = cleanDisplayText(f.section_label);

  if (!chapterLabel && strippedLoc) {
    if (strippedLoc.includes(' › ')) {
      const parts = strippedLoc.split(' › ').map((s) => s.trim()).filter(Boolean);
      if (parts.length >= 2) {
        chapterLabel = parts.slice(0, -1).join(' › ');
        sectionLabel = sectionLabel || parts[parts.length - 1];
      } else {
        chapterLabel = strippedLoc;
      }
    } else {
      chapterLabel = strippedLoc;
    }
  } else if (chapterLabel && !sectionLabel && strippedLoc) {
    // Preserve extra locator specifics (e.g. "表9，序号22" or sub-section name) if not already covered
    const normCh = chapterLabel.replace(/\s+/g, '');
    const normLoc = strippedLoc.replace(/\s+/g, '');
    if (normLoc && normLoc !== normCh && !normCh.includes(normLoc)) {
      if (normLoc.startsWith(normCh)) {
        sectionLabel = strippedLoc.slice(chapterLabel.length).replace(/^[\s·•›/：:]+/, '').trim();
      } else {
        sectionLabel = strippedLoc;
      }
    }
  }

  if (sectionLabel && sectionLabel === chapterLabel) {
    sectionLabel = '';
  }

  const pageTitle = pageEstimated
    ? '按 Word 上次保存时的渲染分页估算，实际页码请以 Word 打开为准'
    : '对应 PDF 物理页码';

  return {
    pageBadge,
    pageEstimated,
    pageTitle,
    chapterLabel,
    sectionLabel,
    hasAny: Boolean(pageBadge || chapterLabel || sectionLabel),
  };
}

const copiedLocateKey = ref('');
let copiedLocateTimer: ReturnType<typeof setTimeout> | null = null;

function findingLocateExcerpt(f: FinalBidAuditFinding): string {
  const sn = cleanDisplayText(f.snippet);
  if (!sn) return '';
  return sn.length > 110 ? sn.slice(0, 109) + '…' : sn;
}

function extractLocateKeyword(f: FinalBidAuditFinding): string {
  const sn = cleanDisplayText(f.snippet);
  if (!sn) return '';
  const firstSeg = sn.split(/\s*[｜|]\s*/)[0] || sn;
  let candidate = firstSeg
    .replace(/^(?:表列|原件|简历表|表\d+|序号\d+行?|CP\d|品牌列填)\s*[:：]?\s*/i, '')
    .replace(/^["'“”‘’]+|["'“”‘’]+$/g, '')
    .trim();
  if (!candidate) candidate = firstSeg.trim();
  // Prefer a clean contiguous phrase of ~12-26 chars for instant Word Ctrl+F hit
  if (candidate.length > 26) {
    const punctIdx = candidate.slice(10, 28).search(/[，,。；;：:]/);
    if (punctIdx >= 0) {
      candidate = candidate.slice(0, 10 + punctIdx).trim();
    } else {
      candidate = candidate.slice(0, 24).trim();
    }
  }
  return candidate;
}

async function copyLocateKeyword(key: string, f: FinalBidAuditFinding) {
  const kw = extractLocateKeyword(f);
  if (!kw) return;
  let ok = false;
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(kw);
      ok = true;
    }
  } catch {
    ok = false;
  }
  if (!ok) {
    try {
      const ta = document.createElement('textarea');
      ta.value = kw;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      ok = document.execCommand('copy');
      document.body.removeChild(ta);
    } catch {
      ok = false;
    }
  }
  if (ok) {
    copiedLocateKey.value = key;
    if (copiedLocateTimer) clearTimeout(copiedLocateTimer);
    copiedLocateTimer = setTimeout(() => {
      if (copiedLocateKey.value === key) copiedLocateKey.value = '';
    }, 2200);
  } else {
    toast.info('定位词', `请手动复制去 Word 中 Ctrl+F 查找：${kw}`);
  }
}

function findingDetailBody(f: FinalBidAuditFinding): string {
  let detail = String(f.detail ?? '');
  const cites = f.tender_citations || [];
  if (cites.length) {
    // Strip only the exact citation suffix the backend appends to detail,
    // so multi-line quotes are removed cleanly without trimming body text.
    const items = cites.map(
      (c) => `${String(c.source_id ?? '')}「${String(c.quote ?? '')}」`,
    );
    const candidates = [
      `\n招标依据：${items.join('；')}`,
      `\r\n招标依据：${items.join('；')}`,
      `\n${items.join('、')}`,
      `\r\n${items.join('、')}`,
      `\n${items.join('；')}`,
      `\r\n${items.join('；')}`,
    ];
    const trimmedEnd = detail.trimEnd();
    let stripped = false;
    for (const suffix of candidates) {
      if (trimmedEnd.endsWith(suffix)) {
        detail = trimmedEnd.slice(0, -suffix.length);
        stripped = true;
        break;
      }
    }
    if (!stripped) {
      const idx = trimmedEnd.lastIndexOf('\n招标依据：');
      if (idx > 0) {
        detail = trimmedEnd.slice(0, idx);
      }
    }
  }
  return cleanDisplayText(detail);
}

function findingCitationsText(f: FinalBidAuditFinding): string {
  const cites = f.tender_citations;
  if (!cites || !cites.length) return '';
  return cites
    .map((c) => `${cleanDisplayText(c.source_id)}「${cleanDisplayText(c.quote)}」`)
    .join('；');
}

function parseFindingTitleParts(f: FinalBidAuditFinding): { tag: string; title: string } {
  const raw = cleanDisplayText(f.title);
  const m = raw.match(/^【([^】]{2,14})】\s*(.+)$/);
  if (m) {
    return { tag: m[1].trim(), title: m[2].trim() };
  }
  return { tag: '', title: raw };
}

function findingDisplayTitle(f: FinalBidAuditFinding): string {
  return parseFindingTitleParts(f).title;
}

function findingDisplayTag(f: FinalBidAuditFinding): string {
  const parsed = parseFindingTitleParts(f);
  if (parsed.tag) return parsed.tag;
  return checkCategoryShort(f.check_id);
}

function hasFindingEvidence(f: FinalBidAuditFinding): boolean {
  const sn = cleanDisplayText(f.snippet);
  return Boolean(
    sn.length > 110 ||
      findingCitationsText(f) ||
      findingBasisLabel(f) ||
      f.tender_reference_unverified === true,
  );
}

function toggleEvidence(key: string) {
  expandedEvidence.value = {
    ...expandedEvidence.value,
    [key]: !expandedEvidence.value[key],
  };
}

function toggleSeverityFilter(sev: 'blocker' | 'warning' | 'info') {
  severityFilter.value = severityFilter.value === sev ? 'all' : sev;
  if (severityFilter.value === 'info') {
    showInfoFindings.value = true;
  }
}

const scopeNoticeHasWarning = computed(
  () =>
    Boolean(llmDegradedNotice.value) ||
    unverifiedItems.value.some((u) => u.tone === 'warning'),
);

const scopeNoticeSummary = computed(() => {
  const parts: string[] = [];
  if (unverifiedItems.value.length) {
    const labels = unverifiedItems.value
      .slice(0, 3)
      .map((u) => u.label)
      .join('、');
    const more = unverifiedItems.value.length > 3 ? ` 等 ${unverifiedItems.value.length} 项` : '';
    parts.push(`未自动核实 ${unverifiedItems.value.length} 项（${labels}${more}）`);
  }
  if (llmDegradedNotice.value) {
    parts.push('部分智能核验未完成');
  }
  if (!parts.length && activeProof.value?.reference_date_note) {
    parts.push(activeProof.value.reference_date_note);
  }
  return parts.join(' · ');
});

const infoSectionExpanded = computed(
  () =>
    severityFilter.value === 'info' ||
    showInfoFindings.value ||
    (blockerFindings.value.length === 0 && warningFindings.value.length === 0),
);

function checkCategoryShort(checkId: string): string {
  const map: Record<string, string> = {
    ai_body_semantics: '正文内容与条款',
    proof_performance_suitability: '业绩核验',
    proof_qual_and_credit: '证照与信誉',
    proof_personnel_consistency: '人员与社保',
    pricing_and_arithmetic: '报价与算术',
    placeholders_and_refs: '占位符与日期',
    todo_and_highlight: '待办与高亮',
    todo_and_highlight_clearance: '待办与高亮',
    wps_and_layout: '目录版面与清晰度',
    dates_and_deadline: '签章与日期',
    dates_and_signature_logic: '签章与日期',
    identity_consistency: '主体与编号',
    entity_and_tender_consistency: '主体与编号',
    archive_personnel_and_certs: '档案核验',
    draft_diff_and_p0: '附件与贴图',
    draft_delta_and_attachments: '附件与贴图',
  };
  return map[checkId] || '综合检查';
}

type UnverifiedItem = { key: string; label: string; state: string; tone: 'warning' | 'info'; reason: string };

const LLM_MODULE_LABELS: Record<string, string> = {
  qual_and_credit: '证照与信誉',
  qualification_credit: '证照与信誉',
  qualification_and_credit: '证照与信誉',
  qual_and_credit_audit: '证照与信誉',
  personnel: '人员与社保',
  personnel_consistency: '人员与社保',
  performance: '业绩与合同',
  performance_suitability: '业绩与合同',
  pricing_audit: '匿名报价与清单',
  body_commercial: '商务与表证',
  body_technical: '技术方案与评分',
  body_semantics: '正文内容与条款',
};
const LLM_MODULE_FAILED_STATUSES = new Set(['failed', 'transport_error', 'response_invalid']);

function llmModuleDisplayLabel(key: string): string {
  return LLM_MODULE_LABELS[key] || key;
}

const UNVERIFIED_TEXT_RE = /离线|不可达|已跳过|跳过|未执行|未启用|未配置|不可用|未就绪|未完成|缺条件|未核实|未识别|未检出明确|无文字层|纯图|纯扫描|未上传|未填写|识别失败|刷域失败|核验失败|执行失败|正文[^，。；]{0,16}(?:未|离线|跳过|失败)/;

function classifyUnverifiedText(text: string): { state: string; tone: 'warning' | 'info' } {
  if (/离线|不可达|断网|offline|unreachable/i.test(text)) return { state: '离线', tone: 'warning' };
  if (/跳过|skipped|disabled/i.test(text)) return { state: '已跳过', tone: 'info' };
  if (/失败|failed|接口异常|异常中断/i.test(text)) return { state: '失败', tone: 'warning' };
  if (/未配置|未启用|不可用|未就绪|缺条件|未上传|未填写|无文字层|纯图|纯扫描|未识别|未检出明确|缺失/.test(text)) return { state: '缺条件', tone: 'warning' };
  return { state: '待核对', tone: 'info' };
}

function checkSummaryNeedsManual(summary?: string | null): boolean {
  return Boolean(summary && UNVERIFIED_TEXT_RE.test(summary));
}

const unverifiedItems = computed<UnverifiedItem[]>(() => {
  const detail = activeAudit.value;
  const rep = activeReport.value;
  if (!detail || !rep) return [];
  const items: UnverifiedItem[] = [];
  const coveredCheckIds = new Set<string>();
  const push = (item: UnverifiedItem) => {
    if (!items.some((x) => x.key === item.key)) items.push(item);
  };
  if (criteriaExtractionAlert.value) {
    push({
      key: 'tender_criteria_llm',
      label: '招标条件智能提取',
      state: '异常回退',
      tone: 'warning',
      reason: criteriaExtractionAlert.value.message,
    });
  }
  const pricing = rep.pricing;
  if (!pricing) {
    push({ key: 'pricing', label: '报价与算术', state: '缺条件', tone: 'warning', reason: '未返回报价与限价核验数据；报价大小写、三处一致、算术与限价比对均未自动核实，需人工核对报价原件。' });
  } else {
    if (pricing.canonical_total_wan == null) {
      push({ key: 'pricing_total', label: '报价总价', state: '缺条件', tone: 'warning', reason: '未检出明确投标总价；大小写、三处一致与算术无法完整核验，需人工对照报价原件。' });
      coveredCheckIds.add('pricing_and_arithmetic');
    }
    if (pricing.ceiling_wan == null) {
      push({ key: 'pricing_ceiling', label: '最高限价', state: '缺条件', tone: 'warning', reason: `${activeCase.value?.case.has_tender ? '最高限价未识别或未填写' : '未上传招标文件且未填写最高限价'}；无法判断报价是否超限价，需人工对照招标文件及报价表。` });
      coveredCheckIds.add('pricing_and_arithmetic');
    } else if (pricing.canonical_total_wan != null && pricing.within_ceiling == null) {
      push({ key: 'pricing_compare', label: '报价与限价比对', state: '缺条件', tone: 'warning', reason: '未返回是否超限价的比对结论，可能缺少有效报价总价或限价比对条件；需人工核对报价与最高限价。' });
      coveredCheckIds.add('pricing_and_arithmetic');
    }
  }
  const isPdfSource = detail.source_format === 'pdf' || Boolean(detail.original_filename.toLowerCase().endsWith('.pdf'));
  if (isPdfSource) {
    const pm = rep.pdf_metrics;
    if (!pm) {
      push({ key: 'pdf_metrics', label: 'PDF 版面与文字层', state: '缺条件', tone: 'warning', reason: '未返回 PDF 页数、文字层与目录指标；版面与清晰度未自动核实，需人工核对原件。' });
      coveredCheckIds.add('wps_and_layout');
    } else if (pm.is_mostly_scanned || (pm.scanned_pages ?? 0) > 0) {
      const n = pm.scanned_pages ?? 0;
      push({ key: 'pdf_scanned', label: 'PDF 扫描页文字核验', state: '缺条件', tone: 'warning', reason: `含 ${n} 页纯图页${pm.is_mostly_scanned ? '（以扫描图片为主）' : ''}，页内文字未自动核验，需人工对照原件。` });
      coveredCheckIds.add('wps_and_layout');
    }
  } else {
    const wpsStatus = detail.wps_status;
    const wpsReason = detail.wps_error_reason || rep.wps?.error_reason || '';
    if (wpsStatus === 'skipped') {
      push({ key: 'wps', label: 'WPS 目录与页码', state: '已跳过', tone: 'info', reason: `${wpsReason || '本次已跳过 WPS 刷域'}；目录页码与域是否更新未自动核实，需人工核对原件。` });
      coveredCheckIds.add('wps_and_layout');
    } else if (wpsStatus === 'failed') {
      push({ key: 'wps', label: 'WPS 目录与页码', state: '失败', tone: 'warning', reason: `${wpsReason || 'WPS 刷域失败（未返回原因）'}；目录页码未核实，需人工核对原件。` });
      coveredCheckIds.add('wps_and_layout');
    } else if (wpsStatus === 'unavailable') {
      push({ key: 'wps', label: 'WPS 目录与页码', state: '缺条件', tone: 'warning', reason: `${wpsReason || 'WPS 未配置或暂不可用'}；目录页码未自动核实，需人工核对原件。` });
      coveredCheckIds.add('wps_and_layout');
    }
  }
  const ocr = activeProof.value?.ocr;
  if (!ocr) {
    push({ key: 'proof_ocr', label: '扫描证明 OCR', state: '缺条件', tone: 'warning', reason: '未获取扫描证明识别结果；扫描件是否完整识别未自动核实，需人工对照原件。' });
  } else {
    const msg = (ocr.message || '').trim().replace(/。+$/, '');
    const st = String(ocr.status || '').toLowerCase();
    const engine = String(ocr.engine || '').toLowerCase();
    const failedCount = Number(ocr.failed_count || 0);
    const failedLocs = (ocr.failed_locations || []).join('、');
    const doneSt = ['completed', 'done', 'ok', 'success'].includes(st);
    if (ocr.unreachable || st === 'offline' || st === 'unreachable' || engine === 'offline') {
      push({ key: 'proof_ocr', label: '扫描证明 OCR', state: '离线', tone: 'warning', reason: `${msg || '识图服务离线或不可达'}${failedCount ? `；${failedCount} 张识别失败${failedLocs ? `（${failedLocs}）` : ''}` : ''}；扫描证明未完成自动核验，需人工对照原件。` });
    } else if (ocr.enabled === false || st === 'skipped' || st === 'disabled') {
      push({ key: 'proof_ocr', label: '扫描证明 OCR', state: '已跳过', tone: 'info', reason: `${msg || (ocr.enabled === false ? '本次未启用扫描证明识别' : '本次已跳过扫描证明识别')}；扫描证明未自动核验，需人工对照原件。` });
    } else if (st === 'failed' || st === 'error' || failedCount > 0) {
      push({ key: 'proof_ocr', label: '扫描证明 OCR', state: '失败', tone: 'warning', reason: `${msg || '扫描证明识别失败'}${failedCount ? `；${failedCount} 张识别失败${failedLocs ? `（${failedLocs}）` : ''}` : ''}；未识别部分需人工对照原件。` });
    } else if (st === 'not_configured' || ocr.endpoint_configured === false) {
      push({ key: 'proof_ocr', label: '扫描证明 OCR', state: '缺条件', tone: 'warning', reason: `${msg || '识图服务未配置'}；扫描证明未自动核验，需人工对照原件。` });
    } else if (!doneSt) {
      const cls = classifyUnverifiedText(msg || st);
      push({ key: 'proof_ocr', label: '扫描证明 OCR', state: cls.state, tone: cls.tone, reason: `${msg || '扫描证明识别未完成'}；扫描证明未完成自动核验，需人工对照原件。` });
    } else if ((ocr.candidates_total ?? 0) === 0 && (ocr.recognized_count ?? 0) === 0) {
      push({ key: 'proof_ocr', label: '扫描证明 OCR', state: '缺条件', tone: 'warning', reason: '未检出可识别扫描证明图，无法自动核验扫描件，需人工确认原件是否齐全。' });
    }
    if ((ocr.skipped_technical_diagrams ?? 0) > 0) {
      push({ key: 'proof_ocr_diagrams', label: '技术示意图 OCR', state: '已跳过', tone: 'info', reason: `已跳过 ${ocr.skipped_technical_diagrams} 张技术示意图（不参与证明核验）；如涉及证明内容需人工核对原件。` });
    }
    coveredCheckIds.add('proof_qual_and_credit');
    coveredCheckIds.add('proof_personnel_consistency');
    coveredCheckIds.add('proof_performance_suitability');
  }
  const lm = activeProof.value?.llm_audit;
  const lmStatus = String(lm?.status || '').toLowerCase();
  coveredCheckIds.add('ai_body_semantics');
  if (!lm) {
    push({ key: 'body_semantics', label: '正文内容与条款核验', state: '缺条件', tone: 'warning', reason: '未返回智能深度核验结果；正文内容与条款未自动核验，需人工对照招标原文。' });
  } else if (lmStatus === 'offline' || lmStatus === 'unreachable') {
    push({ key: 'body_semantics', label: '正文内容与条款核验', state: '离线', tone: 'warning', reason: '智能深度核验服务离线或不可达；正文内容与条款未自动核验，需人工对照招标原文。' });
  } else if (!lm.enabled) {
    push({ key: 'body_semantics', label: '正文内容与条款核验', state: '已跳过', tone: 'info', reason: '本次未启用智能深度核验；正文内容与条款未自动核验，需人工对照招标原文。' });
  } else {
    const body = lm.modules?.body_semantics;
    const bodyStatus = String(body?.status || '').toLowerCase();
    const bodyErr = body?.error || body?.error_code || '';
    const bodyDone = ['ok', 'done', 'completed', 'success', 'passed'].includes(bodyStatus);
    if (!bodyDone) {
      let state = '待核对';
      let tone: 'warning' | 'info' = 'info';
      if (!body) {
        if (lmStatus === 'offline' || lmStatus === 'unreachable') state = '离线';
        else if (lmStatus === 'skipped' || lmStatus === 'disabled') state = '已跳过';
        else if (lmStatus === 'failed') state = '失败';
        else state = '缺条件';
        tone = state === '已跳过' ? 'info' : 'warning';
      } else if (bodyStatus === 'offline' || bodyStatus === 'unreachable') {
        state = '离线';
        tone = 'warning';
      } else if (bodyStatus === 'skipped' || bodyStatus === 'disabled' || bodyStatus === 'pending' || bodyStatus === 'not_run') {
        state = bodyStatus === 'pending' || bodyStatus === 'not_run' ? '缺条件' : '已跳过';
        tone = state === '已跳过' ? 'info' : 'warning';
      } else if (bodyStatus === 'partial') {
        state = '部分未完成';
        tone = 'warning';
      } else if (
        bodyStatus === 'failed' ||
        bodyStatus === 'error' ||
        bodyStatus === 'timeout' ||
        bodyStatus === 'transport_error' ||
        bodyStatus === 'response_invalid'
      ) {
        state = bodyStatus === 'response_invalid' ? '异常' : bodyStatus === 'transport_error' ? '传输失败' : '失败';
        tone = 'warning';
      } else {
        const cls = classifyUnverifiedText(`${bodyStatus} ${bodyErr} ${String(lm.status || '')}`);
        state = cls.state;
        tone = cls.tone;
      }
      const reasonPrefix = !body
        ? '未返回正文内容与条款核验结果'
        : state === '离线'
          ? '正文内容与条款核验离线未执行'
          : state === '已跳过'
            ? '正文内容与条款核验已跳过'
            : state === '失败' || state === '传输失败' || state === '异常'
              ? '正文内容与条款核验失败'
              : '正文内容与条款核验未完成';
      push({ key: 'body_semantics', label: '正文内容与条款核验', state, tone, reason: `${reasonPrefix}${bodyErr ? `：${bodyErr}` : ''}；未覆盖内容需人工对照招标原文。` });
    }
  }
  if (lm) {
    for (const [modKey, mod] of Object.entries(lm.modules || {})) {
      if (!mod || modKey === 'body_semantics') continue;
      const modStatus = String(mod.status || '').toLowerCase();
      if (!LLM_MODULE_FAILED_STATUSES.has(modStatus)) continue;
      const modLabel = llmModuleDisplayLabel(modKey);
      const modErr = String(mod.error || mod.error_code || '').trim();
      const modState =
        modStatus === 'response_invalid' ? '输出异常' : modStatus === 'transport_error' ? '传输失败' : '失败';
      push({
        key: `llm_module_${modKey}`,
        label: `${modLabel}核验`,
        state: modState,
        tone: 'warning',
        reason: `智能核验模块「${modLabel}」执行未完成${modErr ? `：${modErr}` : ''}；该项未自动核实，请人工对照招标原件核对。`,
      });
    }
    if (['partial', 'failed', 'transport_error', 'response_invalid'].includes(lmStatus)) {
      const totalAll = lm.modules_total_all ?? lm.modules_total ?? 4;
      const detailParts: string[] = [];
      if (lmStatus === 'partial') detailParts.push(`仅完成 ${lm.modules_ok ?? 0}/${totalAll} 项`);
      else if (lmStatus === 'transport_error') detailParts.push('与模型服务的传输异常');
      else if (lmStatus === 'response_invalid') detailParts.push('模型返回内容无法解析');
      else detailParts.push('执行失败');
      if (lm.modules_failed != null && lm.modules_failed > 0) detailParts.push(`失败 ${lm.modules_failed} 项`);
      if (lm.modules_skipped != null && lm.modules_skipped > 0) detailParts.push(`跳过 ${lm.modules_skipped} 项`);
      const topErr = String(lm.error_code || '').trim();
      if (topErr) detailParts.push(`错误码：${topErr}`);
      push({
        key: 'llm_audit_status',
        label: '智能深度核验整体状态',
        state: lmStatus === 'transport_error' ? '传输异常' : lmStatus === 'partial' ? '未完成' : '失败',
        tone: 'warning',
        reason: `本次智能深度核验状态为「${lmStatus}」（${detailParts.join('，')}）；未覆盖项未自动核实，请人工对照招标原件逐项复核。`,
      });
    }
    if (lm.modules?.body_semantics?.main_sources_truncated === true) {
      push({
        key: 'body_semantics_truncated',
        label: '招标原文抽样范围',
        state: '待核对',
        tone: 'warning',
        reason: '招标原文较长已截断抽样，未覆盖章节请人工对照原件核对。',
      });
    }
    const truncNotices = Array.isArray((lm as any).truncation_notices) ? (lm as any).truncation_notices : [];
    truncNotices.forEach((notice: unknown, idx: number) => {
      const txt = String(notice || '').trim();
      if (txt) {
        push({
          key: `truncation_notice_${idx}`,
          label: '超长折叠边界',
          state: '待核对',
          tone: 'info',
          reason: txt,
        });
      }
    });
  }
  const repUnverified = Array.isArray((rep as any).unverified_items) ? (rep as any).unverified_items : [];
  repUnverified.forEach((entry: unknown, idx: number) => {
    const txt = String(entry || '').trim();
    if (!txt) return;
    const isDuplicateNotice = items.some((it) => it.reason === txt);
    if (isDuplicateNotice) return;
    if (txt.includes('目录页码') && items.some((it) => it.key === 'wps')) return;
    const cls = classifyUnverifiedText(txt);
    push({
      key: `report_unverified_${idx}`,
      label: txt.includes('目录页码') ? '目录页码与域更新' : '核验边界说明',
      state: cls.state,
      tone: cls.tone,
      reason: txt,
    });
  });
  for (const chk of rep.checks || []) {
    if (coveredCheckIds.has(chk.check_id) || !checkSummaryNeedsManual(chk.summary)) continue;
    const cls = classifyUnverifiedText(chk.summary || '');
    push({ key: `check_${chk.check_id}`, label: chk.label, state: cls.state, tone: cls.tone, reason: chk.summary });
  }
  return items;
});

const verdictHeroMeta = computed(() => {
  const a = activeAudit.value;
  if (!a) return null;
  const unverifiedCount = unverifiedItems.value.length;
  if (a.overall_status === 'fail') {
    return {
      tone: 'danger',
      badge: '发现红线阻断',
      headline: `共检出 ${a.blocker_count} 项废标红线，建议修正后上传修订版复审`,
      sub: '红线项涉及待办残留、报价/限价冲突、过期证照、陈旧信誉截图或业绩硬门槛不符，请优先核对修正；本报告仅作人工辅助，请对照原件逐项确认。',
    };
  }
  if (a.overall_status === 'warning') {
    return {
      tone: 'warning',
      badge: '无红线 · 存在预警',
      headline: `未检出红线阻断，另有 ${a.warning_count} 项风险预警需经办人复核`,
      sub: `请逐项核对原件和预警${unverifiedCount ? `及 ${unverifiedCount} 项未核实原因` : ''}；本报告仅作人工辅助，最终以人工对照原件确认为准。`,
    };
  }
  if (unverifiedCount > 0) {
    return {
      tone: 'warning',
      badge: `未发现自动异常 · ${unverifiedCount} 项待人工核实`,
      headline: `未检出废标红线与风险预警，但有 ${unverifiedCount} 项未自动核实`,
      sub: '请查看下方未核实原因，对照原件逐项确认。',
    };
  }
  return {
    tone: 'info',
    badge: '未发现自动异常（待人工复核）',
    headline: '本次已检查范围内暂未发现风险',
    sub: '自动检查仅作辅助，仍需人工对照原件及招标文件逐项核对确认。',
  };
});

function statusLabel(st?: string | null): string {
  if (st === 'pass') return '未发现异常（待人工）';
  if (st === 'warning') return '存在预警';
  if (st === 'fail') return '红线阻断';
  return '待核';
}

function statusClass(st?: string | null): string {
  if (st === 'pass') return 'badge-info';
  if (st === 'warning') return 'badge-warning';
  if (st === 'fail') return 'badge-danger';
  return 'badge-muted';
}

function verdictLabel(v: string): string {
  if (v === 'preliminary_pass') return '初筛符合（待核）';
  if (v === 'likely_unqualified') return '疑似不满足';
  return '存疑待人工复核';
}

function verdictClass(v: string): string {
  if (v === 'preliminary_pass') return 'badge-info';
  if (v === 'likely_unqualified') return 'badge-danger';
  return 'badge-warning';
}

function sourceModeLabel(m: string): string {
  if (m === 'table_and_ocr') return '业绩表 + 扫描原件';
  if (m === 'ocr_only') return '扫描原件';
  return '仅业绩汇总表';
}

function fileExtBadge(name: string): string {
  const n = name.toLowerCase();
  if (n.endsWith('.pdf')) return 'PDF';
  if (n.endsWith('.xlsx')) return 'XLSX';
  if (n.endsWith('.txt')) return 'TXT';
  return 'DOCX';
}

function isAcceptedDoc(file: File): boolean {
  const n = file.name.toLowerCase();
  return n.endsWith('.docx') || n.endsWith('.pdf');
}

function isAcceptedTenderFile(file: File): boolean {
  const n = file.name.toLowerCase();
  return n.endsWith('.pdf') || n.endsWith('.docx') || n.endsWith('.xlsx') || n.endsWith('.txt');
}

function _tenderMainScore(name: string): number {
  const n = name.toLowerCase();
  if (n.endsWith('.xlsx') || n.endsWith('.txt')) return 0;
  let score = n.endsWith('.pdf') || n.endsWith('.docx') ? 10 : 0;
  if (/招标文件|竞争性磋商|询比|谈判文件|采购文件/.test(name)) score += 20;
  if (/附件|清单|图纸|报价表|答疑|补遗|澄清/.test(name)) score -= 8;
  return score;
}

function assignBidFile(f: File | null | undefined) {
  if (!f) return;
  if (!isAcceptedDoc(f)) {
    toast.warning('标书仅支持 .docx 或 .pdf 格式');
    return;
  }
  bidFile.value = f;
  releaseLinkedHandoff();
}

function appendTenderFiles(incomingList: FileList | File[] | null | undefined) {
  if (!incomingList || incomingList.length === 0) return;
  const accepted: File[] = [];
  const rejected: string[] = [];
  for (const f of Array.from(incomingList)) {
    if (!isAcceptedTenderFile(f)) {
      rejected.push(f.name);
      continue;
    }
    accepted.push(f);
  }
  if (rejected.length) {
    toast.warning(
      '部分招标附件格式暂不支持',
      `已跳过：${rejected.slice(0, 3).join('、')}（支持 .pdf / .docx / .xlsx / .txt；旧版 .doc/.xls 请另存为新格式）`,
    );
  }
  if (!accepted.length) return;
  const seenKeys = new Set(tenderFiles.value.map((f) => `${f.name}::${f.size}`));
  let duplicateNameSizeCount = 0;
  for (const f of accepted) {
    const key = `${f.name}::${f.size}`;
    if (seenKeys.has(key)) duplicateNameSizeCount += 1;
    else seenKeys.add(key);
  }
  if (duplicateNameSizeCount > 0) {
    toast.info(
      '检测到同名同大小附件',
      `同名同大小文件 ${duplicateNameSizeCount} 份已全部保留，请人工核对内容是否重复`,
    );
  }
  const remaining = Math.max(0, 15 - tenderFiles.value.length);
  const toAdd = accepted.slice(0, remaining);
  const excluded = accepted.slice(remaining);
  if (excluded.length) {
    const listed = excluded
      .slice(0, 10)
      .map((f) => `《${f.name}》`)
      .join('、');
    const more = excluded.length > 10 ? ` 等共 ${excluded.length} 份` : '';
    toast.warning(
      '单次最多上传 15 份招标文件及附件',
      `已排除超出上限的 ${excluded.length} 份：${listed}${more}`,
    );
  }
  if (!toAdd.length) return;
  releaseLinkedUnpack();
  const hadFiles = tenderFiles.value.length > 0;
  const merged = [...tenderFiles.value, ...toAdd];
  // On first multi-file batch, promote the most likely main tender file to index 0
  if (!hadFiles && merged.length > 1) {
    let bestIdx = 0;
    let bestScore = _tenderMainScore(merged[0].name);
    for (let i = 1; i < merged.length; i += 1) {
      const sc = _tenderMainScore(merged[i].name);
      if (sc > bestScore) {
        bestScore = sc;
        bestIdx = i;
      }
    }
    if (bestIdx > 0) {
      const [main] = merged.splice(bestIdx, 1);
      merged.unshift(main);
    }
  }
  tenderFiles.value = merged;
}

function onBidFilePick(e: Event) {
  const input = e.target as HTMLInputElement;
  assignBidFile(input.files?.[0]);
  input.value = '';
}

function onTenderFilePick(e: Event) {
  const input = e.target as HTMLInputElement;
  appendTenderFiles(input.files);
  input.value = '';
}

function onDropBid(e: DragEvent) {
  bidDragOver.value = false;
  assignBidFile(e.dataTransfer?.files?.[0]);
}

function onDropTender(e: DragEvent) {
  tenderDragOver.value = false;
  appendTenderFiles(e.dataTransfer?.files);
}

function onRevTenderFilesChange(e: Event) {
  const input = e.target as HTMLInputElement;
  const picked = Array.from(input.files || []);
  const selected = picked.slice(0, 15);
  const excluded = picked.slice(15);
  const seenKeys = new Set<string>();
  let duplicateNameSizeCount = 0;
  for (const f of selected) {
    const key = `${f.name}::${f.size}`;
    if (seenKeys.has(key)) duplicateNameSizeCount += 1;
    else seenKeys.add(key);
  }
  if (duplicateNameSizeCount > 0) {
    toast.info(
      '检测到同名同大小附件',
      `同名同大小文件 ${duplicateNameSizeCount} 份已全部保留，请人工核对内容是否重复`,
    );
  }
  if (excluded.length) {
    const listed = excluded
      .slice(0, 10)
      .map((f) => `《${f.name}》`)
      .join('、');
    const more = excluded.length > 10 ? ` 等共 ${excluded.length} 份` : '';
    toast.warning(
      '单次最多上传 15 份招标文件及附件',
      `已排除超出上限的 ${excluded.length} 份：${listed}${more}`,
    );
  }
  revTenderFiles.value = selected;
  input.value = '';
}

function clearBidFile() {
  bidFile.value = null;
}

function removeTenderFile(index: number) {
  tenderFiles.value = tenderFiles.value.filter((_, idx) => idx !== index);
}

function setMainTenderFile(index: number) {
  if (index <= 0 || index >= tenderFiles.value.length) return;
  const next = [...tenderFiles.value];
  const [picked] = next.splice(index, 1);
  next.unshift(picked);
  tenderFiles.value = next;
}

function markLinkedFieldManual(field: LinkedUnpackField) {
  linkedUnpackManual.value[field] = true;
  linkedUnpackAuto.value[field] = null;
}

function onBidDeadlineChange(v: unknown) {
  markLinkedFieldManual('bidDeadline');
  formBidDeadline.value = typeof v === 'string' ? v : '';
}

function onRevBidDeadlineChange(v: unknown) {
  revBidDeadline.value = typeof v === 'string' ? v : '';
}

function clearLinkedUnpackAutoFields() {
  const auto = linkedUnpackAuto.value;
  if (auto.title !== null && !linkedUnpackManual.value.title && formTitle.value === auto.title) {
    formTitle.value = '';
  }
  if (
    auto.ceilingWan !== null &&
    !linkedUnpackManual.value.ceilingWan &&
    formCeilingWan.value === auto.ceilingWan
  ) {
    formCeilingWan.value = '';
  }
  if (
    auto.bidDeadline !== null &&
    !linkedUnpackManual.value.bidDeadline &&
    formBidDeadline.value === auto.bidDeadline
  ) {
    formBidDeadline.value = '';
  }
  linkedUnpackAuto.value = { title: null, ceilingWan: null, bidDeadline: null };
}

function releaseLinkedUnpack() {
  linkedUnpackReqSeq += 1;
  clearLinkedUnpackAutoFields();
  linkedUnpack.value = null;
  if (route.query.fromUnpack) {
    const query = { ...route.query };
    delete query.fromUnpack;
    void router.replace({ query });
  }
}

function resetAuditUploadForm() {
  releaseLinkedUnpack();
  releaseLinkedHandoff(true);
  linkedUnpackManual.value = { title: false, ceilingWan: false, bidDeadline: false };
  bidFile.value = null;
  tenderFiles.value = [];
  formTitle.value = '';
  formCompanyHint.value = '';
  formCeilingWan.value = '';
  formBidDeadline.value = '';
  formNotes.value = '';
}

function clearAllTenderFiles() {
  tenderFiles.value = [];
  releaseLinkedUnpack();
}

async function loadLinkedUnpack(unpackId: string) {
  const seq = ++linkedUnpackReqSeq;
  clearLinkedUnpackAutoFields();
  linkedUnpack.value = null;
  try {
    const rec = await api.getTenderUnpack(unpackId);
    if (seq !== linkedUnpackReqSeq || tenderFiles.value.length) return;
    linkedUnpack.value = rec;
    if (!linkedUnpackManual.value.title && !formTitle.value.trim()) {
      const title = rec.project_name || rec.title || '';
      if (title) {
        formTitle.value = title;
        linkedUnpackAuto.value.title = title;
      }
    }
    if (!linkedUnpackManual.value.ceilingWan && !formCeilingWan.value.trim() && rec.ceiling_wan != null) {
      const ceiling = String(rec.ceiling_wan);
      if (ceiling) {
        formCeilingWan.value = ceiling;
        linkedUnpackAuto.value.ceilingWan = ceiling;
      }
    }
    if (!linkedUnpackManual.value.bidDeadline && !formBidDeadline.value.trim() && rec.bid_deadline_date) {
      formBidDeadline.value = rec.bid_deadline_date;
      linkedUnpackAuto.value.bidDeadline = rec.bid_deadline_date;
    }
  } catch {
    if (seq === linkedUnpackReqSeq) {
      linkedUnpack.value = null;
      clearLinkedUnpackAutoFields();
    }
  }
}

function getHandoffQueryParams(): {
  fromProjectId?: string;
  fromRunId?: string;
  fromDeliveryRecordId?: string;
  fromDeliveryOutputId?: string;
} | null {
  const q = route.query;
  const fromProject = typeof q.fromProject === 'string' ? q.fromProject.trim() : '';
  const fromRun = typeof q.fromRun === 'string' ? q.fromRun.trim() : '';
  const fromDeliveryRecord = typeof q.fromDeliveryRecord === 'string' ? q.fromDeliveryRecord.trim() : '';
  const fromDeliveryOutput = typeof q.fromDeliveryOutput === 'string' ? q.fromDeliveryOutput.trim() : '';
  if (fromProject && fromRun) {
    return { fromProjectId: fromProject, fromRunId: fromRun };
  }
  if (fromDeliveryRecord && fromDeliveryOutput) {
    return { fromDeliveryRecordId: fromDeliveryRecord, fromDeliveryOutputId: fromDeliveryOutput };
  }
  return null;
}

function hasHandoffQuery(): boolean {
  const q = route.query;
  return Boolean(q.fromProject || q.fromRun || q.fromDeliveryRecord || q.fromDeliveryOutput);
}

function clearHandoffQuery(alsoClearUnpack = false) {
  const hasQuery = hasHandoffQuery() || (alsoClearUnpack && Boolean(route.query.fromUnpack));
  if (!hasQuery) return;
  const query = { ...route.query };
  delete query.fromProject;
  delete query.fromRun;
  delete query.fromDeliveryRecord;
  delete query.fromDeliveryOutput;
  if (alsoClearUnpack) delete query.fromUnpack;
  void router.replace({ query });
}

function clearLinkedHandoffAutoTitle() {
  if (
    linkedHandoffAutoTitle !== null &&
    !linkedUnpackManual.value.title &&
    formTitle.value === linkedHandoffAutoTitle
  ) {
    formTitle.value = '';
  }
  linkedHandoffAutoTitle = null;
}

function resetLinkedHandoffState() {
  linkedHandoffReqSeq += 1;
  linkedHandoffLoading.value = false;
  linkedHandoff.value = null;
  clearLinkedHandoffAutoTitle();
}

function releaseLinkedHandoff(alsoClearUnpack = false) {
  resetLinkedHandoffState();
  clearHandoffQuery(alsoClearUnpack);
}

async function loadLinkedHandoffFromQuery() {
  const params = getHandoffQueryParams();
  if (!params) {
    if (linkedHandoff.value || linkedHandoffLoading.value) {
      resetLinkedHandoffState();
    }
    if (hasHandoffQuery()) clearHandoffQuery();
    return;
  }
  const seq = ++linkedHandoffReqSeq;
  linkedHandoffLoading.value = true;
  try {
    const preview = await api.getStandaloneAuditHandoffPreview(params);
    if (seq !== linkedHandoffReqSeq) return;
    linkedHandoff.value = preview;
    if (
      !linkedUnpackManual.value.title &&
      (!formTitle.value.trim() || formTitle.value === linkedHandoffAutoTitle)
    ) {
      if (preview.title) {
        formTitle.value = preview.title;
        linkedHandoffAutoTitle = preview.title;
      } else {
        linkedHandoffAutoTitle = null;
      }
    }
  } catch (err) {
    if (seq !== linkedHandoffReqSeq) return;
    linkedHandoff.value = null;
    clearLinkedHandoffAutoTitle();
    toast.warning(
      '未能带入关联标书文件',
      err instanceof ApiError ? err.message : '来源记录可能已失效，请改选本地文件或重新从交标工具带入',
    );
    if (seq === linkedHandoffReqSeq) clearHandoffQuery();
  } finally {
    if (seq === linkedHandoffReqSeq) linkedHandoffLoading.value = false;
  }
}

async function openHarvestModal() {
  if (!activeCase.value || !activeAudit.value || harvestLoading.value) return;
  showHarvestModal.value = true;
  harvestLoading.value = true;
  harvestPreview.value = null;
  harvestSelected.value = {};
  harvestCommitErrors.value = [];
  try {
    const prev = await api.getAuditHarvestPreview(activeCase.value.case.case_id, activeAudit.value.audit_id);
    harvestPreview.value = prev;
    const sel: Record<string, boolean> = {};
    for (const it of prev.items) {
      if (
        it.recommended &&
        !it.already_in_library &&
        !it.duplicate_in_batch &&
        !it.same_logical_in_library
      ) {
        sel[it.harvest_id] = true;
      }
    }
    harvestSelected.value = sel;
  } catch (err) {
    toast.error('解析可沉淀原件失败', err instanceof ApiError ? err.message : '请稍后重试');
    showHarvestModal.value = false;
  } finally {
    harvestLoading.value = false;
  }
}

async function submitHarvest() {
  if (!activeCase.value || !activeAudit.value || !harvestPreview.value || harvestSubmitting.value) return;
  const ids = Object.entries(harvestSelected.value)
    .filter(([, v]) => v)
    .map(([k]) => k);
  if (!ids.length) {
    toast.warning('请至少勾选 1 项待沉淀资料');
    return;
  }
  harvestSubmitting.value = true;
  harvestCommitErrors.value = [];
  try {
    const res = await api.commitAuditHarvest(activeCase.value.case.case_id, activeAudit.value.audit_id, ids);
    void loadCases();
    if (res.error_count > 0 && res.created_count === 0) {
      harvestCommitErrors.value = res.errors || [];
      toast.error('沉淀入库失败', `共 ${res.error_count} 项未能写入公司档案库，请查看下方原因`);
    } else if (res.error_count > 0 && res.created_count > 0) {
      harvestCommitErrors.value = res.errors || [];
      const doneIds = new Set<string>([
        ...(res.created || []).map((c) => c.harvest_id),
        ...(res.dedup_skipped || []).map((d) => d.harvest_id),
      ]);
      if (harvestPreview.value) {
        for (const it of harvestPreview.value.items) {
          if (doneIds.has(it.harvest_id)) {
            it.already_in_library = true;
            harvestSelected.value[it.harvest_id] = false;
          }
        }
      }
      toast.warning(`部分沉淀完成（成功 ${res.created_count} 项，失败 ${res.error_count} 项）`, '失败项原因见弹窗内提示');
    } else if (res.error_count === 0 && res.created_count > 0) {
      toast.success(
        `已沉淀 ${res.created_count} 项至公司档案库（待核对）`,
        res.dedup_skipped_count > 0
          ? `另自动跳过 ${res.dedup_skipped_count} 项已有重复原件；请到「公司档案」复核后启用`
          : '请到「公司档案」核对无误后一键启用',
      );
      showHarvestModal.value = false;
    } else {
      toast.info(
        '所选原件均已在公司档案库中',
        res.dedup_skipped_count > 0 ? `已自动跳过 ${res.dedup_skipped_count} 项重复原件` : '本次未新增资料',
      );
      showHarvestModal.value = false;
    }
  } catch (err) {
    toast.error('沉淀入库失败', err instanceof ApiError ? err.message : '请稍后重试');
  } finally {
    harvestSubmitting.value = false;
  }
}

const harvestSelectedCount = computed(() => Object.values(harvestSelected.value).filter(Boolean).length);

const hasStagedHandoff = computed(() => Boolean(linkedHandoff.value || linkedUnpack.value));

function openCreateModal() {
  showCreateModal.value = true;
}

function closeCreateModal() {
  if (submitting.value) return;
  showCreateModal.value = false;
}

function resetCaseFilters() {
  statusFilter.value = 'all';
  caseSearch.value = '';
}

function onCreateModalKeydown(ev: KeyboardEvent) {
  if (ev.key !== 'Escape' || !showCreateModal.value || submitting.value) return;
  if (document.querySelector('.ant-picker-dropdown:not(.ant-picker-dropdown-hidden)')) return;
  closeCreateModal();
}

function startNewAudit() {
  openTaskSeq += 1;
  openCaseSeq += 1;
  mode.value = 'new';
  showCreateModal.value = false;
  activeCase.value = null;
  activeProgressId.value = '';
  fetchedTaskDetail.value = null;
  loadingTaskDetail.value = false;
  resetAuditUploadForm();
  if (route.params.caseId || route.params.progressId) {
    void router.replace('/audit');
  }
}

async function reuploadFromFailedTask(task?: StandaloneAuditTask) {
  if (task && task.status !== 'running') {
    void dismissTask(task.progress_id);
  }
  startNewAudit();
  openCreateModal();
}

async function transitionCompletedTaskToCase(task: {
  progress_id?: string;
  case_id?: string | null;
  audit_id?: string | null;
}) {
  const caseId = (task.case_id || '').trim();
  if (!caseId) return;
  const pid = (task.progress_id || '').trim();
  if (pid && transitioningProgressId === pid) return;
  transitioningProgressId = pid || caseId;
  try {
    activeProgressId.value = '';
    fetchedTaskDetail.value = null;
    loadingTaskDetail.value = false;
    await openCase(caseId, task.audit_id || undefined);
    if (pid) void dismissTask(pid);
    void loadCases();
  } finally {
    if (transitioningProgressId === (pid || caseId)) {
      transitioningProgressId = '';
    }
  }
}

async function openTaskDetail(progressId: string, pushRoute = true) {
  const pid = progressId.trim();
  if (!pid) return;
  const seq = ++openTaskSeq;
  openCaseSeq += 1;
  mode.value = 'task';
  showCreateModal.value = false;
  activeCase.value = null;
  activeProgressId.value = pid;
  fetchedTaskDetail.value = null;

  if (pushRoute && route.params.progressId !== pid) {
    void router.push(`/audit/tasks/${encodeURIComponent(pid)}`);
  }

  const existing = tasks.value.find((item) => item.progress_id === pid);
  if (existing) {
    loadingTaskDetail.value = false;
    if (existing.status === 'completed' && existing.case_id) {
      await transitionCompletedTaskToCase(existing);
      return;
    }
    void syncActiveTasks();
    return;
  }

  loadingTaskDetail.value = true;
  void syncActiveTasks();
  try {
    const snap = await api.getStandaloneAuditProgress(pid);
    if (seq !== openTaskSeq) return;
    if (snap && snap.found) {
      if (snap.status === 'completed' && snap.case_id) {
        await transitionCompletedTaskToCase({ ...snap, progress_id: snap.progress_id || pid });
        return;
      }
      const normalizedStatus =
        snap.status === 'completed' ? 'completed' : snap.status === 'failed' ? 'failed' : 'running';
      const now = Date.now();
      fetchedTaskDetail.value = {
        ...snap,
        progress_id: snap.progress_id || pid,
        status: normalizedStatus,
        received_at_ms: now,
        first_seen_at_ms: now,
      };
      if (normalizedStatus === 'running') {
        void syncActiveTasks();
      }
    }
  } catch {
    if (seq !== openTaskSeq) return;
    fetchedTaskDetail.value = null;
  } finally {
    if (seq === openTaskSeq) loadingTaskDetail.value = false;
  }
}

async function loadCases() {
  loadingList.value = true;
  try {
    const res = await api.listStandaloneAuditCases();
    cases.value = res.items || [];
    const keepSelected: Record<string, boolean> = {};
    for (const c of cases.value) {
      if (selectedCaseIds.value[c.case_id] && !isCaseBatchDisabled(c)) {
        keepSelected[c.case_id] = true;
      }
    }
    selectedCaseIds.value = keepSelected;
  } catch (err) {
    toast.error('加载审标历史失败', err instanceof ApiError ? err.message : '请稍后重试');
  } finally {
    loadingList.value = false;
  }
}

async function loadCapabilities() {
  try {
    caps.value = await api.getStandaloneAuditCapabilities();
  } catch {
    caps.value = null;
  }
}

function refreshAll() {
  void Promise.all([loadCapabilities(), loadCases()]);
}

async function openCase(caseId: string, auditId?: string) {
  const seq = ++openCaseSeq;
  mode.value = 'detail';
  loadingDetail.value = true;
  selectedCheckId.value = 'all';
  severityFilter.value = 'all';
  showPassedChecks.value = false;
  showScopeNotes.value = false;
  showInfoFindings.value = false;
  expandedEvidence.value = {};
  try {
    const detail = await api.getStandaloneAuditCase(caseId, auditId);
    if (seq !== openCaseSeq) return;
    activeCase.value = detail;
    const selectedAuditId = detail.active_audit?.audit_id || '';
    const currentCaseId = typeof route.params.caseId === 'string' ? route.params.caseId : '';
    const currentAuditId = typeof route.query.audit_id === 'string' ? route.query.audit_id : '';
    if (currentCaseId !== caseId || currentAuditId !== selectedAuditId) {
      const query = { ...route.query };
      if (selectedAuditId) query.audit_id = selectedAuditId;
      else delete query.audit_id;
      void router.replace({ path: `/audit/${caseId}`, query });
    }
  } catch (err) {
    if (seq !== openCaseSeq) return;
    toast.error('加载审标详情失败', err instanceof ApiError ? err.message : '记录不存在或无权限');
    mode.value = 'new';
  } finally {
    if (seq === openCaseSeq) loadingDetail.value = false;
  }
}

const exportMenuOpen = ref(false);
const exportMenuRef = ref<HTMLElement | null>(null);
const exportingFormat = ref<'docx' | 'xlsx' | null>(null);

function onExportMenuOutsideClick(e: MouseEvent) {
  if (!exportMenuOpen.value) return;
  const el = exportMenuRef.value;
  if (el && e.target instanceof Node && !el.contains(e.target)) {
    exportMenuOpen.value = false;
  }
}

async function handleExportAuditReport(format: 'docx' | 'xlsx'): Promise<void> {
  if (!activeCase.value || !activeAudit.value || exportingFormat.value) return;
  exportMenuOpen.value = false;
  exportingFormat.value = format;
  const stem = (activeCase.value.case.title || activeAudit.value.original_filename || '成品标书')
    .replace(/\.(docx|pdf|doc)$/i, '')
    .trim();
  const fallback =
    format === 'xlsx'
      ? `${stem}_v${activeAudit.value.version_no}_审标整改清单.xlsx`
      : `${stem}_v${activeAudit.value.version_no}_审标报告.docx`;
  try {
    await downloadAuthenticatedFile(
      api.standaloneAuditExportUrl(activeCase.value.case.case_id, activeAudit.value.audit_id, format),
      fallback,
    );
    toast.success(
      format === 'xlsx' ? 'Excel 整改清单已导出' : 'Word 审标报告已导出',
      fallback,
    );
  } catch (err) {
    toast.error('导出审标报告失败', err instanceof ApiError ? err.message : '请稍后重试');
  } finally {
    exportingFormat.value = null;
  }
}

async function handleDownloadFile(url: string, fallbackName?: string): Promise<void> {
  try {
    await downloadAuthenticatedFile(url, fallbackName);
  } catch (err) {
    toast.error('文件下载失败', err instanceof ApiError ? err.message : '请检查登录状态或稍后重试');
  }
}

function auditDownloadFallback(kind: 'source_file' | 'refreshed_docx' | 'refreshed_pdf'): string {
  const audit = activeAudit.value;
  if (!audit) return '审标文件';
  if (kind === 'source_file') return audit.original_filename || '原上传稿';
  const stem = (audit.original_filename || '标书').replace(/\.[^.]+$/, '');
  return kind === 'refreshed_docx' ? `${stem}-目录更新版.docx` : `${stem}-目录更新版.pdf`;
}

async function openTaskReport(task: StandaloneAuditTask) {
  if (!task.case_id) return;
  const caseId = task.case_id;
  const progressId = task.progress_id;
  await openCase(caseId, task.audit_id || undefined);
  if (mode.value === 'detail' && activeCase.value?.case.case_id === caseId) {
    await dismissTask(progressId);
  }
}

function closeTaskCard(task: StandaloneAuditTask) {
  void dismissTask(task.progress_id);
}

async function submitNewAudit() {
  const handoff = linkedHandoff.value;
  if (!bidFile.value && !handoff) {
    toast.warning('请先选择或拖入需要审核的成品标书（.docx 或 .pdf）');
    return;
  }
  const file = bidFile.value;
  const tenderSnapshot = [...tenderFiles.value];
  const runWps = false;
  const runProofOcr = true;
  // 速拆条件由服务端按关联记录读取。只有手工值才可覆盖该记录。
  const auto = linkedUnpackAuto.value;
  const ceilingToValidate = auto.ceilingWan === null ? formCeilingWan.value : auto.ceilingWan;
  const ceilingError = validateCeilingWanInput(ceilingToValidate);
  if (ceilingError) {
    toast.warning('最高限价填写有误', ceilingError);
    return;
  }
  const normalizedCeilingWan = auto.ceilingWan === null ? formCeilingWan.value.trim() : undefined;
  const handoffFields: {
    handoffFilename?: string;
    handoffSizeBytes?: number;
    fromProjectId?: string;
    fromRunId?: string;
    fromDeliveryRecordId?: string;
    fromDeliveryOutputId?: string;
  } = {};
  if (!file && handoff) {
    const queryParams = getHandoffQueryParams();
    handoffFields.handoffFilename = handoff.bid_file.filename;
    handoffFields.handoffSizeBytes = handoff.bid_file.size_bytes;
    let projectId = '';
    let runId = '';
    let recordId = '';
    let outputId = '';
    if (handoff.source_kind === 'delivery_tool') {
      recordId = handoff.from_delivery_record_id || queryParams?.fromDeliveryRecordId || '';
      outputId = handoff.from_delivery_output_id || queryParams?.fromDeliveryOutputId || '';
      if (!recordId || !outputId) {
        projectId = handoff.from_project_id || queryParams?.fromProjectId || '';
        runId = handoff.from_run_id || queryParams?.fromRunId || '';
      }
    } else {
      projectId = handoff.from_project_id || queryParams?.fromProjectId || '';
      runId = handoff.from_run_id || queryParams?.fromRunId || '';
      if (!projectId || !runId) {
        recordId = handoff.from_delivery_record_id || queryParams?.fromDeliveryRecordId || '';
        outputId = handoff.from_delivery_output_id || queryParams?.fromDeliveryOutputId || '';
      }
    }
    if (projectId && runId) {
      handoffFields.fromProjectId = projectId;
      handoffFields.fromRunId = runId;
    } else if (recordId && outputId) {
      handoffFields.fromDeliveryRecordId = recordId;
      handoffFields.fromDeliveryOutputId = outputId;
    }
  }
  submitting.value = true;
  try {
    const accepted = await startCreateAudit({
      bidFile: file,
      ...handoffFields,
      tenderFiles: tenderSnapshot,
      fromUnpackId: !tenderSnapshot.length ? linkedUnpack.value?.unpack_id : undefined,
      title: auto.title === null ? formTitle.value : undefined,
      companyNameHint: formCompanyHint.value,
      ceilingWan: normalizedCeilingWan,
      bidDeadline: auto.bidDeadline === null ? formBidDeadline.value : undefined,
      runWps,
      runProofOcr,
      notes: formNotes.value,
    });
    // 202 Accepted: close modal, clear draft, and enter the audit detail/progress page directly.
    resetAuditUploadForm();
    showCreateModal.value = false;
    toast.info('已提交后台审标', '正在详情页展示实时进度，完成后自动呈现完整报告');
    if (accepted.progress_id) {
      await openTaskDetail(accepted.progress_id, true);
    }
  } catch {
    // Error toast is emitted by the shared store so it stays visible even after navigation.
  } finally {
    submitting.value = false;
  }
}

function openRevisionModal() {
  revBidFile.value = null;
  revTenderFiles.value = [];
  revRunWps.value = true;
  revRunProofOcr.value = true;
  revCeilingWan.value = '';
  revBidDeadline.value = '';
  revNotes.value = '';
  showRevisionModal.value = true;
}

async function submitRevision() {
  if (!activeCase.value || !revBidFile.value) {
    toast.warning('请选择修订后的成品标书文件');
    return;
  }
  const ceilingError = validateCeilingWanInput(revCeilingWan.value);
  if (ceilingError) {
    toast.warning('最高限价填写有误', ceilingError);
    return;
  }
  const caseId = activeCase.value.case.case_id;
  const caseTitle = activeCase.value.case.title;
  const file = revBidFile.value;
  const tenderSnapshot = [...revTenderFiles.value];
  const runWps = file.name.toLowerCase().endsWith('.pdf') ? false : revRunWps.value;
  const runProofOcr = revRunProofOcr.value;
  const ceilingWan = revCeilingWan.value.trim();
  const bidDeadline = revBidDeadline.value.trim();
  const notes = revNotes.value;
  revSubmitting.value = true;
  try {
    await startRevisionAudit(caseId, caseTitle, {
      bidFile: file,
      tenderFiles: tenderSnapshot,
      ceilingWan: ceilingWan || undefined,
      bidDeadline: bidDeadline || undefined,
      runWps,
      runProofOcr,
      notes,
    });
    // 202 Accepted: close the modal immediately; the top task card takes over progress.
    showRevisionModal.value = false;
    revBidFile.value = null;
    revTenderFiles.value = [];
    revCeilingWan.value = '';
    revBidDeadline.value = '';
    revNotes.value = '';
    toast.info('已提交后台复审', '可继续其他工作，完成后将自动提醒并刷新最新复审版本');
  } catch {
    // Error toast is emitted by the shared store.
  } finally {
    revSubmitting.value = false;
  }
}

async function handleArchiveCase(item: StandaloneAuditCaseSummary) {
  if (!window.confirm(`确定移除审标记录「${item.title}」吗？归档后不会再在列表中展示。`)) return;
  try {
    await api.deleteStandaloneAuditCase(item.case_id);
    toast.success('已归档该审标记录');
    if (activeCase.value?.case.case_id === item.case_id) {
      startNewAudit();
    }
    await loadCases();
  } catch (err) {
    toast.error('操作失败', err instanceof ApiError ? err.message : '请稍后重试');
  }
}

function pickCheckCard(checkId: string) {
  selectedCheckId.value = selectedCheckId.value === checkId ? 'all' : checkId;
  activeTab.value = 'checks';
}

watch(
  () => [route.params.caseId, route.params.progressId],
  ([cid, pid]) => {
    if (typeof pid === 'string' && pid.trim()) {
      const normalizedPid = pid.trim();
      if (mode.value !== 'task' || activeProgressId.value !== normalizedPid) {
        void openTaskDetail(normalizedPid, false);
      }
      return;
    }
    if (typeof cid === 'string' && cid.trim()) {
      const normalizedCid = cid.trim();
      if (mode.value !== 'detail' || activeCase.value?.case.case_id !== normalizedCid) {
        const aid =
          typeof route.query.audit_id === 'string' && route.query.audit_id.trim()
            ? route.query.audit_id.trim()
            : undefined;
        void openCase(normalizedCid, aid);
      }
      return;
    }
    if (mode.value !== 'new') {
      openTaskSeq += 1;
      openCaseSeq += 1;
      mode.value = 'new';
      activeCase.value = null;
      activeProgressId.value = '';
      fetchedTaskDetail.value = null;
      loadingTaskDetail.value = false;
    }
  },
);

watch(
  () => route.query.audit_id,
  (val) => {
    if (mode.value !== 'detail') return;
    const caseId = typeof route.params.caseId === 'string' ? route.params.caseId : '';
    const auditId = typeof val === 'string' ? val.trim() : '';
    if (!caseId || !auditId) return;
    if (activeCase.value?.case.case_id !== caseId) return;
    if (activeCase.value?.active_audit?.audit_id === auditId) return;
    void openCase(caseId, auditId);
  },
);

watch(
  () => route.query.fromUnpack,
  (val) => {
    const unpackId = typeof val === 'string' ? val.trim() : '';
    if (unpackId) {
      if (mode.value !== 'new') {
        openCaseSeq += 1;
        openTaskSeq += 1;
        mode.value = 'new';
        activeCase.value = null;
        activeProgressId.value = '';
        fetchedTaskDetail.value = null;
      }
      showCreateModal.value = true;
      void loadLinkedUnpack(unpackId);
    } else if (mode.value === 'new') {
      releaseLinkedUnpack();
    }
  },
);

watch(
  () => [
    route.query.fromProject,
    route.query.fromRun,
    route.query.fromDeliveryRecord,
    route.query.fromDeliveryOutput,
  ],
  () => {
    const params = getHandoffQueryParams();
    if (params) {
      if (mode.value !== 'new') {
        openCaseSeq += 1;
        openTaskSeq += 1;
        mode.value = 'new';
        activeCase.value = null;
        activeProgressId.value = '';
        fetchedTaskDetail.value = null;
        if (route.params.caseId || route.params.progressId) {
          void router.replace({ path: '/audit', query: { ...route.query } });
        }
      }
      showCreateModal.value = true;
      void loadLinkedHandoffFromQuery();
      return;
    }
    if (hasHandoffQuery()) {
      if (mode.value === 'new') void loadLinkedHandoffFromQuery();
      return;
    }
    if (linkedHandoff.value || linkedHandoffLoading.value) {
      resetLinkedHandoffState();
    }
  },
);

watch(currentTaskCard, (card) => {
  if (mode.value === 'task' && card && card.isCompleted && card.task.case_id) {
    void transitionCompletedTaskToCase(card.task);
  }
});

watch(lastCompletedEvent, async (ev) => {
  if (!ev) return;
  void loadCases();
  if (mode.value === 'task' && ev.progressId === activeProgressId.value && ev.caseId) {
    await transitionCompletedTaskToCase({
      progress_id: ev.progressId,
      case_id: ev.caseId,
      audit_id: ev.auditId,
    });
    return;
  }
  if (mode.value === 'detail' && activeCase.value) {
    const currentCaseId = activeCase.value.case.case_id;
    if (ev.mode === 'revision' && ev.caseId === currentCaseId) {
      await openCase(currentCaseId, ev.auditId || undefined);
    }
  }
});

onMounted(async () => {
  window.addEventListener('keydown', onCreateModalKeydown);
  document.addEventListener('click', onExportMenuOutsideClick);
  void syncActiveTasks();
  await Promise.all([loadCapabilities(), loadCases()]);
  const pid = route.params.progressId;
  const cid = route.params.caseId;
  if (typeof pid === 'string' && pid.trim()) {
    await openTaskDetail(pid.trim(), false);
  } else if (typeof cid === 'string' && cid) {
    const aid =
      typeof route.query.audit_id === 'string' && route.query.audit_id.trim()
        ? route.query.audit_id.trim()
        : undefined;
    await openCase(cid, aid);
  } else if (typeof route.query.fromUnpack === 'string' && route.query.fromUnpack.trim()) {
    showCreateModal.value = true;
    await loadLinkedUnpack(route.query.fromUnpack.trim());
  }
  if (mode.value === 'new' && hasHandoffQuery()) {
    showCreateModal.value = true;
    await loadLinkedHandoffFromQuery();
  }
});

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onCreateModalKeydown);
  document.removeEventListener('click', onExportMenuOutsideClick);
});

// NOTE: Background polling and clock belong to the shared standaloneAuditTasks store
// and intentionally survive route changes.
</script>

<template>
  <div class="stack-md">
    <!-- =====================================================================
         MODE A: STANDALONE AUDIT LIST-FIRST WORKBENCH (MATCHING /app/projects)
         ===================================================================== -->
    <template v-if="mode === 'new'">
      <header class="page-header" style="margin-bottom: 0">
        <div>
          <div class="breadcrumb">标书工作台 / 成品标书审核</div>
          <h1 class="page-title">成品标书审核</h1>
          <p class="page-subtitle">
            免建公司档案库，直接上传成品标书体检；自动排查废标红线、扫描证照与业绩合适性。
          </p>
        </div>

        <div class="header-actions">
          <div class="audit-clean-status">
            <span
              class="status-dot-pill"
              :class="isOcrReady ? 'is-ok' : 'is-muted'"
              :title="caps?.ocr_label || '识图状态'"
            >
              <i />
              {{ ocrEnginePillLabel }}
            </span>
            <span
              class="status-dot-pill"
              :class="caps?.wps_configured ? 'is-ok' : 'is-muted'"
              :title="caps?.wps_configured ? '自动更新目录页码并导出目录更新版 PDF 已就绪' : (caps?.wps_reason || '目录自动更新尚未就绪')"
            >
              <i />
              {{ caps?.wps_configured ? '目录自动更新就绪' : '目录自动更新未就绪' }}
            </span>
          </div>
          <button
            type="button"
            class="btn btn-secondary"
            :disabled="loadingList"
            @click="refreshAll"
          >
            <Icon name="refresh" :size="15" />
            <span>刷新</span>
          </button>
          <button type="button" class="btn btn-primary" @click="openCreateModal">
            <Icon name="plus" :size="15" />
            <span>{{ hasStagedHandoff ? '继续已带入审标' : '新建标书审核' }}</span>
          </button>
        </div>
      </header>

      <!-- Persistent Background/Live Audit Tasks (survives route switch & refresh) -->
      <section v-if="visibleTaskCards.length" class="audit-task-stack" aria-label="审标任务进度与结果">
        <template v-for="card in visibleTaskCards" :key="card.task.progress_id">
          <div v-if="card.isRunning" class="live-progress-panel" role="status" aria-live="polite">
            <div class="live-progress-head">
              <div class="live-progress-title">
                <span class="spinner" />
                <span class="task-title-text">{{ card.displayTitle }}</span>
                <span class="task-mode-pill">{{ card.modeLabel }}</span>
              </div>
              <div class="live-progress-meta mono">
                <span class="live-progress-pct">{{ card.task.percent ?? 0 }}%</span>
                <span class="live-progress-sep">·</span>
                <span>已用 {{ card.elapsedLabel }}</span>
                <button
                  type="button"
                  class="btn btn-soft btn-sm"
                  style="margin-left: 8px; padding: 2px 9px; font-size: 12px"
                  @click="openTaskDetail(card.task.progress_id)"
                >
                  进入详情页
                </button>
              </div>
            </div>

            <div class="task-sub-line">
              <span v-if="card.task.bid_filename" class="mono task-file-name">{{ card.task.bid_filename }}</span>
              <span class="task-persist-hint">后台持续执行中，切页或刷新不会中断</span>
            </div>

            <div class="live-progress-bar">
              <div
                class="live-progress-fill"
                :style="{ width: `${Math.max(4, Math.min(100, card.task.percent ?? 4))}%` }"
              />
            </div>

            <div v-if="card.task.label || card.task.detail" class="live-progress-detail">
              <span v-if="card.task.label">{{ card.task.label }}</span>
              <span v-if="card.task.detail" class="task-detail-sub">{{ card.task.detail }}</span>
            </div>
            <div v-if="card.task.poll_error" class="task-result-error" style="font-size: 12px; margin-top: 4px">
              {{ card.task.poll_error }}
            </div>

            <div
              v-if="
                card.task.phase === 'ocr' ||
                Number(card.task.ocr_total ?? 0) > 0 ||
                Number(card.task.ocr_done ?? 0) > 0
              "
              class="task-ocr-line mono"
            >
              <span>扫描图识别：{{ card.task.ocr_done ?? 0 }} / {{ card.task.ocr_total ?? 0 }} 页</span>
              <span v-if="Number(card.task.ocr_cached ?? 0) > 0"> · 复用缓存 {{ card.task.ocr_cached }} 页</span>
            </div>

            <div v-if="card.task.steps && card.task.steps.length" class="live-step-grid">
              <div
                v-for="st in card.task.steps"
                :key="st.key"
                class="live-step-item"
                :class="`is-${st.status}`"
              >
                <div class="live-step-top">
                  <span class="live-step-dot">
                    <Icon v-if="st.status === 'done'" name="check" :size="11" />
                    <span v-else-if="st.status === 'running'" class="live-step-pulse" />
                  </span>
                  <span class="live-step-name">{{ st.label }}</span>
                  <span class="live-step-badge">{{ progressStepBadge(st.status) }}</span>
                </div>
                <div v-if="st.detail" class="live-step-detail">{{ st.detail }}</div>
              </div>
            </div>

            <div
              v-if="
                card.task.phase === 'llm' ||
                card.llmModules.some((m) => m.status === 'running' || m.status === 'done')
              "
              class="live-llm-chips"
            >
              <span class="live-llm-label">深度核验进度：</span>
              <span
                v-for="m in card.llmModules"
                :key="m.key"
                class="live-llm-chip"
                :class="`is-${m.status}`"
                :title="m.detail || m.name"
              >
                <i />
                <span>{{ m.name }}</span>
                <em>{{ llmChipBadge(m) }}</em>
              </span>
            </div>
          </div>

          <div
            v-else-if="card.isCompleted"
            class="audit-task-result is-completed"
            :class="{ 'is-fresh': card.isFresh }"
          >
            <div class="task-result-main">
              <span class="task-result-icon is-completed">
                <Icon name="check" :size="14" />
              </span>
              <div class="task-result-text">
                <div class="task-result-title">
                  <span class="task-title-text">{{ card.displayTitle }}</span>
                  <span class="task-mode-pill">{{ card.modeLabel }}</span>
                  <span v-if="card.task.version_no" class="badge badge-muted mono">v{{ card.task.version_no }}</span>
                  <span
                    v-if="card.task.overall_status"
                    class="badge"
                    :class="statusClass(card.task.overall_status)"
                  >
                    {{ statusLabel(card.task.overall_status) }}
                  </span>
                </div>
                <div class="task-result-meta">
                  <span>
                    红线
                    <strong :style="{ color: (card.task.blocker_count ?? 0) > 0 ? 'var(--danger)' : undefined }">
                      {{ card.task.blocker_count ?? 0 }}
                    </strong>
                  </span>
                  <span>预警 <strong>{{ card.task.warning_count ?? 0 }}</strong></span>
                  <span class="mono">总耗时 {{ card.elapsedLabel }}</span>
                </div>
              </div>
            </div>
            <div class="task-result-actions">
              <button
                type="button"
                class="btn btn-primary btn-sm"
                :disabled="!card.task.case_id"
                @click="openTaskReport(card.task)"
              >
                立即查看报告
              </button>
              <button
                type="button"
                class="btn btn-ghost btn-sm task-close-btn"
                title="关闭此任务卡片"
                aria-label="关闭"
                @click="closeTaskCard(card.task)"
              >
                <Icon name="x" :size="14" />
              </button>
            </div>
          </div>

          <div v-else class="audit-task-result is-failed">
            <div class="task-result-main">
              <span class="task-result-icon is-failed">
                <Icon name="alert" :size="14" />
              </span>
              <div class="task-result-text">
                <div class="task-result-title">
                  <span class="task-title-text">{{ card.displayTitle }}</span>
                  <span class="task-mode-pill">{{ card.modeLabel }}</span>
                  <span class="badge badge-danger">审核失败</span>
                </div>
                <div class="task-result-error">{{ card.task.error || '后台审核中断，请稍后重试' }}</div>
                <div class="task-result-meta">
                  <span class="mono">耗时 {{ card.elapsedLabel }}</span>
                </div>
              </div>
            </div>
            <div class="task-result-actions">
              <button
                type="button"
                class="btn btn-ghost btn-sm task-close-btn"
                title="关闭此任务卡片"
                aria-label="关闭"
                @click="closeTaskCard(card.task)"
              >
                <Icon name="x" :size="14" />
              </button>
            </div>
          </div>
        </template>
      </section>

      <!-- Full-Width Audit History Table Card -->
      <section class="card" aria-label="审标历史记录">
        <div class="card-header">
          <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
            <h2 class="card-title">
              <span>审标记录</span>
              <span class="badge badge-muted mono">{{ cases.length }}</span>
            </h2>
            <div v-if="cases.length" class="chip-row">
              <button
                type="button"
                class="chip"
                :class="{ active: statusFilter === 'all' }"
                @click="statusFilter = 'all'"
              >
                全部
              </button>
              <button
                type="button"
                class="chip"
                :class="{ active: statusFilter === 'fail' }"
                @click="statusFilter = 'fail'"
              >
                红线（{{ caseStatusCounts.fail }}）
              </button>
              <button
                type="button"
                class="chip"
                :class="{ active: statusFilter === 'warning' }"
                @click="statusFilter = 'warning'"
              >
                预警（{{ caseStatusCounts.warning }}）
              </button>
              <button
                type="button"
                class="chip"
                :class="{ active: statusFilter === 'pass' }"
                @click="statusFilter = 'pass'"
              >
                零发现（{{ caseStatusCounts.pass }}）
              </button>
            </div>
          </div>

          <input
            v-model="caseSearch"
            type="search"
            class="input"
            style="width: 260px"
            placeholder="搜索项目或文件名…"
          />
        </div>

        <div v-if="selectableFilteredCases.length || selectedCaseCount > 0" class="batch-harvest-bar">
          <span class="subtle" style="font-size: 12.5px">
            勾选多份审标记录，可将推荐证明原件批量沉淀至公司档案库（单次最多 20 份）
          </span>
          <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
            <button
              v-if="selectedCaseCount > 0"
              type="button"
              class="btn btn-ghost btn-sm"
              @click="clearSelectedCases"
            >
              清空选择
            </button>
            <button
              type="button"
              class="btn btn-sm"
              :class="selectedCaseCount > 0 ? 'btn-primary' : 'btn-secondary'"
              :disabled="selectedCaseCount === 0 || batchHarvestLoading"
              @click="openBatchHarvestModal"
            >
              <Icon name="library" :size="14" />
              <span>{{ selectedCaseCount > 0 ? `批量沉淀入库（已选 ${selectedCaseCount} 份）` : '批量沉淀入库' }}</span>
            </button>
          </div>
        </div>

        <div v-if="loadingList" class="empty-state">
          <span class="spinner" /> 正在加载审标记录…
        </div>

        <div v-else-if="!cases.length" class="empty-state">
          <div style="font-weight: 700; color: var(--ink-primary); margin-bottom: 6px; font-size: 15px">
            暂无审标记录
          </div>
          <div style="margin-bottom: 16px">
            点击“新建标书审核”上传标书即可自动留存历史版本；线下改稿可上传 v2 / v3 复审，未变动的扫描图将自动复用上次识别结果。
          </div>
          <button type="button" class="btn btn-primary" @click="openCreateModal">
            <Icon name="plus" :size="15" />
            <span>立即新建审标</span>
          </button>
        </div>

        <div v-else-if="!filteredCases.length" class="empty-state">
          <div style="font-weight: 600; color: var(--ink-primary); margin-bottom: 6px; font-size: 14px">
            当前筛选条件下没有匹配的审标记录
          </div>
          <button type="button" class="btn btn-secondary btn-sm" style="margin-top: 8px" @click="resetCaseFilters">
            重置筛选
          </button>
        </div>

        <div v-else class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th style="width: 40px" @click.stop>
                  <span title="全选当前筛选列表内可沉淀的记录">
                    <Checkbox
                      :checked="allSelectableSelected"
                      :indeterminate="someSelectableSelected && !allSelectableSelected"
                      :disabled="!selectableFilteredCases.length"
                      aria-label="全选可沉淀的审标记录"
                      @update:checked="(v) => toggleSelectAllCases(Boolean(v))"
                    />
                  </span>
                </th>
                <th style="width: 34%">审标案件与文件</th>
                <th>版本</th>
                <th>体检结论</th>
                <th>业绩合适性初筛</th>
                <th>最近更新</th>
                <th style="text-align: right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="item in filteredCases"
                :key="item.case_id"
                class="clickable"
                @click="openCase(item.case_id)"
              >
                <td style="width: 40px" @click.stop>
                  <span
                    :title="
                      isCaseBatchDisabled(item)
                        ? caseBatchDisabledTitle(item)
                        : '勾选后可批量沉淀本标书的推荐证明原件'
                    "
                  >
                    <Checkbox
                      :checked="Boolean(selectedCaseIds[item.case_id])"
                      :disabled="isCaseBatchDisabled(item)"
                      @update:checked="(v) => toggleCaseSelection(item.case_id, Boolean(v))"
                    />
                  </span>
                </td>
                <td>
                  <div class="case-row-title">
                    <span>{{ item.title }}</span>
                    <span v-if="item.has_tender" class="badge badge-info" style="font-size: 11px; padding: 1px 7px">
                      {{ (item.tender_file_count || 1) > 1 ? `含 ${item.tender_file_count} 份招标` : '含招标对照' }}
                    </span>
                    <span
                      v-if="item.harvest_status === 'full'"
                      class="badge badge-success"
                      style="font-size: 11px; padding: 1px 7px"
                      :title="caseFullHarvestTitle(item)"
                    >
                      {{ item.harvested_via_same_source ? '同原件已入库' : '已入库' }}
                      <template v-if="(item.harvested_material_count ?? 0) > 0">
                        （{{ item.harvested_material_count }}项）
                      </template>
                    </span>
                    <span
                      v-else-if="item.harvest_status === 'partial'"
                      class="badge badge-info"
                      style="font-size: 11px; padding: 1px 7px"
                      title="部分推荐原件已沉淀入公司档案库，可勾选继续补录或进入报告详情操作"
                    >
                      已入 {{ item.harvested_material_count ?? 0 }} 项
                    </span>
                    <span
                      v-if="item.owner_username && item.owner_user_id !== user?.user_id"
                      class="badge badge-muted"
                      style="font-size: 11px; padding: 1px 7px"
                    >
                      {{ item.owner_username }}
                    </span>
                  </div>
                  <div class="subtle mono" style="font-size: 12px; margin-top: 2px">
                    {{ item.latest_audit?.original_filename || '—' }}
                    <template v-if="item.tender_code"> · 编号 {{ item.tender_code }}</template>
                  </div>
                </td>
                <td class="mono">
                  <span class="badge badge-muted">v{{ item.version_count || 1 }}</span>
                </td>
                <td>
                  <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
                    <span class="badge" :class="statusClass(item.latest_audit?.overall_status)">
                      {{ statusLabel(item.latest_audit?.overall_status) }}
                    </span>
                    <span v-if="item.latest_audit" class="subtle" style="font-size: 12px">
                      红线 {{ item.latest_audit.blocker_count }} · 预警 {{ item.latest_audit.warning_count }}
                    </span>
                  </div>
                </td>
                <td>
                  <template v-if="item.latest_audit && item.latest_audit.perf_total > 0">
                    <span style="font-weight: 600">{{ item.latest_audit.perf_total }} 项</span>
                    <span class="subtle" style="font-size: 12px; margin-left: 6px">
                      初筛符合（待核） {{ item.latest_audit.perf_pass }} · 不符 {{ item.latest_audit.perf_unqualified }}
                    </span>
                  </template>
                  <span v-else class="subtle" style="font-size: 12px">未检出业绩</span>
                </td>
                <td class="subtle mono" style="font-size: 12px; white-space: nowrap">
                  {{ item.updated_at ? formatTime(item.updated_at) : '—' }}
                </td>
                <td style="text-align: right; white-space: nowrap" @click.stop>
                  <button type="button" class="btn btn-secondary btn-sm" @click="openCase(item.case_id)">
                    查看报告
                  </button>
                  <button
                    v-if="item.owner_user_id === user?.user_id"
                    type="button"
                    class="btn btn-ghost btn-sm"
                    style="margin-left: 4px"
                    title="归档移除"
                    @click="handleArchiveCase(item)"
                  >
                    <Icon name="trash" :size="14" />
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </template>

    <!-- =====================================================================
         MODE B-PENDING: NEW AUDIT IN-PROGRESS / FAILED DETAIL VIEW
         ===================================================================== -->
    <template v-else-if="mode === 'task'">
      <header class="page-header" style="margin-bottom: 0">
        <div style="min-width: 0">
          <div class="breadcrumb">
            <a href="#" @click.prevent="startNewAudit">成品标书审核中心</a>
            <span>/</span>
            <span>{{ currentTaskCard?.displayTitle || '审标任务进度' }}</span>
          </div>
          <h1 class="page-title" style="word-break: break-word">
            {{ currentTaskCard?.displayTitle || '成品标书审核进度' }}
          </h1>
          <p class="page-subtitle">
            <span v-if="currentTaskCard?.task.bid_filename" class="mono">
              {{ currentTaskCard.task.bid_filename }} ·
            </span>
            <span>后台持续执行中，切页或刷新浏览器不会中断，完成后将自动展示完整审标报告。</span>
          </p>
        </div>

        <div class="header-actions">
          <button type="button" class="btn btn-secondary btn-sm" @click="startNewAudit">
            <Icon name="chevron-left" :size="14" />
            <span>返回列表</span>
          </button>
        </div>
      </header>

      <div v-if="loadingTaskDetail && !currentTaskCard" class="card">
        <div class="empty-state">
          <span class="spinner" /> 正在同步审标任务进度…
        </div>
      </div>

      <template v-else-if="currentTaskCard">
        <div v-if="currentTaskCard.isRunning" class="live-progress-panel" role="status" aria-live="polite">
          <div class="live-progress-head">
            <div class="live-progress-title">
              <span class="spinner" />
              <span class="task-title-text">{{ currentTaskCard.task.label || '正在执行成品标书审核…' }}</span>
              <span class="task-mode-pill">{{ currentTaskCard.modeLabel }}</span>
            </div>
            <div class="live-progress-meta mono">
              <span class="live-progress-pct">{{ currentTaskCard.task.percent ?? 0 }}%</span>
              <span class="live-progress-sep">·</span>
              <span>已用 {{ currentTaskCard.elapsedLabel }}</span>
            </div>
          </div>

          <div class="task-sub-line">
            <span v-if="currentTaskCard.task.bid_filename" class="mono task-file-name">
              {{ currentTaskCard.task.bid_filename }}
            </span>
            <span class="task-persist-hint">后台持续执行中，切页或刷新不会中断</span>
          </div>

          <div class="live-progress-bar">
            <div
              class="live-progress-fill"
              :style="{ width: `${Math.max(4, Math.min(100, currentTaskCard.task.percent ?? 4))}%` }"
            />
          </div>

          <div v-if="currentTaskCard.task.detail" class="live-progress-detail">
            <span>{{ currentTaskCard.task.detail }}</span>
          </div>
          <div v-if="currentTaskCard.task.poll_error" class="task-result-error" style="font-size: 12px; margin-top: 4px">
            {{ currentTaskCard.task.poll_error }}
          </div>

          <div
            v-if="
              currentTaskCard.task.phase === 'ocr' ||
              Number(currentTaskCard.task.ocr_total ?? 0) > 0 ||
              Number(currentTaskCard.task.ocr_done ?? 0) > 0
            "
            class="task-ocr-line mono"
          >
            <span>扫描图识别：{{ currentTaskCard.task.ocr_done ?? 0 }} / {{ currentTaskCard.task.ocr_total ?? 0 }} 页</span>
            <span v-if="Number(currentTaskCard.task.ocr_cached ?? 0) > 0">
              · 复用缓存 {{ currentTaskCard.task.ocr_cached }} 页
            </span>
          </div>

          <div v-if="currentTaskCard.task.steps && currentTaskCard.task.steps.length" class="live-step-grid">
            <div
              v-for="st in currentTaskCard.task.steps"
              :key="st.key"
              class="live-step-item"
              :class="`is-${st.status}`"
            >
              <div class="live-step-top">
                <span class="live-step-dot">
                  <Icon v-if="st.status === 'done'" name="check" :size="11" />
                  <span v-else-if="st.status === 'running'" class="live-step-pulse" />
                </span>
                <span class="live-step-name">{{ st.label }}</span>
                <span class="live-step-badge">{{ progressStepBadge(st.status) }}</span>
              </div>
              <div v-if="st.detail" class="live-step-detail">{{ st.detail }}</div>
            </div>
          </div>

          <div
            v-if="
              currentTaskCard.task.phase === 'llm' ||
              currentTaskCard.llmModules.some((m) => m.status === 'running' || m.status === 'done')
            "
            class="live-llm-chips"
          >
            <span class="live-llm-label">深度核验进度：</span>
            <span
              v-for="m in currentTaskCard.llmModules"
              :key="m.key"
              class="live-llm-chip"
              :class="`is-${m.status}`"
              :title="m.detail || m.name"
            >
              <i />
              <span>{{ m.name }}</span>
              <em>{{ progressStepBadge(m.status) }}</em>
            </span>
          </div>
        </div>

        <div v-else-if="currentTaskCard.isCompleted" class="card">
          <div class="empty-state">
            <span class="spinner" /> 审核已完成，正在打开完整审标报告…
          </div>
        </div>

        <div v-else class="card">
          <div class="card-body stack-md">
            <div class="banner banner-danger">
              <Icon name="alert" :size="16" style="margin-top: 2px; flex-shrink: 0" />
              <div>
                <div style="font-weight: 700; margin-bottom: 4px">本次成品标书审核未能完成</div>
                <div>{{ currentTaskCard.task.error || '后台审核中断，请检查文件是否加密或损坏后重试。' }}</div>
              </div>
            </div>
            <div style="display: flex; gap: 10px; flex-wrap: wrap">
              <button type="button" class="btn btn-primary" @click="reuploadFromFailedTask(currentTaskCard.task)">
                <Icon name="plus" :size="15" />
                <span>返回重新上传</span>
              </button>
              <button type="button" class="btn btn-secondary" @click="startNewAudit">
                返回审标列表
              </button>
            </div>
          </div>
        </div>
      </template>

      <div v-else class="card">
        <div class="empty-state">
          <div style="font-weight: 700; color: var(--ink-primary); margin-bottom: 6px; font-size: 15px">
            未找到该审标进度记录
          </div>
          <div style="margin-bottom: 16px">
            该任务可能已完成并归档至审标列表，或进度记录已过期，请返回列表查看最新审标报告。
          </div>
          <button type="button" class="btn btn-primary" @click="startNewAudit">
            返回审标列表
          </button>
        </div>
      </div>
    </template>

    <!-- =====================================================================
         MODE B: AUDIT CASE DETAIL & MULTI-TAB EXECUTIVE REPORT
         ===================================================================== -->
    <template v-else>
      <div v-if="loadingDetail && !activeCase" class="card">
        <div class="card-body">
          <div class="empty-inline">
            <span class="spinner" />
            <span>正在加载审标报告…</span>
          </div>
        </div>
      </div>

      <template v-else-if="activeCase && activeAudit">
        <!-- Detail Top Bar -->
        <header class="page-header detail-header" style="margin-bottom: 0">
          <div style="min-width: 0">
            <div class="breadcrumb">
              <a href="#" @click.prevent="startNewAudit">成品标书审核中心</a>
              <span>/</span>
              <span>{{ activeCase.case.title }}</span>
            </div>
            <h1 class="page-title" style="word-break: break-word">{{ activeCase.case.title }}</h1>
            <p class="page-subtitle detail-subtitle">
              <span v-if="activeCase.case.tender_code" class="mono">编号 {{ activeCase.case.tender_code }} · </span>
              <span v-if="activeCase.case.has_tender">
                关联招标：{{ activeCase.case.tender_filename }}
                <template v-if="(activeCase.case.tender_file_count || 1) > 1">
                  等 {{ activeCase.case.tender_file_count }} 份
                </template>
              </span>
              <span v-else>独立审标（未上传招标文件对照）</span>
              <span class="detail-assistive-note"> · 自动检查仅供参考，请对照投标原件与招标要求复核</span>
            </p>
          </div>

          <div class="header-actions">
            <button type="button" class="btn btn-secondary btn-sm" @click="startNewAudit">
              <Icon name="chevron-left" :size="14" />
              <span>返回列表</span>
            </button>
            <a
              class="btn btn-secondary btn-sm"
              :href="api.standaloneAuditFileUrl(activeCase.case.case_id, activeAudit.audit_id, 'source_file')"
              @click.prevent="
                handleDownloadFile(
                  api.standaloneAuditFileUrl(activeCase.case.case_id, activeAudit.audit_id, 'source_file'),
                  auditDownloadFallback('source_file'),
                )
              "
            >
              <Icon name="download" :size="14" />
              <span>原上传稿</span>
            </a>
            <div ref="exportMenuRef" class="audit-export-dropdown">
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                :disabled="Boolean(exportingFormat)"
                :aria-expanded="exportMenuOpen"
                title="导出当前版本的完整审标结果（支持 Word 审标报告与 Excel 整改清单）"
                @click.stop="exportMenuOpen = !exportMenuOpen"
              >
                <span v-if="exportingFormat" class="spinner" style="width: 12px; height: 12px" />
                <Icon v-else name="file" :size="14" />
                <span>{{ exportingFormat ? '正在导出…' : '导出审标结果' }}</span>
                <Icon :name="exportMenuOpen ? 'arrow-up' : 'arrow-down'" :size="11" />
              </button>
              <div v-if="exportMenuOpen" class="audit-export-menu" role="menu">
                <button
                  type="button"
                  class="audit-export-item"
                  role="menuitem"
                  @click="handleExportAuditReport('docx')"
                >
                  <div class="audit-export-item-title">
                    <span>Word 审标报告</span>
                    <span class="audit-export-ext mono">.docx</span>
                  </div>
                  <div class="audit-export-item-sub">完整图文排版、分级卡片与核验依据，适合传阅汇报和归档</div>
                </button>
                <button
                  type="button"
                  class="audit-export-item"
                  role="menuitem"
                  @click="handleExportAuditReport('xlsx')"
                >
                  <div class="audit-export-item-title">
                    <span>Excel 整改跟踪清单</span>
                    <span class="audit-export-ext mono">.xlsx</span>
                  </div>
                  <div class="audit-export-item-sub">4 张分表、冻结表头与自动筛选，含定位词和整改列，适合多人分工打勾</div>
                </button>
              </div>
            </div>
            <a
              v-if="activeAudit.has_refreshed_docx"
              class="btn btn-secondary btn-sm"
              :href="api.standaloneAuditFileUrl(activeCase.case.case_id, activeAudit.audit_id, 'refreshed_docx')"
              @click.prevent="
                handleDownloadFile(
                  api.standaloneAuditFileUrl(activeCase.case.case_id, activeAudit.audit_id, 'refreshed_docx'),
                  auditDownloadFallback('refreshed_docx'),
                )
              "
            >
              <Icon name="download" :size="14" />
              <span>目录 Word</span>
            </a>
            <a
              v-if="activeAudit.has_refreshed_pdf"
              class="btn btn-secondary btn-sm"
              :href="api.standaloneAuditFileUrl(activeCase.case.case_id, activeAudit.audit_id, 'refreshed_pdf')"
              @click.prevent="
                handleDownloadFile(
                  api.standaloneAuditFileUrl(activeCase.case.case_id, activeAudit.audit_id, 'refreshed_pdf'),
                  auditDownloadFallback('refreshed_pdf'),
                )
              "
            >
              <Icon name="download" :size="14" />
              <span>目录 PDF</span>
            </a>
            <button
              v-if="activeAudit"
              type="button"
              class="btn btn-soft btn-sm"
              title="将本次核验通过的证照、业绩与人员原件自动去重沉淀到公司公共档案库"
              @click="openHarvestModal"
            >
              <Icon name="library" :size="14" />
              <span>沉淀入公司库</span>
            </button>
            <button v-if="isCaseOwner" type="button" class="btn btn-primary btn-sm" @click="openRevisionModal">
              <Icon name="upload" :size="14" />
              <span>上传修订版复审</span>
            </button>
          </div>
        </header>

        <!-- Compact Background Audit Task Strip (revision review or any running task) -->
        <section v-if="detailTaskCards.length" class="detail-task-stack" aria-label="后台审标任务进度">
          <template v-for="card in detailTaskCards" :key="`detail-${card.task.progress_id}`">
            <div v-if="card.isRunning" class="live-progress-panel is-compact detail-task-card" role="status" aria-live="polite">
              <div class="live-progress-head">
                <div class="live-progress-title">
                  <span class="spinner" />
                  <span class="task-title-text">{{ card.modeLabel }} · {{ card.displayTitle }}</span>
                </div>
                <div class="live-progress-meta mono">
                  <span class="live-progress-pct">{{ card.task.percent ?? 0 }}%</span>
                  <span class="live-progress-sep">·</span>
                  <span>已用 {{ card.elapsedLabel }}</span>
                </div>
              </div>
              <div class="live-progress-bar">
                <div
                  class="live-progress-fill"
                  :style="{ width: `${Math.max(4, Math.min(100, card.task.percent ?? 4))}%` }"
                />
              </div>
              <div class="task-compact-foot">
                <span class="live-progress-detail">{{ card.task.label || '后台持续执行中…' }}</span>
                <span class="task-persist-hint">切页或刷新不会中断</span>
              </div>
              <div v-if="card.task.poll_error" class="task-result-error" style="font-size: 12px; margin-top: 4px">
                {{ card.task.poll_error }}
              </div>
            </div>

            <div v-else class="audit-task-result is-completed is-compact">
              <div class="task-result-main">
                <span class="task-result-icon is-completed">
                  <Icon name="check" :size="13" />
                </span>
                <div class="task-result-text">
                  <div class="task-result-title">
                    <span class="task-title-text">{{ card.modeLabel }} · {{ card.displayTitle }}</span>
                    <span v-if="card.task.version_no" class="badge badge-muted mono">v{{ card.task.version_no }}</span>
                  </div>
                  <div class="task-result-meta">
                    <span>红线 {{ card.task.blocker_count ?? 0 }} · 预警 {{ card.task.warning_count ?? 0 }}</span>
                    <span class="mono">总耗时 {{ card.elapsedLabel }}</span>
                  </div>
                </div>
              </div>
              <div class="task-result-actions">
                <button type="button" class="btn btn-primary btn-sm" @click="openTaskReport(card.task)">
                  切换查看新版本
                </button>
                <button
                  type="button"
                  class="btn btn-ghost btn-sm task-close-btn"
                  title="关闭"
                  aria-label="关闭"
                  @click="closeTaskCard(card.task)"
                >
                  <Icon name="x" :size="14" />
                </button>
              </div>
            </div>
          </template>
        </section>

        <div v-if="activeCaseRevisionRunning" class="banner banner-warning" role="status">
          <Icon name="alert" :size="15" style="margin-top: 2px; flex-shrink: 0" />
          <span>正在复审新版本，以下暂为历史版本结果；可查看上方任务进度，完成后会提示切换至新版本。</span>
        </div>

        <!-- Clean Focus Metric Bar (Single Scannable Entry Point) -->
        <section v-if="verdictHeroMeta" class="audit-focus-bar">
          <div class="audit-focus-metrics">
            <button
              type="button"
              class="focus-metric is-danger"
              :class="{ active: activeTab === 'checks' && severityFilter === 'blocker', 'is-zero': activeAudit.blocker_count === 0 }"
              @click="activeTab = 'checks'; toggleSeverityFilter('blocker')"
            >
              <span class="focus-metric-num mono">{{ activeAudit.blocker_count }}</span>
              <span class="focus-metric-label">红线阻断</span>
            </button>
            <button
              type="button"
              class="focus-metric is-warning"
              :class="{ active: activeTab === 'checks' && severityFilter === 'warning', 'is-zero': activeAudit.warning_count === 0 }"
              @click="activeTab = 'checks'; toggleSeverityFilter('warning')"
            >
              <span class="focus-metric-num mono">{{ activeAudit.warning_count }}</span>
              <span class="focus-metric-label">风险预警</span>
            </button>
            <button
              type="button"
              class="focus-metric is-info"
              :class="{ active: activeTab === 'checks' && severityFilter === 'info', 'is-zero': activeAudit.info_count === 0 }"
              @click="activeTab = 'checks'; toggleSeverityFilter('info')"
            >
              <span class="focus-metric-num mono">{{ activeAudit.info_count }}</span>
              <span class="focus-metric-label">辅助提示</span>
            </button>
          </div>

          <div class="audit-focus-side">
            <div class="audit-focus-facts mono">
              <span>{{ activeAudit.page_count ? `${activeAudit.page_count} 页` : activeAudit.source_format.toUpperCase() }}</span>
              <span>·</span>
              <span>识图 {{ activeProof?.ocr?.recognized_count ?? 0 }} 张</span>
              <template v-if="activeAudit.perf_total > 0">
                <span>·</span>
                <button type="button" class="report-meta-link" @click="activeTab = 'proofs'">
                  {{ activeAudit.perf_total }} 项业绩
                </button>
              </template>
            </div>
            <div v-if="activeCase.versions.length > 1" class="report-ver-pills">
              <button
                v-for="ver in activeCase.versions"
                :key="ver.audit_id"
                type="button"
                class="report-ver-btn"
                :class="{ active: ver.audit_id === activeAudit.audit_id }"
                @click="openCase(activeCase.case.case_id, ver.audit_id)"
              >
                <span class="mono">v{{ ver.version_no }}</span>
              </button>
            </div>
            <span v-else class="focus-ver-tag mono">v{{ activeAudit.version_no }}</span>
          </div>
        </section>

        <!-- Clean 3-Tab Bar -->
        <nav class="tabs audit-detail-tabs" style="margin-bottom: 0" aria-label="审标报告维度">
          <button type="button" class="tab-btn" :class="{ active: activeTab === 'checks' }" @click="activeTab = 'checks'">
            <span>待处理问题</span>
            <span class="tab-count mono">{{ activeReport?.findings?.length ?? 0 }}</span>
          </button>
          <button type="button" class="tab-btn" :class="{ active: activeTab === 'proofs' }" @click="activeTab = 'proofs'">
            <span>业绩与证明明细</span>
            <span class="tab-count mono">{{ proofDetailTotalCount }}</span>
          </button>
          <button type="button" class="tab-btn" :class="{ active: activeTab === 'tender' }" @click="activeTab = 'tender'">
            <span>招标对照条件</span>
          </button>
        </nav>

        <!-- TAB 1: Focused Editorial Checklist -->
        <div v-if="activeTab === 'checks'" class="stack-md">
          <!-- Single Compact Collapsible Scope & Unverified Bar -->
          <div
            v-if="unverifiedItems.length || llmDegradedNotice || activeProof?.reference_date_note"
            class="scope-strip"
            :class="{ 'is-warn': scopeNoticeHasWarning }"
          >
            <button type="button" class="scope-strip-head" @click="showScopeNotes = !showScopeNotes">
              <span class="scope-strip-left">
                <Icon :name="scopeNoticeHasWarning ? 'alert' : 'shield'" :size="14" style="flex-shrink: 0" />
                <span class="scope-strip-text">{{ scopeNoticeSummary }}</span>
              </span>
              <span class="scope-strip-toggle">
                {{ showScopeNotes ? '收起说明' : '查看边界说明' }}
                <Icon :name="showScopeNotes ? 'arrow-up' : 'arrow-down'" :size="12" />
              </span>
            </button>
            <div v-if="showScopeNotes" class="scope-strip-body">
              <div v-for="u in unverifiedItems" :key="u.key" class="scope-strip-row">
                <span class="scope-state-tag" :class="`tone-${u.tone}`">{{ u.state }}</span>
                <div>
                  <strong>{{ u.label }}：</strong>{{ u.reason }}
                </div>
              </div>
              <div v-if="llmDegradedNotice" class="scope-strip-row">
                <span class="scope-state-tag tone-warning">核验降级</span>
                <div>{{ llmDegradedNotice }}</div>
              </div>
              <div v-if="activeProof?.reference_date_note" class="scope-strip-row">
                <span class="scope-state-tag tone-info">基准日期</span>
                <div>{{ activeProof.reference_date_note }}</div>
              </div>
            </div>
          </div>

          <!-- Slim Single-Row Category Filter (Only when needed) -->
          <div v-if="issueChecks.length > 1 || severityFilter !== 'all'" class="audit-filter-bar">
            <div class="chip-row">
              <button
                type="button"
                class="filter-pill"
                :class="{ active: severityFilter === 'all' && selectedCheckId === 'all' }"
                @click="severityFilter = 'all'; selectedCheckId = 'all'"
              >
                全部（{{ activeReport?.findings?.length ?? 0 }}）
              </button>
              <button
                v-for="chk in issueChecks"
                :key="chk.check_id"
                type="button"
                class="filter-pill"
                :class="{ active: selectedCheckId === chk.check_id }"
                @click="pickCheckCard(chk.check_id)"
              >
                {{ checkCategoryShort(chk.check_id) }}
                <span class="mono">{{ chk.blocker_count + chk.warning_count + chk.info_count }}</span>
              </button>
            </div>
            <button
              v-if="severityFilter !== 'all' || selectedCheckId !== 'all'"
              type="button"
              class="btn btn-ghost btn-sm"
              @click="severityFilter = 'all'; selectedCheckId = 'all'"
            >
              清除筛选
            </button>
          </div>

          <!-- Clean All-Clear State -->
          <div v-if="!filteredFindings.length" class="card">
            <div class="card-body">
              <div class="empty-calm" style="padding: 24px 12px">
                <div class="empty-calm-title" style="color: var(--ink-primary)">
                  {{ (activeReport?.findings?.length ?? 0) === 0 ? '未发现自动检出的废标红线或风险预警' : '当前筛选条件下无匹配问题' }}
                </div>
                <div class="empty-calm-desc">
                  {{ (activeReport?.findings?.length ?? 0) === 0 ? '请展开上方边界说明核查未覆盖项，并对照原件人工确认。' : '点击「清除筛选」可查看全部体检结果；自动结果仅作辅助，仍需对照原件。' }}
                </div>
              </div>
            </div>
          </div>

          <!-- Group 1: Blockers (Must Fix Before Submission) -->
          <section v-if="blockerFindings.length" class="finding-section">
            <div class="finding-section-head is-danger">
              <span class="finding-dot" />
              <h3>红线阻断 · 必须优先核改</h3>
              <span class="finding-section-count mono">{{ blockerFindings.length }}</span>
            </div>
            <div class="finding-sheet is-blocker">
              <article
                v-for="(f, idx) in blockerFindings"
                :key="'b-' + idx"
                class="finding-item"
              >
                <div class="finding-item-head">
                  <span class="finding-index is-danger mono">{{ idx + 1 }}</span>
                  <h4 class="finding-title">{{ findingDisplayTitle(f) }}</h4>
                </div>
                <div v-if="findingLocationInfo(f).hasAny" class="finding-loc-bar">
                  <span
                    v-if="findingLocationInfo(f).pageBadge"
                    class="finding-page-pill mono"
                    :class="{ 'is-estimated': findingLocationInfo(f).pageEstimated }"
                    :title="findingLocationInfo(f).pageTitle"
                  >
                    {{ findingLocationInfo(f).pageBadge }}
                  </span>
                  <span v-if="findingLocationInfo(f).chapterLabel" class="finding-chapter-pill">
                    <span class="finding-chapter-k">章节</span>
                    <span class="finding-chapter-v">{{ findingLocationInfo(f).chapterLabel }}</span>
                  </span>
                  <span v-if="findingLocationInfo(f).sectionLabel" class="finding-section-crumb">
                    › {{ findingLocationInfo(f).sectionLabel }}
                  </span>
                </div>
                <p class="finding-body">{{ findingDetailBody(f) }}</p>
                <div v-if="findingLocateExcerpt(f)" class="finding-locate-strip">
                  <span class="finding-locate-label">原文定位</span>
                  <span class="finding-locate-text" :title="cleanDisplayText(f.snippet)">
                    {{ findingLocateExcerpt(f) }}
                  </span>
                  <button
                    type="button"
                    class="finding-copy-btn"
                    :class="{ 'is-copied': copiedLocateKey === `b-${idx}` }"
                    :title="`复制定位词「${extractLocateKeyword(f)}」并在 Word 中 Ctrl+F 查找`"
                    @click="copyLocateKeyword(`b-${idx}`, f)"
                  >
                    {{ copiedLocateKey === `b-${idx}` ? '✓ 已复制 · Ctrl+F' : '复制定位词' }}
                  </button>
                </div>
                <div v-if="f.suggestion" class="finding-action">
                  <span>建议：</span>{{ cleanDisplayText(f.suggestion) }}
                </div>
                <div class="finding-meta-row">
                  <span class="finding-tag">{{ findingDisplayTag(f) }}</span>
                  <span v-if="f.tender_reference_unverified === true" class="finding-meta-note">部分依据待原文复核</span>
                  <button
                    v-if="hasFindingEvidence(f)"
                    type="button"
                    class="finding-evidence-btn"
                    @click="toggleEvidence(`b-${idx}`)"
                  >
                    {{ expandedEvidence[`b-${idx}`] ? '收起依据与原文 ▴' : '查看依据与原文 ▾' }}
                  </button>
                </div>
                <div v-if="expandedEvidence[`b-${idx}`]" class="finding-evidence-box">
                  <div v-if="findingBasisLabel(f)" class="finding-evidence-line">
                    <span class="finding-evidence-key">判定依据</span>
                    <span>{{ findingBasisLabel(f) }}</span>
                  </div>
                  <div v-if="findingCitationsText(f)" class="finding-evidence-line">
                    <span class="finding-evidence-key">招标原文</span>
                    <span>{{ findingCitationsText(f) }}</span>
                  </div>
                  <div v-if="cleanDisplayText(f.snippet)" class="finding-evidence-line">
                    <span class="finding-evidence-key">标书摘录</span>
                    <span>{{ cleanDisplayText(f.snippet) }}</span>
                  </div>
                </div>
              </article>
            </div>
          </section>

          <!-- Group 2: Warnings (Human Verification Recommended) -->
          <section v-if="warningFindings.length" class="finding-section">
            <div class="finding-section-head is-warning">
              <span class="finding-dot" />
              <h3>风险预警 · 建议逐项核对</h3>
              <span class="finding-section-count mono">{{ warningFindings.length }}</span>
            </div>
            <div class="finding-sheet is-warning">
              <article
                v-for="(f, idx) in warningFindings"
                :key="'w-' + idx"
                class="finding-item"
              >
                <div class="finding-item-head">
                  <span class="finding-index is-warning mono">{{ blockerFindings.length + idx + 1 }}</span>
                  <h4 class="finding-title">{{ findingDisplayTitle(f) }}</h4>
                </div>
                <div v-if="findingLocationInfo(f).hasAny" class="finding-loc-bar">
                  <span
                    v-if="findingLocationInfo(f).pageBadge"
                    class="finding-page-pill mono"
                    :class="{ 'is-estimated': findingLocationInfo(f).pageEstimated }"
                    :title="findingLocationInfo(f).pageTitle"
                  >
                    {{ findingLocationInfo(f).pageBadge }}
                  </span>
                  <span v-if="findingLocationInfo(f).chapterLabel" class="finding-chapter-pill">
                    <span class="finding-chapter-k">章节</span>
                    <span class="finding-chapter-v">{{ findingLocationInfo(f).chapterLabel }}</span>
                  </span>
                  <span v-if="findingLocationInfo(f).sectionLabel" class="finding-section-crumb">
                    › {{ findingLocationInfo(f).sectionLabel }}
                  </span>
                </div>
                <p class="finding-body">{{ findingDetailBody(f) }}</p>
                <div v-if="findingLocateExcerpt(f)" class="finding-locate-strip">
                  <span class="finding-locate-label">原文定位</span>
                  <span class="finding-locate-text" :title="cleanDisplayText(f.snippet)">
                    {{ findingLocateExcerpt(f) }}
                  </span>
                  <button
                    type="button"
                    class="finding-copy-btn"
                    :class="{ 'is-copied': copiedLocateKey === `w-${idx}` }"
                    :title="`复制定位词「${extractLocateKeyword(f)}」并在 Word 中 Ctrl+F 查找`"
                    @click="copyLocateKeyword(`w-${idx}`, f)"
                  >
                    {{ copiedLocateKey === `w-${idx}` ? '✓ 已复制 · Ctrl+F' : '复制定位词' }}
                  </button>
                </div>
                <div v-if="f.suggestion" class="finding-action">
                  <span>建议：</span>{{ cleanDisplayText(f.suggestion) }}
                </div>
                <div class="finding-meta-row">
                  <span class="finding-tag">{{ findingDisplayTag(f) }}</span>
                  <span v-if="f.tender_reference_unverified === true" class="finding-meta-note">部分依据待原文复核</span>
                  <button
                    v-if="hasFindingEvidence(f)"
                    type="button"
                    class="finding-evidence-btn"
                    @click="toggleEvidence(`w-${idx}`)"
                  >
                    {{ expandedEvidence[`w-${idx}`] ? '收起依据与原文 ▴' : '查看依据与原文 ▾' }}
                  </button>
                </div>
                <div v-if="expandedEvidence[`w-${idx}`]" class="finding-evidence-box">
                  <div v-if="findingBasisLabel(f)" class="finding-evidence-line">
                    <span class="finding-evidence-key">判定依据</span>
                    <span>{{ findingBasisLabel(f) }}</span>
                  </div>
                  <div v-if="findingCitationsText(f)" class="finding-evidence-line">
                    <span class="finding-evidence-key">招标原文</span>
                    <span>{{ findingCitationsText(f) }}</span>
                  </div>
                  <div v-if="cleanDisplayText(f.snippet)" class="finding-evidence-line">
                    <span class="finding-evidence-key">标书摘录</span>
                    <span>{{ cleanDisplayText(f.snippet) }}</span>
                  </div>
                </div>
              </article>
            </div>
          </section>

          <!-- Group 3: Info Notes (Collapsed by Default When Higher-Priority Issues Exist) -->
          <section v-if="infoFindings.length" class="finding-section">
            <button
              type="button"
              class="finding-section-toggle"
              @click="showInfoFindings = !infoSectionExpanded"
            >
              <span class="finding-section-head is-info">
                <span class="finding-dot" />
                <h3>辅助提示</h3>
                <span class="finding-section-count mono">{{ infoFindings.length }}</span>
                <span class="finding-section-sub">文字校对、模板残留、扫描读数与版面提醒</span>
              </span>
              <span class="scope-strip-toggle">
                {{ infoSectionExpanded ? '收起' : '展开查看' }}
                <Icon :name="infoSectionExpanded ? 'arrow-up' : 'arrow-down'" :size="12" />
              </span>
            </button>
            <div v-if="infoSectionExpanded" class="finding-sheet is-info">
              <article
                v-for="(f, idx) in infoFindings"
                :key="'i-' + idx"
                class="finding-item"
              >
                <div class="finding-item-head">
                  <span class="finding-index is-info mono">{{ idx + 1 }}</span>
                  <h4 class="finding-title">{{ findingDisplayTitle(f) }}</h4>
                </div>
                <div v-if="findingLocationInfo(f).hasAny" class="finding-loc-bar">
                  <span
                    v-if="findingLocationInfo(f).pageBadge"
                    class="finding-page-pill mono"
                    :class="{ 'is-estimated': findingLocationInfo(f).pageEstimated }"
                    :title="findingLocationInfo(f).pageTitle"
                  >
                    {{ findingLocationInfo(f).pageBadge }}
                  </span>
                  <span v-if="findingLocationInfo(f).chapterLabel" class="finding-chapter-pill">
                    <span class="finding-chapter-k">章节</span>
                    <span class="finding-chapter-v">{{ findingLocationInfo(f).chapterLabel }}</span>
                  </span>
                  <span v-if="findingLocationInfo(f).sectionLabel" class="finding-section-crumb">
                    › {{ findingLocationInfo(f).sectionLabel }}
                  </span>
                </div>
                <p class="finding-body">{{ findingDetailBody(f) }}</p>
                <div v-if="findingLocateExcerpt(f)" class="finding-locate-strip">
                  <span class="finding-locate-label">原文定位</span>
                  <span class="finding-locate-text" :title="cleanDisplayText(f.snippet)">
                    {{ findingLocateExcerpt(f) }}
                  </span>
                  <button
                    type="button"
                    class="finding-copy-btn"
                    :class="{ 'is-copied': copiedLocateKey === `i-${idx}` }"
                    :title="`复制定位词「${extractLocateKeyword(f)}」并在 Word 中 Ctrl+F 查找`"
                    @click="copyLocateKeyword(`i-${idx}`, f)"
                  >
                    {{ copiedLocateKey === `i-${idx}` ? '✓ 已复制 · Ctrl+F' : '复制定位词' }}
                  </button>
                </div>
                <div v-if="f.suggestion" class="finding-action">
                  <span>建议：</span>{{ cleanDisplayText(f.suggestion) }}
                </div>
                <div class="finding-meta-row">
                  <span class="finding-tag">{{ findingDisplayTag(f) }}</span>
                  <span v-if="findingBasisLabel(f)" class="finding-meta-note">{{ findingBasisLabel(f) }}</span>
                  <button
                    v-if="hasFindingEvidence(f)"
                    type="button"
                    class="finding-evidence-btn"
                    @click="toggleEvidence(`i-${idx}`)"
                  >
                    {{ expandedEvidence[`i-${idx}`] ? '收起依据与原文 ▴' : '查看依据与原文 ▾' }}
                  </button>
                </div>
                <div v-if="expandedEvidence[`i-${idx}`]" class="finding-evidence-box">
                  <div v-if="findingCitationsText(f)" class="finding-evidence-line">
                    <span class="finding-evidence-key">招标原文</span>
                    <span>{{ findingCitationsText(f) }}</span>
                  </div>
                  <div v-if="cleanDisplayText(f.snippet)" class="finding-evidence-line">
                    <span class="finding-evidence-key">标书摘录</span>
                    <span>{{ cleanDisplayText(f.snippet) }}</span>
                  </div>
                </div>
              </article>
            </div>
          </section>

          <!-- Historical Unverified Check Items (Never Present as Clean) -->
          <section v-if="unverifiedPassedChecks.length" class="passed-accordion">
            <div class="passed-accordion-body">
              <div class="passed-accordion-left" style="margin-bottom: 8px">
                <span class="badge badge-warning" style="font-size: 11px">未核实</span>
                <strong>未核实项 {{ unverifiedPassedChecks.length }} 项 · 需人工对照原件</strong>
              </div>
              <div v-for="chk in unverifiedPassedChecks" :key="'unverified-' + chk.check_id" class="passed-row">
                <span class="badge badge-warning" style="font-size: 11px">未核实</span>
                <strong>{{ chk.label }}</strong>
                <span class="subtle">{{ chk.summary }}（该项因跳过/离线/缺条件未自动核实，需人工对照原件）</span>
              </div>
            </div>
          </section>

          <!-- Collapsed Passed Checks Footer (Out of the way unless user wants to inspect) -->
          <section v-if="cleanPassedChecks.length" class="passed-accordion">
            <button
              type="button"
              class="passed-accordion-toggle"
              @click="showPassedChecks = !showPassedChecks"
            >
              <div class="passed-accordion-left">
                <span class="passed-check-icon"><Icon name="check" :size="12" /></span>
                <strong>已核对未见异常 {{ cleanPassedChecks.length }} 项（仍需对照原件）</strong>
                <span class="passed-preview">
                  {{ cleanPassedChecks.map((c) => checkCategoryShort(c.check_id)).join(' · ') }}
                </span>
              </div>
              <span class="passed-accordion-act">
                {{ showPassedChecks ? '收起' : '展开查看' }}
                <Icon :name="showPassedChecks ? 'arrow-up' : 'arrow-down'" :size="12" />
              </span>
            </button>

            <div v-if="showPassedChecks" class="passed-accordion-body">
              <div v-for="chk in cleanPassedChecks" :key="chk.check_id" class="passed-row">
                <span class="badge badge-info" style="font-size: 11px">未检出异常</span>
                <strong>{{ chk.label }}</strong>
                <span class="subtle">{{ chk.summary }}（仅作辅助，仍需人工对照原件）</span>
              </div>
            </div>
          </section>
        </div>

        <!-- TAB 2: Zero-Library Proof OCR & Performance Suitability -->
        <div v-if="activeTab === 'proofs'" class="stack-md">
          <div class="banner" :class="activeProof?.ocr?.status === 'completed' && !activeProof.ocr.failed_count && !activeProof.ocr.unreachable && activeProof.ocr.enabled ? 'banner-info' : 'banner-warning'">
            <Icon name="shield" :size="16" style="margin-top: 2px; flex-shrink: 0" />
            <span>
              {{ ocrBannerNote || activeProof?.ocr?.message || '未获取扫描证明识别摘要' }}
              <template v-if="activeProof?.ocr?.failed_count && !ocrBannerNote">
                · {{ activeProof.ocr.failed_count }} 张识别失败，请核对原图
                {{ activeProof.ocr.failed_locations?.join('、') }}
              </template>
              <template v-if="activeProof?.ocr?.skipped_technical_diagrams">
                · 已跳过 {{ activeProof.ocr.skipped_technical_diagrams }} 张技术示意图（不参与证明核验）
              </template>
              · 识别结果仅作人工辅助，需对照原件核对。
            </span>
          </div>

          <div v-if="activeCriteria?.performance_requirements?.has_requirement" class="card">
            <div class="card-header">
              <h3 class="card-title">招标文件业绩硬条件摘要（自动提取）</h3>
            </div>
            <div class="card-body">
              <div class="criteria-pills">
                <span class="crit-item">
                  时间要求：<strong>{{ activeCriteria.performance_requirements.since_date ? `${activeCriteria.performance_requirements.since_date} 起` : (activeCriteria.performance_requirements.since_expr || '未明确') }}</strong>
                </span>
                <span class="crit-item">
                  单笔金额门槛：<strong>{{ activeCriteria.performance_requirements.min_amount_wan ? `≥ ${activeCriteria.performance_requirements.min_amount_wan} 万元` : '未明确' }}</strong>
                </span>
                <span class="crit-item">
                  数量要求：<strong>{{ activeCriteria.performance_requirements.min_count ? `≥ ${activeCriteria.performance_requirements.min_count} 项` : '未明确' }}</strong>
                </span>
                <span class="crit-item">
                  要求支撑件：
                  <strong>{{ activeCriteria.performance_requirements.required_proof_labels?.join(proofMatchMode === 'any' ? ' 或 ' : proofMatchMode === 'all' ? ' + ' : '、') || '未明确' }}</strong>
                </span>
                <span v-if="activeCriteria.performance_requirements.scope_keywords?.length" class="crit-item">
                  领域关键词：<strong>{{ activeCriteria.performance_requirements.scope_keywords.join(' / ') }}</strong>
                </span>
              </div>
            </div>
          </div>

          <div class="card">
            <div class="card-header">
              <div>
                <h3 class="card-title">业绩合适性逐份核验（共 {{ activeProof?.performance?.counts.total ?? 0 }} 项）</h3>
                <div class="subtle" style="font-size: 12px; margin-top: 2px">
                  已结合合同/验收/发票扫描件与招标要求自动归组并评估专业相关性（供人工最终确认）
                </div>
              </div>
            </div>
            <div v-if="!(activeProof?.performance?.items?.length)" class="card-body">
              <div class="empty-inline">未在标书中识别到业绩汇总表或业绩扫描证明图。</div>
            </div>
            <div v-else class="table-wrap">
              <table class="table">
                <thead>
                  <tr>
                    <th style="width: 28%">业绩名称与甲方</th>
                    <th>金额（万元）</th>
                    <th>日期</th>
                    <th>已检出支撑件</th>
                    <th>核验结论与原因</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="p in activeProof.performance.items" :key="p.item_id">
                    <td>
                      <div style="font-weight: 600; color: var(--ink-primary)">{{ p.title }}</div>
                      <div v-if="p.client" class="subtle" style="font-size: 12px">甲方：{{ p.client }}</div>
                      <div class="subtle mono" style="font-size: 11px; margin-top: 2px">
                        {{ performanceSourceLine(p) }}
                      </div>
                    </td>
                    <td class="mono">
                      <div v-if="typeof p.effective_amount_wan === 'number' && Number.isFinite(p.effective_amount_wan)">
                        <strong style="color: var(--ink-primary)">{{ p.effective_amount_wan.toFixed(2) }} 万</strong>
                      </div>
                      <div v-else-if="p.amount_evidence === 'ocr_conflict'" style="color: var(--warning)">读数待核</div>
                      <div v-else class="subtle">未识别</div>
                      <div
                        v-if="
                          typeof p.claimed_amount_wan === 'number' &&
                          Number.isFinite(p.claimed_amount_wan) &&
                          typeof p.ocr_amount_wan === 'number' &&
                          Number.isFinite(p.ocr_amount_wan)
                        "
                        class="subtle"
                        style="font-size: 11px"
                      >
                        表 {{ p.claimed_amount_wan.toFixed(2) }} / 图 {{ p.ocr_amount_wan.toFixed(2) }}
                      </div>
                    </td>
                    <td class="mono">
                      <span :style="{ color: p.date_status === 'fail' ? 'var(--danger)' : undefined }">
                        {{ p.effective_date || '未识别' }}
                      </span>
                    </td>
                    <td>
                      <div style="display: flex; flex-wrap: wrap; gap: 4px">
                        <span v-for="lbl in p.proof_labels" :key="lbl" class="badge badge-success" style="font-size: 11px">{{ lbl }}</span>
                        <span v-if="p.missing_proof_labels.length" class="badge badge-warning" style="font-size: 11px">
                          未检出 {{ p.missing_proof_labels.join(proofMatchMode === 'any' ? ' 或 ' : '、') }}
                        </span>
                        <span v-if="!p.proof_labels.length && !p.missing_proof_labels.length" class="subtle" style="font-size: 12px">无扫描件</span>
                      </div>
                    </td>
                    <td>
                      <div style="margin-bottom: 4px">
                        <span class="badge" :class="verdictClass(p.verdict)">{{ verdictLabel(p.verdict) }}</span>
                        <span v-if="p.matched_keywords.length" class="subtle" style="font-size: 11px; margin-left: 6px">
                          命中：{{ p.matched_keywords.slice(0, 3).join('、') }}
                        </span>
                      </div>
                      <ul v-if="p.fail_reasons.length || p.warn_reasons.length" class="reason-list">
                        <li v-for="(r, i) in p.fail_reasons" :key="'f' + i" style="color: var(--danger)">{{ cleanDisplayText(r) }}</li>
                        <li v-for="(r, i) in p.warn_reasons" :key="'w' + i" style="color: var(--warning)">{{ cleanDisplayText(r) }}</li>
                      </ul>
                      <details v-if="p.redacted_excerpts.length" style="margin-top: 4px">
                        <summary class="subtle" style="font-size: 11.5px; cursor: pointer">查看识别原文摘录</summary>
                        <div class="finding-snippet" style="margin-top: 4px">{{ cleanDisplayText(p.redacted_excerpts.join(' ｜ ')) }}</div>
                      </details>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>

          <div class="grid-3">
            <div class="card">
              <div class="card-header"><h3 class="card-title">企业证照与财务审计（{{ activeProof?.qualifications?.length ?? 0 }}）</h3></div>
              <div class="card-body stack-sm">
                <div v-if="!(activeProof?.qualifications?.length)" class="subtle" style="font-size: 12.5px">未识别到营业执照/资质/安许证扫描图。</div>
                <div v-for="(q, idx) in activeProof?.qualifications" :key="idx" class="mini-item">
                  <div class="mini-item-head">
                    <strong>{{ q.doc_label }}</strong>
                    <span
                      class="badge"
                      :class="
                        q.doc_category === 'financial_audit' && q.is_insolvent === true
                          ? 'badge-danger'
                          : q.status === 'expired'
                            ? 'badge-danger'
                            : q.status === 'expiring_soon'
                              ? 'badge-warning'
                              : statusClass(q.status)
                      "
                    >
                      <template v-if="q.doc_category === 'financial_audit' && q.is_insolvent === true">{{ q.audit_year ? q.audit_year + '年度 · ' : '' }}资不抵债</template>
                      <template v-else-if="q.doc_category === 'financial_audit'">{{ q.audit_year ? q.audit_year + ' 年度' : '年度待核' }}</template>
                      <template v-else-if="q.doc_category === 'license_no_expiry' && !q.valid_through">无固定有效期</template>
                      <template v-else>{{ q.valid_through || '待目视核对' }}</template>
                    </span>
                  </div>
                  <div class="subtle" style="font-size: 12px">{{ joinDisplayParts([cleanDisplayText(q.note), cleanDisplayText(q.location)]) }}</div>
                </div>
              </div>
            </div>

            <div class="card">
              <div class="card-header"><h3 class="card-title">信誉截图时效（{{ activeProof?.credit_screenshots?.length ?? 0 }}）</h3></div>
              <div class="card-body stack-sm">
                <div v-if="!(activeProof?.credit_screenshots?.length)" class="subtle" style="font-size: 12.5px">未识别到信用中国/失信被执行人查询截图。</div>
                <div v-for="(c, idx) in activeProof?.credit_screenshots" :key="idx" class="mini-item">
                  <div class="mini-item-head">
                    <strong>{{ c.site }}</strong>
                    <span class="badge" :class="c.status === 'stale' ? 'badge-danger' : c.status === 'pass' ? 'badge-success' : 'badge-muted'">
                      {{ c.query_date || '未识出日期' }}
                    </span>
                  </div>
                  <div class="subtle" style="font-size: 12px">{{ joinDisplayParts([cleanDisplayText(c.note), cleanDisplayText(c.location)]) }}</div>
                </div>
              </div>
            </div>

            <div class="card">
              <div class="card-header"><h3 class="card-title">关键人员证书与社保（{{ activeProof?.personnel?.length ?? 0 }}）</h3></div>
              <div class="card-body stack-sm">
                <div v-if="!(activeProof?.personnel?.length)" class="subtle" style="font-size: 12.5px">未提取到拟委任主要人员表。</div>
                <div v-for="(st, idx) in activeProof?.personnel" :key="idx" class="mini-item">
                  <div class="mini-item-head">
                    <strong>{{ st.role }} · {{ st.name }}</strong>
                    <span class="badge" :class="statusClass(st.status)">
                      证 {{ st.matched_cert_count }} · 社保 {{ st.ss_months?.length ? st.ss_months.length + ' 个月' : st.matched_ss_count + ' 份' }}
                    </span>
                  </div>
                  <div class="subtle" style="font-size: 12px">{{ cleanDisplayText(st.notes.join('；')) }}</div>
                </div>
              </div>
            </div>
          </div>

          <div class="subtle" style="font-size: 12px; padding: 0 2px">
            <template v-if="activeProof?.ocr?.engine === 'deepseek' || activeProof?.ocr?.engine === 'dashscope'">
              说明：本次扫描证明与业绩核验由智能识图与语义核验自动完成（仅作人工辅助，未核实项及原因见识别摘要与问题页），未改动图片将自动复用识别缓存，不依赖公司档案库；最终资格有效性请由经办人结合原件确认。
            </template>
            <template v-else>
              说明：本次扫描证明与业绩核验在内网识图环境下自动完成（仅作人工辅助，未核实项及原因见识别摘要与问题页），原图不出内网且不依赖公司档案库；最终资格有效性请由经办人结合原件确认。
            </template>
          </div>
        </div>

        <!-- TAB 3: Extracted Tender Overview -->
        <div v-if="activeTab === 'tender'" class="stack-md">
          <div v-if="!activeCase.case.has_tender" class="card">
            <div class="card-body">
              <div class="empty-inline">
                本审标记录尚未上传招标文件。点击右上角「上传修订版复审」时可一并补充上传招标文件。
              </div>
            </div>
          </div>
          <template v-else>
            <div v-if="criteriaExtractionAlert" class="banner banner-warning">
              <Icon name="alert" :size="15" style="margin-top: 2px; flex-shrink: 0" />
              <span>{{ criteriaExtractionAlert.message }}</span>
            </div>
            <div class="card">
              <div class="card-header">
                <h3 class="card-title">
                  招标文件包与核心要素自动提取（共 {{ activeCase.case.tender_files?.length || 1 }} 份）
                </h3>
                <a
                  v-if="!(activeCase.case.tender_files && activeCase.case.tender_files.length > 1)"
                  class="btn btn-secondary btn-sm"
                  :href="api.standaloneAuditFileUrl(activeCase.case.case_id, activeAudit.audit_id, 'tender_file')"
                  @click.prevent="
                    handleDownloadFile(
                      api.standaloneAuditFileUrl(activeCase.case.case_id, activeAudit.audit_id, 'tender_file'),
                      activeCase.case.tender_filename || '招标文件',
                    )
                  "
                >
                  <Icon name="download" :size="14" />
                  <span>下载招标原件</span>
                </a>
              </div>
              <div class="card-body stack-md">
                <div v-if="activeCase.case.tender_files && activeCase.case.tender_files.length" class="tender-bundle-list">
                  <div v-for="tf in activeCase.case.tender_files" :key="tf.file_id || tf.filename" class="tender-bundle-row">
                    <span class="badge" :class="tf.role === 'main' ? 'badge-brand' : 'badge-muted'">
                      {{ tf.role === 'main' ? '主文件' : '附件' }}
                    </span>
                    <span style="font-weight: 600; color: var(--ink-primary)">{{ tf.filename }}</span>
                    <span class="subtle mono" style="font-size: 12px">{{ formatBytes(tf.size_bytes) }}</span>
                    <a
                      class="btn btn-ghost btn-sm"
                      style="margin-left: auto"
                      :href="api.standaloneAuditFileUrl(activeCase.case.case_id, activeAudit.audit_id, 'tender_file', tf.file_id)"
                      @click.prevent="
                        handleDownloadFile(
                          api.standaloneAuditFileUrl(activeCase.case.case_id, activeAudit.audit_id, 'tender_file', tf.file_id),
                          tf.filename || '招标文件',
                        )
                      "
                    >
                      <Icon name="download" :size="13" />
                      <span>下载</span>
                    </a>
                  </div>
                </div>
                <div class="criteria-pills">
                  <span class="crit-item">项目名称：<strong>{{ activeCriteria?.project_name || '—' }}</strong></span>
                  <span class="crit-item">招标编号：<strong class="mono">{{ activeCriteria?.tender_code || '未识别' }}</strong></span>
                  <span class="crit-item">
                    最高限价：<strong class="mono">{{ formatCeilingDisplay(activeAudit?.ceiling_wan ?? activeCriteria?.ceiling_wan, activeAudit?.ceiling_yuan ?? activeCriteria?.ceiling_yuan) }}</strong>
                    <span v-if="activeCeilingSourceBadge" class="badge" :class="activeCeilingSourceBadge.cls" style="font-size: 11px; margin-left: 6px">{{ activeCeilingSourceBadge.label }}</span>
                    <span v-if="priceTermsNote" class="subtle" style="font-size: 12px; margin-left: 4px">（{{ priceTermsNote }}）</span>
                  </span>
                  <span v-if="activeCriteria?.price_terms?.separate_tax_amount_quote" class="crit-item">
                    税额要求：<strong>需单列增值税税额</strong>
                  </span>
                  <span class="crit-item">
                    开标截止：<strong class="mono">{{ tenderDeadlineDisplay || '未识别' }}</strong>
                    <span v-if="activeDeadlineSourceBadge" class="badge" :class="activeDeadlineSourceBadge.cls" style="font-size: 11px; margin-left: 6px">{{ activeDeadlineSourceBadge.label }}</span>
                  </span>
                  <span v-if="socialSecurityRequirementLabel" class="crit-item">
                    社保要求：<strong>{{ socialSecurityRequirementLabel }}</strong>
                  </span>
                </div>

                <div v-if="activeCriteria?.is_multi_lot" class="banner banner-warning">
                  <Icon name="alert" :size="15" style="margin-top: 2px; flex-shrink: 0" />
                  <div style="flex: 1; min-width: 0">
                    <div>
                      <strong>检测到多标段 / 多分包招标：</strong>请经办人核实本次所投标段对应的最高限价，必要时可在「上传修订版复审」中手工填写所投标段限价。
                    </div>
                    <div v-if="activeCriteria.lot_ceilings?.length" class="criteria-pills" style="margin-top: 8px">
                      <span v-for="(lot, li) in activeCriteria.lot_ceilings" :key="'lot-' + li" class="crit-item mono" style="font-size: 12px">
                        {{ lot.lot }}：<strong>{{ formatCeilingDisplay(lot.ceiling_wan, lot.ceiling_yuan) }}</strong>
                      </span>
                    </div>
                  </div>
                </div>

                <div v-if="activeCriteria?.disqualification_excerpts?.length">
                  <h4 class="excerpt-head">废标 / 实质性红线条款摘录</h4>
                  <ul class="excerpt-list">
                    <li v-for="(line, i) in activeCriteria.disqualification_excerpts" :key="'dq' + i">{{ line }}</li>
                  </ul>
                </div>

                <div v-if="activeCriteria?.performance_requirements?.excerpts?.length">
                  <h4 class="excerpt-head">业绩要求原文摘录</h4>
                  <ul class="excerpt-list">
                    <li v-for="(line, i) in activeCriteria.performance_requirements.excerpts" :key="'pf' + i">{{ line }}</li>
                  </ul>
                </div>

                <div v-if="activeCriteria?.scoring_excerpts?.length">
                  <h4 class="excerpt-head">评分细则摘录</h4>
                  <ul class="excerpt-list">
                    <li v-for="(line, i) in activeCriteria.scoring_excerpts" :key="'sc' + i">{{ line }}</li>
                  </ul>
                </div>
              </div>
            </div>
          </template>
        </div>
      </template>
    </template>

    <!-- Create Standalone Audit Modal -->
    <div v-if="showCreateModal && mode === 'new'" class="modal-backdrop" @click.self="closeCreateModal">
      <div class="modal-panel audit-create-modal">
        <div class="modal-header">
          <h3 class="card-title">新建成品标书审核</h3>
          <button
            type="button"
            class="btn btn-ghost btn-sm"
            :disabled="submitting"
            aria-label="关闭"
            @click="closeCreateModal"
          >
            <Icon name="x" :size="16" />
          </button>
        </div>

        <form class="audit-modal-form" @submit.prevent="submitNewAudit">
          <div class="modal-body stack-md">
            <input
              ref="bidInputRef"
              type="file"
              accept=".docx,.pdf"
              style="display: none"
              @change="onBidFilePick"
            />
            <input
              ref="tenderInputRef"
              type="file"
              multiple
              accept=".pdf,.docx,.xlsx,.txt"
              style="display: none"
              @change="onTenderFilePick"
            />

            <div class="wb-drop-grid">
              <!-- 01 Bid File -->
              <div
                class="wb-dropzone is-primary"
                :class="{ 'is-over': bidDragOver, 'has-file': Boolean(bidFile || linkedHandoff) }"
                role="button"
                tabindex="0"
                @click="bidInputRef?.click()"
                @keydown.enter.prevent="bidInputRef?.click()"
                @dragover.prevent="bidDragOver = true"
                @dragleave.prevent="bidDragOver = false"
                @drop.prevent="onDropBid"
              >
                <div class="wb-drop-head">
                  <span class="wb-drop-label">01 · 成品 / 半成品标书</span>
                  <span class="badge badge-brand">必填</span>
                </div>

                <div v-if="!bidFile && !linkedHandoff && linkedHandoffLoading" class="wb-drop-center">
                  <div class="wb-medallion is-copper">
                    <span class="spinner" />
                  </div>
                  <div class="wb-drop-title">正在读取关联带入的标书文件…</div>
                  <div class="wb-drop-desc">稍候将自动带入成品标书及同版冻结招标文件，无需重复上传</div>
                </div>

                <div v-else-if="!bidFile && !linkedHandoff" class="wb-drop-center">
                  <div class="wb-medallion is-copper">
                    <Icon name="upload" :size="20" />
                  </div>
                  <div class="wb-drop-title">拖入或点击上传标书文件</div>
                  <div class="wb-drop-desc">支持含扫描证照、合同业绩、信誉截图的 .docx / .pdf（≤ 1 GB）</div>
                </div>

                <div v-else-if="linkedHandoff && !bidFile" class="wb-file-selected wb-handoff-card">
                  <span class="wb-file-ext mono">{{ fileExtBadge(linkedHandoff.bid_file.filename) }}</span>
                  <div class="wb-file-meta">
                    <div class="wb-handoff-source">
                      <span class="wb-handoff-badge">已带入 · {{ linkedHandoff.source_label }}</span>
                      <span v-if="linkedHandoff.title" class="wb-handoff-title" :title="linkedHandoff.title">
                        {{ linkedHandoff.title }}
                      </span>
                    </div>
                    <div class="wb-file-name" :title="linkedHandoff.bid_file.filename">
                      {{ linkedHandoff.bid_file.filename }}
                    </div>
                    <div class="wb-file-sub mono">
                      {{ formatBytes(linkedHandoff.bid_file.size_bytes) }} · 已关联来源文件，免重复上传
                    </div>
                  </div>
                  <div class="wb-handoff-actions">
                    <button type="button" class="btn btn-ghost btn-sm" @click.stop="releaseLinkedHandoff()">
                      取消关联
                    </button>
                    <button type="button" class="btn btn-secondary btn-sm" @click.stop="bidInputRef?.click()">
                      改选本地文件
                    </button>
                  </div>
                </div>

                <div v-else-if="bidFile" class="wb-file-selected">
                  <span class="wb-file-ext mono">{{ fileExtBadge(bidFile.name) }}</span>
                  <div class="wb-file-meta">
                    <div class="wb-file-name" :title="bidFile.name">{{ bidFile.name }}</div>
                    <div class="wb-file-sub mono">{{ formatBytes(bidFile.size) }} · 点击可重新选择</div>
                  </div>
                  <button
                    type="button"
                    class="btn btn-ghost btn-sm wb-file-clear"
                    title="移除文件"
                    @click.stop="clearBidFile"
                  >
                    <Icon name="x" :size="14" />
                  </button>
                </div>
              </div>

              <!-- 02 Tender Files (Multi-file: main + attachments/addenda) -->
              <div
                class="wb-dropzone"
                :class="{ 'is-over': tenderDragOver, 'has-file': tenderFiles.length > 0 }"
                role="button"
                tabindex="0"
                @click="tenderInputRef?.click()"
                @keydown.enter.prevent="tenderInputRef?.click()"
                @dragover.prevent="tenderDragOver = true"
                @dragleave.prevent="tenderDragOver = false"
                @drop.prevent="onDropTender"
              >
                <div class="wb-drop-head">
                  <span class="wb-drop-label">02 · 招标文件及附件（支持多选）</span>
                  <div style="display: flex; align-items: center; gap: 6px">
                    <span v-if="tenderFiles.length" class="badge badge-info mono">已选 {{ tenderFiles.length }} 份</span>
                    <span
                      v-else-if="
                        !linkedUnpack &&
                        linkedHandoff?.source_kind === 'project_run' &&
                        linkedHandoff.tender_files.length
                      "
                      class="badge badge-info mono"
                    >
                      已附带 {{ linkedHandoff.tender_files.length }} 份
                    </span>
                    <span v-else class="badge badge-info">推荐 · 可选</span>
                    <button
                      v-if="tenderFiles.length"
                      type="button"
                      class="btn btn-ghost btn-sm"
                      style="padding: 1px 6px; font-size: 11.5px"
                      @click.stop="clearAllTenderFiles"
                    >
                      清空
                    </button>
                  </div>
                </div>

                <div v-if="!tenderFiles.length && linkedUnpack" class="wb-tender-list" @click.stop>
                  <div class="wb-tender-item" style="background: #f0fdf4; border-color: #bbf7d0">
                    <span class="wb-file-ext-sm mono is-main">已关联速拆</span>
                    <span class="wb-tender-name" :title="linkedUnpack.project_name || linkedUnpack.title">
                      {{ linkedUnpack.project_name || linkedUnpack.title }}
                    </span>
                    <span class="wb-tender-size mono">{{ linkedUnpack.tender_files.length }} 份招标</span>
                    <button type="button" class="wb-tender-del" title="解除关联" @click="releaseLinkedUnpack">
                      <Icon name="x" :size="12" />
                      <span>解除关联</span>
                    </button>
                  </div>
                  <div class="subtle" style="font-size: 11.5px; padding: 2px 4px">
                    已自动复用该拆标记录的全部招标文件与门槛条件（免重复上传）；直接拖入上方成品标书即可开审。
                  </div>
                </div>

                <div
                  v-else-if="
                    linkedHandoff?.source_kind === 'project_run' &&
                    linkedHandoff.tender_files.length &&
                    !tenderFiles.length
                  "
                  class="wb-tender-list"
                >
                  <div class="wb-tender-item" style="background: #f0fdf4; border-color: #bbf7d0">
                    <span class="wb-file-ext-sm mono is-main">同版冻结</span>
                    <span class="wb-tender-name">
                      已自动附带同版冻结招标文件（{{ linkedHandoff.tender_files.length }} 份）
                    </span>
                    <span class="wb-tender-size mono">免重复上传</span>
                  </div>
                  <div
                    v-for="(tf, idx) in linkedHandoff.tender_files"
                    :key="`${tf.filename}-${idx}`"
                    class="wb-tender-item"
                  >
                    <span class="wb-file-ext-sm mono" :class="{ 'is-main': idx === 0 }">
                      {{ idx === 0 ? '主件' : '附件' }}
                    </span>
                    <span class="wb-tender-name" :title="tf.filename">{{ tf.filename }}</span>
                    <span class="wb-tender-size mono">{{ formatBytes(tf.size_bytes) }}</span>
                  </div>
                  <div class="subtle" style="font-size: 11.5px; padding: 2px 4px">
                    以上为来源项目同版冻结的招标文件（免重复上传）；点击此处仍可改选本地招标文件覆盖。
                  </div>
                </div>

                <div v-else-if="!tenderFiles.length" class="wb-drop-center">
                  <div class="wb-medallion is-stone">
                    <Icon name="file" :size="20" />
                  </div>
                  <div class="wb-drop-title">拖入或点击上传招标主文件与附件</div>
                  <div class="wb-drop-desc">支持一次选多份（主件、补遗答疑、评分办法、工程量清单 .pdf/.docx/.xlsx）</div>
                </div>

                <div v-else class="wb-tender-list" @click.stop>
                  <div v-for="(tf, idx) in tenderFiles" :key="`${tf.name}-${tf.size}-${idx}`" class="wb-tender-item">
                    <span class="wb-file-ext-sm mono" :class="{ 'is-main': idx === 0 }">
                      {{ idx === 0 ? '主件' : '附件' }}
                    </span>
                    <span class="wb-tender-name" :title="tf.name">{{ tf.name }}</span>
                    <span class="wb-tender-size mono">{{ formatBytes(tf.size) }}</span>
                    <button
                      v-if="idx > 0"
                      type="button"
                      class="wb-tender-act"
                      title="设为主招标文件"
                      @click="setMainTenderFile(idx)"
                    >
                      设主件
                    </button>
                    <button
                      type="button"
                      class="wb-tender-del"
                      title="移除"
                      @click="removeTenderFile(idx)"
                    >
                      <Icon name="x" :size="12" />
                    </button>
                  </div>
                  <button type="button" class="wb-tender-add" @click="tenderInputRef?.click()">
                    <Icon name="plus" :size="13" />
                    <span>继续添加招标附件 / 补遗答疑</span>
                  </button>
                </div>
              </div>
            </div>

            <!-- Advanced Drawer Trigger -->
            <div class="wb-inline-opts">
              <button type="button" class="wb-adv-trigger" @click="showAdvanced = !showAdvanced">
                <span>{{ showAdvanced ? '收起参数' : '补充参数（限价 / 开标日 / 备注）' }}</span>
                <Icon :name="showAdvanced ? 'arrow-up' : 'arrow-down'" :size="12" />
              </button>
            </div>

            <!-- Optional Parameters Drawer (hidden by default) -->
            <div v-if="showAdvanced" class="wb-adv-drawer">
              <div class="field">
                <label class="field-label">记录标题</label>
                <input
                  v-model="formTitle"
                  class="input"
                  maxlength="200"
                  placeholder="留空自动识别"
                  @input="markLinkedFieldManual('title')"
                />
              </div>
              <div class="field">
                <label class="field-label">投标人名称</label>
                <input v-model="formCompanyHint" class="input" maxlength="120" placeholder="可选，用于主体核验" />
              </div>
              <div class="field">
                <label class="field-label">最高限价（万元）</label>
                <input
                  v-model="formCeilingWan"
                  class="input mono"
                  placeholder="留空从招标识别"
                  @input="markLinkedFieldManual('ceilingWan')"
                />
              </div>
              <div class="field">
                <label class="field-label">开标截止日期</label>
                <DatePicker
                  :value="formBidDeadline || undefined"
                  value-format="YYYY-MM-DD"
                  placeholder="选择日期"
                  style="width: 100%; height: 38px"
                  @update:value="onBidDeadlineChange"
                />
              </div>
              <div class="field" style="grid-column: 1 / -1">
                <label class="field-label">版本备注</label>
                <input v-model="formNotes" class="input" maxlength="300" placeholder="例如：初稿自审 / 终版复核" />
              </div>
            </div>

            <!-- Compact Scope Hint Line -->
            <div class="wb-scope-strip">
              <Icon name="shield" :size="13" style="color: var(--brand); flex-shrink: 0" />
              <span>
                上传一次自动完成：全书结构建图与高亮待补扫描 · 证照/信誉/社保/劳动合同与业绩自主查证 · <strong>独立匿名完整报价与精确算术核验</strong>（自动隐去公司、项目与人员身份）· 正文条款复核与跨专窗终审统筹
              </span>
            </div>
          </div>

          <div class="modal-footer">
            <button
              type="button"
              class="btn btn-secondary"
              :disabled="submitting"
              @click="closeCreateModal"
            >
              取消
            </button>
            <button
              type="submit"
              class="btn btn-primary wb-submit-btn"
              :disabled="submitting || (!bidFile && !linkedHandoff)"
            >
              <span v-if="submitting" class="spinner" />
              <Icon v-else name="shield" :size="15" />
              <span>{{ submitting ? '正在上传…' : '上传并开始审核' }}</span>
            </button>
          </div>
        </form>
      </div>
    </div>

    <!-- Upload Revision Modal -->
    <div v-if="showRevisionModal" class="modal-backdrop" @click.self="showRevisionModal = false">
      <div class="modal-panel">
        <div class="modal-header">
          <h3 class="card-title">上传修订版标书复审</h3>
          <button type="button" class="btn btn-ghost btn-sm" @click="showRevisionModal = false">
            <Icon name="x" :size="16" />
          </button>
        </div>
        <form @submit.prevent="submitRevision">
          <div class="modal-body stack-md">
            <div class="banner banner-info">
              <Icon name="shield" :size="15" style="margin-top: 2px; flex-shrink: 0" />
              <span>自动沿用本案件已上传的招标要求，未变动的扫描证明图将自动复用上次识别结果，无需重复识别。</span>
            </div>
            <div class="field">
              <label class="field-label">修订后的成品标书（.docx / .pdf）*</label>
              <label class="rev-file-pick" :class="{ 'has-file': Boolean(revBidFile) }">
                <input
                  type="file"
                  accept=".docx,.pdf"
                  class="rev-file-native"
                  @change="(e) => { revBidFile = (e.target as HTMLInputElement).files?.[0] || null; }"
                />
                <span class="rev-file-btn">选择文件</span>
                <span class="rev-file-name" :title="revBidFile?.name || ''">
                  {{ revBidFile ? revBidFile.name : '点击选择文件' }}
                </span>
              </label>
            </div>
            <div class="field">
              <label class="field-label">替换本次复审所用招标文件及附件（留空则沿用本案件已有招标，支持多选）</label>
              <label class="rev-file-pick" :class="{ 'has-file': revTenderFiles.length > 0 }">
                <input
                  type="file"
                  multiple
                  accept=".pdf,.docx,.xlsx,.xlsm,.txt"
                  class="rev-file-native"
                  @change="onRevTenderFilesChange"
                />
                <span class="rev-file-btn">选择文件</span>
                <span class="rev-file-name">
                  {{ revTenderFiles.length ? `已选 ${revTenderFiles.length} 份文件` : '点击选择文件（留空沿用已有招标）' }}
                </span>
              </label>
              <div v-if="revTenderFiles.length" class="field-hint">
                已选择 {{ revTenderFiles.length }} 份：{{ revTenderFiles.map((f) => f.name).join('、') }}
              </div>
            </div>
            <div style="display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px">
              <div class="field">
                <label class="field-label">最高限价（万元，可选）</label>
                <input
                  v-model="revCeilingWan"
                  class="input mono"
                  placeholder="留空沿用招标或上版限价"
                />
              </div>
              <div class="field">
                <label class="field-label">开标截止日期（可选）</label>
                <DatePicker
                  :value="revBidDeadline || undefined"
                  value-format="YYYY-MM-DD"
                  placeholder="留空沿用招标或上版日期"
                  style="width: 100%; height: 38px"
                  @update:value="onRevBidDeadlineChange"
                />
              </div>
            </div>
            <div class="stack-sm">
              <Checkbox v-model:checked="revRunProofOcr">
                启用扫描证明图自动识别（证照、人员与业绩）
              </Checkbox>
              <Checkbox v-model:checked="revRunWps">
                Word 自动更新目录页码并导出目录更新版 PDF（仍需人工核对）
              </Checkbox>
            </div>
            <div class="field">
              <label class="field-label">修订说明</label>
              <input v-model="revNotes" class="input" maxlength="300" placeholder="例如：已替换过期安许证并补全业绩发票" />
            </div>
          </div>
          <div class="modal-footer">
            <button type="button" class="btn btn-secondary" @click="showRevisionModal = false">取消</button>
            <button type="submit" class="btn btn-primary" :disabled="revSubmitting || !revBidFile">
              <span v-if="revSubmitting" class="spinner" />
              <span>{{ revSubmitting ? '正在上传…' : '上传并复审' }}</span>
            </button>
          </div>
        </form>
      </div>
    </div>

    <!-- Audit-to-Library Reverse Harvest Modal ("审标即建库") -->
    <div v-if="showHarvestModal" class="modal-backdrop" @click.self="closeHarvestModal">
      <div class="modal-panel wide" style="max-width: 780px">
        <div class="modal-header">
          <div class="harvest-modal-title">
            <h3 style="margin: 0; font-size: 16px">沉淀证明原件到公司档案库</h3>
            <div class="subtle" style="font-size: 12px; margin-top: 2px">
              从本次审核的标书中提取证照、业绩合同与人员证明原件，自动跳过库内重复文件；统一先以「待核对」入库，在公司档案复核后再启用。
            </div>
          </div>
          <button type="button" class="btn btn-ghost btn-sm harvest-modal-close" :disabled="harvestSubmitting" @click="closeHarvestModal">
            <Icon name="x" :size="16" />
          </button>
        </div>

        <div class="modal-body" style="flex: 1; min-height: 140px; overflow-y: auto">
          <div v-if="harvestCommitErrors.length" class="harvest-error-box">
            <div class="harvest-error-title">以下 {{ harvestCommitErrors.length }} 项未能写入公司档案库，原因如下：</div>
            <ul class="harvest-error-list">
              <li v-for="(e, idx) in harvestCommitErrors" :key="`${e.harvest_id}-${idx}`">
                <strong>{{ e.title || '未命名资料' }}</strong>：{{ e.error }}
              </li>
            </ul>
          </div>

          <div v-if="harvestLoading" class="empty-inline">
            <span class="spinner" />
            <span>正在提取本次标书中的证明原件并核对重复项…</span>
          </div>
          <div v-else-if="!harvestPreview || !harvestPreview.items.length" class="stack-sm">
            <div class="empty-inline">
              <span v-if="harvestPreview?.skipped_items?.length">本次未发现可自动提取的证明原件，以下为未自动提取项及原因：</span>
              <span v-else>本次审标结果中暂未发现可沉淀的证明原件（可能未上传扫描证明或未开启扫描图识别）。</span>
            </div>
            <div v-if="harvestPreview?.skipped_items?.length" class="harvest-skip-box">
              <div class="harvest-skip-title">本次未自动提取项（{{ harvestPreview.skipped_count ?? harvestPreview.skipped_items.length }} 项）</div>
              <ul class="harvest-skip-list">
                <li v-for="(s, idx) in harvestVisibleSkipped" :key="idx">
                  <strong>{{ s.title || '未命名项' }}</strong>：{{ s.reason }}<span v-if="s.location" class="subtle"> · {{ s.location }}</span>
                </li>
              </ul>
              <div v-if="(harvestPreview.skipped_items.length || 0) > 10" class="subtle" style="font-size: 12px; margin-top: 4px">
                另有 {{ harvestPreview.skipped_items.length - 10 }} 项未列出。
              </div>
            </div>
          </div>
          <div v-else class="stack-sm">
            <div class="subtle" style="font-size: 12.5px; display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap">
              <span>
                共识别 <strong>{{ harvestPreview.total_count }}</strong> 项原件（推荐新增
                <strong>{{ harvestPreview.recommended_count ?? harvestPreview.new_count }}</strong> 项 · 库内已有
                <strong>{{ harvestPreview.already_in_library_count }}</strong> 项<template v-if="(harvestPreview.skipped_count ?? 0) > 0"> · 未定位跳过
                <strong>{{ harvestPreview.skipped_count }}</strong> 项</template>）
              </span>
              <span>
                入库状态：<strong>待核对（入库后可复核启用）</strong>
              </span>
            </div>

            <div
              v-for="item in harvestPreview.items"
              :key="item.harvest_id"
              class="harvest-item-row"
              :class="{ 'is-dup': item.already_in_library || item.duplicate_in_batch }"
            >
              <Checkbox
                v-model:checked="harvestSelected[item.harvest_id]"
                :disabled="item.already_in_library || Boolean(item.duplicate_in_batch) || harvestSubmitting"
              />
              <div style="flex: 1; min-width: 0">
                <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                  <span class="badge" :class="item.kind === 'performance' ? 'badge-info' : item.kind === 'qualification' ? 'badge-success' : 'badge-muted'">
                    {{ item.kind === 'performance' ? '业绩合同' : item.kind === 'qualification' ? '企业证照' : '人员资料' }}
                  </span>
                  <strong style="font-size: 13.5px">{{ item.title }}</strong>
                  <span class="badge" :class="harvestStatusBadgeClass(item)">{{ harvestStatusLabel(item) }}</span>
                  <span v-if="item.already_in_library" class="badge badge-muted">已在库（自动跳过）</span>
                  <span v-if="item.duplicate_in_batch" class="badge badge-warning">与本批其他项同原件</span>
                  <span
                    v-if="item.same_logical_in_library"
                    class="badge badge-warning"
                    :title="item.same_logical_note || '公司档案库中已有同名资料，默认不勾选；确需补充可手动勾选'"
                  >
                    库内已有同名
                  </span>
                  <span v-if="item.truncated" class="badge badge-warning">页数超限已截断</span>
                </div>
                <div class="subtle" style="font-size: 12px; margin-top: 2px">
                  {{ item.summary }} · {{ item.location || '标书原件' }} · {{ harvestFormatInfo(item) }} · {{ formatBytes(item.size_bytes) }}
                </div>
              </div>
            </div>

            <div v-if="harvestPreview?.skipped_items?.length" class="harvest-skip-box">
              <div class="harvest-skip-title">
                本次未自动提取项（{{ harvestPreview.skipped_count ?? harvestPreview.skipped_items.length }} 项）
              </div>
              <ul class="harvest-skip-list">
                <li v-for="(s, idx) in harvestVisibleSkipped" :key="idx">
                  <strong>{{ s.title || '未命名项' }}</strong>：{{ s.reason }}<span v-if="s.location" class="subtle"> · {{ s.location }}</span>
                </li>
              </ul>
              <div v-if="(harvestPreview.skipped_items.length || 0) > 10" class="subtle" style="font-size: 12px; margin-top: 4px">
                另有 {{ harvestPreview.skipped_items.length - 10 }} 项未列出。
              </div>
            </div>
          </div>
        </div>

        <div class="modal-footer">
          <button type="button" class="btn btn-secondary" :disabled="harvestSubmitting" @click="closeHarvestModal">关闭</button>
          <button
            type="button"
            class="btn btn-primary"
            :disabled="harvestSubmitting || harvestSelectedCount === 0"
            @click="submitHarvest"
          >
            <span v-if="harvestSubmitting" class="spinner" />
            <span>{{ harvestSubmitting ? '正在沉淀入库…' : `确认沉淀 ${harvestSelectedCount} 项入公司库` }}</span>
          </button>
        </div>
      </div>
    </div>

    <!-- Batch Audit-to-Library Reverse Harvest Modal ("批量沉淀") -->
    <div v-if="showBatchHarvestModal" class="modal-backdrop" @click.self="closeBatchHarvestModal">
      <div class="modal-panel wide">
        <div class="modal-header">
          <div class="harvest-modal-title">
            <h3 style="margin: 0; font-size: 16px">批量沉淀证明原件到公司档案库</h3>
            <div class="subtle" style="font-size: 12px; margin-top: 2px">
              已跨标书自动去重（优先保留较新标书原件）；所有沉淀资料统一先以「待核对」入库，在公司档案复核后再启用。
            </div>
          </div>
          <button
            type="button"
            class="btn btn-ghost btn-sm harvest-modal-close"
            :disabled="batchHarvestSubmitting"
            @click="closeBatchHarvestModal"
          >
            <Icon name="x" :size="16" />
          </button>
        </div>

        <div class="modal-body" style="flex: 1; min-height: 160px; overflow-y: auto">
          <div v-if="batchHarvestSubmitting && batchHarvestProgress" class="batch-progress-box">
            <div class="batch-progress-top">
              <span>
                正在入库第 {{ batchHarvestProgress.current }} / {{ batchHarvestProgress.total }} 份标书：《{{ batchHarvestProgress.caseTitle }}》…
              </span>
              <span class="mono">{{ batchHarvestProgressPercent }}%</span>
            </div>
            <div class="batch-progress-track">
              <div
                class="batch-progress-fill"
                :style="{ width: `${Math.max(4, batchHarvestProgressPercent)}%` }"
              />
            </div>
          </div>

          <div v-if="batchHarvestErrors.length" class="harvest-error-box">
            <div class="harvest-error-title">以下 {{ batchHarvestErrors.length }} 项未能写入公司档案库，原因如下：</div>
            <ul class="harvest-error-list">
              <li
                v-for="(e, idx) in batchHarvestErrors"
                :key="`${e.case_id}-${e.harvest_id || e.title}-${idx}`"
              >
                <span class="subtle">《{{ e.case_title }}》</span>
                <strong>{{ e.title || '未命名资料' }}</strong>：{{ e.error }}
              </li>
            </ul>
          </div>

          <div v-if="batchHarvestLoading" class="empty-inline">
            <span class="spinner" />
            <span>正在解析所选标书中的证明原件并跨标书去重…</span>
          </div>

          <div v-else-if="!batchHarvestPreview || !batchHarvestPreview.items.length" class="stack-sm">
            <div class="empty-inline">
              <span>本次所选标书中暂未发现可沉淀的证明原件。</span>
            </div>
            <div v-if="batchHarvestPreview?.case_errors?.length" class="harvest-error-box">
              <div class="harvest-error-title">以下标书未能完成解析：</div>
              <ul class="harvest-error-list">
                <li v-for="(ce, idx) in batchHarvestPreview.case_errors" :key="`${ce.case_id}-${ce.audit_id}-${idx}`">
                  <span class="subtle">《{{ ce.case_title || '未命名标书' }}》</span>{{ ce.error }}
                </li>
              </ul>
            </div>
          </div>

          <div v-else class="stack-sm">
            <div
              class="subtle"
              style="font-size: 12.5px; display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap"
            >
              <span>
                共选 <strong>{{ batchHarvestPreview.case_count }}</strong> 份标书 · 识别
                <strong>{{ batchHarvestPreview.total_count }}</strong> 项原件 · 推荐新增
                <strong>{{ batchHarvestPreview.recommended_count }}</strong> 项 · 库内已有
                <strong>{{ batchHarvestPreview.already_in_library_count }}</strong> 项 · 跨标书/同类去重
                <strong>{{
                  (batchHarvestPreview.duplicate_in_batch_count || 0) +
                  (batchHarvestPreview.logical_duplicate_count || 0)
                }}</strong>
                项
              </span>
              <span>入库状态：<strong>待核对（入库后可复核启用）</strong></span>
            </div>

            <div style="display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap">
              <div class="chip-row">
                <button
                  type="button"
                  class="chip"
                  :class="{ active: batchHarvestFilter === 'all' }"
                  @click="batchHarvestFilter = 'all'"
                >
                  全部原件（{{ batchHarvestPreview.items.length }}）
                </button>
                <button
                  type="button"
                  class="chip"
                  :class="{ active: batchHarvestFilter === 'new' }"
                  @click="batchHarvestFilter = 'new'"
                >
                  仅看可新增（{{ batchHarvestNewableCount }}）
                </button>
              </div>
              <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                <button
                  type="button"
                  class="btn btn-ghost btn-sm"
                  :disabled="batchHarvestSubmitting"
                  @click="selectRecommendedBatchItems"
                >
                  全选推荐项
                </button>
                <button
                  type="button"
                  class="btn btn-ghost btn-sm"
                  :disabled="batchHarvestSubmitting || batchHarvestSelectedCount === 0"
                  @click="clearBatchSelection"
                >
                  清空勾选
                </button>
              </div>
            </div>

            <div
              v-for="grp in batchHarvestCaseGroups"
              :key="`${grp.case_id}-${grp.audit_id}`"
              class="batch-case-group"
            >
              <div class="batch-case-head">
                <div style="min-width: 0; display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                  <strong style="font-size: 13px">《{{ grp.case_title }}》</strong>
                  <span v-if="grp.source_filename" class="subtle mono" style="font-size: 12px">
                    {{ grp.source_filename }}
                  </span>
                  <span class="badge badge-muted" style="font-size: 11px; padding: 1px 7px">
                    命中 {{ grp.items.length }} 项
                  </span>
                </div>
                <span v-if="grp.recommended_count" class="subtle" style="font-size: 12px; white-space: nowrap">
                  推荐 {{ grp.recommended_count }} 项
                </span>
              </div>

              <div v-if="grp.error" class="harvest-error-box" style="margin: 6px 0 0; padding: 8px 10px">
                {{ grp.error }}
              </div>

              <div v-if="!grp.items.length" class="subtle" style="font-size: 12px; padding: 6px 2px">
                当前筛选条件下暂无候选项。
              </div>

              <div
                v-for="item in grp.items"
                :key="item.batch_item_id"
                class="harvest-item-row"
                :class="{ 'is-dup': item.already_in_library || item.duplicate_in_batch }"
              >
                <Checkbox
                  v-model:checked="batchHarvestSelected[item.batch_item_id]"
                  :disabled="item.already_in_library || Boolean(item.duplicate_in_batch) || batchHarvestSubmitting"
                />
                <div style="flex: 1; min-width: 0">
                  <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                    <span
                      class="badge"
                      :class="
                        item.kind === 'performance'
                          ? 'badge-info'
                          : item.kind === 'qualification'
                            ? 'badge-success'
                            : 'badge-muted'
                      "
                    >
                      {{ item.kind === 'performance' ? '业绩合同' : item.kind === 'qualification' ? '企业证照' : '人员资料' }}
                    </span>
                    <strong style="font-size: 13.5px">{{ item.title }}</strong>
                    <span class="badge" :class="harvestStatusBadgeClass(item)">{{ harvestStatusLabel(item) }}</span>
                    <span v-if="item.already_in_library" class="badge badge-muted">已在库（自动跳过）</span>
                    <span v-if="item.duplicate_in_batch" class="badge badge-muted">与本批其他标书同原件</span>
                    <span
                      v-if="batchLogicalLabel(item)"
                      class="badge badge-warning"
                      :title="item.same_logical_note || '同类资料已存在，默认不勾选；确需补充可手动勾选'"
                    >
                      {{ batchLogicalLabel(item) }}
                    </span>
                    <span v-if="item.truncated" class="badge badge-warning">页数超限已截断</span>
                  </div>
                  <div class="subtle" style="font-size: 12px; margin-top: 2px">
                    {{ item.summary }} · {{ item.location || '标书原件' }} · {{ harvestFormatInfo(item) }} ·
                    {{ formatBytes(item.size_bytes) }}
                  </div>
                </div>
              </div>
            </div>
          </div>

          <div
            v-if="!batchHarvestLoading && batchHarvestPreview?.skipped_items?.length"
            class="harvest-skip-box"
            style="margin-top: 12px"
          >
            <div class="harvest-skip-title">
              未自动提取项（{{ batchHarvestPreview.skipped_count ?? batchHarvestPreview.skipped_items.length }} 项）
            </div>
            <ul class="harvest-skip-list">
              <li v-for="(s, idx) in batchHarvestVisibleSkipped" :key="idx">
                <strong>{{ s.title || '未命名项' }}</strong>：{{ s.reason
                }}<span v-if="s.case_title" class="subtle"> · 来自《{{ s.case_title }}》</span
                ><span v-if="s.location" class="subtle"> · {{ s.location }}</span>
              </li>
            </ul>
            <div
              v-if="batchHarvestPreview.skipped_items.length > 10"
              class="subtle"
              style="font-size: 12px; margin-top: 4px"
            >
              另有 {{ batchHarvestPreview.skipped_items.length - 10 }} 项未列出。
            </div>
          </div>
        </div>

        <div class="modal-footer">
          <button
            type="button"
            class="btn btn-secondary"
            :disabled="batchHarvestSubmitting"
            @click="closeBatchHarvestModal"
          >
            关闭
          </button>
          <button
            type="button"
            class="btn btn-primary"
            :disabled="batchHarvestSubmitting || batchHarvestSelectedCount === 0"
            @click="submitBatchHarvest"
          >
            <span v-if="batchHarvestSubmitting" class="spinner" />
            <span>{{ batchHarvestSubmitting ? '正在批量沉淀入库…' : `确认批量沉淀 ${batchHarvestSelectedCount} 项入公司库` }}</span>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.audit-modal-form {
  display: flex;
  flex-direction: column;
  min-height: 0;
  min-width: 0;
  flex: 1;
  overflow: hidden;
}

.audit-modal-form > .modal-body {
  min-width: 0;
  overflow-x: hidden;
}

.harvest-modal-title {
  min-width: 0;
  padding-right: 12px;
}

.harvest-modal-close {
  flex-shrink: 0;
}

/* ============================================================================
   CALM, LOW-NOISE UPLOAD WORKBENCH
   ============================================================================ */
.audit-clean-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.audit-clean-sub {
  margin: 4px 0 0;
  font-size: 13px;
  color: var(--ink-muted);
}

.audit-clean-status {
  display: flex;
  align-items: center;
  gap: 8px;
}

.status-dot-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  color: var(--ink-secondary);
}

.status-dot-pill i {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--ink-faint);
}

.status-dot-pill.is-ok i {
  background: #2f9e62;
}

.upload-card {
  box-shadow: var(--shadow-sm);
}

.upload-card-inner {
  padding: 20px 22px 18px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.audit-create-modal {
  max-width: 720px;
}

.wb-drop-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 12px;
  min-width: 0;
}

.wb-dropzone {
  position: relative;
  border: 1.5px dashed var(--border-strong);
  border-radius: 12px;
  padding: 14px 16px 16px;
  background: var(--bg-subtle);
  cursor: pointer;
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-height: 126px;
  min-width: 0;
  max-width: 100%;
  transition:
    border-color 0.16s ease,
    background 0.16s ease,
    box-shadow 0.16s ease;
}

.wb-dropzone.is-primary {
  border-color: #d9b8a8;
  background: #fffaf7;
}

.wb-dropzone:hover,
.wb-dropzone.is-over {
  border-color: var(--brand);
  background: var(--brand-soft);
}

.wb-dropzone.has-file {
  border-style: solid;
  border-color: var(--brand);
  background: var(--bg-surface);
  box-shadow: 0 3px 12px rgba(194, 83, 45, 0.08);
  justify-content: space-between;
}

.wb-drop-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}

.wb-drop-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--ink-secondary);
}

.wb-drop-center {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  gap: 5px;
  padding: 2px 8px;
}

.wb-medallion {
  width: 40px;
  height: 40px;
  border-radius: 10px;
  display: grid;
  place-items: center;
  margin-bottom: 2px;
}

.wb-medallion.is-copper {
  background: var(--brand-soft);
  color: var(--brand);
  border: 1px solid var(--brand-border);
}

.wb-medallion.is-stone {
  background: #ede6da;
  color: var(--ink-secondary);
  border: 1px solid var(--border-hairline);
}

.wb-drop-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--ink-primary);
}

.wb-drop-desc {
  font-size: 12px;
  color: var(--ink-muted);
}

.wb-file-selected {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 11px 13px;
  border-radius: 9px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  margin: auto 0;
  min-width: 0;
  max-width: 100%;
}

.wb-file-ext {
  padding: 5px 8px;
  border-radius: 7px;
  font-size: 11px;
  font-weight: 700;
  background: var(--brand);
  color: #fffbf5;
  flex-shrink: 0;
}

.wb-file-ext.is-stone {
  background: #47392e;
}

.wb-file-meta {
  min-width: 0;
  flex: 1;
}

.wb-file-name {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--ink-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.wb-file-sub {
  font-size: 12px;
  color: var(--ink-muted);
  margin-top: 2px;
}

.wb-file-clear {
  flex-shrink: 0;
  padding: 5px;
}

/* Cross-module handoff card (AI Write Bid project run / Delivery Tools output) */
.wb-handoff-card {
  align-items: flex-start;
  flex-wrap: wrap;
  background: #fffaf7;
  border-color: #ebd5c3;
}

.wb-handoff-source {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-bottom: 3px;
}

.wb-handoff-badge {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--brand-soft);
  border: 1px solid var(--brand-border);
  color: var(--brand-ink);
  font-size: 11px;
  font-weight: 600;
  white-space: nowrap;
}

.wb-handoff-title {
  font-size: 11.5px;
  color: var(--ink-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 100%;
}

.wb-handoff-actions {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 6px;
  flex-shrink: 0;
  margin-left: auto;
}

/* Multi-file Tender List inside Right Dropzone */
.wb-tender-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 158px;
  overflow-y: auto;
  overflow-x: hidden;
  min-width: 0;
  max-width: 100%;
}

.wb-tender-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 9px;
  border-radius: 8px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  font-size: 12.5px;
  min-width: 0;
  max-width: 100%;
}

.wb-file-ext-sm {
  padding: 2px 6px;
  border-radius: 5px;
  font-size: 11px;
  font-weight: 700;
  background: var(--muted-bg);
  color: var(--ink-secondary);
  flex-shrink: 0;
}

.wb-file-ext-sm.is-main {
  background: var(--brand);
  color: #fffbf5;
}

.wb-tender-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 500;
  color: var(--ink-primary);
}

.wb-tender-size {
  font-size: 11px;
  color: var(--ink-muted);
  flex-shrink: 0;
}

.wb-tender-act {
  border: 1px solid var(--border-hairline);
  background: var(--bg-surface);
  color: var(--ink-secondary);
  border-radius: 5px;
  padding: 1px 6px;
  font-size: 11px;
  cursor: pointer;
  flex-shrink: 0;
}

.wb-tender-act:hover {
  border-color: var(--brand-border);
  color: var(--brand-ink);
  background: var(--brand-soft);
}

.wb-tender-del {
  border: none;
  background: transparent;
  color: var(--ink-muted);
  padding: 2px 4px;
  border-radius: 5px;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 3px;
  font-size: 11.5px;
  font-weight: 500;
  white-space: nowrap;
  flex-shrink: 0;
}

.wb-tender-del:hover {
  color: var(--danger);
  background: var(--danger-soft);
}

.wb-tender-add {
  align-self: flex-start;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 10px;
  border-radius: 7px;
  border: 1px dashed var(--border-strong);
  background: transparent;
  color: var(--ink-secondary);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  margin-top: 2px;
}

.wb-tender-add:hover {
  border-color: var(--brand);
  color: var(--brand-ink);
  background: var(--brand-soft);
}

.tender-bundle-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.tender-bundle-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 12px;
  border-radius: 9px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  font-size: 13px;
}

/* Single-line Action Bar */
.wb-action-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  padding-top: 12px;
  border-top: 1px solid var(--border-hairline);
}

.wb-inline-opts {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 18px;
  font-size: 13px;
}

.wb-adv-trigger {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: none;
  background: transparent;
  padding: 2px 4px;
  font-size: 12.5px;
  font-weight: 500;
  color: var(--ink-muted);
  cursor: pointer;
  transition: color 0.14s ease;
}

.wb-adv-trigger:hover {
  color: var(--brand);
}

.wb-adv-drawer {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  padding: 14px 16px;
  border-radius: 10px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
}

.wb-opt-hint {
  font-style: normal;
  font-size: 12px;
  color: var(--ink-muted);
}

.wb-scope-strip {
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 9px 13px;
  border-radius: 9px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  font-size: 12px;
  color: var(--ink-secondary);
  line-height: 1.5;
}

.wb-submit-btn {
  min-width: 152px;
  padding: 9px 22px;
}

.empty-calm {
  padding: 28px 16px;
  text-align: center;
}

.empty-calm-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--ink-secondary);
}

.empty-calm-desc {
  margin-top: 6px;
  font-size: 12.5px;
  color: var(--ink-muted);
}

/* History Table helpers */
.case-row-title {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
  font-weight: 600;
  color: var(--ink-primary);
}

.empty-inline {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 9px;
  padding: 26px 16px;
  color: var(--ink-muted);
  font-size: 13px;
}

/* ============================================================================
   DETAIL REPORT VERDICT HERO & CHECKS
   ============================================================================ */
.verdict-hero {
  padding: 20px 24px;
}

.verdict-hero-top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 20px;
  flex-wrap: wrap;
}

.verdict-badge-row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.verdict-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 700;
}

.verdict-pill.is-danger {
  background: rgba(220, 62, 50, 0.25);
  border: 1px solid rgba(248, 128, 118, 0.45);
  color: #ffd7d4;
}

.verdict-pill.is-warning {
  background: rgba(232, 152, 34, 0.24);
  border: 1px solid rgba(246, 192, 98, 0.45);
  color: #ffebc7;
}

.verdict-pill.is-success {
  background: rgba(52, 178, 108, 0.24);
  border: 1px solid rgba(114, 218, 160, 0.45);
  color: #d6f8e4;
}

.verdict-file-meta {
  font-size: 12px;
  color: var(--hero-muted);
}

.verdict-headline {
  margin: 10px 0 4px;
  font-size: 18px;
  font-weight: 700;
  color: #fffbf5;
  line-height: 1.35;
}

.verdict-sub {
  margin: 0;
  font-size: 13px;
  color: var(--hero-muted);
  max-width: 760px;
}

.verdict-versions {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 6px;
}

.verdict-ver-label {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.05em;
  color: var(--hero-muted);
}

.verdict-ver-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.verdict-ver-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  border-radius: 8px;
  border: 1px solid rgba(255, 240, 220, 0.2);
  background: rgba(255, 248, 238, 0.08);
  color: #f3e6d8;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease;
}

.verdict-ver-btn:hover {
  background: rgba(255, 248, 238, 0.16);
}

.verdict-ver-btn.active {
  background: var(--brand);
  border-color: #e68c68;
  color: #fffbf5;
}

.verdict-ver-tag {
  font-size: 11px;
  opacity: 0.88;
}

.kpi-unit {
  font-size: 13px;
  font-weight: 500;
  color: var(--ink-muted);
  margin-left: 3px;
}

/* Check Matrix & Findings */
.check-matrix {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(265px, 1fr));
  gap: 12px;
}

.check-card {
  text-align: left;
  border: 1px solid var(--border-hairline);
  border-left-width: 4px;
  border-radius: var(--radius-md);
  padding: 13px 14px;
  background: var(--bg-surface);
  cursor: pointer;
  transition: border-color 0.15s ease, box-shadow 0.15s ease, transform 0.15s ease;
}

.check-card:hover {
  box-shadow: var(--shadow-xs);
  transform: translateY(-1px);
}

.check-card.st-fail {
  border-left-color: var(--danger);
}

.check-card.st-warning {
  border-left-color: var(--warning);
}

.check-card.st-pass {
  border-left-color: var(--success);
}

.check-card.selected {
  border-color: var(--brand);
  background: var(--brand-soft);
  box-shadow: 0 0 0 2px rgba(194, 83, 45, 0.15);
}

.check-card-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 8px;
  font-size: 13px;
  color: var(--ink-primary);
}

.check-card-desc {
  margin-top: 6px;
  font-size: 12px;
  color: var(--ink-secondary);
  line-height: 1.45;
}

.finding-row {
  border: 1px solid var(--border-hairline);
  border-left-width: 4px;
  border-radius: var(--radius-md);
  padding: 13px 15px;
  background: var(--bg-subtle);
}

.finding-row.sev-blocker {
  border-left-color: var(--danger);
  background: #fffaf9;
}

.finding-row.sev-warning {
  border-left-color: var(--warning);
  background: #fffcf6;
}

.finding-row.sev-info {
  border-left-color: var(--info);
}

.finding-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  font-size: 13.5px;
  color: var(--ink-primary);
}

.finding-detail {
  margin-top: 7px;
  font-size: 13px;
  color: var(--ink-secondary);
  line-height: 1.55;
}

.finding-snippet {
  margin-top: 7px;
  padding: 8px 11px;
  border-radius: 7px;
  background: var(--muted-bg);
  font-size: 12px;
  color: var(--ink-secondary);
  word-break: break-word;
}

.finding-sug {
  margin-top: 7px;
  font-size: 12.5px;
  font-weight: 500;
  color: var(--brand-ink);
}

.criteria-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 10px 22px;
  font-size: 13px;
  color: var(--ink-secondary);
}

.criteria-pills strong {
  color: var(--ink-primary);
}

.reason-list {
  margin: 5px 0 0;
  padding-left: 16px;
  font-size: 12px;
  line-height: 1.5;
}

.mini-item {
  border: 1px solid var(--border-hairline);
  border-radius: 9px;
  padding: 10px 12px;
  background: var(--bg-subtle);
}

.mini-item-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: var(--ink-primary);
  margin-bottom: 4px;
}

.excerpt-head {
  margin: 0 0 8px;
  font-size: 13.5px;
  font-weight: 700;
  color: var(--ink-primary);
}

.excerpt-list {
  margin: 0;
  padding-left: 18px;
  font-size: 13px;
  line-height: 1.6;
  color: var(--ink-secondary);
}

/* ============================================================================
   FOCUSED EDITORIAL AUDIT REPORT (CLEAN HIERARCHY, LOW NOISE)
   ============================================================================ */
.detail-subtitle {
  line-height: 1.5;
}

.detail-assistive-note {
  color: var(--ink-muted);
}

.audit-focus-bar {
  display: flex;
  align-items: stretch;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  border-radius: 12px;
  padding: 6px 14px 6px 8px;
}

.audit-focus-metrics {
  display: flex;
  align-items: stretch;
  gap: 4px;
  flex-wrap: wrap;
}

.focus-metric {
  display: inline-flex;
  align-items: baseline;
  gap: 7px;
  padding: 8px 14px;
  border-radius: 9px;
  border: 1px solid transparent;
  background: transparent;
  cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease;
}

.focus-metric:hover {
  background: var(--bg-subtle);
}

.focus-metric.active {
  background: var(--bg-subtle);
  border-color: var(--border-strong);
}

.focus-metric.is-danger.active {
  background: rgba(192, 57, 43, 0.06);
  border-color: rgba(192, 57, 43, 0.3);
}

.focus-metric.is-warning.active {
  background: rgba(217, 130, 43, 0.08);
  border-color: rgba(217, 130, 43, 0.35);
}

.focus-metric-num {
  font-size: 20px;
  font-weight: 700;
  line-height: 1;
}

.focus-metric.is-danger .focus-metric-num {
  color: var(--danger);
}

.focus-metric.is-warning .focus-metric-num {
  color: #b4610e;
}

.focus-metric.is-info .focus-metric-num {
  color: var(--ink-primary);
}

.focus-metric.is-zero .focus-metric-num {
  color: var(--ink-muted);
  font-weight: 600;
}

.focus-metric-label {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink-secondary);
}

.audit-focus-side {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  padding: 4px 0;
}

.audit-focus-facts {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 12.5px;
  color: var(--ink-muted);
}

.focus-ver-tag {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-secondary);
  padding: 2px 8px;
  border-radius: 6px;
  background: var(--bg-subtle);
}

.audit-detail-tabs .tab-count {
  margin-left: 6px;
  font-size: 12px;
  color: var(--ink-muted);
  font-weight: 600;
}

.audit-detail-tabs .tab-btn.active .tab-count {
  color: var(--brand);
}

.scope-strip {
  border: 1px solid var(--border-hairline);
  border-radius: 10px;
  background: var(--bg-surface);
  overflow: hidden;
}

.scope-strip.is-warn {
  border-color: rgba(217, 130, 43, 0.3);
  background: #fffcf7;
}

.scope-strip-head {
  width: 100%;
  border: 0;
  background: transparent;
  padding: 9px 14px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  cursor: pointer;
  text-align: left;
  font-size: 12.5px;
  color: var(--ink-secondary);
}

.scope-strip.is-warn .scope-strip-head {
  color: #8c5215;
}

.scope-strip-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.scope-strip-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.scope-strip-toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-muted);
}

.scope-strip-body {
  border-top: 1px solid var(--border-hairline);
  padding: 10px 14px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  background: var(--bg-surface);
}

.scope-strip-row {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 12.5px;
  line-height: 1.5;
  color: var(--ink-secondary);
}

.scope-state-tag {
  flex-shrink: 0;
  font-size: 11px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 4px;
}

.scope-state-tag.tone-warning {
  background: rgba(217, 130, 43, 0.14);
  color: #9e540d;
}

.scope-state-tag.tone-info {
  background: var(--bg-subtle);
  color: var(--ink-secondary);
}

.audit-filter-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.filter-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 10px;
  border-radius: 7px;
  border: 1px solid var(--border-hairline);
  background: var(--bg-surface);
  color: var(--ink-secondary);
  font-size: 12px;
  cursor: pointer;
  transition: all 0.14s ease;
}

.filter-pill:hover {
  border-color: var(--border-strong);
  color: var(--ink-primary);
}

.filter-pill.active {
  background: var(--ink-primary);
  border-color: var(--ink-primary);
  color: #fff;
  font-weight: 600;
}

.finding-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.finding-section-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.finding-section-head h3 {
  margin: 0;
  font-size: 13.5px;
  font-weight: 700;
  color: var(--ink-primary);
}

.finding-section-count {
  font-size: 12px;
  font-weight: 700;
  color: var(--ink-muted);
}

.finding-section-sub {
  font-size: 12px;
  color: var(--ink-muted);
  font-weight: 400;
}

.finding-section-toggle {
  width: 100%;
  border: 1px solid var(--border-hairline);
  border-radius: 10px;
  background: var(--bg-surface);
  padding: 10px 14px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  cursor: pointer;
  text-align: left;
}

.finding-section-toggle:hover {
  background: var(--bg-subtle);
}

.finding-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
}

.finding-section-head.is-danger .finding-dot {
  background: var(--danger);
}

.finding-section-head.is-warning .finding-dot {
  background: var(--warning);
}

.finding-section-head.is-info .finding-dot {
  background: var(--ink-muted);
}

.finding-sheet {
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  border-radius: 12px;
  overflow: hidden;
}

.finding-sheet.is-blocker {
  border-left: 3px solid var(--danger);
}

.finding-sheet.is-warning {
  border-left: 3px solid var(--warning);
}

.finding-sheet.is-info {
  border-left: 3px solid var(--border-strong);
}

.finding-item {
  padding: 14px 18px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.finding-item + .finding-item {
  border-top: 1px solid var(--border-hairline);
}

.finding-item-head {
  display: flex;
  align-items: baseline;
  gap: 10px;
  flex-wrap: wrap;
}

.finding-index {
  flex-shrink: 0;
  width: 20px;
  height: 20px;
  border-radius: 6px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 11.5px;
  font-weight: 700;
}

.finding-index.is-danger {
  background: rgba(192, 57, 43, 0.11);
  color: var(--danger);
}

.finding-index.is-warning {
  background: rgba(217, 130, 43, 0.13);
  color: #a65c12;
}

.finding-index.is-info {
  background: var(--bg-subtle);
  color: var(--ink-muted);
}

.finding-title {
  margin: 0;
  font-size: 14.5px;
  font-weight: 700;
  color: var(--ink-primary);
  line-height: 1.4;
}

.finding-loc-bar {
  margin: 2px 0 2px 30px;
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
}

.finding-page-pill {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 6px;
  font-size: 11.5px;
  font-weight: 700;
  background: rgba(180, 83, 9, 0.11);
  color: #9a3412;
  border: 1px solid rgba(180, 83, 9, 0.22);
  white-space: nowrap;
}

.finding-page-pill.is-estimated {
  background: rgba(180, 83, 9, 0.06);
  border-style: dashed;
  color: #9a4a1a;
}

.finding-chapter-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 8px;
  border-radius: 6px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  font-size: 12px;
  line-height: 1.4;
  max-width: 100%;
}

.finding-chapter-k {
  font-size: 10.5px;
  font-weight: 700;
  color: var(--ink-muted);
  flex-shrink: 0;
}

.finding-chapter-v {
  font-weight: 600;
  color: var(--ink-primary);
  word-break: break-word;
}

.finding-section-crumb {
  font-size: 12px;
  color: var(--ink-secondary);
  line-height: 1.4;
  word-break: break-word;
}

.finding-locate-strip {
  margin: 2px 0 2px 30px;
  padding: 6px 10px;
  border-radius: 7px;
  background: rgba(248, 245, 240, 0.92);
  border: 1px solid var(--border-hairline);
  display: flex;
  align-items: center;
  gap: 8px;
}

.finding-locate-label {
  flex-shrink: 0;
  font-size: 11px;
  font-weight: 700;
  color: var(--ink-muted);
  padding: 1px 6px;
  border-radius: 4px;
  background: rgba(0, 0, 0, 0.04);
}

.finding-locate-text {
  flex: 1;
  min-width: 0;
  font-size: 12.5px;
  line-height: 1.45;
  color: var(--ink-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.finding-copy-btn {
  flex-shrink: 0;
  border: 1px solid var(--border-subtle, #ddd5c9);
  background: #fff;
  color: var(--ink-secondary);
  border-radius: 6px;
  padding: 3px 9px;
  font-size: 11.5px;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.15s ease;
}

.finding-copy-btn:hover {
  border-color: var(--brand);
  color: var(--brand);
}

.finding-copy-btn.is-copied {
  border-color: #2f7d4d;
  color: #2f7d4d;
  background: rgba(47, 125, 77, 0.08);
}

.finding-body {
  margin: 0 0 0 30px;
  font-size: 13.5px;
  line-height: 1.6;
  color: var(--ink-secondary);
}

.finding-action {
  margin: 0 0 0 30px;
  font-size: 13px;
  line-height: 1.5;
  color: var(--brand);
}

.finding-action span {
  font-weight: 600;
}

.finding-meta-row {
  margin: 2px 0 0 30px;
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.finding-tag {
  font-size: 11.5px;
  color: var(--ink-muted);
}

.finding-meta-note {
  font-size: 11.5px;
  color: var(--ink-muted);
}

.finding-evidence-btn {
  border: 0;
  background: transparent;
  padding: 0;
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-secondary);
  cursor: pointer;
}

.finding-evidence-btn:hover {
  color: var(--brand);
}

.finding-evidence-box {
  margin: 4px 0 0 30px;
  padding: 9px 12px;
  border-radius: 8px;
  background: var(--bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.finding-evidence-line {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 12.5px;
  line-height: 1.5;
  color: var(--ink-secondary);
  word-break: break-word;
}

.finding-evidence-key {
  flex-shrink: 0;
  font-size: 11px;
  font-weight: 600;
  color: var(--ink-muted);
  width: 52px;
}

.report-meta-link {
  border: 0;
  background: transparent;
  padding: 0;
  color: var(--brand);
  font-weight: 600;
  font-size: inherit;
  font-family: inherit;
  cursor: pointer;
  text-decoration: underline;
  text-underline-offset: 2px;
}

.report-ver-pills {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.report-ver-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 9px;
  border-radius: 6px;
  border: 1px solid var(--border-hairline);
  background: var(--bg-subtle);
  color: var(--ink-secondary);
  font-size: 12px;
  white-space: nowrap;
  flex-shrink: 0;
  cursor: pointer;
  transition: all 0.14s ease;
}

.report-ver-btn.active {
  border-color: var(--brand);
  background: rgba(194, 89, 52, 0.1);
  color: var(--brand);
  font-weight: 600;
}

.passed-accordion {
  border: 1px solid var(--border-hairline);
  border-radius: 10px;
  background: var(--bg-surface);
  overflow: hidden;
  margin-top: 4px;
}

.passed-accordion-toggle {
  width: 100%;
  border: 0;
  background: transparent;
  padding: 11px 14px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  cursor: pointer;
  text-align: left;
  color: var(--ink-primary);
}

.passed-accordion-toggle:hover {
  background: var(--bg-subtle);
}

.passed-accordion-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex-wrap: wrap;
  font-size: 13px;
}

.passed-check-icon {
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: rgba(47, 158, 98, 0.14);
  color: var(--success);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.passed-preview {
  font-size: 12px;
  color: var(--ink-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.passed-accordion-act {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  color: var(--ink-muted);
  flex-shrink: 0;
}

.passed-accordion-body {
  border-top: 1px solid var(--border-hairline);
  padding: 10px 14px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  background: var(--bg-subtle);
}

.passed-row {
  display: flex;
  align-items: baseline;
  gap: 10px;
  flex-wrap: wrap;
  font-size: 12.5px;
  color: var(--ink-primary);
}

/* ============================================================================
   LIVE REAL-TIME AUDIT PROGRESS PANEL
   ============================================================================ */
.live-progress-panel {
  border: 1px solid rgba(194, 89, 52, 0.28);
  border-radius: 12px;
  padding: 14px 16px;
  background: linear-gradient(180deg, #fffdf9 0%, #faf3ec 100%);
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.live-progress-panel.is-compact {
  padding: 12px 14px;
  gap: 8px;
}

.live-progress-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.live-progress-title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--ink-primary);
}

.live-progress-meta {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  color: var(--ink-secondary);
}

.live-progress-pct {
  font-weight: 700;
  color: var(--brand);
}

.live-progress-sep {
  color: var(--ink-faint);
}

.live-progress-bar {
  width: 100%;
  height: 7px;
  border-radius: 999px;
  background: rgba(194, 89, 52, 0.14);
  overflow: hidden;
}

.live-progress-fill {
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, #c25934 0%, #df7a4f 100%);
  transition: width 0.35s ease;
}

.live-progress-detail {
  font-size: 12.5px;
  color: var(--ink-secondary);
}

.live-step-grid {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 8px;
  margin-top: 2px;
}

.live-step-item {
  border: 1px solid var(--border-hairline);
  border-radius: 9px;
  padding: 8px 10px;
  background: rgba(255, 255, 255, 0.72);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.live-step-item.is-running {
  border-color: rgba(194, 89, 52, 0.45);
  background: #ffffff;
  box-shadow: 0 2px 8px rgba(194, 89, 52, 0.08);
}

.live-step-item.is-done {
  border-color: rgba(47, 158, 98, 0.28);
  background: rgba(47, 158, 98, 0.05);
}

.live-step-item.is-skipped {
  opacity: 0.62;
}

.live-step-top {
  display: flex;
  align-items: center;
  gap: 6px;
}

.live-step-dot {
  width: 16px;
  height: 16px;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  background: var(--border-hairline);
  color: #ffffff;
}

.live-step-item.is-done .live-step-dot {
  background: #2f9e62;
}

.live-step-item.is-running .live-step-dot {
  background: rgba(194, 89, 52, 0.16);
}

.live-step-pulse {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--brand);
  animation: livePulse 1.1s ease-in-out infinite;
}

@keyframes livePulse {
  0%, 100% { transform: scale(0.85); opacity: 0.55; }
  50% { transform: scale(1.18); opacity: 1; }
}

.live-step-name {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  flex: 1;
}

.live-step-badge {
  font-size: 10.5px;
  color: var(--ink-muted);
  flex-shrink: 0;
}

.live-step-item.is-running .live-step-badge {
  color: var(--brand);
  font-weight: 600;
}

.live-step-item.is-done .live-step-badge {
  color: #2f9e62;
  font-weight: 600;
}

.live-step-detail {
  font-size: 11.5px;
  color: var(--ink-muted);
  line-height: 1.4;
  word-break: break-word;
}

.live-llm-chips {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding-top: 4px;
  border-top: 1px dashed rgba(194, 89, 52, 0.18);
  font-size: 12px;
}

.live-llm-label {
  color: var(--ink-muted);
  font-weight: 500;
}

.live-llm-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 9px;
  border-radius: 999px;
  border: 1px solid var(--border-hairline);
  background: #ffffff;
  color: var(--ink-secondary);
}

.live-llm-chip i {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--ink-faint);
}

.live-llm-chip.is-running {
  border-color: rgba(194, 89, 52, 0.4);
  color: var(--brand);
}

.live-llm-chip.is-running i {
  background: var(--brand);
  animation: livePulse 1.1s ease-in-out infinite;
}

.live-llm-chip.is-done {
  border-color: rgba(47, 158, 98, 0.35);
  color: #267d4d;
}

.live-llm-chip.is-done i {
  background: #2f9e62;
}

.live-llm-chip em {
  font-style: normal;
  font-size: 11px;
  opacity: 0.85;
}

@media (max-width: 1080px) {
  .live-step-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 980px) {
  .wb-options-grid,
  .wb-adv-drawer {
    grid-template-columns: 1fr;
  }
  .live-step-grid {
    grid-template-columns: 1fr;
  }
  .verdict-versions {
    align-items: flex-start;
  }
}

.harvest-item-row {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 10px 12px;
  border: 1px solid #ebe2d8;
  border-radius: 8px;
  background: #fffdfb;
}
.harvest-item-row.is-dup {
  opacity: 0.58;
  background: #faf7f3;
}
.harvest-error-box {
  margin-bottom: 12px;
  padding: 10px 12px;
  border: 1px solid #e7b4ab;
  border-radius: 8px;
  background: #fdf1ee;
  color: #8f2f1f;
  font-size: 12.5px;
}
.harvest-error-title {
  font-weight: 600;
  margin-bottom: 4px;
}
.harvest-error-list,
.harvest-skip-list {
  margin: 0;
  padding-left: 18px;
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.harvest-skip-box {
  margin-top: 4px;
  padding: 8px 12px;
  border: 1px solid #f0e0bd;
  border-radius: 8px;
  background: #fdf8ec;
  color: #7a5a1a;
  font-size: 12px;
}
.harvest-skip-title {
  font-weight: 600;
  margin-bottom: 4px;
}
.batch-harvest-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding: 8px 18px;
  border-bottom: 1px solid var(--border-hairline);
  background: var(--bg-subtle);
}
.batch-progress-box {
  margin-bottom: 12px;
  padding: 10px 12px;
  border: 1px solid #d9c9b8;
  border-radius: 8px;
  background: #fffaf4;
}
.batch-progress-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12.5px;
  font-weight: 600;
  margin-bottom: 6px;
}
.batch-progress-track {
  height: 8px;
  border-radius: 999px;
  background: #efe5da;
  overflow: hidden;
}
.batch-progress-fill {
  height: 100%;
  border-radius: 999px;
  background: var(--brand);
  transition: width 0.2s ease;
}
.batch-case-group {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 10px 12px;
  border: 1px solid var(--border-hairline);
  border-radius: 10px;
  background: var(--bg-subtle);
}
.batch-case-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

/* ============================================================================
   PERSISTENT BACKGROUND AUDIT TASK CARDS
   ============================================================================ */
.audit-task-stack {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.detail-task-stack {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.task-title-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: min(520px, 52vw);
}

.task-mode-pill {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 999px;
  border: 1px solid var(--border-hairline);
  background: rgba(255, 255, 255, 0.72);
  color: var(--ink-secondary);
  font-size: 11px;
  font-weight: 500;
  line-height: 1.5;
  white-space: nowrap;
  flex-shrink: 0;
}

.task-sub-line {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  font-size: 12px;
  color: var(--ink-muted);
}

.task-file-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 100%;
}

.task-persist-hint {
  color: var(--ink-muted);
  font-size: 11.5px;
}

.task-detail-sub {
  margin-left: 8px;
  color: var(--ink-muted);
}

.task-ocr-line {
  align-self: flex-start;
  padding: 5px 9px;
  border-radius: 7px;
  border: 1px solid var(--border-hairline);
  background: rgba(255, 255, 255, 0.65);
  font-size: 12px;
  color: var(--ink-secondary);
}

.task-compact-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.audit-task-result {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 12px 16px;
  border-radius: 12px;
  border: 1px solid var(--border-hairline);
  background: var(--bg-surface);
  box-shadow: var(--shadow-sm);
}

.audit-task-result.is-completed {
  border-color: rgba(47, 158, 98, 0.25);
  background: linear-gradient(180deg, #fffefb 0%, #f6faf5 100%);
}

.audit-task-result.is-completed.is-fresh {
  border-color: rgba(194, 89, 52, 0.35);
  box-shadow: 0 3px 12px rgba(194, 89, 52, 0.08);
}

.audit-task-result.is-failed {
  border-color: rgba(190, 55, 55, 0.28);
  background: linear-gradient(180deg, #fffdfb 0%, #fbf2f1 100%);
}

.audit-task-result.is-compact {
  padding: 10px 14px;
  box-shadow: none;
}

.task-result-main {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  min-width: 0;
  flex: 1;
}

.task-result-icon {
  width: 26px;
  height: 26px;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.task-result-icon.is-completed {
  background: rgba(47, 158, 98, 0.14);
  color: #2f9e62;
}

.task-result-icon.is-failed {
  background: rgba(190, 55, 55, 0.12);
  color: var(--danger);
}

.task-result-text {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.task-result-title {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--ink-primary);
}

.task-result-meta {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  font-size: 12px;
  color: var(--ink-secondary);
}

.task-result-meta strong {
  color: var(--ink-primary);
}

.task-result-error {
  font-size: 12.5px;
  color: var(--danger);
  line-height: 1.5;
  word-break: break-word;
}

.task-result-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.task-close-btn {
  padding: 5px 7px;
  color: var(--ink-muted);
}

.task-close-btn:hover {
  color: var(--danger);
  background: var(--danger-soft);
}

.rev-file-pick {
  position: relative;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 9px 12px;
  border: 1px dashed var(--border-strong);
  border-radius: 8px;
  background: var(--bg-subtle);
  cursor: pointer;
  min-width: 0;
  max-width: 100%;
}

.rev-file-pick:hover {
  border-color: var(--brand);
  background: var(--brand-soft);
}

.rev-file-pick.has-file {
  border-style: solid;
  border-color: var(--brand-border);
}

.rev-file-native {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  opacity: 0;
  cursor: pointer;
}

.rev-file-btn {
  flex-shrink: 0;
  padding: 3px 10px;
  border-radius: 6px;
  border: 1px solid var(--border-hairline);
  background: var(--bg-surface);
  color: var(--ink-primary);
  font-size: 12px;
  font-weight: 600;
}

.rev-file-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12.5px;
  color: var(--ink-secondary);
}

.audit-export-dropdown {
  position: relative;
  display: inline-flex;
}

.audit-export-menu {
  position: absolute;
  top: calc(100% + 6px);
  right: 0;
  z-index: 40;
  width: 288px;
  padding: 6px;
  border-radius: 12px;
  background: var(--bg-surface);
  border: 1px solid var(--border-subtle);
  box-shadow: 0 12px 32px rgba(45, 29, 18, 0.14);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.audit-export-item {
  width: 100%;
  text-align: left;
  padding: 9px 11px;
  border-radius: 8px;
  border: 1px solid transparent;
  background: transparent;
  cursor: pointer;
  transition: background 0.15s ease, border-color 0.15s ease;
}

.audit-export-item:hover {
  background: var(--brand-soft);
  border-color: var(--brand-border);
}

.audit-export-item-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 13px;
  font-weight: 600;
  color: var(--ink-primary);
}

.audit-export-ext {
  font-size: 11px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(140, 70, 39, 0.1);
  color: var(--brand-ink);
}

.audit-export-item-sub {
  margin-top: 3px;
  font-size: 11.5px;
  line-height: 1.45;
  color: var(--ink-muted);
}
</style>
