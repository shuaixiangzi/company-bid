<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { Button, Checkbox, Modal, Tag } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type { TenderUnpackDetail, TenderUnpackProgress, TenderUnpackSummary } from '@/api/types';
import Icon from '@/components/Icon.vue';
import { useToast } from '@/stores/toast';
import { formatBytes, formatTime } from '@/utils/format';

const route = useRoute();
const router = useRouter();
const { success, error, info } = useToast();

const listLoading = ref(false);
const records = ref<TenderUnpackSummary[]>([]);
const searchQuery = ref('');
const statusFilter = ref<'all' | 'completed' | 'running' | 'failed'>('all');
const showCreateModal = ref(false);
const detailLoading = ref(false);
const activeRecord = ref<TenderUnpackDetail | null>(null);
const activeTab = ref<'disqual' | 'scoring' | 'prep' | 'quals' | 'formats'>('disqual');
const checkedDisqual = ref<Record<number, boolean>>({});
const checkedPrep = ref<Record<string, boolean>>({});
const checkedFormats = ref<Record<number, boolean>>({});
const roleFilter = ref<string>('all');
const prepRoleFilter = ref<string>('all');
const showAllBusinessMeta = ref(false);
const showAllRiskAlerts = ref(false);
const showDecisionBriefEntry = false;
const decisionModalOpen = ref(false);

// Upload form & live progress tracking
const tenderFiles = ref<File[]>([]);
const formTitle = ref('');
const formRunOcr = ref(true);
const submitting = ref(false);
const dragOver = ref(false);
const fileInput = ref<HTMLInputElement | null>(null);

const liveProgress = ref<TenderUnpackProgress | null>(null);
const localElapsedSec = ref(0);
let progressPollTimer: ReturnType<typeof setInterval> | null = null;
let elapsedClockTimer: ReturnType<typeof setInterval> | null = null;
let progressPollSeq = 0;
let detailLoadSeq = 0;
let isUnmounted = false;

function makeProgressId(): string {
  const rand = Math.random().toString(36).slice(2, 10);
  return `up_${Date.now().toString(36)}_${rand}`;
}

function progressStepBadge(status?: string): string {
  if (status === 'done') return '已完成';
  if (status === 'running') return '进行中';
  if (status === 'skipped') return '已跳过';
  if (status === 'failed') return '失败';
  return '待开始';
}

const formattedElapsed = computed(() => {
  const serverSec =
    liveProgress.value && typeof liveProgress.value.elapsed_ms === 'number'
      ? Math.floor(liveProgress.value.elapsed_ms / 1000)
      : 0;
  const sec = Math.max(localElapsedSec.value, serverSec);
  const mm = String(Math.floor(sec / 60)).padStart(2, '0');
  const ss = String(sec % 60).padStart(2, '0');
  return `${mm}:${ss}`;
});

function stopProgressPolling() {
  progressPollSeq += 1;
  if (progressPollTimer !== null) {
    clearInterval(progressPollTimer);
    progressPollTimer = null;
  }
  if (elapsedClockTimer !== null) {
    clearInterval(elapsedClockTimer);
    elapsedClockTimer = null;
  }
}

function startProgressPolling(progressId: string, fileCount: number, runOcr: boolean) {
  stopProgressPolling();
  const pollSeq = progressPollSeq;
  localElapsedSec.value = 0;
  liveProgress.value = {
    found: true,
    progress_id: progressId,
    status: 'running',
    phase: 'upload',
    percent: 4,
    label: `正在上传 ${fileCount} 份招标文件…`,
    detail: '上传完成后将自动提取全文并交由 DeepSeek 深度拆解',
    elapsed_ms: 0,
    steps: [
      { key: 'ingest', label: '校验与归档招标文件包', status: 'running', detail: `正在上传 ${fileCount} 份文件…` },
      { key: 'parse', label: '提取全文与扫描页识图', status: 'pending', detail: runOcr ? '含内网 GPU OCR 扫描页识别' : '仅解析原生文本与表格' },
      { key: 'llm', label: 'DeepSeek 拆解红线与评分', status: 'pending', detail: '提炼 ★ 废标项、评分分工与硬门槛' },
      { key: 'save', label: '生成分工表与审标条件包', status: 'pending', detail: '' },
    ],
  };

  elapsedClockTimer = setInterval(() => {
    if (isUnmounted || pollSeq !== progressPollSeq) return;
    localElapsedSec.value += 1;
  }, 1000);

  let inFlight = false;
  progressPollTimer = setInterval(async () => {
    if (inFlight || isUnmounted || pollSeq !== progressPollSeq) return;
    inFlight = true;
    try {
      const snap = await api.getTenderUnpackProgress(progressId);
      if (isUnmounted || pollSeq !== progressPollSeq) return;
      if (snap && snap.found) {
        liveProgress.value = snap;
      }
    } catch {
      // Transient polling glitches are safely ignored while main upload executes
    } finally {
      inFlight = false;
    }
  }, 900);
}

const activeResult = computed(() => activeRecord.value?.result ?? null);
const keyFacts = computed(() => activeResult.value?.key_facts ?? null);

const deadlineDisplay = computed(() => {
  const kf = keyFacts.value;
  if (!kf) return '—';
  if (kf.bid_deadline) return kf.bid_deadline_time ? `${kf.bid_deadline} ${kf.bid_deadline_time}` : kf.bid_deadline;
  const dlv = kf.delivery_requirement || '';
  if (/电子招标平台|招标平台|公告/.test(dlv)) return '见电子招标平台公告';
  return '原文未载明';
});

const bidBondDisplay = computed(() => {
  const kf = keyFacts.value;
  if (!kf) return '—';
  if (kf.bid_bond_wan != null) return `${kf.bid_bond_wan} 万元`;
  const note = (kf.bid_bond_note || '').trim();
  if (!note) return '见原文';
  if (/不要求|无需|免交|不收取/.test(note)) return '不要求递交';
  return note.length > 22 ? `${note.slice(0, 22)}…` : note;
});

const visibleRiskAlerts = computed(() => {
  const list = activeResult.value?.risk_alerts ?? [];
  return showAllRiskAlerts.value ? list : list.slice(0, 4);
});

const hardGates = computed(() => activeResult.value?.hard_gates ?? []);
const prepItems = computed(() => activeResult.value?.prep_items ?? []);
const scoreCheck = computed(() => activeResult.value?.score_check ?? null);
const consistencyChecks = computed(() => activeResult.value?.consistency_checks ?? []);

const filteredPrepItems = computed(() => {
  if (prepRoleFilter.value === 'all') return prepItems.value;
  return prepItems.value.filter((it) => it.owner_role === prepRoleFilter.value);
});

const scoringOneLiner = computed(() => {
  const sc = scoreCheck.value;
  if (!sc || !sc.group_totals?.length) return '评分细则见下方分工表';
  const parts = sc.group_totals.map((g) => `${g.section} ${g.score}分`);
  const head = sc.total_score != null ? `总分 ${sc.total_score} 分（` : '分值构成（';
  return `${head}${parts.join(' + ')}）`;
});

async function copyTextSafely(text: string, okMsg: string) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
    }
    success(okMsg);
  } catch {
    error('复制失败，请手动选中复制');
  }
}

function buildDecisionBriefText(): string {
  const rec = activeRecord.value;
  const kf = keyFacts.value;
  if (!rec || !kf) return '';
  const lines: string[] = [];
  lines.push(`【投标决策一页纸】${rec.project_name || rec.title}`);
  if (rec.tender_code) lines.push(`项目编号：${rec.tender_code}`);
  if (kf.purchaser || kf.project_location) {
    lines.push(`业主 / 地点：${[kf.purchaser, kf.project_location].filter(Boolean).join(' · ')}`);
  }
  lines.push('');
  lines.push('一、核心硬数字');
  lines.push(`• 最高限价：${kf.ceiling_wan != null ? `${kf.ceiling_wan} 万元` : (kf.ceiling_note || '原文未载明')}`);
  lines.push(`• 开标 / 截标：${deadlineDisplay.value}`);
  lines.push(`• 投标保证金：${bidBondDisplay.value}`);
  lines.push(`• 工期 / 有效期：${kf.service_period || '见原文'}${kf.bid_validity_days ? `（有效期 ${kf.bid_validity_days}）` : ''}`);
  lines.push(`• 评分构成：${scoringOneLiner.value}`);
  if (hardGates.value.length) {
    lines.push('');
    lines.push(`二、能不能投 · 核心硬门槛（共 ${hardGates.value.length} 条，已滤除流程套话）`);
    hardGates.value.forEach((g, idx) => {
      lines.push(`${idx + 1}. [${g.dimension}] ${g.title}${g.impact ? ` → ${g.impact}` : ''}`);
    });
  }
  const alerts = activeResult.value?.risk_alerts ?? [];
  if (alerts.length) {
    lines.push('');
    lines.push('三、重点排雷提醒');
    alerts.slice(0, 6).forEach((rk, idx) => {
      lines.push(`${idx + 1}. ${rk}`);
    });
  }
  return lines.join('\n');
}

function copyDecisionBrief() {
  void copyTextSafely(buildDecisionBriefText(), '已复制「决策一页纸」，可直接粘贴发微信 / 钉钉');
}

function copyPrepList() {
  const rec = activeRecord.value;
  if (!rec) return;
  const list = filteredPrepItems.value;
  const roleTag = prepRoleFilter.value === 'all' ? '全部角色' : prepRoleFilter.value;
  const lines = [
    `【备料总清单 · ${roleTag}】${rec.project_name || rec.title}（共 ${list.length} 项）`,
    ...list.map(
      (it, idx) =>
        `${idx + 1}. [${it.owner_role}｜${it.source_tags.join('/')}] ${it.material_name}${it.detail ? `：${it.detail}` : ''}`,
    ),
  ];
  void copyTextSafely(lines.join('\n'), `已复制 ${list.length} 条备料清单，可直接派发给写标团队`);
}

function gateDimColor(dim: string): string {
  if (dim === '资质准入') return 'red';
  if (dim === '人员社保') return 'volcano';
  if (dim === '业绩财务') return 'orange';
  return 'purple';
}

const statusCounts = computed(() => {
  const counts = { completed: 0, running: 0, failed: 0 };
  for (const r of records.value) {
    if (r.status === 'running') counts.running += 1;
    else if (r.status === 'failed') counts.failed += 1;
    else counts.completed += 1;
  }
  return counts;
});

const filteredRecords = computed(() => {
  const q = searchQuery.value.trim().toLowerCase();
  return records.value.filter((r) => {
    if (statusFilter.value === 'running' && r.status !== 'running') return false;
    if (statusFilter.value === 'failed' && r.status !== 'failed') return false;
    if (statusFilter.value === 'completed' && (r.status === 'running' || r.status === 'failed')) return false;
    if (!q) return true;
    return (
      (r.project_name || '').toLowerCase().includes(q) ||
      r.title.toLowerCase().includes(q) ||
      (r.tender_code || '').toLowerCase().includes(q) ||
      r.primary_filename.toLowerCase().includes(q)
    );
  });
});

function openCreateModal() {
  showCreateModal.value = true;
}

function closeCreateModal() {
  if (submitting.value) return;
  showCreateModal.value = false;
}

function resetFilters() {
  statusFilter.value = 'all';
  searchQuery.value = '';
}

async function reuploadFromFailed() {
  await router.push('/tender-unpack');
  openCreateModal();
}

function onModalKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Escape' && showCreateModal.value && !submitting.value) {
    closeCreateModal();
  }
}

const totalScorePoints = computed(() => {
  const items = activeResult.value?.scoring_items ?? [];
  let sum = 0;
  let hasNum = false;
  for (const it of items) {
    if (typeof it.max_score === 'number' && !Number.isNaN(it.max_score)) {
      sum += it.max_score;
      hasNum = true;
    }
  }
  return hasNum ? Math.round(sum * 100) / 100 : null;
});

const filteredScoring = computed(() => {
  const items = activeResult.value?.scoring_items ?? [];
  if (roleFilter.value === 'all') return items;
  return items.filter((it) => it.owner_role === roleFilter.value);
});

function addFiles(fileList: FileList | File[]) {
  const arr = Array.from(fileList);
  const allowed = ['.pdf', '.docx', '.xlsx', '.xlsm', '.txt'];
  const valid: File[] = [];
  for (const f of arr) {
    const low = f.name.toLowerCase();
    if (!allowed.some((ext) => low.endsWith(ext))) {
      error(`《${f.name}》格式暂不支持，请上传 PDF / DOCX / XLSX / XLSM / TXT`);
      continue;
    }
    valid.push(f);
  }
  if (!valid.length) return;
  const seenKeys = new Set(tenderFiles.value.map((f) => `${f.name}::${f.size}`));
  let duplicateNameSizeCount = 0;
  for (const f of valid) {
    const key = `${f.name}::${f.size}`;
    if (seenKeys.has(key)) duplicateNameSizeCount += 1;
    else seenKeys.add(key);
  }
  if (duplicateNameSizeCount > 0) {
    info(
      '检测到同名同大小附件',
      `同名同大小文件 ${duplicateNameSizeCount} 份已全部保留，请人工核对内容是否重复`,
    );
  }
  const remaining = Math.max(0, 15 - tenderFiles.value.length);
  const toAdd = valid.slice(0, remaining);
  const excluded = valid.slice(remaining);
  if (excluded.length) {
    const listed = excluded
      .slice(0, 10)
      .map((f) => `《${f.name}》`)
      .join('、');
    const more = excluded.length > 10 ? ` 等共 ${excluded.length} 份` : '';
    error(`单次最多上传 15 份招标文件及附件，已排除 ${excluded.length} 份：${listed}${more}`);
  }
  if (!toAdd.length) return;
  tenderFiles.value.push(...toAdd);
}

function onFileChange(ev: Event) {
  const input = ev.target as HTMLInputElement;
  if (input.files && input.files.length > 0) {
    addFiles(input.files);
  }
  input.value = '';
}

function onDrop(ev: DragEvent) {
  dragOver.value = false;
  if (ev.dataTransfer?.files?.length) {
    addFiles(ev.dataTransfer.files);
  }
}

function removeFile(idx: number) {
  tenderFiles.value.splice(idx, 1);
}

function promoteMain(idx: number) {
  if (idx <= 0 || idx >= tenderFiles.value.length) return;
  const [picked] = tenderFiles.value.splice(idx, 1);
  tenderFiles.value.unshift(picked);
}

async function loadList() {
  listLoading.value = true;
  try {
    const resp = await api.listTenderUnpacks();
    records.value = resp.items;
  } catch (err) {
    error(err instanceof ApiError ? err.message : '加载拆标记录失败');
  } finally {
    listLoading.value = false;
  }
}

let activeRunningPollTimer: ReturnType<typeof setInterval> | null = null;
let activePollSeq = 0;

function stopActiveRunningPoll() {
  activePollSeq += 1;
  if (activeRunningPollTimer !== null) {
    clearInterval(activeRunningPollTimer);
    activeRunningPollTimer = null;
  }
}

function startActiveRunningPoll(unpackId: string, progressId: string | null | undefined, fileCount: number) {
  stopActiveRunningPoll();
  stopProgressPolling();
  if (isUnmounted) return;
  const pollSeq = activePollSeq;
  const pid = (progressId || '').trim();
  localElapsedSec.value = 0;
  liveProgress.value = {
    found: true,
    progress_id: pid || unpackId,
    status: 'running',
    phase: 'parse',
    percent: 12,
    label: `后台正在深度拆解 ${fileCount} 份招标文件…`,
    detail: '切页面或刷新浏览器不会中断拆标任务，可随时回来查看',
    elapsed_ms: 0,
    steps: [
      { key: 'ingest', label: '校验与归档招标文件包', status: 'done', detail: `已归档 ${fileCount} 份文件` },
      { key: 'parse', label: '提取全文与扫描页识图', status: 'running', detail: '读取段落、表格与扫描页…' },
      { key: 'llm', label: 'DeepSeek 拆解红线与评分', status: 'pending', detail: '整本直喂提炼决策门槛与分工' },
      { key: 'save', label: '生成分工表与审标条件包', status: 'pending', detail: '' },
    ],
  };
  elapsedClockTimer = setInterval(() => {
    if (isUnmounted || pollSeq !== activePollSeq) return;
    localElapsedSec.value += 1;
  }, 1000);

  let inFlight = false;
  activeRunningPollTimer = setInterval(async () => {
    if (inFlight || isUnmounted || pollSeq !== activePollSeq) return;
    inFlight = true;
    try {
      if (pid) {
        const snap = await api.getTenderUnpackProgress(pid);
        if (isUnmounted || pollSeq !== activePollSeq) return;
        if (snap && snap.found) {
          liveProgress.value = snap;
        }
      }
      const latest = await api.getTenderUnpack(unpackId);
      if (isUnmounted || pollSeq !== activePollSeq) return;
      if (latest.status !== 'running') {
        stopActiveRunningPoll();
        stopProgressPolling();
        liveProgress.value = null;
        activeRecord.value = latest;
        void loadList();
        if (latest.status === 'completed') {
          success('招标文件速拆完成，已生成废标红线与评分分工表');
        } else if (latest.status === 'failed') {
          error(latest.error_message || '招标文件拆解失败');
        }
      }
    } catch {
      // Transient polling glitch ignored
    } finally {
      inFlight = false;
    }
  }, 1000);
}

async function loadDetail(unpackId: string) {
  const loadSeq = ++detailLoadSeq;
  stopActiveRunningPoll();
  stopProgressPolling();
  detailLoading.value = true;
  try {
    const rec = await api.getTenderUnpack(unpackId);
    if (isUnmounted || loadSeq !== detailLoadSeq) return;
    activeRecord.value = rec;
    activeTab.value = 'disqual';
    roleFilter.value = 'all';
    prepRoleFilter.value = 'all';
    checkedDisqual.value = {};
    checkedPrep.value = {};
    checkedFormats.value = {};
    showAllBusinessMeta.value = false;
    showAllRiskAlerts.value = false;
    decisionModalOpen.value = false;
    if (rec.status === 'running') {
      startActiveRunningPoll(rec.unpack_id, rec.progress_id, rec.tender_files?.length || 1);
    } else {
      liveProgress.value = null;
      stopProgressPolling();
    }
  } catch (err) {
    if (isUnmounted || loadSeq !== detailLoadSeq) return;
    error(err instanceof ApiError ? err.message : '读取拆标详情失败');
    await router.replace('/tender-unpack');
  } finally {
    if (!isUnmounted && loadSeq === detailLoadSeq) {
      detailLoading.value = false;
    }
  }
}

async function handleSubmit() {
  if (tenderFiles.value.length === 0) {
    error('请先上传至少 1 份招标文件');
    return;
  }
  submitting.value = true;
  const pid = makeProgressId();
  const fCount = tenderFiles.value.length;
  startProgressPolling(pid, fCount, formRunOcr.value);
  try {
    const detail = await api.createTenderUnpack({
      tenderFiles: tenderFiles.value,
      title: formTitle.value,
      runOcr: formRunOcr.value,
      progressId: pid,
    });
    tenderFiles.value = [];
    formTitle.value = '';
    showCreateModal.value = false;
    activeRecord.value = detail;
    void loadList();
    if (detail.status === 'running') {
      success('已创建后台拆标任务，切页或刷新不会中断');
      await router.push(`/tender-unpack/${detail.unpack_id}`);
      startActiveRunningPoll(detail.unpack_id, detail.progress_id || pid, fCount);
    } else {
      stopProgressPolling();
      liveProgress.value = null;
      success('招标文件速拆完成，已生成废标红线与评分分工表');
      await router.push(`/tender-unpack/${detail.unpack_id}`);
    }
  } catch (err) {
    stopProgressPolling();
    liveProgress.value = null;
    error(err instanceof ApiError ? err.message : '招标文件拆解失败');
  } finally {
    submitting.value = false;
  }
}

function confirmDelete(rec: TenderUnpackSummary) {
  Modal.confirm({
    title: `删除拆标记录「${rec.title}」？`,
    content: '删除后该记录将从列表中移除，已导出的 Excel 与审标案件不受影响。',
    okText: '确认删除',
    okButtonProps: { danger: true },
    cancelText: '取消',
    async onOk() {
      await api.deleteTenderUnpack(rec.unpack_id);
      success('已删除拆标记录');
      if (activeRecord.value?.unpack_id === rec.unpack_id) {
        activeRecord.value = null;
        await router.replace('/tender-unpack');
      }
      await loadList();
    },
  });
}

const handingOffToProject = ref(false);

function goAuditWithUnpack(unpackId: string) {
  router.push({ path: '/audit', query: { fromUnpack: unpackId } });
}

async function createProjectFromUnpack(unpackId: string) {
  if (handingOffToProject.value) return;
  handingOffToProject.value = true;
  try {
    const res = await api.createProjectFromTenderUnpack(unpackId);
    const importedCount = res.imported_files.length;
    const skippedCount = res.skipped_files.length;
    if (skippedCount > 0) {
      success(
        `已创建写标项目并免重传导入 ${importedCount} 份招标文件`,
        `另有 ${skippedCount} 份文件因格式限制未自动导入（可在项目页手动补传无宏版）。`,
      );
    } else {
      success(`已创建写标项目并免重传导入 ${importedCount} 份招标文件`);
    }
    await router.push({ path: `/projects/${res.project_id}`, query: { fromUnpack: unpackId } });
  } catch (err) {
    error(err instanceof ApiError ? err.message : '转入 AI 写标项目失败');
  } finally {
    handingOffToProject.value = false;
  }
}

function roleColor(role: string): string {
  if (role === '技术') return 'blue';
  if (role === '造价') return 'orange';
  if (role === '行政') return 'purple';
  return 'geekblue';
}

watch(
  () => route.params.unpackId,
  (val) => {
    detailLoadSeq += 1;
    detailLoading.value = false;
    if (typeof val === 'string' && val.trim()) {
      void loadDetail(val.trim());
    } else {
      stopActiveRunningPoll();
      stopProgressPolling();
      liveProgress.value = null;
      activeRecord.value = null;
      void loadList();
    }
  },
);

onMounted(async () => {
  window.addEventListener('keydown', onModalKeydown);
  await loadList();
  if (isUnmounted) return;
  const id = route.params.unpackId;
  if (typeof id === 'string' && id.trim()) {
    await loadDetail(id.trim());
  }
});

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onModalKeydown);
  isUnmounted = true;
  detailLoadSeq += 1;
  stopActiveRunningPoll();
  stopProgressPolling();
});
</script>

<template>
  <div :class="activeRecord ? 'unpack-page' : 'stack-md'">
    <!-- Detail View -->
    <template v-if="activeRecord">
      <div class="up-header-row">
        <div>
          <div class="up-crumb">
            <a class="up-back" @click.prevent="router.push('/tender-unpack')">← 返回拆标列表</a>
            <span>·</span>
            <span>{{ activeRecord.tender_code || '未识别招标编号' }}</span>
          </div>
          <h1 class="up-title">{{ activeRecord.project_name || activeRecord.title }}</h1>
        </div>
        <div class="up-actions">
          <template v-if="activeRecord.status !== 'running' && activeRecord.status !== 'failed'">
            <Button v-if="showDecisionBriefEntry" @click="decisionModalOpen = true">
              <Icon name="file" :size="14" style="margin-right: 5px" />
              决策一页纸（能不能投）
            </Button>
            <a
              class="up-btn-link"
              :href="api.tenderUnpackExportXlsxUrl(activeRecord.unpack_id)"
              download
            >
              <Icon name="download" :size="14" />
              <span>导出 Excel 分工表</span>
            </a>
            <Button :loading="handingOffToProject" @click="createProjectFromUnpack(activeRecord.unpack_id)">
              <Icon name="folder" :size="14" style="margin-right: 5px" />
              转入 AI 写标
            </Button>
            <Button type="primary" @click="goAuditWithUnpack(activeRecord.unpack_id)">
              <Icon name="shield" :size="14" style="margin-right: 5px" />
              带此条件去审成品标书
            </Button>
          </template>
        </div>
      </div>

      <!-- Running Background Task Live Progress State -->
      <div v-if="activeRecord.status === 'running'" class="up-upload-card">
        <div class="up-progress-panel" style="margin-top: 0" role="status" aria-live="polite">
          <div class="up-progress-head">
            <div class="up-progress-title">
              <span class="up-spinner" />
              <span>{{ liveProgress?.label || '后台正在深度拆解招标文件…' }}</span>
            </div>
            <div class="up-progress-meta">
              <span class="up-progress-pct">{{ liveProgress?.percent ?? 12 }}%</span>
              <span class="up-progress-sep">·</span>
              <span>已用 {{ formattedElapsed }}</span>
            </div>
          </div>
          <div class="up-progress-bar">
            <div
              class="up-progress-fill"
              :style="{ width: `${Math.max(6, Math.min(100, liveProgress?.percent ?? 12))}%` }"
            />
          </div>
          <div class="up-progress-detail">
            {{ liveProgress?.detail || '后台异步执行中，切换页面或刷新浏览器不会中断任务，完成后将自动展示拆标结果。' }}
          </div>
          <div v-if="liveProgress?.steps?.length" class="up-step-grid">
            <div
              v-for="st in liveProgress.steps"
              :key="st.key"
              class="up-step-item"
              :class="`is-${st.status}`"
            >
              <div class="up-step-top">
                <span class="up-step-dot">
                  <Icon v-if="st.status === 'done'" name="check" :size="10" />
                  <span v-else-if="st.status === 'running'" class="up-step-pulse" />
                </span>
                <span class="up-step-name">{{ st.label }}</span>
                <span class="up-step-badge">{{ progressStepBadge(st.status) }}</span>
              </div>
              <div v-if="st.detail" class="up-step-detail">{{ st.detail }}</div>
            </div>
          </div>
        </div>
      </div>

      <!-- Failed Task State -->
      <div v-else-if="activeRecord.status === 'failed'" class="up-panel up-failed-box">
        <strong>本次招标拆解失败</strong>
        <p>{{ activeRecord.error_message || '未知错误，请检查文件是否加密或损坏后重试。' }}</p>
        <Button type="primary" @click="reuploadFromFailed">返回重新上传</Button>
      </div>

      <template v-else>

      <!-- Clean Two-Tier Summary Card -->
      <div v-if="keyFacts" class="up-summary-card">
        <div class="up-kpi-row">
          <div class="up-kpi-item" :title="keyFacts.ceiling_note || ''">
            <span class="up-kpi-k">最高限价</span>
            <strong class="up-kpi-v accent">{{
              keyFacts.ceiling_wan != null ? `${keyFacts.ceiling_wan} 万元` : (keyFacts.ceiling_note || '原文未载明')
            }}</strong>
          </div>
          <div class="up-kpi-item">
            <span class="up-kpi-k">开标 / 截标日</span>
            <strong class="up-kpi-v" :class="{ muted: !keyFacts.bid_deadline }">{{ deadlineDisplay }}</strong>
          </div>
          <div class="up-kpi-item" :title="keyFacts.bid_bond_note || ''">
            <span class="up-kpi-k">投标保证金</span>
            <strong class="up-kpi-v">{{ bidBondDisplay }}</strong>
          </div>
          <div class="up-kpi-item" :title="keyFacts.service_period || ''">
            <span class="up-kpi-k">工期 / 服务期</span>
            <strong class="up-kpi-v">{{ keyFacts.service_period || '见原文' }}</strong>
          </div>
        </div>

        <div class="up-meta-strip">
          <div class="up-meta-inline">
            <span v-if="keyFacts.purchaser || keyFacts.project_location" class="up-meta-pair">
              <em>采购人 / 地点</em>
              <strong>{{ [keyFacts.purchaser, keyFacts.project_location].filter(Boolean).join(' · ') }}</strong>
            </span>
            <span v-if="keyFacts.bid_validity_days" class="up-meta-pair">
              <em>有效期</em>
              <strong>{{ keyFacts.bid_validity_days }}</strong>
            </span>
            <span v-if="keyFacts.consortium_policy" class="up-meta-pair">
              <em>联合体</em>
              <strong>{{ keyFacts.consortium_policy }}</strong>
            </span>
          </div>
          <button type="button" class="up-expand-btn" @click="showAllBusinessMeta = !showAllBusinessMeta">
            {{ showAllBusinessMeta ? '收起商务条款 ▲' : '展开限价口径 / 质保 / 付款 / 递交 ▼' }}
          </button>
        </div>

        <div v-if="showAllBusinessMeta" class="up-meta-drawer">
          <div v-if="keyFacts.ceiling_note" class="up-drawer-row">
            <span>限价口径</span>
            <div>{{ keyFacts.ceiling_note }}</div>
          </div>
          <div v-if="keyFacts.warranty_period" class="up-drawer-row">
            <span>质保期</span>
            <div>{{ keyFacts.warranty_period }}</div>
          </div>
          <div v-if="keyFacts.payment_terms" class="up-drawer-row">
            <span>付款方式</span>
            <div>{{ keyFacts.payment_terms }}</div>
          </div>
          <div v-if="keyFacts.subcontract_policy" class="up-drawer-row">
            <span>分包规定</span>
            <div>{{ keyFacts.subcontract_policy }}</div>
          </div>
          <div v-if="keyFacts.delivery_requirement" class="up-drawer-row">
            <span>递交与开标</span>
            <div>{{ keyFacts.delivery_requirement }}</div>
          </div>
          <div v-if="keyFacts.agency" class="up-drawer-row">
            <span>代理机构</span>
            <div>{{ keyFacts.agency }}</div>
          </div>
        </div>
      </div>

      <!-- High-Priority Risk Alerts (Compact 2-Column Grid) -->
      <div v-if="activeResult?.risk_alerts?.length" class="up-risk-banner">
        <div class="up-risk-head">
          <div class="up-risk-head-l">
            <Icon name="alert" :size="15" />
            <strong>重点排雷提醒（{{ activeResult.risk_alerts.length }} 条）</strong>
          </div>
          <button
            v-if="activeResult.risk_alerts.length > 4"
            type="button"
            class="up-risk-toggle"
            @click="showAllRiskAlerts = !showAllRiskAlerts"
          >
            {{ showAllRiskAlerts ? '收起部分' : `展开全部 ${activeResult.risk_alerts.length} 条` }}
          </button>
        </div>
        <ol class="up-risk-grid">
          <li v-for="(rk, i) in visibleRiskAlerts" :key="i">
            <span class="up-risk-num">{{ i + 1 }}</span>
            <span>{{ rk }}</span>
          </li>
        </ol>
      </div>

      <!-- Cross-File Consistency Conflict Alert (if any) -->
      <div v-if="consistencyChecks.length" class="up-conflict-banner">
        <div class="up-conflict-head">
          <Icon name="alert" :size="15" />
          <strong>跨文件工程量 / 单位冲突预警（{{ consistencyChecks.length }} 处）</strong>
        </div>
        <div v-for="(cf, ci) in consistencyChecks" :key="ci" class="up-conflict-item">
          <strong>{{ cf.title }}</strong>：{{ cf.detail }}
        </div>
      </div>

      <!-- Mega-Tender Coverage / AI Fallback Notice -->
      <div v-if="activeResult?.coverage_notices?.length" class="up-conflict-banner">
        <div class="up-conflict-head">
          <Icon name="alert" :size="15" />
          <strong>拆解覆盖与核对提示（{{ activeResult.coverage_notices.length }} 项）</strong>
        </div>
        <div v-for="(cn, cni) in activeResult.coverage_notices" :key="cni" class="up-conflict-item">
          {{ cn }}
        </div>
      </div>

      <!-- Clean 5-Tab Bar -->
      <div class="up-tabs">
        <button
          type="button"
          class="up-tab"
          :class="{ active: activeTab === 'disqual' }"
          @click="activeTab = 'disqual'"
        >
          ★ 废标红线
          <span class="up-badge danger">{{ activeResult?.disqualification_items?.length || 0 }}</span>
        </button>
        <button
          type="button"
          class="up-tab"
          :class="{ active: activeTab === 'scoring' }"
          @click="activeTab = 'scoring'"
        >
          评分细则与分工
          <span class="up-badge">{{ activeResult?.scoring_items?.length || 0 }}</span>
        </button>
        <button
          type="button"
          class="up-tab"
          :class="{ active: activeTab === 'prep' }"
          @click="activeTab = 'prep'"
        >
          备料总清单
          <span class="up-badge">{{ prepItems.length }}</span>
        </button>
        <button
          type="button"
          class="up-tab"
          :class="{ active: activeTab === 'quals' }"
          @click="activeTab = 'quals'"
        >
          资格 · 业绩 · 人员
          <span class="up-badge">{{ activeResult?.qualification_checklist?.length || 0 }}</span>
        </button>
        <button
          type="button"
          class="up-tab"
          :class="{ active: activeTab === 'formats' }"
          @click="activeTab = 'formats'"
        >
          指定响应格式
          <span class="up-badge">{{ activeResult?.required_formats?.length || 0 }}</span>
        </button>
      </div>

      <!-- Tab 1: Disqualification Redlines -->
      <div v-if="activeTab === 'disqual'" class="up-panel">
        <div v-if="!activeResult?.disqualification_items?.length" class="up-empty">
          未检出明确废标条款摘录，请对照原招标文件核查。
        </div>
        <div v-else class="up-list">
          <div
            v-for="(item, idx) in activeResult.disqualification_items"
            :key="idx"
            class="up-disqual-row"
            :class="{ done: checkedDisqual[idx] }"
          >
            <Checkbox v-model:checked="checkedDisqual[idx]" />
            <div class="up-disqual-body">
              <div class="up-disqual-meta">
                <Tag color="red">{{ item.category }}</Tag>
                <Tag :color="roleColor(item.owner_role)">{{ item.owner_role }}</Tag>
                <span v-if="item.source_location" class="up-loc-chip">{{ item.source_location }}</span>
              </div>
              <div class="up-disqual-text">{{ item.clause }}</div>
              <div v-if="item.source_quote" class="up-quote-line">原文摘录：“{{ item.source_quote }}”</div>
            </div>
          </div>
        </div>
      </div>

      <!-- Tab 2: Scoring Breakdown & Division of Labor -->
      <div v-else-if="activeTab === 'scoring'" class="up-panel">
        <div class="up-toolbar">
          <div class="up-filter-pills">
            <button
              v-for="r in ['all', '技术', '商务', '造价', '行政']"
              :key="r"
              type="button"
              class="up-pill"
              :class="{ active: roleFilter === r }"
              @click="roleFilter = r"
            >
              {{ r === 'all' ? '全部角色' : r }}
            </button>
          </div>
          <div class="up-score-check">
            <Tag v-if="scoreCheck?.status === 'ok'" color="green">总分校验通过：100 分</Tag>
            <Tag v-else-if="scoreCheck?.status === 'mismatch'" color="orange">
              ⚠ 合计 {{ scoreCheck.total_score }} 分 ≠ 100 分，建议核对
            </Tag>
            <span v-else-if="totalScorePoints != null" class="up-muted">
              已识别分值合计：<strong>{{ totalScorePoints }} 分</strong>
            </span>
          </div>
        </div>
        <div v-if="scoreCheck?.group_totals?.length" class="up-score-groups">
          <span v-for="g in scoreCheck.group_totals" :key="g.section" class="up-sg-pill">
            {{ g.section }}：<strong>{{ g.score }} 分</strong>（{{ g.count }} 项）
          </span>
        </div>
        <div class="up-table-wrap">
          <table class="up-table">
            <thead>
              <tr>
                <th style="width: 84px">板块</th>
                <th style="width: 170px">评分项</th>
                <th style="width: 72px">分值</th>
                <th>得分要点与标准</th>
                <th style="width: 210px">需附材料</th>
                <th style="width: 72px">角色</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(sc, idx) in filteredScoring" :key="idx">
                <td><Tag>{{ sc.section }}</Tag></td>
                <td>
                  <strong>{{ sc.item_name }}</strong>
                  <div v-if="sc.source_location" class="up-muted" style="font-size: 11.5px; margin-top: 2px">
                    {{ sc.source_location }}
                  </div>
                </td>
                <td class="num">{{ sc.max_score != null ? `${sc.max_score} 分` : '—' }}</td>
                <td>
                  <div>{{ sc.criteria_summary }}</div>
                  <div v-if="sc.source_quote" class="up-quote-line" style="margin-top: 4px">
                    原文：“{{ sc.source_quote }}”
                  </div>
                </td>
                <td class="up-muted">{{ sc.evidence_needed || '—' }}</td>
                <td><Tag :color="roleColor(sc.owner_role)">{{ sc.owner_role }}</Tag></td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- Tab 3: Consolidated Material Prep List -->
      <div v-else-if="activeTab === 'prep'" class="up-panel">
        <div class="up-toolbar">
          <div class="up-filter-pills">
            <button
              v-for="r in ['all', '商务', '技术', '造价', '行政']"
              :key="r"
              type="button"
              class="up-pill"
              :class="{ active: prepRoleFilter === r }"
              @click="prepRoleFilter = r"
            >
              {{ r === 'all' ? `全部角色 (${prepItems.length})` : r }}
            </button>
          </div>
          <Button size="small" @click="copyPrepList">
            一键复制备料清单（发群催件）
          </Button>
        </div>
        <div v-if="!filteredPrepItems.length" class="up-empty">该角色下暂无待备材料。</div>
        <div v-else class="up-table-wrap">
          <table class="up-table">
            <thead>
              <tr>
                <th style="width: 44px">齐备</th>
                <th style="width: 220px">需准备材料</th>
                <th style="width: 115px">性质</th>
                <th>具体要求与口径</th>
                <th style="width: 165px">对应出处</th>
                <th style="width: 72px">角色</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="pr in filteredPrepItems" :key="pr.prep_id" :class="{ 'up-row-done': checkedPrep[pr.prep_id] }">
                <td><Checkbox v-model:checked="checkedPrep[pr.prep_id]" /></td>
                <td><strong>{{ pr.material_name }}</strong></td>
                <td>
                  <Tag v-for="tg in pr.source_tags" :key="tg" :color="tg === '硬门槛' ? 'red' : tg === '加分项' ? 'blue' : 'default'">
                    {{ tg }}
                  </Tag>
                </td>
                <td>{{ pr.detail || '—' }}</td>
                <td class="up-muted" style="font-size: 12px">{{ pr.source_hints.join('；') || '—' }}</td>
                <td><Tag :color="roleColor(pr.owner_role)">{{ pr.owner_role }}</Tag></td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- Tab 3: Qualifications / Performance / Personnel / Credit -->
      <div v-else-if="activeTab === 'quals'" class="up-grid-2">
        <div class="up-panel">
          <h3 class="up-subhead">企业资格与证照清单</h3>
          <div v-if="!activeResult?.qualification_checklist?.length" class="up-empty">未明确列出特殊资质门槛</div>
          <ul v-else class="up-simple-list">
            <li v-for="(q, idx) in activeResult.qualification_checklist" :key="idx">
              <div class="up-li-head">
                <strong>{{ q.item_name }}</strong>
                <Tag :color="q.mandatory ? 'red' : 'default'">{{ q.mandatory ? '硬门槛' : '加分项' }}</Tag>
              </div>
              <div class="up-muted">{{ q.requirement }}</div>
            </li>
          </ul>
        </div>

        <div class="up-stack">
          <div class="up-panel">
            <h3 class="up-subhead">业绩硬条件</h3>
            <div class="up-kv">
              <span>起算日期</span>
              <strong>{{ activeResult?.performance_summary?.since_date || activeResult?.performance_summary?.since_expr || '未明确' }}</strong>
            </div>
            <div class="up-kv">
              <span>金额 / 数量</span>
              <strong>
                {{
                  activeResult?.performance_summary?.min_amount_wan != null
                    ? `单笔 ≥ ${activeResult.performance_summary.min_amount_wan} 万`
                    : '未限金额'
                }}
                ·
                {{
                  activeResult?.performance_summary?.min_count != null
                    ? `≥ ${activeResult.performance_summary.min_count} 项`
                    : '项数见评分'
                }}
              </strong>
            </div>
            <div class="up-kv">
              <span>专业范围</span>
              <strong>{{ activeResult?.performance_summary?.scope_summary || '见原文' }}</strong>
            </div>
          </div>

          <div class="up-panel">
            <h3 class="up-subhead">关键人员与社保口径</h3>
            <div class="up-kv">
              <span>配置岗位</span>
              <strong>{{ (activeResult?.personnel_summary?.required_roles || []).join('、') || '见原文' }}</strong>
            </div>
            <div class="up-kv">
              <span>社保要求</span>
              <strong>
                {{
                  activeResult?.personnel_summary?.social_security_months
                    ? `近 ${activeResult.personnel_summary.social_security_months} 个月（${
                        activeResult.personnel_summary.social_security_mode === 'any_in_window' ? '窗口内任意1个月' : '以原文为准'
                      }）`
                    : '见原文'
                }}
              </strong>
            </div>
            <div class="up-kv">
              <span>信誉截图</span>
              <strong>{{ (activeResult?.credit_summary?.required_sites || []).join('、') || '见原文' }}</strong>
            </div>
          </div>
        </div>
      </div>

      <!-- Tab 4: Required Response Formats -->
      <div v-else class="up-panel">
        <div v-if="!activeResult?.required_formats?.length" class="up-empty">
          未自动检出固定响应格式目录，请按招标文件第六章核对。
        </div>
        <div v-else class="up-table-wrap">
          <table class="up-table">
            <thead>
              <tr>
                <th style="width: 44px">完成</th>
                <th>指定响应格式 / 表式名称</th>
                <th style="width: 90px">盖公章</th>
                <th style="width: 110px">法代/授权签字</th>
                <th>填写提示</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(rf, idx) in activeResult.required_formats" :key="idx">
                <td><Checkbox v-model:checked="checkedFormats[idx]" /></td>
                <td><strong>{{ rf.form_name }}</strong></td>
                <td><Tag :color="rf.must_stamp ? 'red' : 'default'">{{ rf.must_stamp ? '须盖章' : '按需' }}</Tag></td>
                <td><Tag :color="rf.must_sign_legal_rep ? 'orange' : 'default'">{{ rf.must_sign_legal_rep ? '须签字' : '按需' }}</Tag></td>
                <td class="up-muted">{{ rf.note || '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
      </template>

      <!-- Executive Go/No-Go Decision Brief Modal ("能不能投一页纸") -->
      <Modal
        v-model:open="decisionModalOpen"
        title="投标决策一页纸（能不能投）"
        :width="760"
        :footer="null"
      >
        <div v-if="keyFacts" class="up-brief">
          <div class="up-brief-head">
            <div>
              <div class="up-brief-title">{{ activeRecord.project_name || activeRecord.title }}</div>
              <div class="up-muted" style="font-size: 12px; margin-top: 2px">
                {{ [activeRecord.tender_code, keyFacts.purchaser, keyFacts.project_location].filter(Boolean).join(' · ') }}
              </div>
            </div>
            <Button type="primary" size="small" @click="copyDecisionBrief">
              一键复制发微信 / 钉钉
            </Button>
          </div>

          <div class="up-brief-nums">
            <div><span>最高限价</span><strong>{{ keyFacts.ceiling_wan != null ? `${keyFacts.ceiling_wan} 万元` : '见原文' }}</strong></div>
            <div><span>开标 / 截标</span><strong>{{ deadlineDisplay }}</strong></div>
            <div><span>投标保证金</span><strong>{{ bidBondDisplay }}</strong></div>
            <div><span>工期 / 有效期</span><strong>{{ keyFacts.service_period || '见原文' }}</strong></div>
          </div>

          <div class="up-brief-score">
            <span>评分构成</span>
            <strong>{{ scoringOneLiner }}</strong>
          </div>

          <div class="up-brief-sec">
            <h4>核心硬门槛（共 {{ hardGates.length }} 条 · 已自动滤除盖章 / CA / 逾期等流程套话）</h4>
            <div v-if="!hardGates.length" class="up-muted">未检出特殊准入硬门槛。</div>
            <div v-else class="up-gate-list">
              <div v-for="(g, gi) in hardGates" :key="gi" class="up-gate-item">
                <div class="up-gate-top">
                  <Tag :color="gateDimColor(g.dimension)">{{ g.dimension }}</Tag>
                  <strong>{{ g.title }}</strong>
                </div>
                <div class="up-gate-impact">
                  后果：{{ g.impact }}
                  <span v-if="g.source_location" class="up-loc-chip" style="margin-left: 6px">{{ g.source_location }}</span>
                </div>
              </div>
            </div>
          </div>

          <div v-if="activeResult?.risk_alerts?.length" class="up-brief-sec">
            <h4>关键排雷提示</h4>
            <ul class="up-brief-risks">
              <li v-for="(rk, ri) in activeResult.risk_alerts.slice(0, 6)" :key="ri">{{ rk }}</li>
            </ul>
          </div>
        </div>
      </Modal>
    </template>

    <!-- Landing & History View (List-First, matching /app/projects) -->
    <template v-else>
      <div class="page-header" style="margin-bottom: 0">
        <div>
          <div class="breadcrumb">标书工作台 / 招标文件速拆</div>
          <h1 class="page-title">招标文件速拆</h1>
          <p class="page-subtitle">
            上传招标主文件与补遗附件，快速拆出 ★ 废标红线、评分分工表（可导 Excel），并一键带入成品审标。
          </p>
        </div>
        <div class="header-actions">
          <button type="button" class="btn btn-secondary" :disabled="listLoading" @click="loadList">
            <Icon name="refresh" :size="15" />
            <span>刷新</span>
          </button>
          <button type="button" class="btn btn-primary" @click="openCreateModal">
            <Icon name="plus" :size="15" />
            <span>新建招标速拆</span>
          </button>
        </div>
      </div>

      <!-- History List -->
      <div class="card">
        <div class="card-header">
          <div class="chip-row">
            <button
              type="button"
              class="chip"
              :class="{ active: statusFilter === 'all' }"
              @click="statusFilter = 'all'"
            >
              全部记录（{{ records.length }}）
            </button>
            <button
              type="button"
              class="chip"
              :class="{ active: statusFilter === 'completed' }"
              @click="statusFilter = 'completed'"
            >
              已完成（{{ statusCounts.completed }}）
            </button>
            <button
              v-if="statusCounts.running || statusFilter === 'running'"
              type="button"
              class="chip"
              :class="{ active: statusFilter === 'running' }"
              @click="statusFilter = 'running'"
            >
              拆解中（{{ statusCounts.running }}）
            </button>
            <button
              v-if="statusCounts.failed || statusFilter === 'failed'"
              type="button"
              class="chip"
              :class="{ active: statusFilter === 'failed' }"
              @click="statusFilter = 'failed'"
            >
              拆解失败（{{ statusCounts.failed }}）
            </button>
          </div>
          <input
            v-model="searchQuery"
            class="input"
            style="width: 260px"
            type="search"
            placeholder="搜索项目名 / 招标编号…"
          />
        </div>

        <div v-if="listLoading" class="empty-state">
          <span class="spinner" /> 正在加载拆标记录…
        </div>

        <div v-else-if="!records.length" class="empty-state">
          <div style="font-weight: 700; color: var(--ink-primary); margin-bottom: 6px; font-size: 15px">
            暂无拆标记录
          </div>
          <div style="margin-bottom: 16px">
            点击“新建招标速拆”，上传招标主文件与补遗附件即可快速拆出废标红线与评分分工表。
          </div>
          <button type="button" class="btn btn-primary" @click="openCreateModal">
            <Icon name="plus" :size="15" />
            <span>立即新建速拆</span>
          </button>
        </div>

        <div v-else-if="!filteredRecords.length" class="empty-state">
          <div style="font-weight: 600; color: var(--ink-primary); margin-bottom: 6px; font-size: 14px">
            当前筛选条件下暂无匹配的拆标记录
          </div>
          <button type="button" class="btn btn-secondary btn-sm" style="margin-top: 8px" @click="resetFilters">
            重置筛选
          </button>
        </div>

        <div v-else class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th style="width: 38%">项目名称 / 文件</th>
                <th style="width: 120px">最高限价</th>
                <th style="width: 115px">开标截止</th>
                <th style="width: 165px">拆出要素</th>
                <th style="width: 155px">拆解时间</th>
                <th style="text-align: right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="rec in filteredRecords"
                :key="rec.unpack_id"
                class="clickable"
                @click="router.push(`/tender-unpack/${rec.unpack_id}`)"
              >
                <td>
                  <div style="font-weight: 600; color: var(--ink-primary); font-size: 14px">
                    {{ rec.project_name || rec.title }}
                  </div>
                  <div class="subtle" style="font-size: 12px; margin-top: 2px">
                    {{ rec.tender_code ? `${rec.tender_code} · ` : '' }}{{ rec.primary_filename }}
                    <span v-if="rec.tender_files.length > 1">（共 {{ rec.tender_files.length }} 份）</span>
                  </div>
                </td>
                <td class="num">{{ rec.ceiling_wan != null ? `${rec.ceiling_wan} 万` : '—' }}</td>
                <td class="mono subtle" style="font-size: 12.5px">{{ rec.bid_deadline_date || '—' }}</td>
                <td>
                  <template v-if="rec.status === 'running'">
                    <Tag color="processing">后台拆解中…</Tag>
                  </template>
                  <template v-else-if="rec.status === 'failed'">
                    <Tag color="red">拆解失败</Tag>
                  </template>
                  <template v-else>
                    <Tag color="red">{{ rec.disqualification_count }} 红线</Tag>
                    <Tag color="blue">{{ rec.scoring_count }} 评分</Tag>
                  </template>
                </td>
                <td class="mono subtle" style="font-size: 12.5px; white-space: nowrap">
                  {{ formatTime(rec.created_at) }}
                </td>
                <td style="text-align: right; white-space: nowrap" @click.stop>
                  <div style="display: inline-flex; gap: 6px; align-items: center">
                    <button
                      type="button"
                      class="btn btn-soft btn-sm"
                      @click="router.push(`/tender-unpack/${rec.unpack_id}`)"
                    >
                      {{ rec.status === 'running' ? '看进度' : '查看' }}
                    </button>
                    <a
                      v-if="rec.status !== 'running' && rec.status !== 'failed'"
                      class="btn btn-secondary btn-sm"
                      :href="api.tenderUnpackExportXlsxUrl(rec.unpack_id)"
                      download
                    >
                      Excel
                    </a>
                    <button
                      v-if="rec.status !== 'running' && rec.status !== 'failed'"
                      type="button"
                      class="btn btn-secondary btn-sm"
                      @click="goAuditWithUnpack(rec.unpack_id)"
                    >
                      去审标
                    </button>
                    <button
                      type="button"
                      class="btn btn-ghost btn-sm"
                      title="删除拆标记录"
                      aria-label="删除拆标记录"
                      @click="confirmDelete(rec)"
                    >
                      <Icon name="trash" :size="14" />
                    </button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- Create Unpack Modal -->
      <div v-if="showCreateModal" class="modal-backdrop" @click.self="closeCreateModal">
        <div class="modal-panel up-create-modal">
          <div class="modal-header">
            <h3 class="card-title">新建招标速拆</h3>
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
          <form class="up-modal-form" @submit.prevent="handleSubmit">
            <div class="modal-body stack-md up-modal-body">
              <input
                ref="fileInput"
                type="file"
                multiple
                accept=".pdf,.docx,.xlsx,.xlsm,.txt"
                style="display: none"
                @change="onFileChange"
              />
              <div
                class="up-dropzone"
                :class="{ over: dragOver, disabled: submitting }"
                @dragover.prevent="!submitting && (dragOver = true)"
                @dragleave="dragOver = false"
                @drop.prevent="!submitting && onDrop($event)"
                @click="!submitting && fileInput?.click()"
              >
                <Icon name="upload" :size="22" class="up-drop-ico" />
                <div class="up-drop-main">拖入或点击上传招标文件（支持主文件 + 工程量清单 + 补遗附件多选）</div>
                <div class="up-drop-sub">支持 PDF / Word (.docx) / Excel (.xlsx / .xlsm) / TXT，最多 15 份 · 后台异步拆解不惧切页刷新</div>
              </div>

              <div v-if="tenderFiles.length" class="up-file-list" style="margin-top: 0">
                <div v-for="(f, idx) in tenderFiles" :key="`${f.name}-${idx}`" class="up-file-chip">
                  <Tag :color="idx === 0 ? 'volcano' : 'default'">{{ idx === 0 ? '主件' : '附件' }}</Tag>
                  <span class="up-file-name">{{ f.name }}</span>
                  <span class="up-muted">{{ formatBytes(f.size) }}</span>
                  <button
                    v-if="idx > 0"
                    type="button"
                    class="up-mini-btn"
                    :disabled="submitting"
                    @click.stop="promoteMain(idx)"
                  >
                    设主件
                  </button>
                  <button
                    type="button"
                    class="up-mini-btn danger"
                    :disabled="submitting"
                    @click.stop="removeFile(idx)"
                  >
                    移除
                  </button>
                </div>
              </div>

              <div class="field">
                <label class="field-label" for="unpack-custom-title">自定义项目简称（可选）</label>
                <input
                  id="unpack-custom-title"
                  v-model="formTitle"
                  class="input"
                  type="text"
                  :disabled="submitting"
                  placeholder="留空自动取招标项目名"
                />
              </div>

              <div>
                <Checkbox v-model:checked="formRunOcr" :disabled="submitting">扫描页自动识图</Checkbox>
              </div>

              <!-- Live Real-Time Unpack Progress Panel -->
              <div
                v-if="submitting && liveProgress"
                class="up-progress-panel"
                style="margin-top: 0"
                role="status"
                aria-live="polite"
              >
                <div class="up-progress-head">
                  <div class="up-progress-title">
                    <span class="up-spinner" />
                    <span>{{ liveProgress.label || '正在拆解招标文件…' }}</span>
                  </div>
                  <div class="up-progress-meta">
                    <span class="up-progress-pct">{{ liveProgress.percent ?? 0 }}%</span>
                    <span class="up-progress-sep">·</span>
                    <span>已用 {{ formattedElapsed }}</span>
                  </div>
                </div>
                <div class="up-progress-bar">
                  <div
                    class="up-progress-fill"
                    :style="{ width: `${Math.max(4, Math.min(100, liveProgress.percent ?? 4))}%` }"
                  />
                </div>
                <div v-if="liveProgress.detail" class="up-progress-detail">{{ liveProgress.detail }}</div>
                <div v-if="liveProgress.steps?.length" class="up-step-grid">
                  <div
                    v-for="st in liveProgress.steps"
                    :key="st.key"
                    class="up-step-item"
                    :class="`is-${st.status}`"
                  >
                    <div class="up-step-top">
                      <span class="up-step-dot">
                        <Icon v-if="st.status === 'done'" name="check" :size="10" />
                        <span v-else-if="st.status === 'running'" class="up-step-pulse" />
                      </span>
                      <span class="up-step-name">{{ st.label }}</span>
                      <span class="up-step-badge">{{ progressStepBadge(st.status) }}</span>
                    </div>
                    <div v-if="st.detail" class="up-step-detail">{{ st.detail }}</div>
                  </div>
                </div>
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
                class="btn btn-primary"
                :disabled="submitting || !tenderFiles.length"
              >
                <span v-if="submitting" class="spinner" />
                <span>{{ submitting ? '正在深度拆解招标文件…' : '开始速拆并生成分工表' }}</span>
              </button>
            </div>
          </form>
        </div>
      </div>
    </template>
  </div>
</template>

<style scoped>
.unpack-page {
  max-width: 1220px;
  margin: 0 auto;
  padding: 20px 20px 44px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.up-header-row,
.up-top-intro {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
}
.up-crumb {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12.5px;
  color: #7c6f64;
  margin-bottom: 4px;
}
.up-back {
  color: #9f4a27;
  cursor: pointer;
}
.up-title {
  margin: 0;
  font-size: 21px;
  font-weight: 700;
  color: #241b15;
}
.up-subtitle {
  margin: 4px 0 0;
  font-size: 13px;
  color: #6d6157;
}
.up-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.up-btn-link {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 32px;
  padding: 0 14px;
  border-radius: 6px;
  font-size: 13.5px;
  font-weight: 500;
  color: #362a22;
  background: #ffffff;
  border: 1px solid #d9cdc1;
  text-decoration: none;
  cursor: pointer;
  transition: all 0.15s ease;
}
.up-btn-link:hover {
  color: #9f4a27;
  border-color: #c98f73;
  background: #fff9f5;
}
.up-upload-card,
.up-history-card,
.up-panel,
.up-summary-card {
  background: #ffffff;
  border: 1px solid #e7dfd6;
  border-radius: 12px;
  padding: 16px 18px;
}
.up-dropzone {
  border: 1.5px dashed #d2c3b4;
  background: #fcfaf7;
  border-radius: 10px;
  padding: 26px 16px;
  text-align: center;
  cursor: pointer;
  transition: border-color 0.15s, background 0.15s;
}
.up-dropzone:hover,
.up-dropzone.over {
  border-color: #b25432;
  background: #fdf6f1;
}
.up-drop-ico {
  color: #b25432;
  margin-bottom: 6px;
}
.up-drop-main {
  font-size: 14px;
  font-weight: 600;
  color: #2b211b;
}
.up-drop-sub {
  font-size: 12px;
  color: #7d7065;
  margin-top: 4px;
}
.up-file-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 12px;
}
.up-file-chip {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 10px;
  background: #faf6f1;
  border: 1px solid #ebe2d8;
  border-radius: 8px;
  font-size: 13px;
}
.up-file-name {
  flex: 1;
  font-weight: 500;
  color: #2c221b;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.up-mini-btn {
  border: none;
  background: transparent;
  color: #8c4627;
  font-size: 12px;
  cursor: pointer;
  padding: 2px 6px;
}
.up-mini-btn.danger {
  color: #c0392b;
}
.up-form-bar {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-top: 12px;
  flex-wrap: wrap;
}
.up-input,
.up-search {
  border: 1px solid #dcd1c5;
  border-radius: 8px;
  padding: 6px 10px;
  font-size: 13px;
  outline: none;
  background: #fff;
}
.up-input {
  flex: 1;
  min-width: 240px;
}
.up-search {
  width: 220px;
}
.up-summary-card {
  padding: 0;
  overflow: hidden;
}
.up-kpi-row {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  border-bottom: 1px solid #efe7de;
}
@media (max-width: 860px) {
  .up-kpi-row {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
.up-kpi-item {
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 4px;
  padding: 13px 16px;
  border-right: 1px solid #f0e8df;
  min-width: 0;
}
.up-kpi-item:last-child {
  border-right: none;
}
.up-kpi-k {
  font-size: 11.5px;
  color: #847466;
}
.up-kpi-v {
  font-size: 14.5px;
  font-weight: 700;
  color: #241b15;
  line-height: 1.35;
  overflow: hidden;
  text-overflow: ellipsis;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}
.up-kpi-v.accent {
  font-size: 17px;
  color: #b44a22;
}
.up-kpi-v.muted {
  color: #6d6055;
  font-weight: 600;
}
.up-meta-strip {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 16px;
  background: #fcfaf7;
  flex-wrap: wrap;
}
.up-meta-inline {
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
  min-width: 0;
}
.up-meta-pair {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  font-size: 12.5px;
  color: #362a21;
}
.up-meta-pair em {
  font-style: normal;
  color: #8a796b;
  font-size: 11.5px;
  flex-shrink: 0;
}
.up-meta-pair strong {
  font-weight: 600;
  color: #2a2019;
}
.up-expand-btn {
  border: none;
  background: transparent;
  color: #9f4a27;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  padding: 2px 4px;
  white-space: nowrap;
}
.up-expand-btn:hover {
  text-decoration: underline;
}
.up-meta-drawer {
  border-top: 1px dashed #e9dfd4;
  padding: 10px 16px 12px;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px 18px;
  background: #fffdfb;
}
@media (max-width: 860px) {
  .up-meta-drawer {
    grid-template-columns: 1fr;
  }
}
.up-drawer-row {
  display: flex;
  gap: 10px;
  font-size: 12.5px;
  line-height: 1.5;
  color: #362920;
}
.up-drawer-row span {
  width: 66px;
  flex-shrink: 0;
  color: #887769;
  font-weight: 600;
}
.up-risk-banner {
  background: #fff9f2;
  border: 1px solid #f2cfb0;
  border-radius: 11px;
  padding: 11px 15px;
}
.up-risk-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 8px;
}
.up-risk-head-l {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: #9a3412;
  font-size: 13px;
}
.up-risk-toggle {
  border: 1px solid #ebbfa0;
  background: #ffffff;
  color: #9a3412;
  border-radius: 999px;
  padding: 2px 10px;
  font-size: 11.5px;
  font-weight: 600;
  cursor: pointer;
}
.up-risk-toggle:hover {
  background: #fff1e5;
}
.up-risk-grid {
  margin: 0;
  padding: 0;
  list-style: none;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px 16px;
}
@media (max-width: 860px) {
  .up-risk-grid {
    grid-template-columns: 1fr;
  }
}
.up-risk-grid li {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  font-size: 12.5px;
  line-height: 1.48;
  color: #552f15;
}
.up-risk-num {
  width: 17px;
  height: 17px;
  border-radius: 50%;
  background: #f9dfc9;
  color: #9a3412;
  font-size: 11px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  margin-top: 2px;
}
.up-tabs {
  display: flex;
  gap: 8px;
  border-bottom: 1px solid #e7dfd6;
  padding-bottom: 8px;
  flex-wrap: wrap;
}
.up-tab {
  border: 1px solid transparent;
  background: transparent;
  padding: 7px 14px;
  border-radius: 8px;
  font-size: 13.5px;
  font-weight: 600;
  color: #5c5148;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.up-tab.active {
  background: #fff;
  border-color: #dfd3c6;
  color: #9f4a27;
}
.up-badge {
  font-size: 11.5px;
  padding: 1px 7px;
  border-radius: 999px;
  background: #f0e8df;
  color: #5a4c42;
}
.up-badge.danger {
  background: #fde8e8;
  color: #b91c1c;
}
.up-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.up-disqual-row {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 10px 12px;
  border: 1px solid #efe7de;
  border-radius: 8px;
  background: #fffdfb;
}
.up-disqual-row.done {
  opacity: 0.6;
}
.up-disqual-body {
  flex: 1;
}
.up-disqual-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 4px;
  flex-wrap: wrap;
}
.up-disqual-text {
  font-size: 13.5px;
  color: #241b15;
  line-height: 1.55;
}
.up-toolbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 10px;
  gap: 10px;
  flex-wrap: wrap;
}
.up-filter-pills {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.up-pill {
  border: 1px solid #dfd5ca;
  background: #faf7f3;
  padding: 4px 10px;
  border-radius: 999px;
  font-size: 12px;
  cursor: pointer;
  color: #594e45;
}
.up-pill.active {
  background: #9f4a27;
  border-color: #9f4a27;
  color: #fff;
}
.up-table-wrap {
  overflow-x: auto;
}
.up-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
.up-table th,
.up-table td {
  padding: 9px 10px;
  border-bottom: 1px solid #f0e9e1;
  text-align: left;
  vertical-align: top;
}
.up-table th {
  font-size: 12px;
  font-weight: 600;
  color: #71645a;
  background: #faf7f3;
}
.up-table td.num {
  font-weight: 600;
  color: #9f4a27;
  white-space: nowrap;
}
.up-grid-2 {
  display: grid;
  grid-template-columns: 1.1fr 1fr;
  gap: 14px;
}
@media (max-width: 900px) {
  .up-grid-2 {
    grid-template-columns: 1fr;
  }
}
.up-stack {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.up-subhead {
  margin: 0 0 10px;
  font-size: 14.5px;
  font-weight: 700;
  color: #2b211b;
}
.up-simple-list {
  list-style: none;
  padding: 0;
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.up-li-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 2px;
}
.up-kv {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  padding: 7px 0;
  border-bottom: 1px dashed #eee5dc;
  font-size: 13px;
}
.up-kv span {
  color: #7c6f64;
  white-space: nowrap;
}
.up-kv strong {
  text-align: right;
  color: #251c16;
}
.up-hist-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 12px;
  gap: 10px;
}
.up-hist-head h2 {
  margin: 0;
  font-size: 15px;
  font-weight: 700;
}
.up-row-title {
  font-weight: 600;
  color: #241b15;
  cursor: pointer;
}
.up-row-title:hover {
  color: #9f4a27;
}
.up-ops-cell {
  vertical-align: middle !important;
  white-space: nowrap;
}
.up-row-ops {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-wrap: nowrap;
  white-space: nowrap;
}
.up-op-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 26px;
  padding: 0 9px;
  border-radius: 6px;
  font-size: 12px;
  font-weight: 500;
  line-height: 1;
  color: #3d3129;
  background: #ffffff;
  border: 1px solid #dfd4c9;
  text-decoration: none;
  cursor: pointer;
  transition: all 0.15s ease;
}
.up-op-btn:hover {
  color: #9f4a27;
  border-color: #c98f73;
  background: #fff9f5;
}
.up-op-btn-accent {
  color: #9f4a27;
  border-color: #dfbaa6;
  background: #fff8f3;
}
.up-op-btn-accent:hover {
  color: #ffffff;
  border-color: #9f4a27;
  background: #9f4a27;
}
.up-op-btn-danger {
  color: #b91c1c;
  border-color: transparent;
  background: transparent;
  padding: 0 7px;
}
.up-op-btn-danger:hover {
  color: #991b1b;
  border-color: #f4c2c2;
  background: #fef2f2;
}
.up-muted {
  color: #7c6f64;
}
.up-empty {
  padding: 28px 12px;
  text-align: center;
  color: #84776c;
  font-size: 13px;
}
/* Live Progress Panel */
.up-progress-panel {
  margin-top: 14px;
  padding: 14px 16px;
  border-radius: 12px;
  background: linear-gradient(180deg, #fffbf7 0%, #fcf6ef 100%);
  border: 1px solid #ebd7c5;
}
.up-progress-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
.up-progress-title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 13.5px;
  font-weight: 700;
  color: #2b1d14;
}
.up-spinner {
  width: 14px;
  height: 14px;
  border-radius: 50%;
  border: 2px solid #e7c9b3;
  border-top-color: #b4532a;
  animation: up-spin 0.8s linear infinite;
  display: inline-block;
  flex-shrink: 0;
}
@keyframes up-spin {
  to {
    transform: rotate(360deg);
  }
}
.up-progress-meta {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12.5px;
  color: #7c6655;
}
.up-progress-pct {
  font-weight: 700;
  color: #b4532a;
}
.up-progress-sep {
  opacity: 0.5;
}
.up-progress-bar {
  margin-top: 10px;
  height: 7px;
  border-radius: 999px;
  background: #efe3d6;
  overflow: hidden;
}
.up-progress-fill {
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, #c66235 0%, #a84722 100%);
  transition: width 0.4s ease;
}
.up-progress-detail {
  margin-top: 8px;
  font-size: 12.5px;
  color: #6b5849;
}
.up-step-grid {
  margin-top: 12px;
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
}
@media (max-width: 900px) {
  .up-step-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
.up-step-item {
  padding: 9px 10px;
  border-radius: 9px;
  background: #ffffff;
  border: 1px solid #eadfd4;
}
.up-step-item.is-running {
  border-color: #d98d64;
  background: #fff8f2;
}
.up-step-item.is-done {
  border-color: #bfe3cb;
  background: #f6fdf8;
}
.up-step-top {
  display: flex;
  align-items: center;
  gap: 6px;
}
.up-step-dot {
  width: 14px;
  height: 14px;
  border-radius: 50%;
  background: #ece3da;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  color: #166534;
}
.up-step-item.is-done .up-step-dot {
  background: #dcfce7;
}
.up-step-item.is-running .up-step-dot {
  background: #fde4d4;
}
.up-step-pulse {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #b4532a;
}
.up-step-name {
  font-size: 12px;
  font-weight: 600;
  color: #2b1d14;
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.up-step-badge {
  font-size: 11px;
  color: #8a7768;
  flex-shrink: 0;
}
.up-step-item.is-running .up-step-badge {
  color: #b4532a;
  font-weight: 600;
}
.up-step-item.is-done .up-step-badge {
  color: #15803d;
  font-weight: 600;
}
.up-step-detail {
  margin-top: 4px;
  font-size: 11.5px;
  color: #7c6b5d;
  line-height: 1.35;
}
.up-failed-box {
  border-color: #f3c1be;
  background: #fff7f6;
  color: #8c231c;
}
.up-failed-box p {
  margin: 6px 0 12px;
  font-size: 13px;
}
.up-conflict-banner {
  background: #fef2f2;
  border: 1px solid #fecaca;
  border-radius: 10px;
  padding: 11px 15px;
  color: #991b1b;
}
.up-conflict-head {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  margin-bottom: 6px;
}
.up-conflict-item {
  font-size: 12.5px;
  line-height: 1.5;
  margin-top: 3px;
}
.up-loc-chip {
  font-size: 11.5px;
  padding: 1px 7px;
  border-radius: 999px;
  background: #f5efe8;
  color: #725d4e;
  border: 1px solid #e6dacd;
}
.up-quote-line {
  margin-top: 5px;
  padding: 5px 9px;
  border-left: 2px solid #dfcab6;
  background: #faf7f3;
  color: #6b5a4d;
  font-size: 12px;
  line-height: 1.45;
  border-radius: 0 6px 6px 0;
}
.up-score-check {
  display: flex;
  align-items: center;
  gap: 8px;
}
.up-score-groups {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 12px;
}
.up-sg-pill {
  font-size: 12px;
  padding: 3px 10px;
  border-radius: 999px;
  background: #faf6f1;
  border: 1px solid #e8dfd4;
  color: #4f4238;
}
.up-row-done {
  opacity: 0.52;
  text-decoration: line-through;
}
/* Decision Brief Modal */
.up-brief {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.up-brief-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
.up-brief-title {
  font-size: 16px;
  font-weight: 700;
  color: #241b15;
}
.up-brief-nums {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
  background: #faf6f1;
  border: 1px solid #ebe1d6;
  border-radius: 10px;
  padding: 10px 12px;
}
@media (max-width: 680px) {
  .up-brief-nums {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
.up-brief-nums div {
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.up-brief-nums span {
  font-size: 11.5px;
  color: #827265;
}
.up-brief-nums strong {
  font-size: 13.5px;
  color: #261c16;
}
.up-brief-score {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 12px;
  border-radius: 8px;
  background: #f5f9ff;
  border: 1px solid #d7e6fb;
  font-size: 12.5px;
  color: #1f3b61;
}
.up-brief-score span {
  color: #4b6c94;
  font-weight: 600;
  flex-shrink: 0;
}
.up-brief-sec h4 {
  margin: 0 0 8px;
  font-size: 13.5px;
  font-weight: 700;
  color: #241b15;
}
.up-gate-list {
  display: flex;
  flex-direction: column;
  gap: 7px;
  max-height: 310px;
  overflow-y: auto;
  padding-right: 4px;
}
.up-gate-item {
  padding: 8px 10px;
  border-radius: 8px;
  background: #fffdfb;
  border: 1px solid #ece3d9;
}
.up-gate-top {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  font-size: 13px;
  color: #241b15;
  line-height: 1.45;
}
.up-gate-impact {
  margin-top: 4px;
  font-size: 12px;
  color: #7c6758;
}
.up-dropzone.disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
.up-create-modal {
  max-width: 740px;
}
.up-modal-form {
  display: flex;
  flex-direction: column;
  min-height: 0;
  flex: 1;
  overflow: hidden;
}
.up-modal-body .up-step-grid {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}
.up-brief-risks {
  margin: 0;
  padding-left: 18px;
  font-size: 12.5px;
  line-height: 1.55;
  color: #5c3317;
}
</style>
