<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue';
import { api, ApiError } from '@/api/client';
import type {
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
const activeTab = ref<'all' | 'blocker' | 'warning' | 'diff'>('all');
const selectedCheckId = ref<string>('');
const showAiPreview = ref(false);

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
  { check_id: 'wps_and_layout', label: 'WPS 真实刷目录页码、空白页与图片清晰度', desc: 'WPS 自动刷目录及全本页码并导出交付 PDF，检出域错、意外空白页与模糊低清图' },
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

const report = computed(() => activeDetail.value?.report ?? null);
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

const verdictMeta = computed(() => {
  const detail = activeDetail.value;
  if (!detail) return null;
  if (detail.overall_status === 'fail') {
    return {
      tone: 'danger',
      title: `发现 ${detail.blocker_count} 项废标红线，建议修正后重新上传复检`,
      sub: '红线阻断项涉及未清待办、大小写/三处报价矛盾、超最高限价、离职人员/过期证照或书签域错误，强烈建议处理至 0 红灯后再交标。',
    };
  }
  if (detail.overall_status === 'warning') {
    return {
      tone: 'warning',
      title: `无废标红线阻断，另有 ${detail.warning_count} 项人工核对提醒`,
      sub: '核心红线已全部通过；请按下方提醒逐项确认日期空槽、在建人员或截图清晰度即可放心交标。',
    };
  }
  return {
    tone: 'success',
    title: '全部确定性红线体检通过，可直接下载交标成品',
    sub: '0 项待办残留、0 项报价/限价冲突、0 项证照/离职异常、0 项域错。',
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

function fileUrl(kind: 'source_docx' | 'refreshed_docx' | 'refreshed_pdf'): string {
  if (!activeDetail.value) return '#';
  return api.finalBidAuditFileUrl(props.projectId, activeDetail.value.audit_id, kind);
}

async function loadAudits(selectId?: string) {
  if (!props.projectId) return;
  loadingList.value = true;
  try {
    const res = await api.listFinalBidAudits(props.projectId);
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
    if (err instanceof ApiError && err.status !== 404) {
      toast.error(err.message);
    }
  } finally {
    loadingList.value = false;
  }
}

async function selectAudit(auditId: string) {
  selectedAuditId.value = auditId;
  loadingDetail.value = true;
  try {
    activeDetail.value = await api.getFinalBidAudit(props.projectId, auditId);
    selectedCheckId.value = '';
    activeTab.value = activeDetail.value.blocker_count > 0 ? 'blocker' : 'all';
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '加载体检报告失败');
  } finally {
    loadingDetail.value = false;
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
  if (!file.name.toLowerCase().endsWith('.docx')) {
    toast.error('仅支持上传 .docx 格式的 Word 终稿文件');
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
      runWps: runWps.value,
      notes: notes.value,
    });
    pendingFile.value = null;
    notes.value = '';
    activeDetail.value = created;
    selectedAuditId.value = created.audit_id;
    selectedCheckId.value = '';
    activeTab.value = created.blocker_count > 0 ? 'blocker' : 'all';
    const listRes = await api.listFinalBidAudits(props.projectId);
    audits.value = listRes.items || [];
    emit('summaryChange', { count: audits.value.length, latest: audits.value[0] ?? null });
    if (created.overall_status === 'pass') {
      toast.success(`第 v${created.version_no} 版终稿体检全部通过！`);
    } else if (created.overall_status === 'warning') {
      toast.success(`第 v${created.version_no} 版体检完成：0 红线，${created.warning_count} 项提醒`);
    } else {
      toast.error(`第 v${created.version_no} 版体检发现 ${created.blocker_count} 项红线阻断`);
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
          <span class="badge badge-info">零 AI 费用 · 8 项红线核验 + WPS 刷目录</span>
        </div>
        <div class="subtle fba-subtitle">
          线下 Word 定稿后回传，自动查待办残留、报价/限价与证照有效期，并用 WPS 刷全本目录页码导出交标 PDF。
        </div>
      </div>
      <div class="fba-header-right">
        <button
          type="button"
          class="fba-ai-preview-btn"
          :class="{ active: showAiPreview }"
          @click="showAiPreview = !showAiPreview"
        >
          <Icon name="message" :size="14" />
          <span>AI 语义深度复核</span>
          <span class="fba-soon-tag">即将上线</span>
        </button>
        <div v-if="audits.length" class="fba-version-strip">
          <button
            v-for="item in audits.slice(0, 6)"
            :key="item.audit_id"
            type="button"
            class="fba-ver-pill"
            :class="{ active: item.audit_id === selectedAuditId, [`tone-${item.overall_status}`]: true }"
            @click="selectAudit(item.audit_id)"
          >
            <span class="fba-ver-dot" />
            <span>v{{ item.version_no }}</span>
            <span class="fba-ver-count">{{ item.blocker_count > 0 ? `${item.blocker_count}红` : item.warning_count > 0 ? `${item.warning_count}醒` : '通过' }}</span>
          </button>
        </div>
      </div>
    </div>

    <div class="card-body fba-body">
      <!-- Upcoming AI Semantic Deep-Review Preview Drawer -->
      <div v-if="showAiPreview" class="fba-ai-drawer">
        <div class="fba-ai-drawer-head">
          <div class="fba-ai-drawer-title">
            <Icon name="message" :size="15" style="color: var(--brand)" />
            <strong>AI 语义深度复核（按需单次调用 · 即将上线）</strong>
            <span class="badge badge-info">独立于 8 项确定性红线 · 预计单次约 ¥0.03～0.08</span>
          </div>
          <button type="button" class="btn btn-ghost btn-sm" @click="showAiPreview = false">
            收起 ✕
          </button>
        </div>
        <div class="fba-ai-drawer-sub">
          用于捕捉纯规则查不出来的语义漏洞：仅在经办改完终稿、确定性红线清零后手动点击触发，不随每次上传自动扣费；结果单列为「AI 复核建议」供人工拍板，不替代确定性红线。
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
          accept=".docx,application/vnd.openxmlformats-officedocument.wordprocessingml.document"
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
                  改完后可再次拖入或上传新定稿复检（将归档为 v{{ (audits[0]?.version_no ?? audits.length) + 1 }}）
                </template>
                <template v-else>
                  拖入或点击选择改完的终稿 Word（.docx）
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
              选择终稿 .docx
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
              <span>{{ uploading ? '体检与 WPS 刷域中（约 10~25 秒）…' : '立即开始交标前体检' }}</span>
            </button>
          </div>
        </div>

        <div v-if="showAdvanced || pendingFile" class="fba-options-row">
          <label class="fba-checkbox">
            <input v-model="runWps" type="checkbox" :disabled="uploading" />
            <span>同步调用 WPS 刷新目录与全本页码，并生成交付级 PDF</span>
          </label>
          <template v-if="showAdvanced">
            <label class="fba-inline-field">
              <span>最高限价（万元）</span>
              <input v-model="ceilingWan" type="text" placeholder="留空自动从招标识别" :disabled="uploading" />
            </label>
            <label class="fba-inline-field">
              <span>开标截止日</span>
              <input v-model="bidDeadline" type="date" :disabled="uploading" />
            </label>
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
              <Icon :name="activeDetail.overall_status === 'pass' ? 'check' : 'alert'" :size="18" />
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
              <span>已刷目录终稿 Word</span>
            </a>
            <a
              v-if="activeDetail.has_refreshed_pdf"
              :href="fileUrl('refreshed_pdf')"
              class="btn btn-secondary btn-sm"
            >
              <Icon name="file" :size="14" />
              <span>交付级 PDF{{ activeDetail.page_count ? `（${activeDetail.page_count}页）` : '' }}</span>
            </a>
            <a :href="fileUrl('source_docx')" class="btn btn-ghost btn-sm">
              <span>原上传稿</span>
            </a>
          </div>
        </div>

        <!-- 4 Compact Metric Tiles -->
        <div class="fba-metrics">
          <div class="fba-metric">
            <div class="fba-metric-label">红线体检结论</div>
            <div class="fba-metric-value">
              <span :style="{ color: activeDetail.blocker_count > 0 ? 'var(--danger)' : 'var(--success)' }">
                {{ activeDetail.blocker_count }} 阻断
              </span>
              <span class="subtle" style="font-size: 13px; font-weight: 500">
                / {{ activeDetail.warning_count }} 提醒
              </span>
            </div>
            <div class="fba-metric-sub">
              {{ report.counts.checks_passed }} / {{ report.counts.checks_total }} 大项零异常通过
            </div>
          </div>

          <div class="fba-metric">
            <div class="fba-metric-label">报价与最高限价</div>
            <div class="fba-metric-value">
              {{ report.pricing.canonical_total_wan != null ? formatWan(report.pricing.canonical_total_wan) : '未检出明确总价' }}
            </div>
            <div class="fba-metric-sub">
              <template v-if="report.pricing.ceiling_wan != null">
                限价 {{ formatWan(report.pricing.ceiling_wan) }} ·
                <span :style="{ color: report.pricing.within_ceiling === false ? 'var(--danger)' : 'var(--success)' }">
                  {{ report.pricing.within_ceiling === false ? '已超限价！' : report.pricing.within_ceiling === true ? '未超限价' : '待核对' }}
                </span>
              </template>
              <template v-else>
                算术复核 {{ report.pricing.arithmetic_tables_checked || 0 }} 张表
              </template>
            </div>
          </div>

          <div class="fba-metric">
            <div class="fba-metric-label">WPS 目录与页码</div>
            <div class="fba-metric-value">
              <template v-if="activeDetail.wps_status === 'refreshed'">
                {{ activeDetail.page_count ?? '—' }} 页 · {{ activeDetail.toc_entry_count ?? 0 }} 条目录
              </template>
              <template v-else>
                {{ activeDetail.wps_status === 'skipped' ? '已跳过刷域' : 'WPS 未就绪' }}
              </template>
            </div>
            <div class="fba-metric-sub">
              <template v-if="activeDetail.wps_status === 'refreshed'">
                域错 {{ report.wps?.field_errors?.length ?? 0 }} 处 · 空白页 {{ report.wps?.blank_pages?.length ?? 0 }} 页
              </template>
              <template v-else>
                {{ activeDetail.wps_error_reason || '可在本地 WPS 中按 F9 更新目录' }}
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

        <!-- Always-visible 8-Check Matrix -->
        <div class="fba-checklist-section">
          <div class="fba-checklist-head">
            <div class="fba-checklist-title">
              <strong>逐项体检清单（{{ report.counts.checks_passed }} / {{ report.counts.checks_total }} 项通过）</strong>
              <span class="subtle" style="font-size: 12px">点击任意一项可筛选下方对应明细</span>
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
              :class="[`st-${chk.status}`, { 'is-selected': selectedCheckId === chk.check_id }]"
              @click="toggleCheckFilter(chk.check_id)"
            >
              <div class="fba-check-top">
                <Icon :name="chk.status === 'pass' ? 'check' : 'alert'" :size="15" />
                <strong>{{ idx + 1 }}. {{ chk.label }}</strong>
                <span class="fba-check-badges">
                  <span v-if="chk.status === 'pass'" class="badge badge-success">通过 OK</span>
                  <template v-else>
                    <span v-if="chk.blocker_count > 0" class="badge badge-danger">{{ chk.blocker_count }} 阻断</span>
                    <span v-if="chk.warning_count > 0" class="badge badge-warning">{{ chk.warning_count }} 提醒</span>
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
          <button type="button" class="fba-tab" :class="{ active: activeTab === 'diff' }" @click="activeTab = 'diff'">
            <Icon name="diff" :size="13" />
            <span>改稿对比（Diff）</span>
          </button>
          <span v-if="selectedCheckId && activeTab !== 'diff'" class="fba-filter-chip">
            当前仅看：{{ selectedCheckLabel }}
            <button type="button" class="fba-chip-x" @click="selectedCheckId = ''">✕</button>
          </span>
        </div>

        <!-- Tab: Findings -->
        <div v-if="activeTab === 'all' || activeTab === 'blocker' || activeTab === 'warning'" class="fba-list">
          <div v-if="filteredFindings.length === 0" class="fba-empty-pass">
            <Icon name="check" :size="18" style="color: var(--success)" />
            <span v-if="selectedCheckId && activeTab !== 'all' && selectedCheckTotalFindings > 0">
              「{{ selectedCheckLabel }}」在「{{ activeTab === 'blocker' ? '红线阻断' : '人工提醒' }}」下无异常，另有 {{ selectedCheckTotalFindings }} 项位于其他分级。
              <button type="button" class="btn btn-ghost btn-sm" style="margin-left: 6px" @click="activeTab = 'all'">
                查看该项全部明细 →
              </button>
            </span>
            <span v-else>
              {{ selectedCheckId ? `「${selectedCheckLabel}」无异常（通过 OK）` : '当前分类下无任何异常项' }}
            </span>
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
            <strong>上传终稿后将自动执行以下 8 项确定性体检</strong>
            <span class="subtle" style="font-size: 12px">{{ canUpload ? '上传 .docx 后逐项展示「通过 OK / 阻断 / 提醒」' : '该项目暂未上传终稿体检记录' }}</span>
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
