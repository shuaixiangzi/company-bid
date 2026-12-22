<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue';
import { Checkbox, DatePicker } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type {
  FinalBidAiReview,
  FinalBidAiReviewDimension,
  FinalBidAuditCheckItem,
  FinalBidAuditDetail,
  FinalBidAuditFinding,
  FinalBidAuditSummary,
} from '@/api/types';
import Icon from '@/components/Icon.vue';
import { useToast } from '@/stores/toast';
import { formatBytes, formatTime } from '@/utils/format';

const props = withDefaults(
  defineProps<{
    projectId: string;
    sourceRunId?: string | null;
    canUpload: boolean;
    defaultExpanded?: boolean;
    embedded?: boolean;
  }>(),
  {
    sourceRunId: null,
    defaultExpanded: true,
    embedded: false,
  },
);

const emit = defineEmits<{
  summaryChange: [summary: { count: number; latest: FinalBidAuditSummary | null }];
}>();

const toast = useToast();

const loadingList = ref(false);
const loadingDetail = ref(false);
const uploading = ref(false);
const dragOver = ref(false);
const audits = ref<FinalBidAuditSummary[]>([]);
const selectedAuditId = ref<string>('');
const activeDetail = ref<FinalBidAuditDetail | null>(null);
const activeTab = ref<'all' | 'blocker' | 'warning' | 'ai_review' | 'diff'>('all');
const selectedCheckId = ref<string>('');
const selectedAiDim = ref<FinalBidAiReviewDimension | ''>('');
const showAiPreview = ref(false);
const runningAiReview = ref(false);
const aiReviewError = ref('');
const showAllVersions = ref(false);
let selectAuditSeq = 0;
let aiReviewSeq = 0;

const visibleAudits = computed(() => {
  if (showAllVersions.value || audits.value.length <= 6) return audits.value;
  const first = audits.value.slice(0, 6);
  const selected = audits.value.find((item) => item.audit_id === selectedAuditId.value);
  if (selected && !first.some((item) => item.audit_id === selected.audit_id)) {
    return [...first, selected];
  }
  return first;
});

const AI_REVIEW_ROADMAP = [
  {
    title: '1. 跨项目串标 / 张冠李戴排查',
    desc: '专门扫描补写技术方案时从旧标书复制遗留的旧项目名、旧业主、旧地名与错介质（例如输油标中混入“天然气”或外省管线名）。',
  },
  {
    title: '2. 商务实质性条款前后矛盾复核',
    desc: '将终稿投标函、偏差表、承诺书与正文中的服务期、质保期、交付份数、不分包条款逐项对齐招标原文，揪出前后打架。',
  },
  {
    title: '3. 技术评分细则覆盖漏项排查',
    desc: '对照招标详细技术评分表（重难点分析、HSE、应急预案、培训、外部协调等），检查《服务方案》是否遗漏得分细项。',
  },
  {
    title: '4. 隐性多余/高风险承诺提醒',
    desc: '识别招标未要求却因复制旧模板带入的“终身免费维护”“2 小时到场”“承担一切连带责任”等超范围高风险承诺。',
  },
];

const DEFAULT_CHECK_CATALOG = [
  { check_id: 'todo_and_highlight', label: '待办标记与荧光高亮清零', desc: '全文（正文、表格、页眉页脚、文本框）扫描残留【待办】标签与黄色高亮底色' },
  { check_id: 'placeholders_and_refs', label: '未填占位符、日期槽与引用域', desc: '检查未渲染 [[page:]]/[[link:]]、书签域错、待核填占位及空白日期槽' },
  { check_id: 'pricing_and_arithmetic', label: '报价大小写、三处一致、限价与算术', desc: '人民币大写↔小写精确换算、投标函/开标一览表/汇总表一致、最高限价红线与分项算术' },
  { check_id: 'dates_and_deadline', label: '签署日期与开标截止逻辑', desc: '校验封面/投标函/授权书日期不晚于开标日、授权日期不晚于签署日及跨年旧日期' },
  { check_id: 'archive_personnel_and_certs', label: '档案库人员状态与证照有效期反查', desc: '反查公司档案库拦截已离职人员、提示在建占用人员及开标日已过期/临期证照' },
  { check_id: 'identity_consistency', label: '投标人主体与招标编号一致性', desc: '核对封面及前部章节公司全称与招标编号，防历史模板复制串号' },
  { check_id: 'wps_and_layout', label: '目录页码、空白页与图片清晰度（Word 含 WPS 刷域）', desc: 'Word 同步用 WPS 刷目录页码并导出目录更新版 PDF；PDF 直接核查文字层、目录项、空白页与低清图' },
  { check_id: 'draft_diff_and_p0', label: '初稿差异对比与核心贴图核查', desc: '对照系统初稿统计字数/图片/章节修改与待办清零率，核查信誉截图等节贴图情况' },
];

// Upload form controls
const fileInput = ref<HTMLInputElement | null>(null);
const pendingFile = ref<File | null>(null);
const showAdvanced = ref(false);
const ceilingWan = ref('');
const bidDeadline = ref('');
const runWps = ref(true);
const notes = ref('');

const pendingIsPdf = computed(() => Boolean(pendingFile.value?.name.toLowerCase().endsWith('.pdf')));
const activeIsPdf = computed(
  () =>
    activeDetail.value?.source_format === 'pdf' ||
    Boolean(activeDetail.value?.original_filename.toLowerCase().endsWith('.pdf')),
);

const report = computed(() => activeDetail.value?.report ?? null);
const activeAiReview = computed<FinalBidAiReview | null>(() => activeDetail.value?.ai_review ?? null);
const activeIsMostlyScanned = computed(() => Boolean(report.value?.pdf_metrics?.is_mostly_scanned));
const filteredAiFindings = computed(() => {
  const list = activeAiReview.value?.findings ?? [];
  if (!selectedAiDim.value) return list;
  return list.filter((f) => f.dimension === selectedAiDim.value);
});
const selectedAiDimLabel = computed(() => {
  if (!selectedAiDim.value) return '';
  return activeAiReview.value?.dimensions.find((d) => d.dimension === selectedAiDim.value)?.label ?? '';
});

function toggleAiDimFilter(dim: FinalBidAiReviewDimension) {
  selectedAiDim.value = selectedAiDim.value === dim ? '' : dim;
}

function aiRiskMeta(level: string) {
  if (level === 'high') return { tone: 'danger', label: '高语义风险' };
  if (level === 'medium') return { tone: 'warning', label: '中语义风险' };
  return { tone: 'info', label: '未见明显语义风险（仅供参考）' };
}

function aiSeverityLabel(sev: string): string {
  if (sev === 'high') return '高风险建议';
  if (sev === 'medium') return '中风险建议';
  return '提示建议';
}

function openAiReviewSection() {
  if (activeDetail.value && report.value) {
    activeTab.value = 'ai_review';
    showAiPreview.value = false;
  } else {
    showAiPreview.value = !showAiPreview.value;
  }
}

async function triggerAiReview(force = false) {
  if (!activeDetail.value || runningAiReview.value) return;
  const reqProjectId = props.projectId;
  const reqAuditId = activeDetail.value.audit_id;
  const seq = ++aiReviewSeq;
  runningAiReview.value = true;
  aiReviewError.value = '';
  activeTab.value = 'ai_review';
  const isStillCurrent = () =>
    seq === aiReviewSeq &&
    props.projectId === reqProjectId &&
    selectedAuditId.value === reqAuditId &&
    activeDetail.value?.audit_id === reqAuditId;
  try {
    const updated = await api.runFinalBidAiReview(reqProjectId, reqAuditId, { force });
    if (!isStillCurrent()) return;
    activeDetail.value = updated;
    selectedAiDim.value = '';
    const listRes = await api.listFinalBidAudits(reqProjectId);
    if (!isStillCurrent()) return;
    audits.value = listRes.items || [];
    emit('summaryChange', { count: audits.value.length, latest: audits.value[0] ?? null });
    const cnt = updated.ai_review?.counts?.total ?? 0;
    toast.info(
      `v${updated.version_no} AI 语义深度复核完成：共 ${cnt} 条建议（仅作辅助，需人工核对原件）`,
      '已完成深度复核，请逐项对照原件确认',
    );
  } catch (err) {
    if (!isStillCurrent()) return;
    const msg = err instanceof Error ? err.message : 'AI 语义深度复核执行失败';
    aiReviewError.value = msg;
    toast.error('AI 语义深度复核未完成', msg);
  } finally {
    if (seq === aiReviewSeq) {
      runningAiReview.value = false;
    }
  }
}
const SEVERITY_RANK: Record<string, number> = { blocker: 0, warning: 1, info: 2 };
const allFindings = computed<FinalBidAuditFinding[]>(() => {
  const list = [...(report.value?.findings ?? [])];
  list.sort((a, b) => (SEVERITY_RANK[a.severity] ?? 9) - (SEVERITY_RANK[b.severity] ?? 9));
  return list;
});
const blockerFindings = computed(() => allFindings.value.filter((f) => f.severity === 'blocker'));
const warningFindings = computed(() => allFindings.value.filter((f) => f.severity === 'warning'));
const filteredFindings = computed(() => {
  let base = allFindings.value;
  if (activeTab.value === 'blocker') base = blockerFindings.value;
  else if (activeTab.value === 'warning') base = warningFindings.value;
  if (selectedCheckId.value) {
    base = base.filter((f) => f.check_id === selectedCheckId.value);
  }
  return base;
});
const selectedCheckLabel = computed(() => {
  if (!selectedCheckId.value) return '';
  return report.value?.checks.find((c) => c.check_id === selectedCheckId.value)?.label ?? '';
});

function toggleCheckFilter(checkId: string) {
  if (selectedCheckId.value === checkId) {
    selectedCheckId.value = '';
    return;
  }
  selectedCheckId.value = checkId;
  activeTab.value = 'all';
}

const selectedCheckTotalFindings = computed(() => {
  if (!selectedCheckId.value) return 0;
  return allFindings.value.filter((f) => f.check_id === selectedCheckId.value).length;
});

type PanelUnverifiedItem = { key: string; label: string; state: string; tone: 'warning' | 'info'; reason: string };

const PANEL_UNVERIFIED_RE = /离线|不可达|已跳过|跳过|未执行|未启用|未配置|不可用|未就绪|未完成|缺条件|未核实|未识别|未检出明确|无文字层|纯图|纯扫描|未上传|未填写|识别失败|刷域失败|核验失败|执行失败|正文[^，。；]{0,16}(?:未|离线|跳过|失败)/;

function classifyPanelUnverified(text: string): { state: string; tone: 'warning' | 'info' } {
  if (/离线|不可达|断网|offline|unreachable/i.test(text)) return { state: '离线', tone: 'warning' };
  if (/跳过|skipped|disabled/i.test(text)) return { state: '已跳过', tone: 'info' };
  if (/失败|failed|接口异常|异常中断/i.test(text)) return { state: '失败', tone: 'warning' };
  if (/未配置|未启用|不可用|未就绪|缺条件|未上传|未填写|无文字层|纯图|纯扫描|未识别|未检出明确|缺失|扫描页/.test(text)) return { state: '缺条件', tone: 'warning' };
  return { state: '待核对', tone: 'info' };
}

function isCheckUnverified(chk: FinalBidAuditCheckItem): boolean {
  if (chk.status !== 'pass') return false;
  if (chk.summary && PANEL_UNVERIFIED_RE.test(chk.summary)) return true;
  const detail = activeDetail.value;
  const rep = report.value;
  if (!detail || !rep) return false;
  if (chk.check_id === 'pricing_and_arithmetic') {
    const pricing = rep.pricing;
    if (!pricing || pricing.canonical_total_wan == null || pricing.ceiling_wan == null || pricing.within_ceiling == null) return true;
  }
  if (chk.check_id === 'wps_and_layout') {
    if (activeIsPdf.value) {
      const pm = rep.pdf_metrics;
      if (!pm || pm.is_mostly_scanned || (pm.scanned_pages ?? 0) > 0) return true;
    } else if (detail.wps_status !== 'refreshed') {
      return true;
    }
  }
  return false;
}

function checkCardClass(chk: FinalBidAuditCheckItem): string {
  return isCheckUnverified(chk) ? 'st-warning' : `st-${chk.status}`;
}

const unverifiedItems = computed<PanelUnverifiedItem[]>(() => {
  const detail = activeDetail.value;
  const rep = report.value;
  if (!detail || !rep) return [];
  const items: PanelUnverifiedItem[] = [];
  const coveredCheckIds = new Set<string>();
  const push = (item: PanelUnverifiedItem) => {
    if (!items.some((x) => x.key === item.key)) items.push(item);
  };
  const pricing = rep.pricing;
  if (!pricing) {
    push({ key: 'pricing', label: '报价与算术', state: '缺条件', tone: 'warning', reason: '未返回报价与限价核验数据；报价大小写、三处一致、算术与限价比对均未自动核实，需人工核对报价原件。' });
    coveredCheckIds.add('pricing_and_arithmetic');
  } else {
    if (pricing.canonical_total_wan == null) {
      push({ key: 'pricing_total', label: '报价总价', state: '缺条件', tone: 'warning', reason: '未检出明确投标总价；大小写、三处一致与算术无法完整核验，需人工对照报价原件。' });
      coveredCheckIds.add('pricing_and_arithmetic');
    }
    if (pricing.ceiling_wan == null) {
      push({ key: 'pricing_ceiling', label: '最高限价', state: '缺条件', tone: 'warning', reason: '最高限价未识别或未填写；无法判断报价是否超限价，需人工对照招标文件及报价表。' });
      coveredCheckIds.add('pricing_and_arithmetic');
    } else if (pricing.canonical_total_wan != null && pricing.within_ceiling == null) {
      push({ key: 'pricing_compare', label: '报价与限价比对', state: '缺条件', tone: 'warning', reason: '未返回是否超限价的比对结论，可能缺少有效报价总价或限价比对条件；需人工核对报价与最高限价。' });
      coveredCheckIds.add('pricing_and_arithmetic');
    }
  }
  if (activeIsPdf.value) {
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
  for (const chk of rep.checks || []) {
    if (coveredCheckIds.has(chk.check_id) || !isCheckUnverified(chk)) continue;
    const cls = classifyPanelUnverified(chk.summary || '');
    push({ key: `check_${chk.check_id}`, label: chk.label, state: cls.state, tone: cls.tone, reason: chk.summary });
  }
  const ai = activeAiReview.value;
  if (ai?.coverage?.truncated) {
    push({ key: 'ai_coverage', label: 'AI 语义复核覆盖范围', state: '缺条件', tone: 'warning', reason: `复核内容已截断（覆盖 ${Math.round((ai.coverage.coverage_ratio ?? 0) * 100)}%）；未覆盖部分需人工对照原件，AI 结论仅作辅助。` });
  }
  if (ai && (ai.coverage?.scanned_pages ?? 0) > 0) {
    push({ key: 'ai_scanned', label: 'AI 语义复核扫描页', state: '缺条件', tone: 'warning', reason: `含 ${ai.coverage?.scanned_pages} 页扫描图片未纳入文字语义复核，需人工对照原件。` });
  }
  return items;
});

const unverifiedCheckCount = computed(() => (report.value?.checks ?? []).filter((c) => isCheckUnverified(c)).length);
const verifiedCleanCount = computed(() => Math.max(0, (report.value?.counts?.checks_passed ?? 0) - unverifiedCheckCount.value));

const verdictMeta = computed(() => {
  const detail = activeDetail.value;
  if (!detail) return null;
  const unverifiedCount = unverifiedItems.value.length;
  if (detail.overall_status === 'fail') {
    return {
      tone: 'danger',
      title: `发现 ${detail.blocker_count} 项废标红线，建议修正后重新上传复检`,
      sub: '红线阻断项涉及未清待办、大小写/三处报价矛盾、超最高限价、离职人员/过期证照或书签域错误，请优先核对修正；本报告仅作人工辅助，请对照原件确认。',
    };
  }
  if (detail.overall_status === 'warning') {
    return {
      tone: 'warning',
      title: `未检出废标红线阻断，另有 ${detail.warning_count} 项人工核对提醒${unverifiedCount ? `及 ${unverifiedCount} 项未核实` : ''}`,
      sub: '自动检查仅作辅助，请按提醒及未核实原因逐项对照原件确认。',
    };
  }
  if (unverifiedCount > 0) {
    return {
      tone: 'warning',
      title: `未检出废标红线与提醒，但有 ${unverifiedCount} 项未自动核实`,
      sub: '请查看下方未核实原因，对照原件逐项确认。',
    };
  }
  return {
    tone: 'info',
    title: '本次自动检查暂未发现异常',
    sub: '自动检查仅作人工辅助，仍需人工对照原件及招标文件逐项核对确认。',
  };
});

function formatWan(val?: number | null): string {
  if (val === null || val === undefined || Number.isNaN(val)) return '—';
  return `${Number(val).toLocaleString('zh-CN', { maximumFractionDigits: 4 })} 万元`;
}

function severityLabel(sev: string): string {
  if (sev === 'blocker') return '红线阻断';
  if (sev === 'warning') return '人工提醒';
  return '信息提示';
}

function categoryLabel(cat: string): string {
  const map: Record<string, string> = {
    placeholders: '待办与占位',
    pricing: '报价与限价',
    dates_compliance: '日期与主体',
    personnel_archive: '人员与证照',
    layout_fields: '目录与排版',
    p0_checklist: '初稿对账',
  };
  return map[cat] || cat;
}

function fileUrl(kind: 'source_file' | 'source_docx' | 'source_pdf' | 'refreshed_docx' | 'refreshed_pdf'): string {
  if (!activeDetail.value) return '#';
  return api.finalBidAuditFileUrl(props.projectId, activeDetail.value.audit_id, kind);
}

async function loadAudits(selectId?: string) {
  if (!props.projectId) return;
  const reqProjectId = props.projectId;
  loadingList.value = true;
  try {
    const res = await api.listFinalBidAudits(reqProjectId);
    if (props.projectId !== reqProjectId) return;
    audits.value = res.items || [];
    emit('summaryChange', { count: audits.value.length, latest: audits.value[0] ?? null });
    const targetId = selectId || (audits.value[0]?.audit_id ?? '');
    if (targetId) {
      await selectAudit(targetId);
    } else {
      selectedAuditId.value = '';
      activeDetail.value = null;
    }
  } catch (err) {
    // Non-fatal: keep panel usable for fresh uploads
    if (props.projectId === reqProjectId && err instanceof ApiError && err.status !== 404) {
      toast.error(err.message);
    }
  } finally {
    loadingList.value = false;
  }
}

async function selectAudit(auditId: string) {
  const seq = ++selectAuditSeq;
  const reqProjectId = props.projectId;
  // A manual version switch invalidates any in-flight AI review bound to the old version.
  aiReviewSeq += 1;
  runningAiReview.value = false;
  selectedAuditId.value = auditId;
  loadingDetail.value = true;
  aiReviewError.value = '';
  try {
    const detail = await api.getFinalBidAudit(reqProjectId, auditId);
    if (
      seq !== selectAuditSeq ||
      props.projectId !== reqProjectId ||
      selectedAuditId.value !== auditId
    ) {
      return;
    }
    activeDetail.value = detail;
    selectedCheckId.value = '';
    selectedAiDim.value = '';
    activeTab.value = detail.blocker_count > 0 ? 'blocker' : 'all';
  } catch (err) {
    if (
      seq !== selectAuditSeq ||
      props.projectId !== reqProjectId ||
      selectedAuditId.value !== auditId
    ) {
      return;
    }
    toast.error(err instanceof Error ? err.message : '加载体检报告失败');
  } finally {
    if (seq === selectAuditSeq) {
      loadingDetail.value = false;
    }
  }
}

function onPickFile(event: Event) {
  const input = event.target as HTMLInputElement;
  const f = input.files?.[0];
  if (f) acceptFile(f);
  input.value = '';
}

function onDrop(event: DragEvent) {
  dragOver.value = false;
  const f = event.dataTransfer?.files?.[0];
  if (f) acceptFile(f);
}

function acceptFile(file: File) {
  const lower = file.name.toLowerCase();
  if (!lower.endsWith('.docx') && !lower.endsWith('.pdf')) {
    toast.error('仅支持上传 .docx（Word）或 .pdf 格式的终稿文件');
    return;
  }
  pendingFile.value = file;
}

async function submitAudit() {
  if (!pendingFile.value || uploading.value) return;
  uploading.value = true;
  try {
    const created = await api.createFinalBidAudit(props.projectId, pendingFile.value, {
      sourceRunId: props.sourceRunId,
      ceilingWan: ceilingWan.value,
      bidDeadline: bidDeadline.value,
      runWps: pendingIsPdf.value ? false : runWps.value,
      notes: notes.value,
    });
    pendingFile.value = null;
    notes.value = '';
    selectAuditSeq += 1;
    aiReviewSeq += 1;
    runningAiReview.value = false;
    activeDetail.value = created;
    selectedAuditId.value = created.audit_id;
    selectedCheckId.value = '';
    activeTab.value = created.blocker_count > 0 ? 'blocker' : 'all';
    const listRes = await api.listFinalBidAudits(props.projectId);
    audits.value = listRes.items || [];
    emit('summaryChange', { count: audits.value.length, latest: audits.value[0] ?? null });
    if (created.overall_status === 'pass') {
      toast.info(`第 v${created.version_no} 版体检完成：未检出自动异常项，仅作辅助，需人工对照原件确认`);
    } else if (created.overall_status === 'warning') {
      toast.info(`第 v${created.version_no} 版体检完成：未检出红线阻断，${created.warning_count} 项提醒及未核实项请人工核对原件`);
    } else {
      toast.error(`第 v${created.version_no} 版体检发现 ${created.blocker_count} 项红线阻断，请修正并人工对照原件复核`);
    }
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '终稿体检执行失败');
  } finally {
    uploading.value = false;
  }
}

watch(
  () => props.projectId,
  () => {
    selectAuditSeq += 1;
    aiReviewSeq += 1;
    runningAiReview.value = false;
    void loadAudits();
  },
);

onMounted(() => {
  void loadAudits();
});
</script>

<template>
  <section class="card fba-card" :class="{ 'is-embedded': embedded }" aria-labelledby="fba-title">
    <div class="card-header fba-header">
      <div class="fba-title-wrap">
        <div class="fba-title-row">
          <Icon name="shield" :size="17" style="color: var(--brand)" />
          <h2 id="fba-title" class="card-title">交标前终稿回传体检</h2>
          <span class="badge badge-info">本地规则核验 · 支持 .docx / .pdf · 8 项红线核验</span>
        </div>
        <div class="subtle fba-subtitle">
          线下定稿 Word（.docx）或 PDF（.pdf）均可回传体检；自动查待办残留、黄色高亮、报价/限价与证照有效期，Word 支持 WPS 刷目录页码导出 PDF；自动结果仅作人工辅助，不替代原件核对。
        </div>
      </div>
      <div class="fba-header-right">
        <button
          type="button"
          class="fba-ai-preview-btn"
          :class="{ active: showAiPreview || activeTab === 'ai_review' }"
          @click="openAiReviewSection"
        >
          <Icon name="sparkles" :size="14" />
          <span>AI 语义深度复核</span>
          <span class="fba-soon-tag" :class="{ 'is-done': Boolean(activeAiReview) }">
            {{
              runningAiReview
                ? '复核中…'
                : activeAiReview
                  ? `${activeAiReview.counts.total} 建议`
                  : '按需调用'
            }}
          </span>
        </button>
        <div v-if="audits.length" class="fba-version-strip">
          <button
            v-for="item in visibleAudits"
            :key="item.audit_id"
            type="button"
            class="fba-ver-pill"
            :class="{ active: item.audit_id === selectedAuditId, 'tone-fail': item.overall_status === 'fail', 'tone-warning': item.overall_status !== 'fail' }"
            @click="selectAudit(item.audit_id)"
          >
            <span class="fba-ver-dot" />
            <span>v{{ item.version_no }}</span>
            <span class="fba-ver-count">{{ item.blocker_count > 0 ? `${item.blocker_count}红` : item.warning_count > 0 ? `${item.warning_count}醒` : '待核' }}</span>
          </button>
          <button
            v-if="audits.length > 6"
            type="button"
            class="fba-ver-pill fba-ver-more"
            :aria-expanded="showAllVersions"
            @click="showAllVersions = !showAllVersions"
          >
            <span>{{ showAllVersions ? '收起版本' : `展开全部（${audits.length} 版）` }}</span>
          </button>
        </div>
      </div>
    </div>

    <div class="card-body fba-body">
      <!-- Pre-upload AI Semantic Deep-Review Intro Drawer -->
      <div v-if="showAiPreview && !activeDetail" class="fba-ai-drawer">
        <div class="fba-ai-drawer-head">
          <div class="fba-ai-drawer-title">
            <Icon name="sparkles" :size="15" style="color: var(--brand)" />
            <strong>AI 语义深度复核（按需单次调用 · DeepSeek 直连）</strong>
            <span class="badge badge-info">独立于 8 项确定性红线 · 深度语义与条款复核</span>
          </div>
          <button type="button" class="btn btn-ghost btn-sm" @click="showAiPreview = false">
            收起 ✕
          </button>
        </div>
        <div class="fba-ai-drawer-sub">
          上传终稿（.docx 或文字版 .pdf）完成基础体检后，可在下方「AI 语义复核」标签页中手动触发，不随上传自动执行；<strong>发送前在本地对识别出的报价字段做脱敏检查</strong>，请先确认文件符合外发要求。
        </div>
        <div class="fba-ai-grid">
          <div v-for="item in AI_REVIEW_ROADMAP" :key="item.title" class="fba-ai-item">
            <div class="fba-ai-item-title">{{ item.title }}</div>
            <div class="fba-ai-item-desc">{{ item.desc }}</div>
          </div>
        </div>
      </div>
      <!-- Upload Zone -->
      <div
        v-if="canUpload"
        class="fba-upload-box"
        :class="{ 'is-dragover': dragOver, 'is-compact': audits.length > 0 && !pendingFile && !showAdvanced }"
        @dragover.prevent="dragOver = true"
        @dragleave.prevent="dragOver = false"
        @drop.prevent="onDrop"
      >
        <input
          ref="fileInput"
          type="file"
          accept=".docx,.pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document,application/pdf"
          style="display: none"
          @change="onPickFile"
        />
        <div class="fba-upload-main">
          <div class="fba-upload-left" @click="fileInput?.click()">
            <div class="fba-upload-icon">
              <Icon name="upload" :size="audits.length > 0 && !pendingFile ? 16 : 20" />
            </div>
            <div>
              <div class="fba-upload-heading">
                <template v-if="pendingFile">
                  已选择：<strong>{{ pendingFile.name }}</strong>
                  <span class="mono subtle" style="margin-left: 6px">{{ formatBytes(pendingFile.size) }}</span>
                </template>
                <template v-else-if="audits.length > 0">
                  改完后可再次拖入或上传新定稿（.docx / .pdf）复检（将归档为 v{{ (audits[0]?.version_no ?? audits.length) + 1 }}）
                </template>
                <template v-else>
                  拖入或点击选择改完的终稿 Word（.docx）或 PDF（.pdf）
                </template>
              </div>
              <div v-if="audits.length === 0 || pendingFile" class="subtle" style="font-size: 12px; margin-top: 2px">
                支持多次上传复检（v1 → v2 → v3），每次上传独立不可变归档，不会覆盖系统初稿
              </div>
            </div>
          </div>
          <div class="fba-upload-actions">
            <button
              type="button"
              class="btn btn-ghost btn-sm"
              :disabled="uploading"
              @click="showAdvanced = !showAdvanced"
            >
              {{ showAdvanced ? '收起参数' : '限价/截止日参数' }}
            </button>
            <button
              v-if="!pendingFile"
              type="button"
              class="btn btn-secondary btn-sm"
              :disabled="uploading"
              @click="fileInput?.click()"
            >
              选择终稿 .docx / .pdf
            </button>
            <button
              v-else
              type="button"
              class="btn btn-primary"
              :disabled="uploading"
              data-testid="run-final-audit-btn"
              @click="submitAudit"
            >
              <Icon name="shield" :size="15" />
              <span>{{ uploading ? (pendingIsPdf ? 'PDF 终稿体检中（约 2~10 秒）…' : '体检与 WPS 刷域中（约 10~25 秒）…') : '立即开始交标前体检' }}</span>
            </button>
          </div>
        </div>

        <div v-if="showAdvanced || pendingFile" class="fba-options-row">
          <span v-if="pendingIsPdf" class="subtle" style="font-size: 12.5px">
            已选择 PDF 终稿：直接执行 8 项确定性红线与版面/图片清晰度体检（无需调用 WPS 刷域）
          </span>
          <Checkbox v-else v-model:checked="runWps" :disabled="uploading">
            同步调用 WPS 刷新目录与全本页码，并生成目录更新版 PDF（仍需人工核对）
          </Checkbox>
          <template v-if="showAdvanced">
            <label class="fba-inline-field">
              <span>最高限价（万元）</span>
              <input v-model="ceilingWan" type="text" placeholder="留空自动从招标识别" :disabled="uploading" />
            </label>
            <div class="fba-inline-field">
              <span>开标截止日</span>
              <DatePicker
                size="small"
                :value="bidDeadline || undefined"
                value-format="YYYY-MM-DD"
                placeholder="选择日期"
                :disabled="uploading"
                @update:value="(v) => (bidDeadline = typeof v === 'string' ? v : '')"
              />
            </div>
            <label class="fba-inline-field" style="flex: 1; min-width: 180px">
              <span>版本备注</span>
              <input v-model="notes" type="text" placeholder="例如：已补报价和信用截图" :disabled="uploading" />
            </label>
          </template>
        </div>
      </div>

      <!-- Loading -->
      <div v-if="loadingList || loadingDetail" class="subtle" style="padding: 18px 0; text-align: center">
        正在加载终稿体检记录…
      </div>

      <!-- Report View -->
      <template v-else-if="activeDetail && report">
        <!-- Verdict Banner + Delivery Downloads -->
        <div class="fba-verdict" :class="`tone-${verdictMeta?.tone}`">
          <div class="fba-verdict-left">
            <div class="fba-verdict-title">
              <Icon :name="verdictMeta?.tone === 'danger' || verdictMeta?.tone === 'warning' ? 'alert' : 'shield'" :size="18" />
              <span>v{{ activeDetail.version_no }} · {{ verdictMeta?.title }}</span>
            </div>
            <div class="fba-verdict-sub">{{ verdictMeta?.sub }}</div>
            <div class="mono fba-verdict-meta">
              文件：{{ activeDetail.original_filename }}（{{ formatBytes(activeDetail.source_size_bytes) }}） · 体检时间：{{ formatTime(activeDetail.created_at) }}
              <template v-if="activeDetail.notes"> · 备注：{{ activeDetail.notes }}</template>
            </div>
          </div>
          <div class="fba-verdict-downloads">
            <a
              v-if="activeDetail.has_refreshed_docx"
              :href="fileUrl('refreshed_docx')"
              class="btn btn-primary btn-sm"
            >
              <Icon name="download" :size="14" />
              <span>已刷目录 Word（待核对）</span>
            </a>
            <a
              v-if="activeDetail.has_refreshed_pdf"
              :href="fileUrl('refreshed_pdf')"
              class="btn btn-secondary btn-sm"
            >
              <Icon name="file" :size="14" />
              <span>目录更新版 PDF（待核对）{{ activeDetail.page_count ? `（${activeDetail.page_count}页）` : '' }}</span>
            </a>
            <a :href="fileUrl('source_file')" class="btn btn-ghost btn-sm">
              <span>{{ activeIsPdf ? '原上传 PDF' : '原上传 Word' }}</span>
            </a>
          </div>
        </div>

        <!-- 4 Compact Metric Tiles -->
        <div class="fba-metrics">
          <div class="fba-metric">
            <div class="fba-metric-label">红线体检结论</div>
            <div class="fba-metric-value">
              <span :style="{ color: activeDetail.blocker_count > 0 ? 'var(--danger)' : 'var(--warning)' }">
                {{ activeDetail.blocker_count }} 阻断
              </span>
              <span class="subtle" style="font-size: 13px; font-weight: 500">
                / {{ activeDetail.warning_count }} 提醒
              </span>
            </div>
            <div class="fba-metric-sub">
              {{ verifiedCleanCount }} / {{ report.counts.checks_total }} 项未报异常（不代表已核实）<template v-if="unverifiedCheckCount > 0"> · 另有 {{ unverifiedCheckCount }} 项未核实</template>
            </div>
          </div>

          <div class="fba-metric">
            <div class="fba-metric-label">报价与最高限价</div>
            <div class="fba-metric-value">
              {{ report.pricing.canonical_total_wan != null ? formatWan(report.pricing.canonical_total_wan) : '未检出明确总价（缺条件）' }}
            </div>
            <div class="fba-metric-sub">
              <template v-if="report.pricing.ceiling_wan != null">
                限价 {{ formatWan(report.pricing.ceiling_wan) }} ·
                <span :style="{ color: report.pricing.within_ceiling === false ? 'var(--danger)' : report.pricing.within_ceiling === true ? 'var(--success)' : 'var(--warning)' }">
                  {{ report.pricing.within_ceiling === false ? '已超限价！' : report.pricing.within_ceiling === true ? '未超限价（仍待人工核对）' : '未完成比对（缺条件/待人工）' }}
                </span>
              </template>
              <template v-else>
                最高限价未识别/未填写（缺条件），未核对是否超限价 · 算术复核 {{ report.pricing.arithmetic_tables_checked || 0 }} 张表
              </template>
            </div>
          </div>

          <div class="fba-metric">
            <div class="fba-metric-label">{{ activeIsPdf ? 'PDF 页数与目录' : 'WPS 目录与页码' }}</div>
            <div class="fba-metric-value">
              <template v-if="activeIsPdf">
                {{ activeDetail.page_count ?? '—' }} 页 · {{ activeDetail.toc_entry_count ?? 0 }} 条目录
              </template>
              <template v-else-if="activeDetail.wps_status === 'refreshed'">
                {{ activeDetail.page_count ?? '—' }} 页 · {{ activeDetail.toc_entry_count ?? 0 }} 条目录
              </template>
              <template v-else>
                {{ activeDetail.wps_status === 'skipped' ? '已跳过刷域（未核实）' : activeDetail.wps_status === 'failed' ? '刷域失败（未核实）' : 'WPS 不可用（缺条件）' }}
              </template>
            </div>
            <div class="fba-metric-sub">
              <template v-if="activeIsPdf">
                文字页 {{ report.pdf_metrics?.text_pages ?? '—' }} · 纯图页 {{ report.pdf_metrics?.scanned_pages ?? 0 }} · 空白页 {{ report.pdf_metrics?.blank_pages?.length ?? 0 }}
                <template v-if="!report.pdf_metrics"> · 版面指标缺失（缺条件），需人工核对原件</template>
                <template v-else-if="report.pdf_metrics.is_mostly_scanned"> · 以扫描图片为主，正文文字未自动核实</template>
              </template>
              <template v-else-if="activeDetail.wps_status === 'refreshed'">
                域错 {{ report.wps?.field_errors?.length ?? 0 }} 处 · 空白页 {{ report.wps?.blank_pages?.length ?? 0 }} 页
              </template>
              <template v-else>
                {{ activeDetail.wps_error_reason || report.wps?.error_reason || (activeDetail.wps_status === 'skipped' ? '已跳过 WPS 刷域，目录页码需人工对照原件核对' : activeDetail.wps_status === 'failed' ? 'WPS 刷域失败且未返回原因，目录页码需人工核对原件' : 'WPS 未配置或不可用，目录页码需人工核对原件') }}
              </template>
            </div>
          </div>

          <div class="fba-metric">
            <div class="fba-metric-label">相对初稿变化（Diff）</div>
            <div class="fba-metric-value">
              <template v-if="report.diff_summary?.has_baseline_draft && report.diff_summary.deltas">
                {{ report.diff_summary.deltas.chars >= 0 ? '+' : '' }}{{ report.diff_summary.deltas.chars.toLocaleString() }} 字
              </template>
              <template v-else>
                {{ report.diff_summary?.final_stats?.images ?? 0 }} 张图 · {{ report.diff_summary?.final_stats?.tables ?? 0 }} 张表
              </template>
            </div>
            <div class="fba-metric-sub">
              <template v-if="report.diff_summary?.has_baseline_draft && report.diff_summary.deltas">
                新增 {{ report.diff_summary.deltas.images_added_unique }} 张新图 · 待办已清 {{ report.diff_summary.deltas.todos_cleared }} 处
              </template>
              <template v-else>
                独立终稿（无关联系统初稿）
              </template>
            </div>
          </div>
        </div>

        <!-- Unverified Items (Never Treat Unknowns as Passed) -->
        <div v-if="unverifiedItems.length" class="fba-checklist-section">
          <div class="fba-checklist-head">
            <div class="fba-checklist-title">
              <strong>未自动核实项（{{ unverifiedItems.length }}）· 需人工对照原件</strong>
              <span class="subtle" style="font-size: 12px">以下项目未完成核验或缺少条件，不代表通过</span>
            </div>
          </div>
          <div class="fba-list">
            <div v-for="u in unverifiedItems" :key="u.key" class="fba-finding sev-info">
              <div class="fba-finding-head">
                <span class="badge" :class="u.tone === 'warning' ? 'badge-warning' : 'badge-info'">{{ u.state }}</span>
                <strong class="fba-finding-title">{{ u.label }}</strong>
              </div>
              <div class="fba-finding-detail">{{ u.reason }}</div>
            </div>
          </div>
        </div>

        <!-- Always-visible 8-Check Matrix -->
        <div class="fba-checklist-section">
          <div class="fba-checklist-head">
            <div class="fba-checklist-title">
              <strong>逐项体检清单（{{ verifiedCleanCount }} / {{ report.counts.checks_total }} 项未报异常，仅作辅助<template v-if="unverifiedCheckCount > 0">，另有 {{ unverifiedCheckCount }} 项未核实</template>）</strong>
              <span class="subtle" style="font-size: 12px">点击任意一项可筛选下方对应明细；未核实项需人工对照原件</span>
            </div>
            <button
              v-if="selectedCheckId"
              type="button"
              class="btn btn-ghost btn-sm"
              @click="selectedCheckId = ''"
            >
              清除筛选：{{ selectedCheckLabel }} ✕
            </button>
          </div>
          <div class="fba-checks-grid">
            <button
              v-for="(chk, idx) in report.checks"
              :key="chk.check_id"
              type="button"
              class="fba-check-card is-clickable"
              :class="[checkCardClass(chk), { 'is-selected': selectedCheckId === chk.check_id }]"
              @click="toggleCheckFilter(chk.check_id)"
            >
              <div class="fba-check-top">
                <Icon :name="chk.status === 'pass' && !isCheckUnverified(chk) ? 'check' : 'alert'" :size="15" />
                <strong>{{ idx + 1 }}. {{ chk.label }}</strong>
                <span class="fba-check-badges">
                  <template v-if="chk.status === 'pass'">
                    <span v-if="isCheckUnverified(chk)" class="badge badge-warning">未核实</span>
                    <span v-else class="badge badge-info">未检出异常</span>
                  </template>
                  <template v-else>
                    <span v-if="chk.blocker_count > 0" class="badge badge-danger">{{ chk.blocker_count }} 阻断</span>
                    <span v-if="chk.warning_count > 0" class="badge badge-warning">{{ chk.warning_count }} 提醒</span>
                    <span v-if="chk.blocker_count === 0 && chk.warning_count === 0" class="badge badge-warning">待核实</span>
                  </template>
                </span>
              </div>
              <div class="fba-check-summary">{{ chk.summary }}</div>
            </button>
          </div>
        </div>

        <!-- Tabs -->
        <div class="fba-tabs">
          <button type="button" class="fba-tab" :class="{ active: activeTab === 'all' }" @click="activeTab = 'all'">
            全部发现 ({{ allFindings.length }})
          </button>
          <button type="button" class="fba-tab" :class="{ active: activeTab === 'blocker' }" @click="activeTab = 'blocker'">
            红线阻断 ({{ blockerFindings.length }})
          </button>
          <button type="button" class="fba-tab" :class="{ active: activeTab === 'warning' }" @click="activeTab = 'warning'">
            人工提醒 ({{ warningFindings.length }})
          </button>
          <button
            type="button"
            class="fba-tab fba-tab-ai"
            :class="{ active: activeTab === 'ai_review' }"
            data-testid="tab-ai-review"
            @click="activeTab = 'ai_review'"
          >
            <Icon name="sparkles" :size="13" />
            <span>AI 语义复核</span>
            <span v-if="activeAiReview" class="badge" :class="activeAiReview.counts.high > 0 ? 'badge-danger' : activeAiReview.counts.total > 0 ? 'badge-warning' : 'badge-muted'">
              {{ activeAiReview.counts.total }}
            </span>
          </button>
          <button type="button" class="fba-tab" :class="{ active: activeTab === 'diff' }" @click="activeTab = 'diff'">
            <Icon name="diff" :size="13" />
            <span>改稿对比（Diff）</span>
          </button>
          <span v-if="selectedCheckId && activeTab !== 'diff' && activeTab !== 'ai_review'" class="fba-filter-chip">
            当前仅看：{{ selectedCheckLabel }}
            <button type="button" class="fba-chip-x" @click="selectedCheckId = ''">✕</button>
          </span>
        </div>

        <!-- Tab: Findings -->
        <div v-if="activeTab === 'all' || activeTab === 'blocker' || activeTab === 'warning'" class="fba-list">
          <div v-if="filteredFindings.length === 0" class="fba-finding sev-info">
            <div class="fba-finding-detail" style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
              <Icon name="alert" :size="16" style="color: var(--warning); flex-shrink: 0" />
              <span v-if="selectedCheckId && activeTab !== 'all' && selectedCheckTotalFindings > 0">
                「{{ selectedCheckLabel }}」在「{{ activeTab === 'blocker' ? '红线阻断' : '人工提醒' }}」下未检出异常项，另有 {{ selectedCheckTotalFindings }} 项位于其他分级。
                <button type="button" class="btn btn-ghost btn-sm" style="margin-left: 6px" @click="activeTab = 'all'">
                  查看该项全部明细 →
                </button>
              </span>
              <span v-else>
                {{ selectedCheckId ? `「${selectedCheckLabel}」未检出自动异常项（仍需人工对照原件）` : '当前分类下未检出自动异常项（仅作辅助）' }}
              </span>
            </div>
          </div>
          <div
            v-for="(item, idx) in filteredFindings"
            :key="`${item.check_id}-${idx}`"
            class="fba-finding"
            :class="`sev-${item.severity}`"
          >
            <div class="fba-finding-head">
              <span class="badge" :class="item.severity === 'blocker' ? 'badge-danger' : item.severity === 'warning' ? 'badge-warning' : 'badge-muted'">
                {{ severityLabel(item.severity) }}
              </span>
              <span class="badge badge-muted">{{ categoryLabel(item.category) }}</span>
              <strong class="fba-finding-title">{{ item.title }}</strong>
              <span class="mono subtle fba-finding-loc">{{ item.location }}</span>
            </div>
            <div class="fba-finding-detail">{{ item.detail }}</div>
            <div v-if="item.snippet" class="fba-finding-snippet mono">{{ item.snippet }}</div>
            <div v-if="item.suggestion" class="fba-finding-suggest">
              <strong>建议处理：</strong>{{ item.suggestion }}
            </div>
          </div>
        </div>

        <!-- Tab: AI Semantic Deep Review -->
        <div v-else-if="activeTab === 'ai_review'" class="fba-ai-panel">
          <div v-if="aiReviewError" class="fba-ai-error-banner">
            <Icon name="alert" :size="16" />
            <span>{{ aiReviewError }}</span>
          </div>

          <div v-if="runningAiReview" class="fba-ai-loading">
            <span class="spinner" />
            <div>
              <strong>正在调用 DeepSeek 执行 v{{ activeDetail.version_no }} AI 语义深度复核…</strong>
              <div class="subtle" style="font-size: 12px; margin-top: 2px">
                正在比对招标要求与终稿正文/表格（4 大维度有界调用，异常时最多自动重试 2 次，约需 15～45 秒）
              </div>
            </div>
          </div>

          <template v-else-if="activeAiReview">
            <!-- AI Result Header Banner -->
            <div class="fba-ai-result-banner" :class="`tone-${aiRiskMeta(activeAiReview.risk_level).tone}`">
              <div class="fba-ai-result-main">
                <div class="fba-ai-result-head">
                  <Icon name="sparkles" :size="16" style="color: var(--brand)" />
                  <strong>AI 语义深度复核结论（独立于确定性红线）</strong>
                  <span class="badge" :class="`badge-${aiRiskMeta(activeAiReview.risk_level).tone}`">
                    {{ aiRiskMeta(activeAiReview.risk_level).label }}
                  </span>
                  <span class="badge badge-muted">
                    共 {{ activeAiReview.counts.total }} 条建议
                    <template v-if="activeAiReview.counts.high > 0"> · {{ activeAiReview.counts.high }} 高风险</template>
                  </span>
                </div>
                <div class="fba-ai-result-assess">
                  <strong style="color: var(--warning)">模型辅助综述（仅供参考，不代表可交标结论，请人工对照原件）：</strong>
                  <span>{{ activeAiReview.overall_assessment }}</span>
                </div>
                <div class="fba-ai-result-disclaimer">{{ activeAiReview.disclaimer }}</div>
                <div class="mono fba-verdict-meta">
                  复核时间：{{ formatTime(activeAiReview.reviewed_at) }}
                  · 模型：{{ activeAiReview.model }}
                  <template v-if="activeAiReview.duration_ms"> · 耗时 {{ (activeAiReview.duration_ms / 1000).toFixed(1) }}s</template>
                </div>
                <div v-if="activeAiReview.pricing_redaction?.enabled" class="fba-ai-shield-row">
                  <Icon name="shield" :size="14" style="color: var(--success)" />
                  <span>
                    <strong>报价防泄露保护已生效：</strong>
                    发包前已在本地自动脱敏终稿报价 {{ activeAiReview.pricing_redaction.masked_items_count }} 处
                    <template v-if="activeAiReview.pricing_redaction.masked_pricing_tables > 0">
                      （含 {{ activeAiReview.pricing_redaction.masked_pricing_tables }} 张报价/汇总表）
                    </template>
                    ，已执行发送前脱敏检查。
                  </span>
                </div>
                <div v-if="activeAiReview.coverage?.note" class="fba-ai-coverage-note">
                  <strong>复核覆盖范围：</strong>{{ activeAiReview.coverage.note }}
                </div>
              </div>
              <div v-if="canUpload" class="fba-ai-result-actions">
                <button
                  type="button"
                  class="btn btn-secondary btn-sm"
                  :disabled="runningAiReview || activeIsMostlyScanned"
                  @click="triggerAiReview(true)"
                >
                  <Icon name="refresh" :size="13" />
                  <span>重新 AI 复核</span>
                </button>
              </div>
            </div>

            <!-- 4-Dimension Summary Cards (clickable filter) -->
            <div class="fba-ai-dim-head">
              <strong style="font-size: 13px">4 大语义复核维度（点击可按维度筛选建议）</strong>
              <button v-if="selectedAiDim" type="button" class="btn btn-ghost btn-sm" @click="selectedAiDim = ''">
                清除维度筛选：{{ selectedAiDimLabel }} ✕
              </button>
            </div>
            <div class="fba-checks-grid">
              <button
                v-for="(dim, dIdx) in activeAiReview.dimensions"
                :key="dim.dimension"
                type="button"
                class="fba-check-card is-clickable"
                :class="[
                  dim.status === 'high_risk' ? 'st-fail' : dim.status === 'warning' ? 'st-warning' : 'st-pending',
                  { 'is-selected': selectedAiDim === dim.dimension },
                ]"
                @click="toggleAiDimFilter(dim.dimension)"
              >
                <div class="fba-check-top">
                  <Icon :name="dim.status === 'pass' ? 'shield' : 'alert'" :size="15" />
                  <strong>{{ dIdx + 1 }}. {{ dim.label }}</strong>
                  <span class="fba-check-badges">
                    <span v-if="dim.status === 'pass'" class="badge badge-muted">未检出建议（待人工）</span>
                    <template v-else>
                      <span v-if="dim.high_count > 0" class="badge badge-danger">{{ dim.high_count }} 高风险</span>
                      <span v-if="dim.finding_count - dim.high_count > 0" class="badge badge-warning">
                        {{ dim.finding_count - dim.high_count }} 建议
                      </span>
                    </template>
                  </span>
                </div>
                <div class="fba-check-summary">{{ dim.summary }}</div>
              </button>
            </div>

            <!-- AI Suggestions List -->
            <div class="fba-list" style="margin-top: 10px">
              <div v-if="filteredAiFindings.length === 0" class="fba-finding sev-info">
                <div class="fba-finding-detail" style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
                  <Icon name="alert" :size="16" style="color: var(--warning); flex-shrink: 0" />
                  <span>{{ selectedAiDim ? `「${selectedAiDimLabel}」维度未检出自动语义建议（AI 仅作辅助，仍需人工对照原件）` : 'AI 语义深度复核未检出自动语义建议（AI 仅作辅助，仍需人工对照原件）' }}</span>
                </div>
              </div>
              <div
                v-for="item in filteredAiFindings"
                :key="item.finding_id"
                class="fba-finding"
                :class="item.severity === 'high' ? 'sev-blocker' : item.severity === 'medium' ? 'sev-warning' : 'sev-info'"
              >
                <div class="fba-finding-head">
                  <span
                    class="badge"
                    :class="item.severity === 'high' ? 'badge-danger' : item.severity === 'medium' ? 'badge-warning' : 'badge-info'"
                  >
                    AI · {{ aiSeverityLabel(item.severity) }}
                  </span>
                  <span class="badge badge-muted">{{ item.dimension_label }}</span>
                  <strong class="fba-finding-title">{{ item.title }}</strong>
                  <span class="mono subtle fba-finding-loc">{{ item.location }}</span>
                </div>
                <div class="fba-finding-detail">{{ item.analysis }}</div>
                <div v-if="item.evidence_quote" class="fba-finding-snippet mono">
                  终稿原文：{{ item.evidence_quote }}
                </div>
                <div v-if="item.tender_reference" class="fba-finding-snippet fba-tender-ref mono">
                  招标依据：{{ item.tender_reference }}
                </div>
                <div v-if="item.suggestion" class="fba-finding-suggest">
                  <strong>修改建议：</strong>{{ item.suggestion }}
                </div>
              </div>
            </div>
          </template>

          <!-- Not yet run: On-Demand Launch Card -->
          <div v-else class="fba-ai-drawer">
            <div class="fba-ai-drawer-head">
              <div class="fba-ai-drawer-title">
                <Icon name="sparkles" :size="15" style="color: var(--brand)" />
                <strong>对 v{{ activeDetail.version_no }} 发起 AI 语义深度复核（按需单次调用）</strong>
                <span class="badge badge-info">DeepSeek 深度语义复核</span>
              </div>
              <button
                v-if="canUpload"
                type="button"
                class="btn btn-primary btn-sm"
                data-testid="trigger-ai-review-btn"
                :disabled="runningAiReview || activeIsMostlyScanned"
                @click="triggerAiReview(false)"
              >
                <Icon name="sparkles" :size="14" />
                <span>{{ activeDetail.blocker_count > 0 ? '仍要立即发起 AI 复核' : '立即开始 AI 语义深度复核' }}</span>
              </button>
            </div>
            <div class="fba-ai-drawer-sub">
              用于捕捉纯规则查不出来的深层语义漏洞，仅在手动点击后发起调用（异常时最多自动重试 2 次、不随上传自动执行）；输出单列为「AI 复核建议」供经办拍板，不替代 8 项确定性红线及人工原件核对。
            </div>
            <div class="fba-ai-shield-row">
              <Icon name="shield" :size="14" style="color: var(--success)" />
              <span>
                <strong>强制报价脱敏防泄露：</strong>发送前在本地对识别出的报价、分项价格和下浮率做脱敏检查，请人工确认文件符合外发要求。
              </span>
            </div>
            <div v-if="activeIsMostlyScanned" class="fba-ai-warn-box">
              当前 PDF 为纯扫描图片版，无法提取可核查文字，暂不可执行 AI 语义复核；请上传文字版 PDF 或 Word（.docx）后重试。
            </div>
            <div v-else-if="activeDetail.blocker_count > 0" class="fba-ai-warn-box">
              提示：当前 v{{ activeDetail.version_no }} 尚有 <strong>{{ activeDetail.blocker_count }}</strong> 项确定性红线阻断未清零，建议优先清完红线后再触发 AI 复核（也可直接点击右上按钮提前摸底）。
            </div>
            <div class="fba-ai-grid">
              <div v-for="item in AI_REVIEW_ROADMAP" :key="item.title" class="fba-ai-item">
                <div class="fba-ai-item-title">{{ item.title }}</div>
                <div class="fba-ai-item-desc">{{ item.desc }}</div>
              </div>
            </div>
          </div>
        </div>

        <!-- Tab: Draft Diff -->
        <div v-else-if="activeTab === 'diff'" class="fba-diff-panel">
          <template v-if="report.diff_summary?.has_baseline_draft && report.diff_summary.draft_stats && report.diff_summary.final_stats && report.diff_summary.deltas">
            <div class="fba-diff-summary-row">
              <div>初稿字数：<strong>{{ report.diff_summary.draft_stats.chars.toLocaleString() }}</strong> → 终稿：<strong>{{ report.diff_summary.final_stats.chars.toLocaleString() }}</strong></div>
              <div>初稿图片：<strong>{{ report.diff_summary.draft_stats.images }}</strong> → 终稿：<strong>{{ report.diff_summary.final_stats.images }}</strong>（新增独特图片 {{ report.diff_summary.deltas.images_added_unique }} 张）</div>
              <div>待办清零：<strong>{{ report.diff_summary.deltas.todos_cleared }}</strong> / {{ report.diff_summary.draft_stats.initial_todos }}（剩余 {{ report.diff_summary.final_stats.remaining_todos }} 处）</div>
            </div>
            <div v-if="report.diff_summary.chapters_added?.length" class="fba-diff-added">
              <strong>经办新增章节：</strong>{{ report.diff_summary.chapters_added.join('、') }}
            </div>
            <table v-if="report.diff_summary.chapters_changed?.length" class="table fba-diff-table">
              <thead>
                <tr>
                  <th>改动章节</th>
                  <th>字数变化</th>
                  <th>图片变化</th>
                  <th>待办变化（初稿 → 终稿）</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="ch in report.diff_summary.chapters_changed" :key="ch.chapter">
                  <td>{{ ch.chapter }}</td>
                  <td class="mono">{{ ch.char_delta >= 0 ? `+${ch.char_delta}` : ch.char_delta }}</td>
                  <td class="mono">{{ ch.image_delta >= 0 ? `+${ch.image_delta}` : ch.image_delta }}</td>
                  <td class="mono">{{ ch.draft_todos }} → {{ ch.final_todos }}</td>
                </tr>
              </tbody>
            </table>
            <div v-else class="subtle" style="padding: 12px 0">章节级内容与初稿相比无显著增删。</div>
          </template>
          <div v-else class="subtle" style="padding: 12px 0">
            本次体检未关联系统初稿（独立人工标书），终稿共 {{ report.diff_summary?.final_stats?.chapters ?? 0 }} 个章节、{{ report.diff_summary?.final_stats?.tables ?? 0 }} 张表、{{ report.diff_summary?.final_stats?.images ?? 0 }} 张内嵌图片。
          </div>
        </div>
      </template>

      <!-- Pre-upload 8-Check Preview -->
      <div v-else class="fba-checklist-section">
        <div class="fba-checklist-head">
          <div class="fba-checklist-title">
            <strong>上传终稿后将自动执行以下 8 项体检（仅作人工辅助）</strong>
            <span class="subtle" style="font-size: 12px">{{ canUpload ? '上传 .docx 或 .pdf 后逐项展示「未检出异常 / 未核实 / 阻断 / 提醒」，需人工对照原件确认' : '该项目暂未上传终稿体检记录' }}</span>
          </div>
        </div>
        <div class="fba-checks-grid">
          <div
            v-for="(chk, idx) in DEFAULT_CHECK_CATALOG"
            :key="chk.check_id"
            class="fba-check-card st-pending"
          >
            <div class="fba-check-top">
              <Icon name="shield" :size="14" style="color: var(--ink-secondary)" />
              <strong>{{ idx + 1 }}. {{ chk.label }}</strong>
              <span class="badge badge-muted">待体检</span>
            </div>
            <div class="fba-check-summary">{{ chk.desc }}</div>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.fba-card {
  margin-top: 16px;
}
.fba-card.is-embedded {
  margin-top: 0;
}
.fba-header {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
}
.fba-title-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.fba-subtitle {
  font-size: 12.5px;
  margin-top: 3px;
  line-height: 1.48;
}
.fba-version-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.fba-ver-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  border-radius: 999px;
  border: 1px solid var(--border-hairline);
  background: var(--bg-surface);
  color: var(--ink-secondary);
  font-size: 12px;
  cursor: pointer;
  transition: border-color 0.14s ease, background 0.14s ease;
}
.fba-ver-pill:hover {
  border-color: var(--border-strong);
  color: var(--ink-primary);
}
.fba-ver-pill.active {
  border-color: var(--brand);
  background: var(--brand-soft);
  color: var(--brand-ink);
  font-weight: 600;
}
.fba-ver-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--success);
}
.fba-ver-pill.tone-fail .fba-ver-dot {
  background: var(--danger);
}
.fba-ver-pill.tone-warning .fba-ver-dot {
  background: var(--warning);
}
.fba-ver-count {
  font-size: 11px;
  opacity: 0.85;
}
.fba-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.fba-upload-box {
  border: 1.5px dashed var(--border-strong);
  border-radius: var(--radius-md);
  padding: 13px 16px;
  background: var(--bg-subtle);
  transition: border-color 0.15s ease, background 0.15s ease, padding 0.15s ease;
}
.fba-upload-box.is-compact {
  padding: 9px 14px;
  border-style: solid;
  border-width: 1px;
  border-color: var(--border-hairline);
}
.fba-upload-box.is-dragover {
  border-color: var(--brand);
  background: var(--brand-soft);
}
.fba-upload-main {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.fba-upload-left {
  display: flex;
  align-items: center;
  gap: 11px;
  cursor: pointer;
  flex: 1;
  min-width: 240px;
}
.fba-upload-icon {
  width: 36px;
  height: 36px;
  border-radius: 9px;
  display: grid;
  place-items: center;
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  color: var(--brand);
  flex-shrink: 0;
}
.fba-upload-box.is-compact .fba-upload-icon {
  width: 30px;
  height: 30px;
  border-radius: 7px;
}
.fba-upload-heading {
  font-size: 13px;
  color: var(--ink-primary);
}
.fba-upload-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.fba-options-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 14px;
  margin-top: 11px;
  padding-top: 10px;
  border-top: 1px dashed var(--border-hairline);
  font-size: 12.5px;
}
.fba-checkbox {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--ink-primary);
  cursor: pointer;
}
.fba-inline-field {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--ink-secondary);
}
.fba-inline-field input {
  padding: 4px 8px;
  border: 1px solid var(--border-strong);
  border-radius: 6px;
  background: var(--bg-surface);
  color: var(--ink-primary);
  font-size: 12.5px;
  min-width: 130px;
}
.fba-verdict {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  padding: 13px 16px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-hairline);
}
.fba-verdict.tone-danger {
  background: var(--danger-soft);
  border-color: var(--danger-border);
}
.fba-verdict.tone-warning {
  background: var(--warning-soft);
  border-color: var(--warning-border);
}
.fba-verdict.tone-success {
  background: var(--success-soft);
  border-color: var(--success-border);
}
.fba-verdict-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  font-weight: 700;
  color: var(--ink-primary);
}
.fba-verdict.tone-danger .fba-verdict-title { color: var(--danger); }
.fba-verdict.tone-success .fba-verdict-title { color: var(--success); }
.fba-verdict-sub {
  font-size: 12.5px;
  color: var(--ink-secondary);
  margin-top: 3px;
}
.fba-verdict-meta {
  font-size: 11.5px;
  color: var(--ink-muted);
  margin-top: 5px;
}
.fba-verdict-downloads {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.fba-metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}
.fba-metric {
  border: 1px solid var(--border-hairline);
  border-radius: 10px;
  padding: 10px 12px;
  background: var(--bg-surface);
}
.fba-metric-label {
  font-size: 11.5px;
  color: var(--ink-muted);
}
.fba-metric-value {
  font-size: 15px;
  font-weight: 700;
  color: var(--ink-primary);
  margin-top: 3px;
}
.fba-metric-sub {
  font-size: 11.5px;
  color: var(--ink-secondary);
  margin-top: 3px;
}
.fba-tabs {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  border-bottom: 1px solid var(--border-hairline);
  padding-bottom: 8px;
}
.fba-tab {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 5px 11px;
  border-radius: 8px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--ink-secondary);
  font-size: 12.5px;
  cursor: pointer;
  transition: background 0.14s ease, color 0.14s ease;
}
.fba-tab:hover {
  background: var(--bg-subtle);
  color: var(--ink-primary);
}
.fba-tab.active {
  background: var(--brand-soft);
  border-color: var(--brand-border);
  color: var(--brand-ink);
  font-weight: 600;
}
.fba-list {
  display: flex;
  flex-direction: column;
  gap: 9px;
}
.fba-empty-pass {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px 14px;
  border-radius: 9px;
  border: 1px solid var(--success-border);
  background: var(--success-soft);
  color: var(--ink-primary);
  font-size: 13px;
}
.fba-finding {
  border: 1px solid var(--border-hairline);
  border-left: 3px solid var(--border-strong);
  border-radius: 9px;
  padding: 10px 13px;
  background: var(--bg-surface);
}
.fba-finding.sev-blocker { border-left-color: var(--danger); }
.fba-finding.sev-warning { border-left-color: var(--warning); }
.fba-finding.sev-info { border-left-color: var(--info); }
.fba-finding-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 7px;
}
.fba-finding-title {
  font-size: 13px;
  color: var(--ink-primary);
}
.fba-finding-loc {
  font-size: 11.5px;
  margin-left: auto;
}
.fba-finding-detail {
  font-size: 12.5px;
  color: var(--ink-primary);
  margin-top: 5px;
  line-height: 1.5;
}
.fba-finding-snippet {
  margin-top: 6px;
  padding: 5px 9px;
  border-radius: 6px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  font-size: 11.5px;
  color: var(--ink-secondary);
  word-break: break-all;
}
.fba-finding-suggest {
  margin-top: 5px;
  font-size: 12px;
  color: var(--ink-secondary);
}
.fba-checklist-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.fba-checklist-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.fba-checklist-title {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 8px;
  font-size: 13px;
  color: var(--ink-primary);
}
.fba-checks-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}
.fba-check-card {
  border: 1px solid var(--border-hairline);
  border-left: 3px solid var(--border-strong);
  border-radius: 9px;
  padding: 8px 11px;
  background: var(--bg-surface);
  text-align: left;
  width: 100%;
  transition: border-color 0.14s ease, background 0.14s ease, box-shadow 0.14s ease;
}
.fba-check-card.is-clickable {
  cursor: pointer;
}
.fba-check-card.is-clickable:hover {
  border-color: var(--brand);
  background: var(--bg-subtle);
}
.fba-check-card.is-selected {
  border-color: var(--brand);
  box-shadow: 0 0 0 2px rgba(194, 83, 45, 0.16);
}
.fba-check-card.st-pass {
  border-left-color: var(--success);
  background: var(--bg-surface);
}
.fba-check-card.st-fail {
  border-left-color: var(--danger);
  background: var(--danger-soft);
}
.fba-check-card.st-warning {
  border-left-color: var(--warning);
  background: var(--warning-soft);
}
.fba-check-card.st-pending {
  border-left-color: var(--border-strong);
  background: var(--bg-subtle);
}
.fba-check-card.st-pass .fba-check-top { color: var(--success); }
.fba-check-card.st-fail .fba-check-top { color: var(--danger); }
.fba-check-card.st-warning .fba-check-top { color: var(--warning); }
.fba-check-top {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
}
.fba-check-top strong {
  color: var(--ink-primary);
  flex: 1;
  line-height: 1.3;
  font-size: 12.5px;
}
.fba-check-badges {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}
.fba-check-summary {
  margin-top: 3px;
  font-size: 11.5px;
  color: var(--ink-muted);
  line-height: 1.4;
}
.fba-filter-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-left: auto;
  padding: 3px 9px;
  border-radius: 999px;
  background: var(--brand-soft);
  border: 1px solid var(--brand-border);
  color: var(--brand-ink);
  font-size: 12px;
}
.fba-chip-x {
  border: none;
  background: transparent;
  color: var(--brand-ink);
  cursor: pointer;
  padding: 0 2px;
  font-size: 12px;
}
.fba-diff-summary-row {
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  font-size: 12.5px;
  margin-bottom: 10px;
}
.fba-diff-added {
  font-size: 12.5px;
  margin-bottom: 10px;
  color: var(--ink-primary);
}
.fba-diff-table {
  width: 100%;
  font-size: 12.5px;
}
.fba-header-right {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.fba-ai-preview-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 11px;
  border-radius: 9px;
  border: 1px dashed var(--brand-border);
  background: var(--brand-soft);
  color: var(--brand-ink);
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease;
}
.fba-ai-preview-btn:hover,
.fba-ai-preview-btn.active {
  border-color: var(--brand);
  background: #f8e2d8;
}
.fba-soon-tag {
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--brand);
  color: #fffbf5;
  font-size: 10.5px;
  font-weight: 600;
  line-height: 1.5;
}
.fba-soon-tag.is-done {
  background: var(--success);
}
.fba-ai-panel {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.fba-ai-loading {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 18px 16px;
  border-radius: var(--radius-md);
  border: 1px solid var(--brand-border);
  background: var(--brand-soft);
  color: var(--ink-primary);
}
.fba-ai-error-banner {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 13px;
  border-radius: 9px;
  border: 1px solid var(--danger-border);
  background: var(--danger-soft);
  color: var(--danger);
  font-size: 12.5px;
}
.fba-ai-warn-box {
  padding: 8px 11px;
  border-radius: 8px;
  border: 1px solid var(--warning-border);
  background: var(--warning-soft);
  color: var(--warning);
  font-size: 12px;
  line-height: 1.45;
}
.fba-ai-result-banner {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  padding: 13px 16px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-hairline);
  background: var(--bg-subtle);
}
.fba-ai-result-banner.tone-danger {
  background: var(--danger-soft);
  border-color: var(--danger-border);
}
.fba-ai-result-banner.tone-warning {
  background: var(--warning-soft);
  border-color: var(--warning-border);
}
.fba-ai-result-banner.tone-success {
  background: var(--success-soft);
  border-color: var(--success-border);
}
.fba-ai-result-main {
  flex: 1;
  min-width: 260px;
}
.fba-ai-result-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 7px;
  font-size: 13.5px;
  color: var(--ink-primary);
}
.fba-ai-result-assess {
  margin-top: 6px;
  font-size: 13px;
  color: var(--ink-primary);
  line-height: 1.55;
}
.fba-ai-result-disclaimer {
  margin-top: 5px;
  font-size: 11.8px;
  color: var(--ink-secondary);
}
.fba-ai-coverage-note {
  margin-top: 6px;
  font-size: 11.8px;
  color: var(--ink-secondary);
  line-height: 1.45;
}
.fba-ai-shield-row {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  margin-top: 6px;
  padding: 7px 10px;
  border-radius: 8px;
  border: 1px solid var(--success-border);
  background: var(--success-soft);
  color: var(--ink-primary);
  font-size: 12px;
  line-height: 1.45;
}
.fba-ai-dim-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.fba-tender-ref {
  background: var(--info-soft);
  border-color: var(--info-border);
}
.fba-ai-drawer {
  border: 1px dashed var(--brand-border);
  border-radius: var(--radius-md);
  padding: 12px 15px;
  background: var(--brand-soft);
  display: flex;
  flex-direction: column;
  gap: 9px;
}
.fba-ai-drawer-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.fba-ai-drawer-title {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: var(--ink-primary);
}
.fba-ai-drawer-sub {
  font-size: 12px;
  color: var(--ink-secondary);
  line-height: 1.5;
}
.fba-ai-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}
.fba-ai-item {
  border: 1px solid var(--border-hairline);
  border-radius: 9px;
  padding: 9px 11px;
  background: var(--bg-surface);
}
.fba-ai-item-title {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink-primary);
}
.fba-ai-item-desc {
  margin-top: 3px;
  font-size: 11.8px;
  color: var(--ink-secondary);
  line-height: 1.45;
}
@media (max-width: 960px) {
  .fba-metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
@media (max-width: 720px) {
  .fba-checks-grid,
  .fba-ai-grid {
    grid-template-columns: 1fr;
  }
}
</style>
