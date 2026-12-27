<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { Checkbox, DatePicker, Radio, Select, SelectOption } from 'ant-design-vue';
import { api, ApiError, IdempotentKeyTracker, OCR_RECOVERY_REQUIRED_MESSAGE } from '@/api/client';
import type {
  DeliverableFile,
  NodeKey,
  PreWritingPersonFields,
  PreWritingQuestion,
  PreWritingQuestionsResponse,
  ProjectInputItem,
  ProjectSummary,
  RiskPriority,
  RunDetail,
  WriteScope,
} from '@/api/types';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import {
  ARTIFACT_ROLE_META,
  NODE_META,
  RISK_TYPE_LABELS,
  WAIT_REASON_LABELS,
  formatBytes,
  formatDurationMs,
  formatSeconds,
  formatTime,
  isActiveRunStatus,
  runStatusLabel,
  runStatusTone,
  shortHash,
} from '@/utils/format';
import ProjectConfirmationPanel from '@/components/ProjectConfirmationPanel.vue';
import Icon from '@/components/Icon.vue';

const route = useRoute();
const router = useRouter();
const { user, isSuperadmin } = useAuth();
const toast = useToast();

const projectId = computed(() => String(route.params.projectId || ''));
const runId = computed(() => String(route.params.runId || ''));

const project = ref<ProjectSummary | null>(null);
const run = ref<RunDetail | null>(null);
const fallbackFiles = ref<DeliverableFile[]>([]);
const loading = ref(true);
const loadError = ref('');

// Action states with idempotency trackers
const cancelling = ref(false);
const resuming = ref(false);
const rerunning = ref(false);
const republishing = ref(false);
const rerunNode = ref<NodeKey>('N4');
const showRerunModal = ref(false);
const cancelKeys = new IdempotentKeyTracker();
const resumeKeys = new IdempotentKeyTracker();
const rerunKeys = new IdempotentKeyTracker();
const republishKeys = new IdempotentKeyTracker();
const answerKeys = new IdempotentKeyTracker();

// Pre-writing review state
const preWriting = ref<PreWritingQuestionsResponse | null>(null);
const preWritingLoading = ref(false);
const preWritingError = ref('');
const answerDraft = reactive<Record<string, string>>({});
const personnelDrafts = reactive<Record<string, Record<string, string>[]>>({});
const employmentLabels: Record<string, string> = {
  employee: '本单位在职',
  retired_rehire: '退休返聘',
  unverified: '用工情形待核',
};
const paymentDraft = reactive({ person_name: '', employer: '', paid_on: '' });
const deadlineDraft = reactive({ submittedBefore: '', sourceRef: '' });
const imageSupplements = ref<ProjectInputItem[]>([]);
const selectedPaymentInputId = ref<string>('');
const uploadingPayment = ref(false);
const submittingAnswers = ref(false);

// L1 filter state
const l1Search = ref('');
const activeL1Section = ref<string>('all');
const showAllIssueIds = ref(false);

// Post-run segmented workspace tabs
type RunWorkspaceTab = 'checklist' | 'confirm';
function parseRunTab(raw: unknown): RunWorkspaceTab {
  if (raw === 'confirm' || raw === 'checklist') return raw;
  return 'checklist';
}
const activeWorkspaceTab = ref<RunWorkspaceTab>(parseRunTab(route.query.tab));
const confirmationSummary = ref<{
  revision: number;
  personnelCount: number;
  performanceCount: number;
  paramCount: number;
  highWarnCount: number;
} | null>(null);

function selectWorkspaceTab(tab: RunWorkspaceTab) {
  activeWorkspaceTab.value = tab;
  if (route.query.tab !== tab) {
    void router.replace({ query: { ...route.query, tab } });
  }
}

const checklistTabBadge = computed<{ text: string; tone: string }>(() => {
  if (!isSemiFinished.value) {
    const total = run.value?.l1_summary?.sections.reduce((acc, s) => acc + s.items.length, 0) ?? 0;
    return { text: total > 0 ? `${total} 项` : '总览', tone: total > 0 ? 'warning' : 'muted' };
  }
  const p0Count = semiFinishedSummary.value?.priority_counts?.P0 ?? 0;
  if (hasPriorityDetails.value && totalDetailItems.value > 0) {
    if (unaccountedHighRiskCount.value > 0) {
      return {
        text: `${doneDetailItems.value}/${totalDetailItems.value} · 高危未入清单 ${unaccountedHighRiskCount.value}`,
        tone: 'danger',
      };
    }
    if (doneDetailItems.value >= totalDetailItems.value) {
      return { text: '已全部核对', tone: 'success' };
    }
    return {
      text: `${doneDetailItems.value}/${totalDetailItems.value}${p0Count > 0 ? ` · P0 ${p0Count}` : ''}`,
      tone: p0Count > 0 ? 'danger' : 'info',
    };
  }
  return { text: p0Count > 0 ? `P0 ${p0Count} 项` : `${handoffDoneCount.value}/4 类`, tone: p0Count > 0 ? 'danger' : 'muted' };
});

const confirmTabBadge = computed<{ text: string; tone: string }>(() => {
  const s = confirmationSummary.value;
  if (!s) return { text: '快速同步 / AI 修订', tone: 'muted' };
  if (s.highWarnCount > 0) return { text: `${s.highWarnCount} 项高危`, tone: 'danger' };
  const totalSelected = s.personnelCount + s.performanceCount + s.paramCount;
  if (totalSelected > 0) {
    return { text: `${s.personnelCount}人 · ${s.performanceCount}业绩`, tone: 'info' };
  }
  return { text: '快速同步 / AI 修订', tone: 'muted' };
});

let pollTimer: number | null = null;

const isOwner = computed(
  () => project.value !== null && project.value.owner_user_id === user.value?.user_id,
);

const semiFinishedSummary = computed(() => run.value?.semi_finished_summary);
const semiProgress = computed(() => run.value?.semi_finished_progress ?? null);
const isSemiFinished = computed(() => run.value?.pipeline === 'semi_finished_agent' || Boolean(semiFinishedSummary.value));
const effectiveWriteScope = computed<WriteScope>(
  () => run.value?.write_scope || semiFinishedSummary.value?.write_scope || 'business_only',
);

const semiStageMeta = [
  { id: 1, code: '01 · 读取文件', name: '解析招标要求' },
  { id: 2, code: '02 · 匹配资料', name: '查找公司业绩与资质' },
  { id: 3, code: '03 · 编写标书', name: '生成投标文件与待办' },
  { id: 4, code: '04 · 发稿检查', name: '自动合规核查' },
  { id: 5, code: '05 · 生成完成', name: '导出 Word 文件' },
];

const nativeTenderProgress = computed(() => {
  const counts = semiProgress.value?.counts;
  const docxTotal = counts?.tender_docx_blocks_total ?? 0;
  const mainDocxTotal = counts?.tender_main_docx_blocks_total ?? 0;
  const onlyMainDocx = mainDocxTotal > 0 && mainDocxTotal === docxTotal;
  const docxLabel = onlyMainDocx ? 'DOCX 主件' : 'DOCX';
  const formats = [
    { label: `${docxLabel} 已预览结构`, read: counts?.tender_docx_blocks_previewed ?? 0, total: docxTotal, unit: '块' },
    { label: `${docxLabel} 已全文核读`, read: counts?.tender_docx_blocks_read ?? 0, total: docxTotal, unit: '块' },
    { label: 'XLSX 已核读', read: counts?.tender_xlsx_sheets_read ?? 0, total: counts?.tender_xlsx_sheets_total ?? 0, unit: '张工作表' },
  ];
  const progress = formats.filter(({ read, total }) => read > 0 || total > 0).map(({ label, read, total, unit }) => ({
    label, value: total > 0 ? `${read}/${total}` : `${read}`, unit,
  }));
  if (mainDocxTotal > 0 && !onlyMainDocx) {
    progress.unshift({ label: 'DOCX 主件', value: String(mainDocxTotal), unit: '块' });
  }
  return progress;
});

const semiSteps = computed(() => {
  const status = run.value?.status;
  const stage = semiProgress.value?.stage ?? (status === 'queued' ? 1 : status === 'succeeded' ? 5 : 1);
  const c = semiProgress.value?.counts;
  return semiStageMeta.map((step) => {
    let state: 'done' | 'active' | 'stopped' | 'pending' = 'pending';
    if (status === 'succeeded') {
      state = 'done';
    } else if (status === 'queued') {
      state = step.id === 1 ? 'active' : 'pending';
    } else if (status === 'running') {
      state = step.id < stage ? 'done' : step.id === stage ? 'active' : 'pending';
    } else if (status === 'failed' || status === 'cancelled') {
      state = step.id < stage ? 'done' : step.id === stage ? 'stopped' : 'pending';
    }
    let hint = '';
    if (c) {
      if (step.id === 1) {
        let pdfHint = '';
        if (c.ocr_total > 0 && c.ocr_done < c.ocr_total) pdfHint = `扫描页识别 ${c.ocr_done}/${c.ocr_total}`;
        else if (c.tender_pages_read > 0) pdfHint = `PDF 已核读 ${c.tender_pages_read} 页`;
        else if (c.tender_pages_total > 0) pdfHint = `PDF 共 ${c.tender_pages_total} 页`;
        hint = [pdfHint, ...nativeTenderProgress.value.map(({ label, value, unit }) => `${label} ${value} ${unit}`)]
          .filter(Boolean).join(' · ');
      } else if (step.id === 2 && c.company_searches > 0) {
        hint = `已查找 ${c.company_searches} 次`;
      } else if (step.id === 3 && (c.bid_chapters > 0 || c.issues_chapters > 0)) {
        hint = `初稿 ${c.bid_chapters} 章 · 待办 ${c.issues_chapters} 部分`;
      } else if (step.id === 4 && (c.guardrail_passes || c.guardrail_blocks || c.publish_tool_errors)) {
        hint = [
          c.guardrail_passes && `检查通过 ${c.guardrail_passes} 次`,
          c.guardrail_blocks && `护栏退回 ${c.guardrail_blocks} 轮`,
          c.publish_tool_errors && `装配异常 ${c.publish_tool_errors} 次`,
        ].filter(Boolean).join(' · ');
      } else if (step.id === 5 && status === 'succeeded') {
        hint = '两份 Word 已就绪';
      }
    }
    return { ...step, state, hint };
  });
});

const semiProgressPercent = computed(() => {
  const status = run.value?.status;
  if (status === 'succeeded') return 100;
  if (status === 'queued') return 6;
  const stage = semiProgress.value?.stage ?? 1;
  const c = semiProgress.value?.counts;
  const base = (stage - 1) * 20;
  let sub = 8;
  if (c) {
    if (stage === 1) {
      if (c.ocr_total > 0) sub = Math.min(18, Math.round((c.ocr_done / c.ocr_total) * 18));
      else {
        const docxActivity = Math.max(c.tender_docx_blocks_previewed ?? 0, c.tender_docx_blocks_read ?? 0);
        const read = c.tender_pages_read + docxActivity + (c.tender_xlsx_sheets_read ?? 0);
        if (read > 0) sub = Math.min(18, 6 + read);
      }
    } else if (stage === 2) {
      sub = Math.min(18, 6 + c.company_searches * 2);
    } else if (stage === 3) {
      sub = Math.min(18, 4 + (c.bid_chapters + c.issues_chapters) * 2);
    } else if (stage === 4) {
      sub = c.guardrail_passes > 0 ? 18 : 10;
    } else if (stage === 5) {
      sub = 16;
    }
  }
  return Math.min(96, base + sub);
});

function formatEventClock(iso: string): string {
  if (!iso) return '';
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return '';
  return dt.toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' });
}
const priorityItems: { key: RiskPriority; label: string; badgeClass: string; colorVar: string; actionHint: string }[] = [
  { key: 'P0', label: '废标红线', badgeClass: 'badge-danger', colorVar: 'var(--danger)', actionHint: '须最先逐项核对并补齐原件，缺项存在废标风险' },
  { key: 'P1', label: '报价与决策', badgeClass: 'badge-warning', colorVar: 'var(--warning)', actionHint: '由商务/造价负责人填入最终报价、费用与拟派人选' },
  { key: 'P2', label: '补件与签章', badgeClass: 'badge-info', colorVar: 'var(--info)', actionHint: '补扫合同签章页、审计附注、人员社保及逐页盖章' },
  { key: 'P3', label: '冲突与澄清', badgeClass: 'badge-muted', colorVar: 'var(--ink-secondary)', actionHint: '核对招标原文分歧点，定稿前在 Word/WPS 更新自动目录' },
];
const guardrailLabels: Record<string, string> = {
  passed: '已通过',
  passed_with_warnings: '已出稿（含提示待核）',
  passed_with_high_risk_warnings: '已出稿（含 P0 高危项）',
  blocked: '需修改',
  pending: '待检查',
};
const isDegradedDelivery = computed(() => {
  const status = semiFinishedSummary.value?.guardrail_status;
  return status === 'passed_with_warnings' || status === 'passed_with_high_risk_warnings';
});
const isHighRiskDegraded = computed(
  () => semiFinishedSummary.value?.guardrail_status === 'passed_with_high_risk_warnings',
);
const guardrailWarningItems = computed(
  () => semiFinishedSummary.value?.guardrail_warnings?.items ?? [],
);
const guardrailWarningCounts = computed(
  () => semiFinishedSummary.value?.guardrail_warnings?.tier_counts ?? {},
);
const guardrailHighRiskCount = computed(() => {
  const reported = guardrailWarningCounts.value.soft_high_risk;
  if (typeof reported === 'number') return reported;
  return guardrailWarningItems.value.filter((item) => item.tier === 'soft_high_risk').length;
});
const unaccountedHighRiskCount = computed(() => {
  const highRisk = guardrailHighRiskCount.value;
  if (highRisk <= 0) return 0;
  const p0Items = priorityDetails.value?.sections?.P0?.items?.length ?? 0;
  return Math.max(0, highRisk - p0Items);
});
const canRepublishDraft = computed(
  () =>
    Boolean(
      isOwner.value &&
        isSemiFinished.value &&
        (run.value?.status === 'failed' || run.value?.status === 'cancelled') &&
        run.value?.semi_finished_republish_available,
    ),
);
const isTimeoutDraftRecovery = computed(
  () =>
    run.value?.status === 'failed' &&
    run.value?.error_code === 'SEMI_FINISHED_TIME_LIMIT' &&
    canRepublishDraft.value,
);
const semiFinishedErrorMessages: Record<string, string> = {
  SEMI_FINISHED_TENDER_OCR_RECOVERY_REQUIRED: OCR_RECOVERY_REQUIRED_MESSAGE,
  SEMI_FINISHED_TENDER_OCR_RECOVERY_INVALID: '历史 OCR 的原始回执、账本或页图未通过校验。请联系管理员核对历史运行的原件与受控证据。',
  SEMI_FINISHED_SDK_BUDGET_EXHAUSTED: '本次制作已达到单次预算上限，已安全停止。可返回项目调整预算或创建新版本。',
  SEMI_FINISHED_SDK_RETRY_EXHAUSTED: 'AI 接口多次波动或中断，自动重试后仍未恢复，请稍后返回项目重新创建版本。',
  SEMI_FINISHED_SDK_MALFORMED_RESPONSE: 'AI 返回的内容格式多次异常，自动重试后仍未恢复，请返回项目重新创建版本。',
  SEMI_FINISHED_SDK_PROVIDER_QUOTA: '模型接口账户额度或余额不足，请联系管理员检查账户后重试。',
  SEMI_FINISHED_SDK_CREDENTIAL_UNAVAILABLE: '未检测到可用的模型接口密钥，请联系管理员检查配置。',
  SEMI_FINISHED_SDK_CALL_LIMIT: '本次制作交互轮次已达上限，任务已安全停止。如已保存部分章节，可直接点击下方“从断点继续 AI 续写”补齐剩余章节。',
  SEMI_FINISHED_SDK_PUBLISH_LIMIT: '已达到发稿尝试上限，且未能自动保底出稿。请查看最近一次发稿结果与重发日志，或点击“从断点继续 AI 续写 / 基于现有草稿免费重发”。',
  SEMI_FINISHED_SDK_INTERNAL_TOOL_ERROR: '发稿或 Word 排版工具发生内部异常，任务已提前安全停止；修复后可点击“基于现有草稿免费重发”。',
  SEMI_FINISHED_REPUBLISH_HARD_BLOCKED: '历史草稿仍存在结构性红线阻断项（如书签断链、无效原表块、未知证据编号或未填模板键），无法自动保底出稿；可点击“从断点继续 AI 续写”自动修复。',
  SEMI_FINISHED_REPUBLISH_SOURCE_INVALID: '未找到有效的历史冻结草稿或来源清单，无法重发。',
  SEMI_FINISHED_REPUBLISH_FAILED: '基于历史草稿重发失败，请查看调试日志排查。',
  SEMI_FINISHED_SDK_CONTEXT_LIMIT: '本轮标书内容与工具上下文已达到单次模型上下文保护上限，任务已安全停止；请点击下方“从断点继续 AI 续写”在全新上下文中补齐剩余章节。',
  SEMI_FINISHED_REFRESH_PREFLIGHT_FAILED: '制作前的 WPS 检查失败，请检查服务的运行账号和 WPS 安装。',
  SEMI_FINISHED_REFRESH_INVALID: 'Word 自动目录与页码刷新校验未通过，请查看日志排查后重试。',
  SEMI_FINISHED_TIME_LIMIT: '本次制作已超过单次最长耗时限制，任务已安全停止；已保留草稿时请先点击“先零费用重发草稿”（不重跑模型），若仍有缺项可再从断点 AI 续写。',
  SEMI_FINISHED_TENDER_NATIVE_TEXT_REQUIRED: '招标文件包含扫描页，当前离线校验模式无法识别扫描图，请切换为正式生成模式。',
  SEMI_FINISHED_ARCHIVE_EMBEDDING_INTEGRITY: '企业资料向量快照与冻结资料分组不一致，任务已安全停止；请联系管理员重建企业资料索引后重试。',
  RUN_BUDGET_ESTIMATED_USD: '当前运行预算不足，任务已安全停止。',
  RUN_BUDGET_PLATFORM_ESTIMATED_USD: '平台累计费用已达到保护上限，请联系管理员放宽上限后重试。',
};
const refreshMessages: Record<string, string> = {
  wps_com_elevated_hkcu_blocked: '当前服务以管理员权限运行，无法调用用户级 WPS。请用安装 WPS 的账号，在普通权限 PowerShell 中重启服务。',
  com_class_not_registered: '服务账号无法激活 WPS 组件。请在该账号下检查 WPS 文字是否已正确安装并注册。',
  wps_timeout: 'WPS 未在限时内响应。请检查服务账号桌面上是否有待处理的 WPS 对话框。',
  toc_not_expanded: 'WPS 刷新后目录仍未展开，请检查交付文档的目录域及标题。',
  field_errors_remaining: '刷新后的文档仍含错误域，请核对模板域和书签引用。',
  wps_activation_failed: '服务账号启动 WPS 组件失败，请在该账号的桌面上检查 WPS 是否可启动。',
  wps_unavailable: '当前服务环境无法运行 WPS，请检查 Worker 的操作系统与 WPS 安装。',
  wps_receipt_invalid: 'WPS 刷新回执未通过验证，请检查交付诊断记录。',
  wps_export_failed: 'WPS 打开或导出交付副本失败，请检查服务账号对交付目录的访问权限。',
  wps_remote_unreachable: '无法连接内网 Windows WPS 刷域节点，请检查 Windows 节点是否在线及端口连通性。',
  wps_remote_unauthorized: '内网 Windows WPS 刷域节点鉴权失败，请核对两端 WPS_REMOTE_TOKEN 配置是否一致。',
  wps_remote_busy: '内网 Windows WPS 刷域节点正忙或排队超时，请稍后重试。',
};
const semiFinishedErrorDetail = computed(() => {
  const code = run.value?.error_code;
  const reason = semiProgress.value?.refresh_error_reason;
  if (code?.startsWith('SEMI_FINISHED_REFRESH_') && reason && refreshMessages[reason]) {
    return refreshMessages[reason];
  }
  const pubReason = semiProgress.value?.publish_failure_reason;
  if (code === 'SEMI_FINISHED_SDK_PUBLISH_LIMIT') {
    if (pubReason === 'hard_blocked') {
      return '已达到发稿尝试上限，仍存在红线阻断项未能自动消解。请查看最近一次发稿结果，或在调整后尝试基于草稿重发。';
    }
    if (pubReason && pubReason !== 'failed' && pubReason !== 'soft_blocked') {
      return `草稿无红线阻断，但自动保底渲染失败（${pubReason}）。修复后可点击“基于现有草稿重发”。`;
    }
    if (semiProgress.value?.last_publish_outcome?.hard_count === 0) {
      return '已达到发稿尝试上限（最近一次发稿无红线阻断项），但自动保底出稿未成功。请查看重发日志，修复后可点击“基于现有草稿重发”。';
    }
  }
  if (code === 'SEMI_FINISHED_REPUBLISH_FAILED' && pubReason && pubReason !== 'failed' && pubReason !== 'soft_blocked' && pubReason !== 'hard_blocked') {
    return `基于历史草稿重发渲染失败（${pubReason}），请查看调试日志排查。`;
  }
  return (code && semiFinishedErrorMessages[code]) || '请根据下方制作进度和错误记录定位停止环节。';
});

// Local browser-persisted offline handoff sign-off state per runId
const handoffChecks = reactive<Record<RiskPriority, boolean>>({ P0: false, P1: false, P2: false, P3: false });
const handoffItemChecks = reactive<Record<string, boolean>>({});
const expandedPriorities = reactive<Record<RiskPriority, boolean>>({ P0: false, P1: false, P2: false, P3: false });
const prioritySearch = ref('');
const priorityOnlyPending = ref(false);

const priorityDetails = computed(() => semiFinishedSummary.value?.priority_details ?? null);
const hasPriorityDetails = computed(() => {
  const details = priorityDetails.value;
  if (!details) return false;
  return (['P0', 'P1', 'P2', 'P3'] as RiskPriority[]).some(
    (k) => (details.sections[k]?.items?.length ?? 0) > 0 || (details.sections[k]?.notes?.length ?? 0) > 0,
  );
});

function handoffStorageKey(id: string): string {
  return `bid_workbench_handoff_${id}`;
}
function handoffItemsStorageKey(id: string): string {
  return `bid_workbench_handoff_items_${id}`;
}
function loadHandoffChecks(id: string) {
  handoffChecks.P0 = false;
  handoffChecks.P1 = false;
  handoffChecks.P2 = false;
  handoffChecks.P3 = false;
  for (const key of Object.keys(handoffItemChecks)) {
    delete handoffItemChecks[key];
  }
  expandedPriorities.P0 = false;
  expandedPriorities.P1 = false;
  expandedPriorities.P2 = false;
  expandedPriorities.P3 = false;
  prioritySearch.value = '';
  priorityOnlyPending.value = false;
  if (!id) return;
  try {
    const raw = window.localStorage.getItem(handoffStorageKey(id));
    if (raw) {
      const parsed = JSON.parse(raw) as Partial<Record<RiskPriority, boolean>>;
      for (const k of ['P0', 'P1', 'P2', 'P3'] as RiskPriority[]) {
        handoffChecks[k] = Boolean(parsed[k]);
      }
    }
    const rawItems = window.localStorage.getItem(handoffItemsStorageKey(id));
    if (rawItems) {
      const parsedItems = JSON.parse(rawItems) as Record<string, boolean>;
      for (const [k, v] of Object.entries(parsedItems)) {
        if (v) handoffItemChecks[k] = true;
      }
    }
  } catch {
    // Ignore storage unavailability
  }
}
function persistItemChecks() {
  try {
    const active: Record<string, boolean> = {};
    for (const [k, v] of Object.entries(handoffItemChecks)) {
      if (v) active[k] = true;
    }
    window.localStorage.setItem(handoffItemsStorageKey(runId.value), JSON.stringify(active));
  } catch {
    // Ignore storage unavailability
  }
}
function toggleHandoffCheck(key: RiskPriority) {
  handoffChecks[key] = !handoffChecks[key];
  try {
    window.localStorage.setItem(handoffStorageKey(runId.value), JSON.stringify({ ...handoffChecks }));
  } catch {
    // Ignore storage unavailability
  }
}
function togglePriorityItem(itemId: string) {
  handoffItemChecks[itemId] = !handoffItemChecks[itemId];
  persistItemChecks();
}
function toggleAllInPriority(key: RiskPriority) {
  const items = priorityDetails.value?.sections[key]?.items || [];
  if (!items.length) return;
  const allChecked = items.every((item) => handoffItemChecks[item.id]);
  for (const item of items) {
    handoffItemChecks[item.id] = !allChecked;
  }
  persistItemChecks();
}
function togglePriorityExpand(key: RiskPriority) {
  expandedPriorities[key] = !expandedPriorities[key];
}
function setAllPrioritiesExpanded(expanded: boolean) {
  for (const k of ['P0', 'P1', 'P2', 'P3'] as RiskPriority[]) {
    expandedPriorities[k] = expanded;
  }
}
const allPrioritiesExpanded = computed(() =>
  (['P0', 'P1', 'P2', 'P3'] as RiskPriority[]).every((k) => expandedPriorities[k]),
);

function prioritySectionItems(key: RiskPriority) {
  const items = priorityDetails.value?.sections[key]?.items || [];
  const q = prioritySearch.value.trim().toLowerCase();
  return items.filter((item) => {
    if (priorityOnlyPending.value && handoffItemChecks[item.id]) return false;
    if (!q) return true;
    const hay = [
      item.code,
      item.title,
      item.subgroup,
      ...item.fields.flatMap((f) => [f.label, f.value]),
    ].join(' ').toLowerCase();
    return hay.includes(q);
  });
}

function priorityDoneCount(key: RiskPriority): number {
  const items = priorityDetails.value?.sections[key]?.items || [];
  return items.filter((item) => handoffItemChecks[item.id]).length;
}

const totalDetailItems = computed(() => {
  if (!priorityDetails.value) return 0;
  return (['P0', 'P1', 'P2', 'P3'] as RiskPriority[]).reduce(
    (sum, k) => sum + (priorityDetails.value?.sections[k]?.items?.length ?? 0),
    0,
  );
});

const doneDetailItems = computed(() => {
  if (!priorityDetails.value) return 0;
  return (['P0', 'P1', 'P2', 'P3'] as RiskPriority[]).reduce((sum, k) => sum + priorityDoneCount(k), 0);
});

const handoffDoneCount = computed(() => (['P0', 'P1', 'P2', 'P3'] as RiskPriority[]).filter((k) => handoffChecks[k]).length);

const handoffProgressPercent = computed(() => {
  if (hasPriorityDetails.value && totalDetailItems.value > 0) {
    return Math.round((doneDetailItems.value / totalDetailItems.value) * 100);
  }
  return Math.round((handoffDoneCount.value / 4) * 100);
});

function isPriorityOpen(key: RiskPriority): boolean {
  if (prioritySearch.value.trim()) {
    return prioritySectionItems(key).length > 0;
  }
  return expandedPriorities[key];
}

const isPreWritingPause = computed(
  () => run.value?.status === 'paused_debug' && run.value?.pause_reason === 'pre_writing_review',
);

const deadlineQuestion = computed(() => preWriting.value?.questions.find(question => question.key === 'deadline'));
const knownDeadline = computed(() => {
  const value = deadlineQuestion.value?.value;
  if (deadlineQuestion.value?.status !== 'known' || !value || typeof value !== 'object') return '';
  const { submitted_before } = value as Record<string, unknown>;
  return typeof submitted_before === 'string' ? submitted_before.replace('T', ' ').replace(/\+08:00$/, '') : '';
});
const deadlineOriginals = computed(() => {
  const question = deadlineQuestion.value;
  return question?.evidence_refs?.filter(source =>
    source.kind === 'tender' && question.source_refs?.includes(source.source_ref),
  ) ?? [];
});

const timelineNodes = computed(() => {
  if (!run.value) return [];
  const timelineMap = new Map((run.value.node_timeline || []).map((item) => [item.node_key, item]));
  return run.value.nodes.map((node) => {
    const detail = timelineMap.get(node.node_key);
    return {
      node_key: node.node_key,
      status: detail?.status || node.status,
      reused: detail?.reused ?? node.reused,
      duration_ms: detail?.duration_ms ?? null,
      attempt_count: detail?.attempt_count ?? 0,
      error_code: detail?.error_code ?? null,
    };
  });
});

const deliverableFiles = computed<DeliverableFile[]>(() => {
  if (isSemiFinished.value) {
    const files = semiFinishedSummary.value?.files?.length ? semiFinishedSummary.value.files : fallbackFiles.value;
    return ['bid_docx', 'issues_docx'].flatMap((role) => files.filter((file) => file.role === role));
  }
  if (run.value?.l1_summary?.files?.length) {
    return run.value.l1_summary.files;
  }
  return fallbackFiles.value;
});
const hasBidDocxDeliverable = computed(() => deliverableFiles.value.some((f) => f.role === 'bid_docx'));

const filteredL1Sections = computed(() => {
  const sections = run.value?.l1_summary?.sections || [];
  const q = l1Search.value.trim().toLowerCase();
  return sections
    .filter((sec) => activeL1Section.value === 'all' || sec.key === activeL1Section.value)
    .map((sec) => {
      if (!q) return sec;
      const items = sec.items.filter((item) => JSON.stringify(item).toLowerCase().includes(q));
      return { ...sec, items };
    })
    .filter((sec) => sec.items.length > 0 || !q);
});

function stopPolling() {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer);
    pollTimer = null;
  }
}

function schedulePolling() {
  stopPolling();
  if (typeof document !== 'undefined' && document.hidden) return;
  if (run.value && isActiveRunStatus(run.value.status)) {
    pollTimer = window.setTimeout(() => {
      void fetchRun(true);
    }, 2000);
  }
}

function handleVisibilityChange() {
  if (document.hidden) {
    stopPolling();
  } else if (run.value && isActiveRunStatus(run.value.status)) {
    void fetchRun(true);
  }
}

async function fetchPreWriting() {
  if (!isPreWritingPause.value) {
    preWriting.value = null;
    return;
  }
  preWritingLoading.value = true;
  preWritingError.value = '';
  try {
    const [form, inputs] = await Promise.all([
      api.getPreWritingQuestions(projectId.value, runId.value),
      isOwner.value ? api.listProjectInputs(projectId.value) : Promise.resolve([]),
    ]);
    preWriting.value = form;
    imageSupplements.value = inputs.filter(
      (item) => item.purpose === 'supplement' && ['png', 'jpg', 'jpeg'].includes(item.format.toLowerCase()),
    );
    for (const q of form.questions) {
      if (q.answer_fields?.people[0]) {
        personnelDrafts[q.key] ??= [newPerson(q)];
      } else if (!(q.key in answerDraft)) {
        answerDraft[q.key] = typeof q.value === 'string' ? q.value : '';
      }
    }
  } catch (err) {
    preWritingError.value = err instanceof ApiError ? err.message : '加载写标前核对问题失败。';
  } finally {
    preWritingLoading.value = false;
  }
}

async function fetchRun(silent = false) {
  if (!silent) {
    loading.value = true;
    loadError.value = '';
  }
  try {
    const [proj, detail] = await Promise.all([
      project.value && project.value.project_id === projectId.value
        ? Promise.resolve(project.value)
        : api.getProject(projectId.value),
      api.getRun(projectId.value, runId.value),
    ]);
    project.value = proj;
    run.value = detail;

    if (detail.status === 'succeeded' && !detail.l1_summary?.files?.length && !detail.semi_finished_summary?.files?.length) {
      const arts = await api.listRunArtifacts(projectId.value, runId.value);
      fallbackFiles.value = arts.map((art) => ({
        ...art,
        filename: detail.pipeline === 'semi_finished_agent' && art.role === 'issues_docx'
          ? '待办与风险清单.docx'
          : ARTIFACT_ROLE_META[art.role]?.title || `${art.role}.docx`,
        download_url: `/projects/${projectId.value}/runs/${runId.value}/artifacts/${art.artifact_id}`,
      }));
    } else {
      fallbackFiles.value = [];
    }

    if (detail.status === 'paused_debug' && detail.pause_reason === 'pre_writing_review' && !preWriting.value) {
      await fetchPreWriting();
    }
    schedulePolling();
  } catch (err) {
    if (!silent) {
      loadError.value = err instanceof ApiError ? err.message : '加载运行详情失败。';
    }
  } finally {
    if (!silent) loading.value = false;
  }
}

async function handleCancel() {
  if (!run.value || !isOwner.value || cancelling.value) return;
  const rev = run.value.revision;
  const key = cancelKeys.forPayload('cancel', { runId: runId.value, rev });
  cancelling.value = true;
  try {
    await api.cancelRun(projectId.value, runId.value, rev, key);
    cancelKeys.reset();
    toast.info('已提交取消指令', '任务将在当前步骤安全停止。');
    await fetchRun(true);
  } catch (err) {
    toast.error('取消失败', err instanceof ApiError ? err.message : '请刷新状态后重试。');
  } finally {
    cancelling.value = false;
  }
}

async function handleResume() {
  if (!run.value || !isOwner.value || resuming.value) return;
  const rev = run.value.revision;
  const pid = projectId.value;
  const rid = runId.value;
  const key = resumeKeys.forPayload('resume', { runId: rid, rev });
  resuming.value = true;
  try {
    const resumed = await api.resumeRun(pid, rid, rev, key);
    resumeKeys.reset();
    if (resumed.run_id !== rid) {
      toast.success('已创建续跑子版本', '从已保存的检查点继续，父版本的运行记录保留。');
      if (projectId.value === pid && runId.value === rid) {
        await router.push(`/projects/${pid}/runs/${resumed.run_id}`);
      }
    } else {
      toast.success('已重新入队续跑', '将自动复用所有已成功节点检查点。');
      if (projectId.value === pid && runId.value === rid) await fetchRun(true);
    }
  } catch (err) {
    toast.error('断点续跑失败', err instanceof ApiError ? err.message : '请刷新重试。');
  } finally {
    resuming.value = false;
  }
}

const latestConfirmationRev = ref(0);

async function handleRepublish(applyConfirmation = false, revisionMode: 'fast' | 'ai_revise' | 'ai_continue' = 'fast') {
  const isAiContinue = !applyConfirmation && revisionMode === 'ai_continue';
  const allowed = applyConfirmation || isAiContinue
    ? Boolean(isOwner.value && isSemiFinished.value && run.value?.semi_finished_republish_available && ['failed', 'cancelled', 'succeeded'].includes(run.value?.status || ''))
    : canRepublishDraft.value;
  if (!run.value || !allowed || republishing.value) return;
  const rev = run.value.revision;
  const pid = projectId.value;
  const rid = runId.value;
  const isAiRevise = applyConfirmation && revisionMode === 'ai_revise';
  const key = republishKeys.forPayload(
    isAiContinue ? 'republish_ai_continue' : isAiRevise ? 'republish_ai_revise' : applyConfirmation ? 'republish_confirm' : 'republish',
    {
      runId: rid,
      rev,
      allowDegraded: true,
      applyConfirmation,
      ...(applyConfirmation || isAiContinue ? { revisionMode, ...(applyConfirmation ? { confirmationRev: latestConfirmationRev.value } : {}) } : {}),
    },
  );
  republishing.value = true;
  try {
    const child = await api.republishRun(pid, rid, rev, key, true, applyConfirmation, revisionMode);
    republishKeys.reset();
    toast.success(
      isAiContinue
        ? '已创建断点 AI 续写任务'
        : isAiRevise
          ? '已创建 AI 精准修订任务'
          : applyConfirmation
            ? '已创建快速同步重发任务'
            : '已创建草稿重发任务',
      isAiContinue
        ? '复用已有章节草稿与已解析招标文件（免重跑 OCR），在全新上下文中补齐剩余章节并出稿。'
        : isAiRevise
          ? '复用现有草稿与已解析招标文件，仅核看变更原图并精准修订受影响章节与待办清单。'
          : applyConfirmation
            ? '正在原地替换选定人员/业绩、回填基础参数并重新刷新目录，不调用 AI。'
            : '复用已保存草稿重新核验排版并刷新目录。',
    );
    if (projectId.value === pid && runId.value === rid) {
      await router.push(`/projects/${pid}/runs/${child.run_id}`);
    }
  } catch (err) {
    toast.error(
      isAiContinue ? '发起断点续写失败' : isAiRevise ? '发起 AI 精准修订失败' : '草稿重发失败',
      err instanceof ApiError ? err.message : '请刷新重试。',
    );
  } finally {
    republishing.value = false;
  }
}

async function handleRerun() {
  if (!run.value || !isOwner.value || rerunning.value) return;
  const rev = run.value.revision;
  const fromNode = rerunNode.value;
  const key = rerunKeys.forPayload('rerun', { runId: runId.value, rev, fromNode });
  rerunning.value = true;
  try {
    const child = await api.rerunFrom(projectId.value, runId.value, rev, fromNode, key);
    rerunKeys.reset();
    showRerunModal.value = false;
    toast.success('已创建子版本重跑', `复用 ${fromNode} 之前的检查点，父版本产物保持不变。`);
    await router.push(`/projects/${projectId.value}/runs/${child.run_id}`);
  } catch (err) {
    toast.error('派生重跑失败', err instanceof ApiError ? err.message : '请稍后重试。');
  } finally {
    rerunning.value = false;
  }
}

async function handleUploadPaymentProof(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  input.value = '';
  if (!file || !isOwner.value) return;
  uploadingPayment.value = true;
  preWritingError.value = '';
  try {
    const saved = await api.uploadProjectInput(projectId.value, file, 'supplement');
    imageSupplements.value = [saved, ...imageSupplements.value.filter((i) => i.input_id !== saved.input_id)];
    selectedPaymentInputId.value = saved.input_id;
    toast.success('社保凭证已上传至本项目私有区', saved.filename);
  } catch (err) {
    preWritingError.value = err instanceof ApiError ? err.message : '上传凭证失败。';
  } finally {
    uploadingPayment.value = false;
  }
}

function questionVisible(q: PreWritingQuestion): boolean {
  if (!q.depends_on) return true;
  return answerDraft[q.depends_on.key] === q.depends_on.value;
}

function allowedSignerRoles(q: PreWritingQuestion): string[] {
  const raw = q.conditions?.allowed_roles;
  if (Array.isArray(raw) && raw.length) {
    return raw.map(String);
  }
  return ['legal_representative', 'agent'];
}

function newPerson(question: PreWritingQuestion) {
  const initialFields = { ...question.answer_fields?.people[0] };
  for (const conditional of question.conditional_answer_fields ?? []) {
    Object.assign(initialFields, conditional.fields);
  }
  return Object.fromEntries(Object.keys(initialFields).map(field => [field, ''] as const));
}

function activePersonFields(question: PreWritingQuestion, person: Record<string, string>) {
  const fields: PreWritingPersonFields = { ...question.answer_fields?.people[0] };
  if (person.employment_status !== 'retired_rehire') {
    delete fields.retirement_proof_source_ref;
    delete fields.rehire_contract_source_ref;
  }
  for (const { depends_on, fields: conditionalFields } of question.conditional_answer_fields ?? []) {
    if (person[depends_on.field] === depends_on.value) Object.assign(fields, conditionalFields);
  }
  return fields;
}

function personnelProofs(question: PreWritingQuestion) {
  const sources = question.evidence_refs ?? [];
  const registration = new Set(sources.filter(source => source.kind === 'reviewed_registration').map(source => source.source_ref));
  const attachments = sources.filter(source => source.kind === 'attachment' && !registration.has(source.source_ref));
  return Array.from(new Map(attachments.map(source => [source.source_ref, source])).values());
}

function canAddPerson(question: PreWritingQuestion) {
  const limit = question.conditions?.required_people;
  return typeof limit !== 'number' || personnelDrafts[question.key].length < limit;
}

async function handleSubmitPreWriting(skip: boolean) {
  if (!preWriting.value || !isOwner.value || submittingAnswers.value) return;
  preWritingError.value = '';

  let payload: {
    expected_revision: number;
    questions_sha256: string;
    skip: boolean;
    answers?: Record<string, unknown>;
    payment_proof_input_id?: string | null;
  };

  if (skip) {
    payload = {
      expected_revision: preWriting.value.revision,
      questions_sha256: preWriting.value.questions_sha256,
      skip: true,
    };
  } else {
    const answers: Record<string, unknown> = {};
    for (const q of preWriting.value.questions) {
      if (!questionVisible(q)) continue;
      if (q.conditions?.source_item_status === 'pending_review') continue;
      if (q.answer_fields?.people[0]) {
        const people = personnelDrafts[q.key].map(person => Object.fromEntries(
          Object.keys(activePersonFields(q, person)).map(field => [field, person[field].trim()] as const).filter(([, value]) => value),
        )).filter(person => Object.keys(person).length);
        const names = people.map(person => person.name).filter(Boolean);
        if (new Set(names).size !== names.length) {
          preWritingError.value = `${q.label}中有重复姓名，请逐人核对。`;
          return;
        }
        if (people.some(person => person.paid_month && !/^(?!0000)\d{4}-(0[1-9]|1[0-2])$/.test(person.paid_month))) {
          preWritingError.value = `${q.label}的缴费月份须使用 YYYY-MM。`;
          return;
        }
        if (people.length) answers[q.key] = { people };
        continue;
      }
      if (q.key === 'deadline') {
        if (q.status !== 'known' && (deadlineDraft.submittedBefore || deadlineDraft.sourceRef)) {
          if (!deadlineDraft.submittedBefore || !deadlineOriginals.value.some(source => source.source_ref === deadlineDraft.sourceRef)) {
            preWritingError.value = '请填写原件载明的截止时间并选择对应原件位置。';
            return;
          }
          answers.deadline = {
            submitted_before: `${deadlineDraft.submittedBefore}+08:00`,
            source_ref: deadlineDraft.sourceRef,
          };
        }
        continue;
      }
      if (q.key === 'payment_evidence') {
        if (selectedPaymentInputId.value) {
          const person = paymentDraft.person_name.trim();
          const employer = paymentDraft.employer.trim();
          if (!person || !employer || !paymentDraft.paid_on) {
            preWritingError.value = '请填写凭证上的缴费人、缴费单位和实际缴费日期。';
            return;
          }
          answers.payment_evidence = {
            person_name: person,
            employer,
            paid_on: paymentDraft.paid_on,
            source_ref: 'supplied_payment_proof',
          };
        }
        continue;
      }
      const value = (answerDraft[q.key] || '').trim();
      if (value) {
        answers[q.key] = value;
      }
    }
    if (!Object.keys(answers).length) {
      preWritingError.value = '请至少填写一项核对信息，或直接点击“跳过核对，直接继续生成”。';
      return;
    }
    payload = {
      expected_revision: preWriting.value.revision,
      questions_sha256: preWriting.value.questions_sha256,
      skip: false,
      answers,
      ...(selectedPaymentInputId.value ? { payment_proof_input_id: selectedPaymentInputId.value } : {}),
    };
  }

  const key = answerKeys.forPayload('prewrite', { runId: runId.value, ...payload });
  submittingAnswers.value = true;
  try {
    const child = await api.submitPreWritingAnswers(projectId.value, runId.value, payload, key);
    answerKeys.reset();
    toast.success(
      skip ? '已跳过核对并继续生成' : '已冻结核对信息并继续生成',
      `新版本 ${shortHash(child.run_id, 10)} 自动复用 N0～N3 并继续 N4～N6。`,
    );
    await router.push(`/projects/${projectId.value}/runs/${child.run_id}`);
  } catch (err) {
    preWritingError.value = err instanceof ApiError ? err.message : '提交写标前核对失败。';
  } finally {
    submittingAnswers.value = false;
  }
}

watch(
  () => [route.params.projectId, route.params.runId],
  () => {
    stopPolling();
    preWriting.value = null;
    selectedPaymentInputId.value = '';
    Object.assign(deadlineDraft, { submittedBefore: '', sourceRef: '' });
    for (const key of Object.keys(answerDraft)) delete answerDraft[key];
    for (const key of Object.keys(personnelDrafts)) delete personnelDrafts[key];
    loadHandoffChecks(runId.value);
    activeWorkspaceTab.value = parseRunTab(route.query.tab);
    void fetchRun(false);
  },
);
watch(selectedPaymentInputId, () => Object.assign(paymentDraft, { person_name: '', employer: '', paid_on: '' }));
watch(isSemiFinished, (semi) => {
  if (!semi && activeWorkspaceTab.value === 'confirm') {
    activeWorkspaceTab.value = 'checklist';
  }
});

onMounted(() => {
  loadHandoffChecks(runId.value);
  void fetchRun(false);
  document.addEventListener('visibilitychange', handleVisibilityChange);
});
onBeforeUnmount(() => {
  stopPolling();
  document.removeEventListener('visibilitychange', handleVisibilityChange);
});
</script>

<template>
  <div class="stack-md">
    <div class="page-header">
      <div>
        <div class="breadcrumb">
          <RouterLink to="/projects">项目工作台</RouterLink>
          <span>/</span>
          <RouterLink :to="`/projects/${projectId}`">{{ project?.name || '项目' }}</RouterLink>
          <span>/</span>
          <span class="mono">版本 {{ shortHash(runId, 10) }}</span>
        </div>
        <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
          <h1 class="page-title">{{ isSemiFinished ? '投标文件初稿制作与下载' : '制作进度与交付结果' }}</h1>
          <span v-if="run" class="badge" :class="`badge-${runStatusTone(run.status)}`">
            <span v-if="isActiveRunStatus(run.status)" class="spinner" style="width: 11px; height: 11px" />
            <span>{{ runStatusLabel(run.status, run.pause_reason) }}</span>
          </span>
          <span
            v-if="isSemiFinished && effectiveWriteScope === 'business_plus_tech_l1'"
            class="badge badge-info"
            data-testid="run-write-scope-badge"
          >
            商务 + 技术标 L1
          </span>
          <RouterLink
            v-if="run?.parent_run_id"
            :to="`/projects/${projectId}/runs/${run.parent_run_id}`"
            class="badge badge-info"
          >
            派生自 {{ shortHash(run.parent_run_id, 8) }} · 自 {{ run.fork_from_node }} 起
          </RouterLink>
        </div>
        <p v-if="run" class="page-subtitle">
          <span>创建于 {{ formatTime(run.created_at) }}</span>
          <span v-if="isSuperadmin" class="mono"> · 修订 v{{ run.revision }} · Run {{ run.run_id }}</span>
        </p>
      </div>

      <div class="header-actions" v-if="run">
        <button type="button" class="btn btn-secondary" @click="fetchRun(false)" :disabled="loading">
          <Icon name="refresh" :size="15" />
          <span>刷新</span>
        </button>
        <button
          v-if="isOwner && isActiveRunStatus(run.status)"
          type="button"
          class="btn btn-danger-outline"
          data-testid="cancel-run-btn"
          :disabled="cancelling || Boolean(run.cancel_requested_at)"
          @click="handleCancel"
        >
          {{ run.cancel_requested_at ? '取消中…' : '取消任务' }}
        </button>
        <template v-if="canRepublishDraft && isTimeoutDraftRecovery">
          <button
            type="button"
            class="btn btn-primary"
            data-testid="republish-run-btn"
            :disabled="republishing"
            @click="handleRepublish(false)"
          >
            <span v-if="republishing" class="spinner" />
            <Icon v-else name="refresh" :size="15" />
            <span>先零费用重发草稿（不重跑模型）</span>
          </button>
          <button
            v-if="run.backend === 'deepseek'"
            type="button"
            class="btn btn-secondary"
            data-testid="continue-draft-btn"
            :disabled="republishing"
            @click="handleRepublish(false, 'ai_continue')"
          >
            <span v-if="republishing" class="spinner" />
            <Icon v-else name="play" :size="15" />
            <span>从断点继续 AI 续写（失败可续写，需调用模型）</span>
          </button>
        </template>
        <template v-else>
          <button
            v-if="canRepublishDraft && run.backend === 'deepseek'"
            type="button"
            class="btn btn-primary"
            data-testid="continue-draft-btn"
            :disabled="republishing"
            @click="handleRepublish(false, 'ai_continue')"
          >
            <span v-if="republishing" class="spinner" />
            <Icon v-else name="play" :size="15" />
            <span>从断点继续 AI 续写</span>
          </button>
          <button
            v-if="canRepublishDraft"
            type="button"
            class="btn"
            :class="run.backend === 'deepseek' ? 'btn-secondary' : 'btn-primary'"
            data-testid="republish-run-btn"
            :disabled="republishing"
            @click="handleRepublish(false)"
          >
            <span v-if="republishing" class="spinner" />
            <Icon v-else name="refresh" :size="15" />
            <span>基于现有草稿免费重发</span>
          </button>
        </template>
        <button
          v-if="isOwner && !isSemiFinished && run.status === 'failed'"
          type="button"
          class="btn btn-primary"
          data-testid="resume-run-btn"
          :disabled="resuming"
          @click="handleResume"
        >
          <Icon name="play" :size="15" />
          <span>断点续跑</span>
        </button>
        <button
          v-if="isOwner && !isSemiFinished && ['succeeded', 'failed', 'cancelled'].includes(run.status)"
          type="button"
          class="btn btn-secondary"
          @click="showRerunModal = true"
        >
          <Icon name="refresh" :size="15" />
          <span>从指定节点重跑</span>
        </button>
        <RouterLink
          v-if="isSuperadmin"
          :to="`/debug/${projectId}/${runId}`"
          class="btn btn-secondary"
        >
          <Icon name="terminal" :size="15" />
          <span>超管调试台</span>
        </RouterLink>
      </div>
    </div>

    <div v-if="loadError" class="banner banner-danger">
      <Icon name="alert" :size="16" />
      <span>{{ loadError }}</span>
    </div>

    <div v-else-if="loading && !run" class="card card-body empty-state">
      <span class="spinner" /> 正在读取制作任务状态…
    </div>

    <template v-else-if="run">
      <!-- Live status & wait banners -->
      <div v-if="run.wait_reason" class="banner banner-warning">
        <Icon name="clock" :size="16" />
        <div>
          <div style="font-weight: 600">排队等待制作中（关闭页面不影响进度）</div>
          <div>{{ WAIT_REASON_LABELS[run.wait_reason] || run.wait_reason }}</div>
        </div>
      </div>
      <div v-else-if="isActiveRunStatus(run.status)" class="banner banner-info">
        <span class="spinner" />
        <div>
          <div v-if="isSemiFinished" style="font-weight: 600">
            {{ semiProgress?.detail || (run.status === 'queued' ? '任务已排队，马上开始制作投标文件初稿' : '正在为您制作投标文件初稿') }}
          </div>
          <div v-else style="font-weight: 600">
            正在执行 {{ run.current_node ? NODE_META[run.current_node]?.label : '' }}
          </div>
          <div>页面会自动刷新进度；你可以随时离开或关闭页面，后台会继续制作。</div>
        </div>
      </div>

      <div v-if="run.status === 'failed'" class="banner banner-danger">
        <Icon name="alert" :size="16" />
        <div>
          <div v-if="isSemiFinished" style="font-weight: 600">
            投标文件初稿制作停止<span v-if="isSuperadmin">（错误码：<span class="mono">{{ run.error_code || 'UNKNOWN' }}</span>）</span>
          </div>
          <div v-else style="font-weight: 600">
            任务在 {{ run.current_node || '执行中' }} 停止（错误码：<span class="mono">{{ run.error_code || 'UNKNOWN' }}</span>）
          </div>
          <div v-if="isSemiFinished">{{ semiFinishedErrorDetail }}</div>
          <div v-else-if="run.error_code === 'MODEL_REUSE_ORIGIN_INVALID'">
            所选历史版本的快照无法确认。已停止校验该版本的模型响应。
          </div>
          <div v-else-if="run.error_code === 'MODEL_REUSE_EVIDENCE_INVALID'">
            历史请求、响应或来源证据未通过校验。该请求没有再次发送。
          </div>
          <div v-else-if="run.error_code === 'MODEL_REUSE_PAID_RESPONSE_UNAVAILABLE' || run.error_code === 'MODEL_REUSE_OPERATION_UNSUPPORTED'">
            该请求有历史调用记录，当前无法认证可用的成功响应。该请求没有再次发送。
          </div>
          <div v-else>已完成的前置节点检查点已安全保存。处理原因后可点击右上角“断点续跑”继续。</div>
          <div v-if="semiProgress?.stage === 1 && semiProgress.ocr_source_title && semiProgress.ocr_page">
            扫描来源《{{ semiProgress.ocr_source_title }}》物理第 {{ semiProgress.ocr_page }} 页
          </div>
          <div v-if="canRepublishDraft" style="margin-top: 8px; display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
            <template v-if="isTimeoutDraftRecovery">
              <button
                type="button"
                class="btn btn-primary btn-sm"
                data-testid="banner-republish-run-btn"
                :disabled="republishing"
                @click="handleRepublish(false)"
              >
                <span v-if="republishing" class="spinner" />
                <span>先零费用重发草稿（不重跑模型）</span>
              </button>
              <button
                v-if="run.backend === 'deepseek'"
                type="button"
                class="btn btn-secondary btn-sm"
                data-testid="banner-continue-draft-btn"
                :disabled="republishing"
                @click="handleRepublish(false, 'ai_continue')"
              >
                <span v-if="republishing" class="spinner" />
                <span>从断点继续 AI 续写（失败可续写，需调用模型）</span>
              </button>
              <span style="font-size: 12px; opacity: 0.9">
                已保留 {{ run.semi_finished_republish_draft?.bid_chapters ?? 0 }} 章主稿与
                {{ run.semi_finished_republish_draft?.issues_chapters ?? 0 }} 节清单；请先零费用重发草稿（不重跑模型），若仍有缺项可再从断点 AI 续写。
              </span>
            </template>
            <template v-else>
              <button
                v-if="run.backend === 'deepseek'"
                type="button"
                class="btn btn-primary btn-sm"
                :disabled="republishing"
                @click="handleRepublish(false, 'ai_continue')"
              >
                <span v-if="republishing" class="spinner" />
                <span>从断点继续 AI 续写（免重跑 OCR）</span>
              </button>
              <button
                type="button"
                class="btn btn-sm"
                :class="run.backend === 'deepseek' ? 'btn-secondary' : 'btn-primary'"
                :disabled="republishing"
                @click="handleRepublish(false)"
              >
                <span v-if="republishing" class="spinner" />
                <span>基于现有草稿免费重发</span>
              </button>
              <span style="font-size: 12px; opacity: 0.9">
                已保留 {{ run.semi_finished_republish_draft?.bid_chapters ?? 0 }} 章主稿与
                {{ run.semi_finished_republish_draft?.issues_chapters ?? 0 }} 节清单；可继续 AI 补齐剩余章节，或零费用直接保底出稿。
              </span>
            </template>
          </div>
        </div>
      </div>

      <div v-if="run.status === 'cancelled' && canRepublishDraft" class="banner banner-warning">
        <Icon name="alert" :size="16" />
        <div>
          <div style="font-weight: 600">任务已取消，但已保存的章节草稿可继续恢复</div>
          <div style="margin-top: 8px; display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
            <button
              v-if="run.backend === 'deepseek'"
              type="button"
              class="btn btn-primary btn-sm"
              :disabled="republishing"
              @click="handleRepublish(false, 'ai_continue')"
            >
              <span v-if="republishing" class="spinner" />
              <span>从断点继续 AI 续写（免重跑 OCR）</span>
            </button>
            <button
              type="button"
              class="btn btn-sm"
              :class="run.backend === 'deepseek' ? 'btn-secondary' : 'btn-primary'"
              :disabled="republishing"
              @click="handleRepublish(false)"
            >
              <span v-if="republishing" class="spinner" />
              <span>基于现有草稿免费重发</span>
            </button>
            <span style="font-size: 12px; opacity: 0.9">
              已保留 {{ run.semi_finished_republish_draft?.bid_chapters ?? 0 }} 章主稿与
              {{ run.semi_finished_republish_draft?.issues_chapters ?? 0 }} 节清单；可从断点继续补齐，或零费用直接保底出稿。
            </span>
          </div>
        </div>
      </div>

      <div v-if="run.warnings?.length" class="banner banner-warning">
        <Icon name="alert" :size="16" />
        <div>
          <div style="font-weight: 600">本次执行提示（{{ run.warnings.length }} 条）</div>
          <div class="mono" style="font-size: 12px; margin-top: 2px">{{ run.warnings.join(' · ') }}</div>
        </div>
      </div>

      <section v-if="isSemiFinished && run.status !== 'succeeded'" class="card" aria-labelledby="semi-finished-run-title">
        <div class="card-header">
          <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
            <h2 id="semi-finished-run-title" class="card-title">当前制作进度</h2>
            <span v-if="semiProgress" class="badge badge-brand">
              当前：0{{ semiProgress.stage }} · {{ semiProgress.stage_name }}
            </span>
          </div>
          <span v-if="run.backend" class="badge badge-muted">
            {{ run.backend === 'offline' ? '本地离线模式' : 'AI 正式生成' }}
          </span>
        </div>
        <div class="card-body stack-md">
          <div class="semi-stepper">
            <div v-for="step in semiSteps" :key="step.id" class="semi-step" :class="step.state">
              <div class="semi-step-top">
                <span class="semi-step-num">{{ step.code }}</span>
                <span v-if="step.state === 'done'" class="semi-step-tag done">已完成</span>
                <span v-else-if="step.state === 'active'" class="semi-step-tag active">进行中</span>
                <span v-else-if="step.state === 'stopped'" class="semi-step-tag stopped">已停止</span>
              </div>
              <div class="semi-step-name">{{ step.name }}</div>
              <div v-if="step.hint" class="semi-step-hint mono">{{ step.hint }}</div>
            </div>
          </div>

          <div v-if="semiProgress" class="live-progress-box">
            <div class="live-progress-head">
              <div class="live-progress-title">
                <span v-if="run.status === 'running'" class="live-dot" aria-hidden="true" />
                <span>{{ semiProgress.detail }}</span>
              </div>
              <span class="mono subtle" style="font-size: 12px">{{ semiProgressPercent }}%</span>
            </div>
            <div class="live-bar-track" role="progressbar" :aria-valuenow="semiProgressPercent" aria-valuemin="0" aria-valuemax="100">
              <div
                class="live-bar-fill"
                :class="{ stopped: run.status === 'failed' || run.status === 'cancelled' }"
                :style="{ width: `${semiProgressPercent}%` }"
              />
            </div>
            <div class="live-pill-row">
              <span v-if="semiProgress.counts.tender_pages_total > 0" class="live-pill">
                PDF 原件 <strong>{{ semiProgress.counts.tender_pages_total }}</strong> 页
              </span>
              <span v-if="semiProgress.counts.ocr_total > 0" class="live-pill">
                扫描页识别 <strong>{{ semiProgress.counts.ocr_done }}/{{ semiProgress.counts.ocr_total }}</strong>
                <template v-if="semiProgress.counts.ocr_cache_hits > 0">（跳过 {{ semiProgress.counts.ocr_cache_hits }} 页已识别）</template>
              </span>
              <span v-if="semiProgress.stage === 1 && semiProgress.ocr_source_title && semiProgress.ocr_page" class="live-pill">
                {{ semiProgress.ocr_source_title }} · 物理第 {{ semiProgress.ocr_page }} 页
              </span>
              <span v-if="semiProgress.counts.tender_pages_read > 0" class="live-pill">
                PDF 已核读 <strong>{{ semiProgress.counts.tender_pages_read }}</strong> 页
              </span>
              <span v-for="{ label, value, unit } in nativeTenderProgress" :key="label" class="live-pill">
                {{ label }} <strong>{{ value }}</strong> {{ unit }}
              </span>
              <span v-if="semiProgress.counts.company_searches > 0" class="live-pill">
                查找公司资料 <strong>{{ semiProgress.counts.company_searches }}</strong> 次
              </span>
              <span v-if="semiProgress.counts.bid_chapters > 0 || semiProgress.counts.issues_chapters > 0" class="live-pill">
                已编写 投标文件 <strong>{{ semiProgress.counts.bid_chapters }}</strong> 章 / 待办清单 <strong>{{ semiProgress.counts.issues_chapters }}</strong> 部分
              </span>
              <span v-if="isSuperadmin && semiProgress.counts.model_calls > 0" class="live-pill">
                AI 处理 <strong>{{ semiProgress.counts.model_calls }}</strong> 轮
              </span>
            </div>
            <div v-if="semiProgress.recent_events.length" class="live-feed">
              <div class="live-feed-label">最新进展（最近 {{ semiProgress.recent_events.length }} 步）</div>
              <ul class="live-feed-list">
                <li v-for="(ev, idx) in [...semiProgress.recent_events].reverse()" :key="idx" class="live-feed-item">
                  <span class="mono live-feed-time">{{ formatEventClock(ev.time) }}</span>
                  <span class="badge badge-muted" style="font-size: 10.5px; padding: 0 6px">0{{ ev.stage }}</span>
                  <span class="live-feed-text">{{ ev.text }}</span>
                </li>
              </ul>
            </div>
          </div>

          <div class="grid-2">
            <div class="kpi-tile">
              <div class="kpi-label">已用时间</div>
              <div class="kpi-value mono">{{ formatSeconds(semiFinishedSummary?.elapsed_seconds ?? run.execution_seconds) }}</div>
            </div>
            <div class="kpi-tile">
              <div class="kpi-label">发稿自动检查</div>
              <div class="kpi-value">
                <template v-if="semiFinishedSummary">{{ guardrailLabels[semiFinishedSummary.guardrail_status] }}</template>
                <template v-else-if="semiProgress?.last_publish_outcome?.kind === 'tool_error'">发稿装配异常</template>
                <template v-else-if="semiProgress?.last_publish_outcome?.kind === 'guardrail_rejected'">护栏退回</template>
                <template v-else-if="(semiProgress?.counts.guardrail_passes ?? 0) > 0">已通过</template>
                <template v-else-if="(semiProgress?.counts.guardrail_blocks ?? 0) > 0">护栏退回</template>
                <template v-else>待检查</template>
              </div>
              <div v-if="semiProgress" class="kpi-sub">
                已记录护栏退回 {{ semiProgress.counts.guardrail_blocks }} 轮 · 装配异常 {{ semiProgress.counts.publish_tool_errors ?? 0 }} 次
                <template v-if="semiProgress.counts.publish_unclassified_errors"> · 历史未分类 {{ semiProgress.counts.publish_unclassified_errors }} 次</template>
              </div>
            </div>
          </div>
        </div>
      </section>

      <!-- 7-Node Stepper -->
      <div v-else-if="!isSemiFinished" class="card">
        <div class="card-header">
          <h2 class="card-title">流水线执行阶段（N0～N6）</h2>
          <div class="mono subtle" style="font-size: 12.5px">
            累计节点耗时：{{ formatDurationMs(run.duration_ms) }} · 运行总时长：{{ formatSeconds(run.execution_seconds) }}
          </div>
        </div>
        <div class="card-body">
          <div class="stepper">
            <div v-for="node in timelineNodes" :key="node.node_key" class="step-card" :class="node.status">
              <div class="step-key">
                <span class="mono">{{ node.node_key }}</span>
                <span v-if="node.reused" class="badge badge-info" style="font-size: 10.5px; padding: 0 6px">已复用</span>
                <Icon v-else-if="node.status === 'succeeded'" name="check" :size="14" style="color: var(--success)" />
                <Icon v-else-if="node.status === 'failed'" name="alert" :size="14" style="color: var(--danger)" />
                <Icon v-else-if="node.status === 'paused_debug'" name="pause" :size="14" style="color: var(--warning)" />
              </div>
              <div class="step-label">{{ NODE_META[node.node_key]?.short || node.node_key }}</div>
              <div class="step-meta mono">
                <template v-if="node.duration_ms != null">{{ formatDurationMs(node.duration_ms) }}</template>
                <template v-else-if="node.reused">继承检查点</template>
                <template v-else>{{ node.status === 'pending' ? '等待执行' : node.status }}</template>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- Pre-writing Review Form -->
      <div v-if="isPreWritingPause" class="card prewrite-card">
        <div class="card-header">
          <div>
            <h2 class="card-title">
              <Icon name="pause" :size="16" style="color: var(--warning)" />
              <span>写标前项目信息核对（N3 已完成，等待您的决定）</span>
            </h2>
            <div class="subtle" style="font-size: 12.5px; margin-top: 2px">
              以下为本项目需要确认的关键参数；可补充填写并上传项目私有凭证，或一键跳过直接生成初稿与待补清单。
            </div>
          </div>
          <span class="badge badge-warning">不覆写本暂停版本 · 提交将派生子版本</span>
        </div>

        <div class="card-body stack-md">
          <div v-if="preWritingError" class="banner banner-danger" role="alert">
            <Icon name="alert" :size="16" />
            <span>{{ preWritingError }}</span>
          </div>

          <div v-if="preWritingLoading" class="empty-state">
            <span class="spinner" /> 正在读取本项目待核对问题…
          </div>

          <template v-else-if="preWriting">
            <div v-if="!preWriting.questions.length" class="banner banner-info">
              <span>当前项目暂无需要提前补充的特殊字段，可直接点击“跳过核对，直接继续生成”。</span>
            </div>

            <div v-else class="stack-md">
              <template v-for="q in preWriting.questions" :key="q.key">
                <div v-if="questionVisible(q)" class="question-box">
                  <div class="question-head">
                    <span style="font-weight: 600">{{ q.label || q.key }}</span>
                    <span class="badge" :class="q.status === 'known' ? 'badge-success' : 'badge-warning'">
                      {{ q.status === 'known' ? '已自动识别' : '待确认' }}
                    </span>
                  </div>
                  <div v-if="q.prompt || q.reason" class="muted" style="font-size: 12.5px; margin-bottom: 8px">
                    {{ q.prompt || q.reason }}
                  </div>

                  <!-- Signer role selector -->
                  <div v-if="q.key === 'signer_role'" style="display: flex; gap: 16px; flex-wrap: wrap">
                    <div
                      v-for="roleOpt in allowedSignerRoles(q)"
                      :key="roleOpt"
                      class="radio-pill"
                      :class="{ active: answerDraft.signer_role === roleOpt }"
                      @click="isOwner && (answerDraft.signer_role = roleOpt)"
                    >
                      <Radio
                        name="signer_role"
                        :checked="answerDraft.signer_role === roleOpt"
                        :disabled="!isOwner"
                        @change="() => (answerDraft.signer_role = roleOpt)"
                      >
                        {{ roleOpt === 'legal_representative' ? '法定代表人签署' : '授权委托代理人签署' }}
                      </Radio>
                    </div>
                  </div>

                  <div v-else-if="q.key === 'deadline'" class="stack-sm">
                    <div v-if="knownDeadline">{{ knownDeadline }}（北京时间）</div>
                    <template v-else>
                      <div class="muted">请对照本次正式招标原件。填报的时间会保留待核。</div>
                      <div v-if="deadlineOriginals.length" class="grid-2">
                        <label class="field">
                          <span class="field-label">原件载明的截止时间（北京时间）</span>
                          <input v-model="deadlineDraft.submittedBefore" class="input" type="datetime-local" :disabled="!isOwner" />
                        </label>
                        <div class="field">
                          <span class="field-label">截止时间的原件位置</span>
                          <Select v-model:value="deadlineDraft.sourceRef" style="width: 100%" :disabled="!isOwner">
                            <SelectOption value="">选择对应原件位置</SelectOption>
                            <SelectOption v-for="source in deadlineOriginals" :key="source.source_ref" :value="source.source_ref">
                              {{ source.title }} · {{ source.locator }}
                            </SelectOption>
                          </Select>
                        </div>
                      </div>
                    </template>
                  </div>

                  <!-- Payment proof upload -->
                  <div v-else-if="q.key === 'payment_evidence'" class="stack-sm">
                    <div style="display: flex; gap: 10px; align-items: center; flex-wrap: wrap">
                      <Select
                        v-model:value="selectedPaymentInputId"
                        style="min-width: 260px; max-width: 340px"
                        :disabled="!isOwner"
                      >
                        <SelectOption value="">暂不附社保实缴图片（留待补清单）</SelectOption>
                        <SelectOption v-for="img in imageSupplements" :key="img.input_id" :value="img.input_id">
                          {{ img.filename }}（{{ formatBytes(img.size_bytes) }}）
                        </SelectOption>
                      </Select>
                      <label v-if="isOwner" class="btn btn-secondary btn-sm">
                        <Icon name="upload" :size="14" />
                        <span>{{ uploadingPayment ? '上传中…' : '上传社保图片 (PNG/JPG)' }}</span>
                        <input
                          type="file"
                          accept=".png,.jpg,.jpeg"
                          style="display: none"
                          @change="handleUploadPaymentProof"
                        />
                      </label>
                    </div>
                    <div v-if="selectedPaymentInputId" class="grid-3">
                      <label class="field">
                        <span class="field-label">凭证缴费人</span>
                        <input v-model="paymentDraft.person_name" class="input" maxlength="48" :disabled="!isOwner" />
                      </label>
                      <label class="field">
                        <span class="field-label">凭证缴费单位</span>
                        <input v-model="paymentDraft.employer" class="input" maxlength="120" :disabled="!isOwner" />
                      </label>
                      <div class="field">
                        <span class="field-label">凭证实际缴费日期</span>
                        <DatePicker
                          :value="paymentDraft.paid_on || undefined"
                          value-format="YYYY-MM-DD"
                          placeholder="选择缴费日期"
                          style="width: 100%"
                          :disabled="!isOwner"
                          @update:value="(v) => (paymentDraft.paid_on = typeof v === 'string' ? v : '')"
                        />
                      </div>
                    </div>
                  </div>

                  <div v-else-if="q.conditions?.source_item_status === 'pending_review'" class="muted">
                    招标原件中的岗位条件待核，请在待补清单中处理。
                  </div>

                  <div v-else-if="q.answer_fields?.people[0]" class="stack-sm" :data-personnel-role="q.key">
                    <div class="muted">可先填写已知信息，拟派人员与凭证仍须核对。</div>
                    <fieldset v-for="(person, index) in personnelDrafts[q.key]" :key="index" class="question-box stack-sm">
                      <legend>第 {{ index + 1 }} 人</legend>
                      <div class="grid-2">
                        <div v-for="(descriptor, field) in activePersonFields(q, person)" :key="field" class="field">
                          <span class="field-label">{{ Array.isArray(descriptor) ? '用工情形' : descriptor }}</span>
                          <Select v-if="Array.isArray(descriptor)" v-model:value="person[field]" style="width: 100%" :disabled="!isOwner">
                            <SelectOption value="">待核</SelectOption>
                            <SelectOption v-for="option in descriptor" :key="option" :value="option">
                              {{ employmentLabels[option] || option }}
                            </SelectOption>
                          </Select>
                          <Select v-else-if="field.endsWith('_source_ref')" v-model:value="person[field]" style="width: 100%" :disabled="!isOwner">
                            <SelectOption value="">留待核对</SelectOption>
                            <SelectOption v-for="source in personnelProofs(q)" :key="source.source_ref" :value="source.source_ref">
                              {{ source.title }} · {{ source.locator }}
                            </SelectOption>
                          </Select>
                          <input
                            v-else
                            v-model="person[field]"
                            class="input"
                            :type="field === 'paid_month' ? 'month' : 'text'"
                            :maxlength="field === 'name' ? 48 : 128"
                            :disabled="!isOwner"
                          />
                        </div>
                      </div>
                      <button v-if="isOwner && personnelDrafts[q.key].length > 1" type="button" class="btn btn-secondary btn-sm"
                        @click="personnelDrafts[q.key].splice(index, 1)">移除第 {{ index + 1 }} 人</button>
                    </fieldset>
                    <div v-if="isOwner && canAddPerson(q)">
                      <button type="button" class="btn btn-secondary btn-sm" @click="personnelDrafts[q.key].push(newPerson(q))">
                        添加人员
                      </button>
                    </div>
                  </div>

                  <!-- Generic text input -->
                  <input
                    v-else
                    v-model="answerDraft[q.key]"
                    class="input"
                    :disabled="!isOwner"
                    :placeholder="`请输入${q.label || q.key}（留空则保留待补）`"
                  />
                </div>
              </template>
            </div>

            <div v-if="isOwner" style="display: flex; justify-content: flex-end; gap: 10px; flex-wrap: wrap">
              <button
                type="button"
                class="btn btn-secondary"
                data-testid="prewrite-skip-btn"
                :disabled="submittingAnswers"
                @click="handleSubmitPreWriting(true)"
              >
                跳过核对，直接继续生成
              </button>
              <button
                type="button"
                class="btn btn-primary"
                data-testid="prewrite-submit-btn"
                :disabled="submittingAnswers || uploadingPayment"
                @click="handleSubmitPreWriting(false)"
              >
                <span v-if="submittingAnswers" class="spinner" />
                <span>提交核对并继续生成（派生子版本）</span>
              </button>
            </div>
          </template>
        </div>
      </div>

      <!-- Deliverables Section -->
      <div v-if="run.status === 'succeeded'" class="stack-md">
        <!-- W1 Deep Walnut Delivery Hero for Semi-Finished 2-Doc Handoff -->
        <section v-if="isSemiFinished" class="delivery-hero" aria-labelledby="semi-finished-delivery-title">
          <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 8px">
            <span
              class="badge"
              :class="isHighRiskDegraded ? 'badge-danger' : isDegradedDelivery ? 'badge-warning' : 'badge-success'"
            >
              {{
                isHighRiskDegraded
                  ? '带 P0 高危警示保底出稿，可下载'
                  : isDegradedDelivery
                    ? '带提示保底出稿，可下载'
                    : '投标文件初稿已生成，可下载'
              }}
            </span>
            <span v-if="semiFinishedSummary?.published_via === 'zero_cost_republish'" class="badge badge-muted">
              历史草稿重发
            </span>
            <span v-else-if="semiFinishedSummary?.published_via === 'ai_draft_continue'" class="badge badge-brand">
              断点 AI 续写出稿
            </span>
            <span v-else-if="semiFinishedSummary?.published_via === 'ai_confirmation_revise'" class="badge badge-brand">
              AI 精准修订出稿
            </span>
            <span v-if="semiFinishedSummary?.confirmation_applied" class="badge badge-info">
              已应用确认清单 v{{ semiFinishedSummary.confirmation_applied.revision }}（{{
                (semiFinishedSummary.confirmation_applied.mode === 'ai_revise'
                  ? [
                      'AI 核图修订',
                      semiFinishedSummary.confirmation_applied.swapped_roles
                        ? `换岗 ${semiFinishedSummary.confirmation_applied.swapped_roles} 项`
                        : '',
                      semiFinishedSummary.confirmation_applied.affected_chapters?.length
                        ? `核修 ${semiFinishedSummary.confirmation_applied.affected_chapters.length} 章`
                        : '',
                    ]
                  : [
                      semiFinishedSummary.confirmation_applied.swapped_roles
                        ? `原地替换 ${semiFinishedSummary.confirmation_applied.swapped_roles} 岗`
                        : '',
                      semiFinishedSummary.confirmation_applied.group_swaps
                        ? `替换原件 ${semiFinishedSummary.confirmation_applied.group_swaps} 套`
                        : '',
                      semiFinishedSummary.confirmation_applied.mounted_groups
                        ? `补充挂载 ${semiFinishedSummary.confirmation_applied.mounted_groups} 套`
                        : '',
                      semiFinishedSummary.confirmation_applied.slot_fills
                        ? `回填 ${semiFinishedSummary.confirmation_applied.slot_fills} 处`
                        : '',
                    ]
                ).filter(Boolean).join(' · ') || '已同步核对'
              }}）
            </span>
            <span v-if="run.backend" class="mono" style="font-size: 12px; color: var(--hero-muted)">
              {{ run.backend === 'offline' ? '本地离线模式' : 'AI 正式生成' }}
            </span>
            <span v-if="isSuperadmin" class="mono" style="font-size: 12px; color: var(--hero-muted)">
              · 编号 {{ shortHash(run.run_id, 12) }}
            </span>
          </div>
          <h2 id="semi-finished-delivery-title" style="margin: 0; font-size: 19px; font-weight: 700; line-height: 1.35; color: var(--hero-ink)">
            {{
              isHighRiskDegraded
                ? '已保底生成可编辑初稿，存在未自动消解的官方原表/高危项，请先处理清单顶部 P0 警示'
                : isDegradedDelivery
                  ? '已保底生成可编辑初稿，部分格式或评审索引提示待人工复核（已置顶写入待办清单）'
                  : '已按招标文件原表与公司规范整理完成，请下载后对照待办清单补齐定稿'
            }}
          </h2>
          <div class="delivery-hero-meta">
            <span>用时 <strong class="mono" style="color: var(--hero-ink)">{{ formatSeconds(semiFinishedSummary?.elapsed_seconds ?? run.execution_seconds) }}</strong></span>
            <span>·</span>
            <span>发稿检查 <strong style="color: var(--hero-ink)">{{ (semiFinishedSummary && guardrailLabels[semiFinishedSummary.guardrail_status]) || '待人工核对' }}</strong></span>
            <template v-for="{ label, value, unit } in nativeTenderProgress" :key="label">
              <span>·</span>
              <span>{{ label }} <strong class="mono" style="color: var(--hero-ink)">{{ value }}</strong> {{ unit }}</span>
            </template>
          </div>

          <div
            v-if="isDegradedDelivery"
            class="banner"
            :class="isHighRiskDegraded ? 'banner-danger' : 'banner-warning'"
            style="margin-top: 12px"
            data-testid="degraded-guardrail-banner"
          >
            <Icon name="alert" :size="16" />
            <div style="min-width: 0; flex: 1">
              <div style="font-weight: 600">
                <template v-if="isHighRiskDegraded">
                  存在 {{ guardrailWarningCounts.soft_high_risk ?? 0 }} 项 P0 废标高危未消解项（如官方原表缺失/手写替代）
                  <template v-if="(guardrailWarningCounts.soft_warning ?? 0) > 0">
                    ，另含 {{ guardrailWarningCounts.soft_warning }} 项软性提示
                  </template>
                </template>
                <template v-else>
                  存在 {{ guardrailWarningCounts.soft_warning ?? guardrailWarningItems.length }} 项未自动消解的软性格式/索引提示
                </template>
              </div>
              <div style="font-size: 12px; margin-top: 2px">
                以上提示已置顶写入《待办与风险清单.docx》首章，供人工逐项核对；工具仅提供辅助检查，请对照招标文件与原表确认后再修改。
              </div>
              <ul v-if="guardrailWarningItems.length" style="margin: 6px 0 0 18px; padding: 0; font-size: 12px; line-height: 1.55">
                <li v-for="(item, idx) in guardrailWarningItems.slice(0, 6)" :key="idx">
                  <strong>[{{ item.tier === 'soft_high_risk' ? 'P0 高危' : '提示' }}]</strong>
                  {{ item.issue }}
                </li>
                <li v-if="guardrailWarningItems.length > 6" style="opacity: 0.8">
                  其余 {{ guardrailWarningItems.length - 6 }} 项请打开《待办与风险清单.docx》首章查看完整明细。
                </li>
              </ul>
            </div>
          </div>

          <div
            v-if="semiFinishedSummary?.bid_delivery?.status === 'wps_offline_degraded'"
            class="banner banner-warning"
            style="margin-top: 12px"
            data-testid="wps-degraded-delivery-banner"
          >
            <Icon name="alert" :size="16" />
            <div style="min-width: 0; flex: 1">
              <div style="font-weight: 600">WPS 刷域节点暂离线，已直接交付可编辑 Word 初稿</div>
              <div style="font-size: 12px; margin-top: 2px">
                正文、原表与自动目录域均已完整生成；交标前请在本地 WPS 中右键更新目录/页码，或点击右侧按钮送「交标工具」刷新目录。
              </div>
            </div>
            <RouterLink
              :to="{ path: '/tools', query: { fromProject: projectId, fromRun: runId } }"
              class="btn btn-secondary btn-sm"
              style="flex-shrink: 0"
            >
              送交标工具刷新目录
            </RouterLink>
          </div>

          <div class="delivery-downloads">
            <a
              v-for="file in deliverableFiles"
              :key="file.artifact_id"
              :href="file.download_url"
              :download="file.filename"
              class="dl-card"
              :class="{ primary: file.role === 'bid_docx' }"
              data-testid="download-artifact-link"
            >
              <div style="display: flex; align-items: center; gap: 14px; min-width: 0">
                <div class="dl-card-icon">
                  <Icon :name="file.role === 'bid_docx' ? 'file' : 'shield'" :size="20" />
                </div>
                <div style="min-width: 0">
                  <div class="dl-card-title">下载 {{ file.filename }}</div>
                  <div class="dl-card-sub">
                    {{
                      file.role === 'issues_docx'
                        ? '按紧急程度分类列出缺件、待填报价、人选与待澄清事项'
                        : '可编辑投标文件初稿、招标原表、标准宋体排版与自动目录'
                    }}
                  </div>
                  <div class="mono" style="font-size: 11px; opacity: 0.72; margin-top: 4px">
                    {{ formatBytes(file.size_bytes) }}<template v-if="isSuperadmin"> · SHA {{ shortHash(file.sha256, 12) }}</template>
                  </div>
                </div>
              </div>
              <Icon name="download" :size="18" style="flex-shrink: 0" />
            </a>
          </div>

          <div
            style="display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; margin-top: 12px; padding-top: 10px; border-top: 1px solid rgba(255, 255, 255, 0.14)"
          >
            <span style="font-size: 12px; color: var(--hero-muted)">
              免重复上传：直接带入本版《投标文件》与招标原件进入下一环节
            </span>
            <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
              <RouterLink
                :to="{ path: '/audit', query: { fromProject: projectId, fromRun: runId } }"
                class="btn btn-secondary btn-sm"
                data-testid="hero-handoff-audit"
              >
                <Icon name="shield" :size="14" />
                <span>送成品审标深度体检</span>
              </RouterLink>
              <RouterLink
                :to="{ path: '/tools', query: { fromProject: projectId, fromRun: runId } }"
                class="btn btn-secondary btn-sm"
                data-testid="hero-handoff-tools"
              >
                <Icon name="package" :size="14" />
                <span>送交标工具刷目录 / 瘦身</span>
              </RouterLink>
            </div>
          </div>
        </section>

        <!-- Legacy N0-N6 3-Doc Deliverables Card -->
        <div v-else class="card">
          <div class="card-header">
            <div>
              <h2 class="card-title">正式交付件下载（不可变版本）</h2>
              <div class="subtle" style="font-size: 12.5px; margin-top: 2px">
                所有 Word 均保留自动目录与可编辑原生表格；请经办人对照《待补清单》首页 L1 逐项核对后线下定稿。
              </div>
            </div>
            <span class="badge badge-success">已完成发布</span>
          </div>
          <div class="card-body stack-md">
            <div class="grid-3">
              <div v-for="file in deliverableFiles" :key="file.artifact_id" class="deliverable-card">
                <div style="display: flex; align-items: center; justify-content: space-between; gap: 8px">
                  <span class="badge badge-brand">
                    {{ ARTIFACT_ROLE_META[file.role]?.badge || '交付件' }}
                  </span>
                  <span class="mono subtle" style="font-size: 11.5px">{{ formatBytes(file.size_bytes) }}</span>
                </div>
                <div class="deliverable-title">{{ file.filename }}</div>
                <div class="deliverable-sub">
                  {{ ARTIFACT_ROLE_META[file.role]?.subtitle || '标书生成正式交付文件' }}
                </div>
                <div class="mono subtle" style="font-size: 11px; margin-top: auto; padding-top: 8px">
                  SHA-256: {{ shortHash(file.sha256, 16) }}
                </div>
                <a
                  :href="file.download_url"
                  :download="file.filename"
                  class="btn btn-primary"
                  style="margin-top: 10px; width: 100%"
                  data-testid="download-artifact-link"
                >
                  <Icon name="download" :size="15" />
                  <span>下载 {{ file.filename }}</span>
                </a>
              </div>
            </div>

            <div class="banner banner-info">
              <Icon name="shield" :size="16" />
              <span>
                说明：本系统仅基于冻结招标原件与公司档案生成初稿及待补清单，绝不代为判定资格满足或代替签署报价，请经办人线下核验后提交。
              </span>
            </div>
          </div>
        </div>

        <!-- Post-Run Segmented Workflow Switcher -->
        <nav v-if="isSemiFinished && project" class="workspace-nav" aria-label="交付后续工作区" data-testid="run-workspace-tabs">
          <div class="workspace-tabs" role="tablist">
            <button
              type="button"
              role="tab"
              class="workspace-tab"
              :class="{ active: activeWorkspaceTab === 'checklist' }"
              :aria-selected="activeWorkspaceTab === 'checklist'"
              data-testid="run-tab-checklist"
              @click="selectWorkspaceTab('checklist')"
            >
              <span class="workspace-tab-step">01</span>
              <span>待办核对</span>
              <span class="workspace-tab-pill" :class="`tone-${checklistTabBadge.tone}`">
                {{ checklistTabBadge.text }}
              </span>
            </button>

            <button
              type="button"
              role="tab"
              class="workspace-tab"
              :class="{ active: activeWorkspaceTab === 'confirm' }"
              :aria-selected="activeWorkspaceTab === 'confirm'"
              data-testid="run-tab-confirm"
              @click="selectWorkspaceTab('confirm')"
            >
              <span class="workspace-tab-step">02</span>
              <span>人选与业绩微调</span>
              <span class="workspace-tab-pill" :class="`tone-${confirmTabBadge.tone}`">
                {{ confirmTabBadge.text }}
              </span>
            </button>
          </div>
        </nav>

        <!-- Tab 02: Post-Run Confirmation & Revise -->
        <div v-if="isSemiFinished && project" v-show="activeWorkspaceTab === 'confirm'" role="tabpanel">
          <ProjectConfirmationPanel
            :project-id="projectId"
            :project-name="project.name"
            mode="post_run"
            :can-edit="isOwner"
            :can-apply-republish="Boolean(isOwner && run.semi_finished_republish_available)"
            :supports-ai-revise="run.backend === 'deepseek'"
            :republishing="republishing"
            :default-expanded="true"
            :embedded="true"
            @saved="(s) => { latestConfirmationRev = s.revision; }"
            @summary-change="(s) => { confirmationSummary = s; latestConfirmationRev = s.revision; }"
            @apply-republish="(m) => handleRepublish(true, m)"
          />
        </div>

        <!-- Tab 01: Semi-Finished P0-P3 Operational Handoff & Local Sign-Off Workspace -->
        <section
          v-if="isSemiFinished"
          v-show="activeWorkspaceTab === 'checklist'"
          class="card"
          role="tabpanel"
          aria-labelledby="semi-finished-priority-title"
        >
          <div class="card-header">
            <div>
              <h2 id="semi-finished-priority-title" class="card-title">经办待办清单（下载后对照逐项核对）</h2>
              <div class="subtle" style="font-size: 12px; margin-top: 2px">
                点击任意 P0～P3 卡片或下方分组即可展开明细并逐条打勾；勾选记录自动保存在本机浏览器
              </div>
            </div>
            <div class="handoff-progress">
              <span class="mono" style="font-size: 12px; font-weight: 600; color: var(--ink-primary)">
                <template v-if="hasPriorityDetails && totalDetailItems > 0">
                  已完成 {{ doneDetailItems }} / {{ totalDetailItems }} 项
                </template>
                <template v-else>
                  已完成 {{ handoffDoneCount }} / 4 类
                </template>
              </span>
              <div class="handoff-track">
                <div class="handoff-fill" :style="{ width: `${handoffProgressPercent}%` }" />
              </div>
            </div>
          </div>
          <div class="card-body stack-md">
            <div v-if="semiFinishedSummary?.priority_counts" class="grid-4">
              <button
                v-for="priority in priorityItems"
                :key="priority.key"
                type="button"
                class="kpi-tile kpi-tile-btn"
                :class="{ expanded: hasPriorityDetails && isPriorityOpen(priority.key) }"
                :disabled="!hasPriorityDetails"
                @click="hasPriorityDetails && togglePriorityExpand(priority.key)"
              >
                <div class="kpi-label">
                  <span>{{ priority.key }} · {{ priority.label }}</span>
                  <span class="badge" :class="priority.badgeClass">{{ priority.key }}</span>
                </div>
                <div class="kpi-value mono" :style="{ color: priority.colorVar }">
                  {{ semiFinishedSummary.priority_counts[priority.key] }}
                </div>
                <div class="kpi-sub">{{ priority.actionHint }}</div>
                <div v-if="hasPriorityDetails" class="kpi-expand-hint">
                  <span>{{ isPriorityOpen(priority.key) ? '点击收起明细 ▴' : '点击展开明细 ▾' }}</span>
                  <span v-if="(priorityDetails?.sections[priority.key]?.items.length ?? 0) > 0" class="mono">
                    {{ priorityDoneCount(priority.key) }}/{{ priorityDetails?.sections[priority.key]?.items.length }}
                  </span>
                </div>
              </button>
            </div>

            <div v-if="hasPriorityDetails && priorityDetails?.intro?.length" class="priority-intro">
              <div v-for="(line, idx) in priorityDetails.intro" :key="idx" class="priority-intro-line">
                {{ line }}
              </div>
            </div>

            <div v-if="hasPriorityDetails" class="priority-toolbar">
              <input
                v-model="prioritySearch"
                type="search"
                class="input priority-search"
                placeholder="搜索 P0～P3 事项、原件页码、材料或动作…"
              />
              <Checkbox v-model:checked="priorityOnlyPending">仅看未完成</Checkbox>
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                data-testid="toggle-all-priorities"
                @click="setAllPrioritiesExpanded(!allPrioritiesExpanded)"
              >
                {{ allPrioritiesExpanded ? '收起全部明细' : '展开全部明细' }}
              </button>
            </div>

            <div v-if="hasPriorityDetails" class="handoff-list">
              <div
                v-for="priority in priorityItems"
                :key="priority.key"
                class="priority-accordion"
                :data-testid="`priority-section-${priority.key}`"
              >
                <div class="priority-accordion-head" @click="togglePriorityExpand(priority.key)">
                  <div class="priority-accordion-left">
                    <span class="badge" :class="priority.badgeClass">{{ priority.key }} {{ priority.label }}</span>
                    <span class="handoff-text">
                      {{ priorityDetails?.sections[priority.key]?.title || priority.actionHint }}
                    </span>
                  </div>
                  <div class="priority-accordion-right">
                    <span
                      v-if="(priorityDetails?.sections[priority.key]?.items.length ?? 0) > 0"
                      class="mono subtle"
                      style="font-size: 12px"
                    >
                      已完成 {{ priorityDoneCount(priority.key) }} / {{ priorityDetails?.sections[priority.key]?.items.length }} 项
                    </span>
                    <span v-else class="mono subtle" style="font-size: 12px">0 项</span>
                    <button
                      v-if="isPriorityOpen(priority.key) && (priorityDetails?.sections[priority.key]?.items.length ?? 0) > 0"
                      type="button"
                      class="btn btn-ghost btn-sm"
                      @click.stop="toggleAllInPriority(priority.key)"
                    >
                      {{ priorityDoneCount(priority.key) === priorityDetails?.sections[priority.key]?.items.length ? '取消本组全选' : '全部标为已完成' }}
                    </button>
                    <button
                      type="button"
                      class="btn btn-ghost btn-sm"
                      :aria-expanded="isPriorityOpen(priority.key)"
                      @click.stop="togglePriorityExpand(priority.key)"
                    >
                      {{ isPriorityOpen(priority.key) ? '收起 ▴' : '展开明细 ▾' }}
                    </button>
                  </div>
                </div>

                <div v-if="isPriorityOpen(priority.key)" class="priority-accordion-body">
                  <div
                    v-if="priorityDetails?.sections[priority.key]?.notes?.length"
                    class="priority-notes"
                  >
                    <div
                      v-for="(note, nIdx) in priorityDetails.sections[priority.key].notes"
                      :key="nIdx"
                      class="priority-note-line"
                    >
                      {{ note }}
                    </div>
                  </div>

                  <div
                    v-if="!prioritySectionItems(priority.key).length"
                    class="subtle"
                    style="padding: 12px 16px; font-size: 12.5px"
                  >
                    {{ prioritySearch.trim() || priorityOnlyPending ? '当前筛选条件下暂无匹配事项。' : '本级别暂无条目。' }}
                  </div>

                  <div v-else class="priority-items-list">
                    <template v-for="(item, iIdx) in prioritySectionItems(priority.key)" :key="item.id">
                      <div
                        v-if="item.subgroup && (iIdx === 0 || prioritySectionItems(priority.key)[iIdx - 1].subgroup !== item.subgroup)"
                        class="priority-subgroup"
                      >
                        {{ item.subgroup }}
                      </div>
                      <div
                        class="priority-item-row"
                        :class="{ checked: handoffItemChecks[item.id] }"
                        @click="togglePriorityItem(item.id)"
                      >
                        <Checkbox
                          :checked="Boolean(handoffItemChecks[item.id])"
                          @click.stop
                          @change="() => togglePriorityItem(item.id)"
                        />
                        <div class="priority-item-content">
                          <div class="priority-item-head">
                            <span class="badge badge-muted mono" style="font-size: 11px">{{ item.code }}</span>
                            <span class="priority-item-title">{{ item.title }}</span>
                          </div>
                          <div v-if="item.fields.length" class="priority-item-fields">
                            <div v-for="(field, fIdx) in item.fields" :key="fIdx" class="priority-field">
                              <span class="priority-field-label">{{ field.label }}</span>
                              <span class="priority-field-val">{{ field.value }}</span>
                            </div>
                          </div>
                        </div>
                      </div>
                    </template>
                  </div>
                </div>
              </div>
            </div>

            <div v-else class="handoff-list">
              <div
                v-for="priority in priorityItems"
                :key="priority.key"
                class="handoff-row"
                :class="{ checked: handoffChecks[priority.key] }"
                @click="toggleHandoffCheck(priority.key)"
              >
                <Checkbox
                  :checked="handoffChecks[priority.key]"
                  @click.stop
                  @change="() => toggleHandoffCheck(priority.key)"
                />
                <span class="badge" :class="priority.badgeClass">{{ priority.key }} {{ priority.label }}</span>
                <span class="handoff-text">{{ priority.actionHint }}</span>
                <span v-if="semiFinishedSummary?.priority_counts" class="mono subtle" style="margin-left: auto; font-size: 12px">
                  {{ semiFinishedSummary.priority_counts[priority.key] }} 项
                </span>
              </div>
            </div>
            <div v-if="project" class="workspace-handoff-nudge">
              <div>
                <strong>线下 Word 改完定稿后？</strong>
                <span v-if="run.status === 'succeeded' && hasBidDocxDeliverable" style="margin-left: 6px">
                  可将本版标书与招标文件一键带入「成品标书审核」，或送交「交标工具」刷目录与瘦身
                </span>
                <span v-else style="margin-left: 6px">前往「成品审标」做多模态体检与业绩核验，或在「交标工具」用 WPS 一键刷目录导出 PDF</span>
              </div>
              <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
                <button
                  type="button"
                  class="btn btn-ghost btn-sm"
                  @click="selectWorkspaceTab('confirm')"
                >
                  微调人选与业绩
                </button>
                <template v-if="run.status === 'succeeded' && hasBidDocxDeliverable">
                  <RouterLink
                    :to="{ path: '/tools', query: { fromProject: projectId, fromRun: runId } }"
                    class="btn btn-ghost btn-sm"
                    data-testid="handoff-delivery-tools-link"
                  >
                    送交标工具（刷目录 / 瘦身）
                  </RouterLink>
                  <RouterLink
                    :to="{ path: '/audit', query: { fromProject: projectId, fromRun: runId } }"
                    class="btn btn-secondary btn-sm"
                    data-testid="handoff-audit-link"
                    title="一键带入本版标书与招标文件"
                  >
                    <Icon name="shield" :size="14" />
                    <span>前往成品标书审核 →</span>
                  </RouterLink>
                </template>
                <template v-else>
                  <RouterLink to="/tools" class="btn btn-ghost btn-sm">
                    WPS 更新目录导 PDF & 体积瘦身
                  </RouterLink>
                  <RouterLink to="/audit" class="btn btn-secondary btn-sm">
                    <Icon name="shield" :size="14" />
                    <span>前往成品标书审核 →</span>
                  </RouterLink>
                </template>
              </div>
            </div>
          </div>
        </section>

        <!-- L1 Operator Summary Preview -->
        <div v-if="!isSemiFinished && run.l1_summary" v-show="activeWorkspaceTab === 'checklist'" class="card" role="tabpanel">
          <div class="card-header">
            <div>
              <h2 class="card-title">L1 经办人必办总览预览</h2>
              <div class="subtle" style="font-size: 12.5px; margin-top: 2px">
                与《待补清单.docx》首页完全同步，可直接用于团队内部按角色分工补材料。
              </div>
            </div>
            <div style="display: flex; gap: 8px; align-items: center; flex-wrap: wrap">
              <input
                v-model="l1Search"
                type="search"
                class="input"
                style="width: 220px"
                placeholder="搜索 G/F 编号、关键词…"
              />
            </div>
          </div>

          <div class="card-body stack-md">
            <div class="grid-4">
              <div class="kpi-tile">
                <div class="kpi-label">高危防漏核查项 (G)</div>
                <div
                  class="kpi-value mono"
                  :style="{ color: run.l1_summary.high_risk_count > 0 ? 'var(--danger)' : 'var(--success)' }"
                >
                  {{ run.l1_summary.high_risk_count }}
                </div>
                <div class="kpi-sub">废标/限价/评分/签章重点复核</div>
              </div>
              <div class="kpi-tile">
                <div class="kpi-label">正文待补编号 (M)</div>
                <div class="kpi-value mono">{{ run.l1_summary.issue_ids.length }}</div>
                <div class="kpi-sub">与《投标文件》正文双向一致</div>
              </div>
              <div class="kpi-tile">
                <div class="kpi-label">高危审计覆盖</div>
                <div style="font-size: 15px; font-weight: 600; margin-top: 8px">
                  {{
                    run.l1_summary.audit_scope_status === 'selected_scope_audited'
                      ? '选定高危区已审计'
                      : run.l1_summary.audit_scope_status
                  }}
                </div>
                <div class="kpi-sub">模式：{{ run.generation_mode || 'automatic' }}</div>
              </div>
              <div class="kpi-tile">
                <div class="kpi-label">总生成耗时</div>
                <div class="kpi-value mono">{{ formatDurationMs(run.duration_ms) }}</div>
                <div class="kpi-sub">已完成全部 N0～N6</div>
              </div>
            </div>

            <div class="chip-row">
              <button
                type="button"
                class="chip"
                :class="{ active: activeL1Section === 'all' }"
                @click="activeL1Section = 'all'"
              >
                全部板块（{{ run.l1_summary.sections.reduce((acc, s) => acc + s.items.length, 0) }}）
              </button>
              <button
                v-for="sec in run.l1_summary.sections"
                :key="sec.key"
                type="button"
                class="chip"
                :class="{ active: activeL1Section === sec.key }"
                @click="activeL1Section = sec.key"
              >
                {{ sec.title }}（{{ sec.items.length }}）
              </button>
            </div>

            <div v-for="sec in filteredL1Sections" :key="sec.key" class="l1-group">
              <div class="l1-group-head">
                <strong>{{ sec.title }}</strong>
                <span class="badge badge-muted">{{ sec.items.length }} 项</span>
              </div>
              <div v-if="!sec.items.length" class="subtle" style="padding: 12px 14px; font-size: 12.5px">
                本板块暂无待办项。
              </div>
              <div v-else class="l1-item-list">
                <div v-for="(item, idx) in sec.items" :key="idx" class="l1-item">
                  <div class="l1-item-top">
                    <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                      <span
                        v-if="item.display_id"
                        class="badge mono"
                        :class="item.display_id.startsWith('G-') ? 'badge-danger' : 'badge-warning'"
                      >
                        {{ item.display_id }}
                      </span>
                      <span
                        v-for="did in (item.display_ids || []).slice(0, 6)"
                        :key="did"
                        class="badge badge-muted mono"
                      >
                        {{ did }}
                      </span>
                      <span v-if="item.risk_type" class="badge badge-brand">
                        {{ RISK_TYPE_LABELS[item.risk_type] || item.risk_type }}
                      </span>
                      <span style="font-weight: 600">{{ item.title || '待核事项' }}</span>
                    </div>
                    <span v-if="item.contact" class="badge badge-info">分工：{{ item.contact }}</span>
                  </div>

                  <div v-if="item.action" class="l1-action">
                    <strong>办理动作：</strong>{{ item.action }}
                  </div>
                  <ul v-if="item.next_steps?.length" class="l1-steps">
                    <li v-for="(step, sIdx) in item.next_steps" :key="sIdx">{{ step }}</li>
                  </ul>

                  <div class="l1-meta">
                    <span v-if="item.destinations?.length">
                      标书落点：{{ item.destinations.join('、') }}
                    </span>
                    <span v-else-if="item.section_titles?.length">
                      关联章节：{{ item.section_titles.join('、') }}
                    </span>
                    <span v-if="item.locations?.length" class="mono">
                      原文定位：{{ item.locations.slice(0, 3).join('；') }}
                    </span>
                  </div>
                </div>
              </div>
            </div>

            <div v-if="run.l1_summary.issue_ids.length" class="card" style="background: var(--bg-subtle)">
              <div class="card-body">
                <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px">
                  <strong style="font-size: 13px">正文双向待补编号索引（共 {{ run.l1_summary.issue_ids.length }} 个）</strong>
                  <button
                    v-if="run.l1_summary.issue_ids.length > 24"
                    type="button"
                    class="btn btn-ghost btn-sm"
                    @click="showAllIssueIds = !showAllIssueIds"
                  >
                    {{ showAllIssueIds ? '收起' : '展开全部' }}
                  </button>
                </div>
                <div class="chip-row">
                  <span
                    v-for="mid in (showAllIssueIds ? run.l1_summary.issue_ids : run.l1_summary.issue_ids.slice(0, 24))"
                    :key="mid"
                    class="badge badge-muted mono"
                  >
                    {{ mid }}
                  </span>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </template>

    <!-- Rerun from node modal -->
    <div v-if="showRerunModal" class="modal-backdrop" @click.self="showRerunModal = false">
      <div class="modal-panel">
        <div class="modal-header">
          <h3 class="card-title">从指定节点派生新版本重跑</h3>
          <button type="button" class="btn btn-ghost btn-sm" @click="showRerunModal = false">
            <Icon name="x" :size="16" />
          </button>
        </div>
        <div class="modal-body stack-md">
          <div class="banner banner-info">
            <Icon name="shield" :size="16" />
            <span>将创建一个全新不可变子版本，自动复用所选节点之前的所有已成功检查点；当前父版本和历史 Word 字节保持不变。</span>
          </div>
          <div class="field">
            <label class="field-label">选择重跑起始节点</label>
            <Select v-model:value="rerunNode" style="width: 100%">
              <SelectOption v-for="k in (['N0', 'N1', 'N2', 'N3', 'N4', 'N5', 'N6'] as NodeKey[])" :key="k" :value="k">
                {{ NODE_META[k].label }}
              </SelectOption>
            </Select>
          </div>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn btn-secondary" @click="showRerunModal = false">取消</button>
          <button type="button" class="btn btn-primary" :disabled="rerunning" @click="handleRerun">
            <span v-if="rerunning" class="spinner" />
            <span>创建子版本并入队</span>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.semi-stepper {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 10px;
}

.semi-step {
  padding: 12px 14px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-hairline);
  background: var(--bg-subtle);
}

.semi-step.done {
  border-color: var(--success-border);
  background: var(--success-soft);
}

.semi-step.active {
  border-color: var(--brand-border);
  background: var(--brand-soft);
}

.semi-step.stopped {
  border-color: var(--warning-border);
  background: var(--warning-soft);
}

.semi-step-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.semi-step-num {
  font-size: 11px;
  font-weight: 700;
  color: var(--ink-muted);
}

.semi-step-tag {
  font-size: 10.5px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 99px;
}

.semi-step-tag.done {
  background: var(--bg-surface);
  color: var(--success);
}

.semi-step-tag.active {
  background: var(--brand);
  color: #fff;
}

.semi-step-tag.stopped {
  background: var(--bg-surface);
  color: var(--warning);
}

.semi-step.done .semi-step-num {
  color: var(--success);
}

.semi-step.active .semi-step-num {
  color: var(--brand-ink);
}

.semi-step-name {
  font-size: 13px;
  font-weight: 700;
  color: var(--ink-primary);
  margin-top: 4px;
}

.semi-step-hint {
  font-size: 11.5px;
  color: var(--ink-secondary);
  margin-top: 4px;
}

.live-progress-box {
  padding: 14px 16px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-hairline);
  background: var(--bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.live-progress-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.live-progress-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--ink-primary);
}

.live-dot {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: var(--brand);
  flex-shrink: 0;
  animation: livePulse 1.4s ease-in-out infinite;
}

@keyframes livePulse {
  0%, 100% { opacity: 1; transform: scale(1); }
  50% { opacity: 0.4; transform: scale(0.82); }
}

.live-bar-track {
  width: 100%;
  height: 8px;
  border-radius: 99px;
  background: var(--bg-hover);
  overflow: hidden;
}

.live-bar-fill {
  height: 100%;
  border-radius: 99px;
  background: var(--brand);
  transition: width 0.35s ease;
}

.live-bar-fill.stopped {
  background: var(--warning);
}

.live-pill-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.live-pill {
  font-size: 12px;
  color: var(--ink-secondary);
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  border-radius: 99px;
  padding: 2px 10px;
}

.live-pill strong {
  color: var(--ink-primary);
}

.live-feed {
  border-top: 1px solid var(--border-hairline);
  padding-top: 10px;
}

.live-feed-label {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--ink-muted);
  margin-bottom: 6px;
}

.live-feed-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.live-feed-item {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 12.5px;
  color: var(--ink-primary);
}

.live-feed-time {
  font-size: 11.5px;
  color: var(--ink-muted);
  flex-shrink: 0;
}

.live-feed-text {
  line-height: 1.45;
}

@media (max-width: 900px) {
  .semi-stepper {
    grid-template-columns: 1fr;
  }
}

.handoff-progress {
  display: flex;
  align-items: center;
  gap: 10px;
}

.handoff-track {
  width: 120px;
  height: 7px;
  background: var(--bg-hover);
  border-radius: 99px;
  overflow: hidden;
}

.handoff-fill {
  height: 100%;
  background: var(--success);
  border-radius: 99px;
  transition: width 0.2s ease;
}

.handoff-list {
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-md);
  overflow: hidden;
}

.handoff-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 12px 16px;
  border-bottom: 1px solid var(--border-hairline);
  background: var(--bg-surface);
  cursor: pointer;
  flex-wrap: wrap;
  transition: background 0.12s ease, opacity 0.12s ease;
}

.handoff-row:last-child {
  border-bottom: none;
}

.handoff-row:hover {
  background: var(--bg-subtle);
}

.handoff-row.checked {
  opacity: 0.56;
  background: var(--bg-subtle);
}

.handoff-row.checked .handoff-text {
  text-decoration: line-through;
}

.handoff-row input[type='checkbox'] {
  width: 17px;
  height: 17px;
  accent-color: var(--success);
  cursor: pointer;
}

.handoff-text {
  font-size: 13px;
  color: var(--ink-primary);
  font-weight: 500;
}

.kpi-tile-btn {
  text-align: left;
  width: 100%;
  font: inherit;
  cursor: pointer;
  display: flex;
  flex-direction: column;
  transition: border-color 0.14s ease, background 0.14s ease, box-shadow 0.14s ease;
}

.kpi-tile-btn:not(:disabled):hover {
  border-color: var(--brand-border);
  box-shadow: var(--shadow-sm);
}

.kpi-tile-btn.expanded {
  border-color: var(--brand);
  background: var(--brand-soft);
}

.kpi-tile-btn:disabled {
  cursor: default;
}

.kpi-expand-hint {
  margin-top: auto;
  padding-top: 8px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--brand-ink);
}

.priority-intro {
  padding: 10px 14px;
  border-radius: var(--radius-sm);
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.priority-intro-line {
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--ink-secondary);
}

.priority-toolbar {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}

.priority-search {
  flex: 1;
  min-width: 220px;
}

.priority-accordion {
  border-bottom: 1px solid var(--border-hairline);
  background: var(--bg-surface);
}

.priority-accordion:last-child {
  border-bottom: none;
}

.priority-accordion-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 16px;
  cursor: pointer;
  flex-wrap: wrap;
  transition: background 0.12s ease;
}

.priority-accordion-head:hover {
  background: var(--bg-subtle);
}

.priority-accordion-left {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  flex-wrap: wrap;
}

.priority-accordion-right {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-left: auto;
}

.priority-accordion-body {
  border-top: 1px solid var(--border-hairline);
  background: var(--bg-subtle);
}

.priority-notes {
  padding: 10px 16px;
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border-hairline);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.priority-note-line {
  font-size: 12px;
  line-height: 1.55;
  color: var(--ink-secondary);
}

.priority-items-list {
  display: flex;
  flex-direction: column;
}

.priority-subgroup {
  padding: 8px 16px;
  font-size: 12.5px;
  font-weight: 700;
  color: var(--ink-primary);
  background: var(--bg-hover);
  border-bottom: 1px solid var(--border-hairline);
}

.priority-item-row {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 12px 16px;
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border-hairline);
  cursor: pointer;
  transition: background 0.12s ease, opacity 0.12s ease;
}

.priority-item-row:last-child {
  border-bottom: none;
}

.priority-item-row:hover {
  background: var(--bg-subtle);
}

.priority-item-row.checked {
  opacity: 0.56;
  background: var(--bg-subtle);
}

.priority-item-row.checked .priority-item-title {
  text-decoration: line-through;
}

.priority-item-row input[type='checkbox'] {
  width: 17px;
  height: 17px;
  margin-top: 2px;
  flex-shrink: 0;
  accent-color: var(--success);
  cursor: pointer;
}

.priority-item-content {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.priority-item-head {
  display: flex;
  align-items: baseline;
  gap: 8px;
  flex-wrap: wrap;
}

.priority-item-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--ink-primary);
  line-height: 1.45;
  white-space: pre-line;
}

.priority-item-fields {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 8px 16px;
  padding: 8px 12px;
  border-radius: var(--radius-sm);
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
}

.priority-field {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.priority-field-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--ink-muted);
}

.priority-field-val {
  font-size: 12.5px;
  line-height: 1.5;
  color: var(--ink-primary);
  white-space: pre-line;
  overflow-wrap: anywhere;
}

.prewrite-card {
  border-color: var(--warning-border);
  background: linear-gradient(180deg, var(--warning-soft) 0%, var(--bg-surface) 40%);
}

.question-box {
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-sm);
  padding: 13px 15px;
  background: var(--bg-surface);
}

.question-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 6px;
}

.radio-pill {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 8px 14px;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-sm);
  cursor: pointer;
  background: var(--bg-surface);
}

.radio-pill.active {
  border-color: var(--brand);
  background: var(--brand-soft);
  color: var(--brand);
  font-weight: 600;
}

.deliverable-card {
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-md);
  padding: 16px;
  background: var(--bg-subtle);
  display: flex;
  flex-direction: column;
}

.deliverable-title {
  font-size: 16px;
  font-weight: 700;
  color: var(--ink-primary);
  margin-top: 10px;
}

.deliverable-sub {
  font-size: 12.5px;
  color: var(--ink-secondary);
  margin-top: 5px;
  line-height: 1.5;
}

.l1-group {
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-sm);
  overflow: hidden;
}

.l1-group-head {
  padding: 10px 14px;
  background: var(--bg-subtle);
  border-bottom: 1px solid var(--border-hairline);
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.l1-item-list {
  display: flex;
  flex-direction: column;
}

.l1-item {
  padding: 12px 14px;
  border-bottom: 1px solid var(--border-hairline);
}

.l1-item:last-child {
  border-bottom: none;
}

.l1-item-top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.l1-action {
  font-size: 13px;
  margin-top: 6px;
  color: var(--ink-primary);
}

.l1-steps {
  margin: 6px 0 0 18px;
  padding: 0;
  font-size: 12.5px;
  color: var(--ink-secondary);
}

.l1-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 14px;
  font-size: 11.5px;
  color: var(--ink-muted);
  margin-top: 7px;
}
</style>
