<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { Button, Modal, Tag } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type {
  CompressBidResponse,
  DeliveryToolRecordSummary,
  DeliveryToolType,
  DualCompareResponse,
  WpsDeliverResponse,
} from '@/api/types';
import Icon from '@/components/Icon.vue';
import { useToast } from '@/stores/toast';
import { formatBytes, formatTime } from '@/utils/format';

const { success, error, info } = useToast();

const activeTab = ref<'dual' | 'wps_slim'>('dual');

// Shared live elapsed timer for long-running local delivery tool operations
const busyElapsedSec = ref(0);
let busyClock: ReturnType<typeof setInterval> | null = null;
function startBusyClock() {
  stopBusyClock();
  busyElapsedSec.value = 0;
  busyClock = setInterval(() => {
    busyElapsedSec.value += 1;
  }, 1000);
}
function stopBusyClock() {
  if (busyClock !== null) {
    clearInterval(busyClock);
    busyClock = null;
  }
}
const formattedBusyElapsed = computed(() => {
  const mm = String(Math.floor(busyElapsedSec.value / 60)).padStart(2, '0');
  const ss = String(busyElapsedSec.value % 60).padStart(2, '0');
  return `${mm}:${ss}`;
});
onBeforeUnmount(() => stopBusyClock());

// 1. Dual Compare (Word Final vs Stamped PDF)
const dualWord = ref<File | null>(null);
const dualPdf = ref<File | null>(null);
const dualLoading = ref(false);
const dualResult = ref<DualCompareResponse | null>(null);
let dualReqSeq = 0;

function clearDualDisplay() {
  dualResult.value = null;
  activeHistoryRecordId.value = '';
  loadingReportId.value = '';
}

function handleDualWordPick(ev: Event) {
  pickSingle(ev, (f) => {
    dualReqSeq += 1;
    dualLoading.value = false;
    stopBusyClock();
    clearDualDisplay();
    dualWord.value = f;
  });
}

function handleDualPdfPick(ev: Event) {
  pickSingle(ev, (f) => {
    dualReqSeq += 1;
    dualLoading.value = false;
    stopBusyClock();
    clearDualDisplay();
    dualPdf.value = f;
  });
}

async function handleDualCompare() {
  if (!dualWord.value || !dualPdf.value) {
    error('请同时选择 Word 定稿 (.docx) 和 盖章扫描 PDF (.pdf)');
    return;
  }
  const reqSeq = ++dualReqSeq;
  clearDualDisplay();
  dualLoading.value = true;
  startBusyClock();
  try {
    const res = await api.runDualCompare(dualWord.value, dualPdf.value);
    if (reqSeq !== dualReqSeq) return;
    dualResult.value = res;
    activeHistoryRecordId.value = res.record_id || '';
    success('双稿比对与红章检测已完成，结果仅供人工辅助核对');
    void loadHistory();
  } catch (err) {
    if (reqSeq !== dualReqSeq) return;
    clearDualDisplay();
    error(err instanceof ApiError ? err.message : '双稿比对失败');
  } finally {
    if (reqSeq === dualReqSeq) {
      stopBusyClock();
      dualLoading.value = false;
    }
  }
}

// 2A. WPS Field Refresh & Delivery PDF
const wpsFile = ref<File | null>(null);
const wpsLoading = ref(false);
const wpsResult = ref<WpsDeliverResponse | null>(null);
let wpsReqSeq = 0;

function wpsResultHasErrors(res: WpsDeliverResponse): boolean {
  return res.status === 'warning' || (res.field_errors?.length ?? 0) > 0;
}

function handleWpsFilePick(ev: Event) {
  pickSingle(ev, (f) => {
    wpsReqSeq += 1;
    wpsLoading.value = false;
    stopBusyClock();
    wpsResult.value = null;
    wpsFile.value = f;
  });
}

async function handleWpsDeliver() {
  if (!wpsFile.value) {
    error('请先选择待刷域的 Word (.docx) 文件');
    return;
  }
  const reqSeq = ++wpsReqSeq;
  wpsResult.value = null;
  wpsLoading.value = true;
  startBusyClock();
  try {
    const res = await api.runWpsDeliver(wpsFile.value);
    if (reqSeq !== wpsReqSeq) return;
    wpsResult.value = res;
    if (res.status === 'refreshed' && !wpsResultHasErrors(res)) {
      info('WPS 目录已刷新并导出目录更新版 PDF，请人工复核域与页码');
    } else if (wpsResultHasErrors(res)) {
      error(`WPS 域核验发现 ${res.field_errors?.length ?? 0} 处域错，请下载文件后按页号人工修正`);
    } else {
      error(res.error_reason || 'WPS 刷域节点不可用');
    }
    void loadHistory();
  } catch (err) {
    if (reqSeq !== wpsReqSeq) return;
    wpsResult.value = null;
    error(err instanceof ApiError ? err.message : 'WPS 刷域导出失败');
  } finally {
    if (reqSeq === wpsReqSeq) {
      stopBusyClock();
      wpsLoading.value = false;
    }
  }
}

// 2B. Bid File Slimmer (.docx / .pdf)
const slimFile = ref<File | null>(null);
const slimPreset = ref<'balanced' | 'strong' | 'hq'>('balanced');
const slimLoading = ref(false);
const slimResult = ref<CompressBidResponse | null>(null);
const slimNoGain = computed(() => {
  const r = slimResult.value;
  if (!r) return false;
  return Number(r.saved_bytes ?? 0) <= 0 || Number(r.saved_pct ?? 0) <= 0;
});
let slimReqSeq = 0;

function handleSlimFilePick(ev: Event) {
  pickSingle(ev, (f) => {
    slimReqSeq += 1;
    slimLoading.value = false;
    stopBusyClock();
    slimResult.value = null;
    slimFile.value = f;
  });
}

async function handleCompress() {
  if (!slimFile.value) {
    error('请先选择需瘦身的 Word 或 PDF 标书');
    return;
  }
  const opts =
    slimPreset.value === 'strong'
      ? { maxEdge: 1400, jpegQuality: 74 }
      : slimPreset.value === 'hq'
        ? { maxEdge: 2200, jpegQuality: 88 }
        : { maxEdge: 1800, jpegQuality: 82 };
  const reqSeq = ++slimReqSeq;
  slimResult.value = null;
  slimLoading.value = true;
  startBusyClock();
  try {
    const res = await api.runBidCompress(slimFile.value, opts);
    if (reqSeq !== slimReqSeq) return;
    slimResult.value = res;
    if (res.saved_bytes <= 0 || res.saved_pct <= 0) {
      info('已尝试重压，当前文件暂无可压缩空间（体积未降）');
    } else {
      success(`瘦身完成，体积减少 ${res.saved_pct}%，请人工复核后使用`);
    }
    void loadHistory();
  } catch (err) {
    if (reqSeq !== slimReqSeq) return;
    slimResult.value = null;
    error(err instanceof ApiError ? err.message : '文件瘦身失败');
  } finally {
    if (reqSeq === slimReqSeq) {
      stopBusyClock();
      slimLoading.value = false;
    }
  }
}

function pickSingle(ev: Event, setter: (f: File) => void) {
  const input = ev.target as HTMLInputElement;
  if (input.files && input.files[0]) {
    setter(input.files[0]);
  }
  input.value = '';
}

// 3. Persistent History Records
const historyRecords = ref<DeliveryToolRecordSummary[]>([]);
const historyLoading = ref(false);
const historyError = ref('');
const historyTypeFilter = ref<'all' | DeliveryToolType>('all');
const historySearch = ref('');
const loadingReportId = ref('');
const activeHistoryRecordId = ref('');

const filteredHistory = computed(() => {
  const q = historySearch.value.trim().toLowerCase();
  return historyRecords.value.filter((rec) => {
    if (historyTypeFilter.value !== 'all' && rec.tool_type !== historyTypeFilter.value) return false;
    if (!q) return true;
    return rec.title.toLowerCase().includes(q) || toolTypeLabel(rec.tool_type).includes(q);
  });
});

function resetHistoryFilters() {
  historyTypeFilter.value = 'all';
  historySearch.value = '';
}

function toolTypeLabel(t: DeliveryToolType): string {
  if (t === 'dual_compare') return '双稿比对';
  if (t === 'wps_deliver') return 'WPS 刷目录';
  return '体积瘦身';
}

function toolTypeColor(t: DeliveryToolType): string {
  if (t === 'dual_compare') return 'blue';
  if (t === 'wps_deliver') return 'purple';
  return 'orange';
}

function isWpsHistoryWarning(rec: DeliveryToolRecordSummary): boolean {
  if (rec.tool_type !== 'wps_deliver') return false;
  return rec.status === 'warning' || (rec.status === 'completed' && Number(rec.summary?.field_errors_count ?? 0) > 0);
}

function recordSummaryText(rec: DeliveryToolRecordSummary): string {
  const s = rec.summary || {};
  if (rec.tool_type === 'dual_compare') {
    const pages = s.pdf_pages ?? 0;
    const stamped = s.stamped_pages_count ?? 0;
    const miss = s.missing_seal_count ?? 0;
    const blank = s.blank_pages_count ?? 0;
    const amtDiff = s.amount_diff_count ?? 0;
    const headDiff = s.missing_headings_count ?? 0;
    const pureScan = Boolean(s.pdf_is_pure_scan);
    const parts = [`${pages} 页`, `红章 ${stamped} 页`];
    if (miss > 0) parts.push(`漏章 ${miss} 处`);
    if (blank > 0) parts.push(`空白 ${blank} 页`);
    if (amtDiff > 0) parts.push(`金额差异 ${amtDiff} 处`);
    if (headDiff > 0) parts.push(`缺章 ${headDiff} 处`);
    if (pureScan) parts.push('金额未核');
    if (miss === 0 && blank === 0 && amtDiff === 0 && headDiff === 0) {
      parts.push(pureScan ? '仅自动规则辅助筛查，请人工复核' : '自动规则未见异常，请人工复核');
    }
    return parts.join(' · ');
  }
  if (rec.tool_type === 'wps_deliver') {
    if (rec.status === 'failed') return String(s.error_reason || 'WPS 刷域未完成');
    const pages = s.page_count ?? 0;
    const toc = s.toc_entry_count != null ? `目录 ${s.toc_entry_count} 条` : '';
    const errs = s.field_errors_count ?? 0;
    if (isWpsHistoryWarning(rec)) {
      return [pages ? `${pages} 页` : '', toc, errs > 0 ? `${errs} 处域错待修正` : String(s.error_reason || '存在域错待人工修正')].filter(Boolean).join(' · ');
    }
    return [pages ? `${pages} 页` : '', toc, errs > 0 ? `${errs} 处域错待修正` : '未检出域错，请人工复核'].filter(Boolean).join(' · ');
  }
  const orig = Number(s.original_bytes || 0);
  const comp = Number(s.compressed_bytes || 0);
  const pctNum = Number(s.saved_pct ?? 0);
  const delta = pctNum > 0 ? ` (-${s.saved_pct}%)` : '（体积未降）';
  const imgs = s.images_seen ? `重压 ${s.images_compressed ?? 0}/${s.images_seen} 图` : '';
  return [`${formatBytes(orig)} → ${formatBytes(comp)}${delta}`, imgs].filter(Boolean).join(' · ');
}

async function loadHistory() {
  historyLoading.value = true;
  historyError.value = '';
  try {
    const res = await api.listDeliveryToolRecords();
    historyRecords.value = res.items || [];
  } catch (err) {
    historyError.value = err instanceof ApiError ? `历史处理记录加载失败：${err.message}。请点击重试。` : '历史处理记录加载失败，请点击重试。';
  } finally {
    historyLoading.value = false;
  }
}

async function openDualCompareRecord(rec: DeliveryToolRecordSummary) {
  if (loadingReportId.value) return;
  const reqSeq = ++dualReqSeq;
  dualLoading.value = false;
  stopBusyClock();
  clearDualDisplay();
  loadingReportId.value = rec.record_id;
  try {
    const detail = await api.getDeliveryToolRecord(rec.record_id);
    if (reqSeq !== dualReqSeq) return;
    if (detail.result && detail.result.summary) {
      dualResult.value = { ...(detail.result as DualCompareResponse), record_id: rec.record_id };
      activeHistoryRecordId.value = rec.record_id;
      activeTab.value = 'dual';
      window.scrollTo({ top: 0, behavior: 'smooth' });
      success(`已加载历史双稿比对报告：${rec.title}（仅供人工辅助核对）`);
    } else {
      error('该条记录未包含完整报告数据');
    }
  } catch (err) {
    if (reqSeq !== dualReqSeq) return;
    error(err instanceof ApiError ? err.message : '加载历史比对报告失败');
  } finally {
    if (loadingReportId.value === rec.record_id) loadingReportId.value = '';
  }
}

function confirmDeleteRecord(rec: DeliveryToolRecordSummary) {
  Modal.confirm({
    title: '删除此条处理记录？',
    content: `将移除「${rec.title}」的记录，并同步清理服务端暂存的目录更新/瘦身结果文件以释放空间。`,
    okText: '确认删除',
    okButtonProps: { danger: true },
    cancelText: '取消',
    async onOk() {
      await api.deleteDeliveryToolRecord(rec.record_id);
      if (activeHistoryRecordId.value === rec.record_id || dualResult.value?.record_id === rec.record_id) {
        activeHistoryRecordId.value = '';
        dualResult.value = null;
      }
      if (wpsResult.value?.record_id === rec.record_id) {
        wpsResult.value = null;
      }
      if (slimResult.value?.record_id === rec.record_id) {
        slimResult.value = null;
      }
      success('已删除处理记录');
      await loadHistory();
    },
  });
}

function wpsOutputHref(kind: 'docx' | 'pdf'): string {
  const res = wpsResult.value;
  if (!res) return '#';
  if (res.record_id && res.outputs?.some((o) => o.output_id === kind && o.available)) {
    return api.deliveryToolRecordOutputUrl(res.record_id, kind);
  }
  const tok = kind === 'docx' ? res.docx_download_id : res.pdf_download_id;
  return tok ? api.deliveryToolDownloadUrl(tok) : '#';
}

function slimOutputHref(): string {
  const res = slimResult.value;
  if (!res) return '#';
  if (res.record_id && res.outputs?.some((o) => o.output_id === 'compressed' && o.available)) {
    return api.deliveryToolRecordOutputUrl(res.record_id, 'compressed');
  }
  return api.deliveryToolDownloadUrl(res.download_id);
}

onMounted(() => {
  void loadHistory();
});
</script>

<template>
  <div class="tools-page">
    <div class="tl-head">
      <div>
        <h1 class="tl-title">交标最后一公里工具箱</h1>
        <p class="tl-sub">全部纯本地确定性执行（¥0 费用）：盖章扫描双稿比对、WPS 刷目录导 PDF、超大标书瘦身。</p>
      </div>
    </div>

    <div class="tl-tabs">
      <button type="button" class="tl-tab" :class="{ active: activeTab === 'dual' }" @click="activeTab = 'dual'">
        <Icon name="diff" :size="14" />
        盖章扫描 vs Word 双稿比对
      </button>
      <button type="button" class="tl-tab" :class="{ active: activeTab === 'wps_slim' }" @click="activeTab = 'wps_slim'">
        <Icon name="package" :size="14" />
        WPS 刷目录导 PDF & 体积瘦身
      </button>
    </div>

    <!-- Tab 1: Dual Draft Compare -->
    <div v-if="activeTab === 'dual'" class="tl-stack">
      <div class="tl-card">
        <div class="tl-grid-2">
          <label class="tl-box">
            <input type="file" accept=".docx" style="display: none" @change="handleDualWordPick" />
            <div class="tl-box-k">01 · Word 定稿（.docx）</div>
            <div class="tl-box-v">{{ dualWord ? `${dualWord.name} (${formatBytes(dualWord.size)})` : '点击选择盖章前最终 Word 定稿' }}</div>
          </label>
          <label class="tl-box">
            <input type="file" accept=".pdf" style="display: none" @change="handleDualPdfPick" />
            <div class="tl-box-k">02 · 盖章扫描终稿（.pdf）</div>
            <div class="tl-box-v">{{ dualPdf ? `${dualPdf.name} (${formatBytes(dualPdf.size)})` : '点击选择打印盖章后扫描的 PDF' }}</div>
          </label>
        </div>
        <div class="tl-bar">
          <span class="tl-muted">辅助检测每页红色公章、骑缝章、空白页、疑似漏盖红章页、缺失章节及可提取文本中的大写金额差异。</span>
          <Button type="primary" :loading="dualLoading" :disabled="!dualWord || !dualPdf" @click="handleDualCompare">
            开始双稿比对
          </Button>
        </div>
        <div v-if="dualLoading" class="tl-busy-strip" role="status">
          <div class="tl-busy-top">
            <span><i class="tl-spin" /> 正在上传并逐页渲染扫描 PDF 检测红章、骑缝章、空白页与双稿差异…</span>
            <span class="tl-busy-time">已用 {{ formattedBusyElapsed }}</span>
          </div>
          <div class="tl-busy-bar"><div class="tl-busy-indet" /></div>
        </div>
      </div>

      <template v-if="dualResult">
        <div v-if="dualResult.summary.pdf_is_pure_scan" class="tl-card">
          <div class="tl-err-text">纯图扫描正文金额不可比：大写金额未核，请人工逐页核对原件。本工具仅作人工辅助，不代表通过或交标结论。</div>
        </div>
        <div class="tl-metrics">
          <div class="tl-metric">
            <span>PDF 总页数</span>
            <strong>{{ dualResult.summary.pdf_pages }} 页</strong>
          </div>
          <div class="tl-metric">
            <span>检出红章页</span>
            <strong class="ok">{{ dualResult.summary.stamped_pages_count }} 页</strong>
          </div>
          <div class="tl-metric">
            <span>检出骑缝章</span>
            <strong>{{ dualResult.summary.riding_seal_pages_count }} 页</strong>
          </div>
          <div class="tl-metric">
            <span>疑似漏盖红章</span>
            <strong :class="{ bad: dualResult.summary.missing_seal_count > 0 }">{{ dualResult.summary.missing_seal_count }} 处</strong>
          </div>
          <div class="tl-metric">
            <span>空白 / 漏扫页</span>
            <strong :class="{ warn: dualResult.summary.blank_pages_count > 0 }">{{ dualResult.summary.blank_pages_count }} 页</strong>
          </div>
          <div class="tl-metric">
            <span>大写金额差异</span>
            <strong v-if="dualResult.summary.pdf_is_pure_scan" class="warn">未核（纯图不可比）</strong>
            <strong v-else :class="{ bad: dualResult.summary.amount_diff_count > 0 }">
              {{ dualResult.summary.amount_diff_count }} 处
            </strong>
          </div>
          <div class="tl-metric">
            <span>缺失章节</span>
            <strong v-if="dualResult.summary.pdf_is_pure_scan" class="warn">未核（纯图不可比）</strong>
            <strong v-else :class="{ bad: dualResult.summary.missing_headings_count > 0 }">
              {{ dualResult.summary.missing_headings_count }} 处
            </strong>
          </div>
        </div>

        <div class="tl-card">
          <h3 class="tl-h3">辅助核对提示与异常明细（{{ dualResult.findings.length }}）</h3>
          <div v-if="!dualResult.findings.length" class="tl-ok-box">
            <template v-if="dualResult.summary.pdf_is_pure_scan">
              自动规则未检出漏章、空白页、缺章等异常；纯图扫描正文的大写金额不可比、未核，请人工逐页核对原件。结果仅供人工辅助核对，不代表通过或交标结论。
            </template>
            <template v-else>
              自动规则未检出漏章、空白页、缺章或大写金额差异；结果仅供人工辅助核对，请结合原件复核，不代表通过或交标结论。
            </template>
          </div>
          <div v-else class="tl-findings">
            <div v-for="(f, idx) in dualResult.findings" :key="idx" class="tl-finding" :class="f.severity">
              <div class="tl-f-top">
                <Tag :color="f.severity === 'blocker' ? 'red' : f.severity === 'warning' ? 'orange' : 'blue'">
                  {{ f.severity === 'blocker' ? '红线阻断' : f.severity === 'warning' ? '预警' : '提示' }}
                </Tag>
                <strong>{{ f.title }}</strong>
                <span class="tl-muted">{{ f.location }}</span>
              </div>
              <div class="tl-f-detail">{{ f.detail }}</div>
              <div class="tl-f-sug">建议：{{ f.suggestion }}</div>
            </div>
          </div>
        </div>

        <div class="tl-card">
          <h3 class="tl-h3">逐页红章与扫描状态总览（悬停查看页摘录）</h3>
          <div class="tl-legend">
            <span><i class="dot sealed" /> 检出红章</span>
            <span><i class="dot missing" /> 疑似漏盖红章</span>
            <span><i class="dot blank" /> 空白页</span>
            <span><i class="dot plain" /> 普通页</span>
          </div>
          <div class="tl-page-grid">
            <div
              v-for="pg in dualResult.pages"
              :key="pg.page"
              class="tl-pg-cell"
              :class="{
                missing: pg.missing_seal,
                blank: pg.is_blank,
                sealed: !pg.missing_seal && pg.has_red_seal,
              }"
              :title="`第 ${pg.page} 页 · ${pg.has_red_seal ? '已检出红章' : '无红章'}${pg.has_riding_seal ? '（含骑缝章）' : ''} · ${pg.excerpt}`"
            >
              P{{ pg.page }}
            </div>
          </div>
        </div>
      </template>
    </div>

    <!-- Tab 2: WPS Field Refresh + Bid Slimmer -->
    <div v-else class="tl-grid-2">
      <div class="tl-card">
        <h3 class="tl-h3">WPS 一键刷目录并导出 Word / PDF</h3>
        <p class="tl-muted" style="margin-top: 0">自动更新 Word 目录、PAGEREF 页码与域引用，核验域错误并导出 Word + PDF；如检出域错将保留下载供人工修正，结果仅供人工辅助核对。</p>
        <label class="tl-box">
          <input type="file" accept=".docx" style="display: none" @change="handleWpsFilePick" />
          <div class="tl-box-k">选择 Word 标书（.docx）</div>
          <div class="tl-box-v">{{ wpsFile ? `${wpsFile.name} (${formatBytes(wpsFile.size)})` : '点击选择 .docx 文件' }}</div>
        </label>
        <div class="tl-bar">
          <span />
          <Button type="primary" :loading="wpsLoading" :disabled="!wpsFile" @click="handleWpsDeliver">
            刷目录并导出 PDF
          </Button>
        </div>
        <div v-if="wpsLoading" class="tl-busy-strip" role="status">
          <div class="tl-busy-top">
            <span><i class="tl-spin" /> 正在调用 WPS 刷新目录页码、核验域错误并导出 Word / PDF（大文件约需 20～90 秒）…</span>
            <span class="tl-busy-time">已用 {{ formattedBusyElapsed }}</span>
          </div>
          <div class="tl-busy-bar"><div class="tl-busy-indet" /></div>
        </div>

        <div v-if="wpsResult" class="tl-result-box">
          <template v-if="wpsResult.status === 'refreshed' || wpsResult.status === 'warning'">
            <div class="tl-res-line">
              <Tag :color="wpsResultHasErrors(wpsResult) ? 'orange' : 'blue'">
                {{ wpsResultHasErrors(wpsResult) ? '检出域错，待人工修正' : '已完成刷新，请人工复核' }}
              </Tag>
              <strong>共 {{ wpsResult.page_count }} 页</strong>
              <span v-if="wpsResult.toc_entry_count != null" class="tl-muted">· 目录 {{ wpsResult.toc_entry_count }} 条</span>
              <Tag :color="wpsResultHasErrors(wpsResult) ? 'red' : 'green'">
                {{ (wpsResult.field_errors?.length ?? 0) ? `${wpsResult.field_errors.length} 处域错` : (wpsResultHasErrors(wpsResult) ? '域核验异常' : '未检出域错') }}
              </Tag>
            </div>
            <div v-if="wpsResultHasErrors(wpsResult)" class="tl-err-text" style="margin-top: 8px">
              <div>
                发现 {{ wpsResult.field_errors?.length ?? 0 }} 处域错，未通过域核验，请下载文件后按页号人工修正：
              </div>
              <ul v-if="wpsResult.field_errors?.length" style="margin: 4px 0 0; padding-left: 18px">
                <li v-for="(fe, idx) in wpsResult.field_errors" :key="idx">
                  第 {{ fe.page }} 页：{{ fe.snippet }}
                </li>
              </ul>
              <div v-else>{{ wpsResult.error_reason || 'WPS 域核验异常，请人工检查目录与页码域' }}</div>
            </div>
            <div class="tl-dl-row">
              <a
                v-if="wpsResult.docx_download_id"
                class="tl-btn"
                :href="wpsOutputHref('docx')"
                download
              >
                <Icon name="download" :size="13" />
                <span>{{ wpsResultHasErrors(wpsResult) ? '下载待修正 Word' : '下载已刷域 Word' }} ({{ formatBytes(wpsResult.refreshed_docx_bytes || 0) }})</span>
              </a>
              <a
                v-if="wpsResult.pdf_download_id"
                class="tl-btn tl-btn-primary"
                :href="wpsOutputHref('pdf')"
                download
              >
                <Icon name="download" :size="13" />
                <span>{{ wpsResultHasErrors(wpsResult) ? '下载待修正 PDF' : '下载 PDF' }} ({{ formatBytes(wpsResult.refreshed_pdf_bytes || 0) }})</span>
              </a>
            </div>
          </template>
          <div v-else class="tl-err-text">{{ wpsResult.error_reason || 'WPS 刷域节点未连接' }}</div>
        </div>
      </div>

      <div class="tl-card">
        <h3 class="tl-h3">标书体积瘦身（解决 50MB / 100MB 上传超限）</h3>
        <p class="tl-muted" style="margin-top: 0">自动重压 Word/PDF 中超大贴图与截图，保持文字和红章清晰可读，压缩超大文件体积以便上传。</p>
        <label class="tl-box">
          <input type="file" accept=".docx,.pdf" style="display: none" @change="handleSlimFilePick" />
          <div class="tl-box-k">选择超大标书（.docx / .pdf）</div>
          <div class="tl-box-v">{{ slimFile ? `${slimFile.name} (${formatBytes(slimFile.size)})` : '点击选择需压缩的文件' }}</div>
        </label>
        <div class="tl-preset-row">
          <button type="button" class="tl-pill" :class="{ active: slimPreset === 'hq' }" @click="slimPreset = 'hq'">高清（2200px）</button>
          <button type="button" class="tl-pill" :class="{ active: slimPreset === 'balanced' }" @click="slimPreset = 'balanced'">平衡推荐（1800px）</button>
          <button type="button" class="tl-pill" :class="{ active: slimPreset === 'strong' }" @click="slimPreset = 'strong'">强力瘦身（1400px）</button>
        </div>
        <div class="tl-bar">
          <span />
          <Button type="primary" :loading="slimLoading" :disabled="!slimFile" @click="handleCompress">
            开始压缩瘦身
          </Button>
        </div>
        <div v-if="slimLoading" class="tl-busy-strip" role="status">
          <div class="tl-busy-top">
            <span><i class="tl-spin" /> 正在逐张重压内嵌扫描图并重组 OOXML / PDF 打包…</span>
            <span class="tl-busy-time">已用 {{ formattedBusyElapsed }}</span>
          </div>
          <div class="tl-busy-bar"><div class="tl-busy-indet" /></div>
        </div>

        <div v-if="slimResult" class="tl-result-box">
          <div class="tl-res-line">
            <Tag :color="slimNoGain ? 'orange' : 'green'">
              {{ slimNoGain ? '体积未降（0%）' : `减少 ${slimResult.saved_pct}%` }}
            </Tag>
            <strong>{{ formatBytes(slimResult.original_bytes) }} → {{ formatBytes(slimResult.compressed_bytes) }}</strong>
            <span class="tl-muted">（已重压 {{ slimResult.images_compressed }}/{{ slimResult.images_seen }} 张图）</span>
          </div>
          <div class="tl-dl-row">
            <a class="tl-btn tl-btn-primary" :href="slimOutputHref()" download>
              <Icon name="download" :size="13" />
              <span>下载瘦身版文件（{{ slimResult.output_filename }}）</span>
            </a>
          </div>
        </div>
      </div>
    </div>

    <!-- Persistent History Table (All Delivery Tools) -->
    <div class="tl-card">
      <div class="tl-hist-head">
        <div class="tl-hist-title-group">
          <h2 class="tl-hist-title">历史处理记录（{{ historyRecords.length }}）</h2>
          <div class="tl-hist-filters">
            <button
              type="button"
              class="tl-pill"
              :class="{ active: historyTypeFilter === 'all' }"
              @click="historyTypeFilter = 'all'"
            >
              全部
            </button>
            <button
              type="button"
              class="tl-pill"
              :class="{ active: historyTypeFilter === 'dual_compare' }"
              @click="historyTypeFilter = 'dual_compare'"
            >
              双稿比对
            </button>
            <button
              type="button"
              class="tl-pill"
              :class="{ active: historyTypeFilter === 'wps_deliver' }"
              @click="historyTypeFilter = 'wps_deliver'"
            >
              WPS 刷目录
            </button>
            <button
              type="button"
              class="tl-pill"
              :class="{ active: historyTypeFilter === 'compress' }"
              @click="historyTypeFilter = 'compress'"
            >
              体积瘦身
            </button>
          </div>
        </div>
        <input
          v-model="historySearch"
          class="tl-search"
          type="search"
          placeholder="搜索文件名…"
        />
      </div>

      <div v-if="historyLoading" class="tl-empty">加载历史记录中…</div>
      <div v-else-if="historyError" class="tl-empty">
        <span class="tl-err-text">{{ historyError }}</span>
        <button type="button" class="tl-pill" style="margin-left: 8px" @click="loadHistory()">重试</button>
      </div>
      <div v-else-if="!filteredHistory.length && historyRecords.length > 0" class="tl-empty">
        当前筛选条件下无匹配记录
        <button type="button" class="tl-pill" style="margin-left: 8px" @click="resetHistoryFilters">重置筛选</button>
      </div>
      <div v-else-if="!filteredHistory.length" class="tl-empty">
        暂无历史处理记录；在上方完成双稿比对、WPS 刷目录或标书瘦身后会自动归档到这里，支持随时回看报告或重新下载结果文件。
      </div>
      <div v-else class="tl-table-wrap">
        <table class="tl-table">
          <thead>
            <tr>
              <th style="width: 108px">工具类型</th>
              <th>处理文件</th>
              <th style="width: 280px">核心结果</th>
              <th style="width: 145px">处理时间</th>
              <th style="width: 220px">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="rec in filteredHistory"
              :key="rec.record_id"
              :class="{ 'is-active': activeHistoryRecordId === rec.record_id }"
            >
              <td>
                <Tag :color="toolTypeColor(rec.tool_type)">{{ toolTypeLabel(rec.tool_type) }}</Tag>
              </td>
              <td>
                <div class="tl-rec-title" :title="rec.title">{{ rec.title }}</div>
                <div v-if="rec.owner_username" class="tl-muted" style="font-size: 11.5px; margin-top: 2px">
                  操作人：{{ rec.owner_username }}
                </div>
              </td>
              <td>
                <div class="tl-rec-summary">
                  <Tag
                    v-if="rec.status === 'failed'"
                    color="red"
                    style="margin-right: 4px"
                  >
                    失败
                  </Tag>
                  <Tag
                    v-else-if="isWpsHistoryWarning(rec)"
                    color="orange"
                    style="margin-right: 4px"
                  >
                    域错待修正
                  </Tag>
                  <Tag
                    v-else-if="rec.tool_type === 'dual_compare' && rec.summary?.overall_status === 'fail'"
                    color="red"
                    style="margin-right: 4px"
                  >
                    有红线
                  </Tag>
                  <Tag
                    v-else-if="rec.tool_type === 'dual_compare' && rec.summary?.overall_status === 'warning'"
                    color="orange"
                    style="margin-right: 4px"
                  >
                    需核对
                  </Tag>
                  <Tag
                    v-else-if="rec.tool_type === 'dual_compare'"
                    color="blue"
                    style="margin-right: 4px"
                  >
                    待人工复核
                  </Tag>
                  <span>{{ recordSummaryText(rec) }}</span>
                </div>
              </td>
              <td class="tl-muted" style="font-size: 12px; white-space: nowrap">
                {{ formatTime(rec.created_at) }}
              </td>
              <td>
                <div class="tl-row-ops">
                  <button
                    v-if="rec.tool_type === 'dual_compare' && (rec.status === 'completed' || rec.status === 'warning')"
                    type="button"
                    class="tl-op-btn tl-op-btn-accent"
                    :disabled="loadingReportId === rec.record_id"
                    @click="openDualCompareRecord(rec)"
                  >
                    {{ loadingReportId === rec.record_id ? '加载中…' : '查看报告' }}
                  </button>
                  <template v-for="out in rec.outputs" :key="out.output_id">
                    <a
                      v-if="out.available"
                      class="tl-op-btn"
                      :href="api.deliveryToolRecordOutputUrl(rec.record_id, out.output_id)"
                      :title="`${out.filename}（${formatBytes(out.size_bytes)}）`"
                      download
                    >
                      {{ out.output_id === 'docx' ? 'Word' : out.output_id === 'pdf' ? 'PDF' : '下载' }}
                    </a>
                  </template>
                  <button
                    type="button"
                    class="tl-op-btn tl-op-btn-danger"
                    @click="confirmDeleteRecord(rec)"
                  >
                    删除
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>

<style scoped>
.tools-page {
  max-width: 1200px;
  margin: 0 auto;
  padding: 20px 20px 44px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.tl-title {
  margin: 0;
  font-size: 21px;
  font-weight: 700;
  color: #241b15;
}
.tl-sub {
  margin: 4px 0 0;
  font-size: 13px;
  color: #6d6157;
}
.tl-tabs {
  display: flex;
  gap: 8px;
  border-bottom: 1px solid #e7dfd6;
  padding-bottom: 8px;
  flex-wrap: wrap;
}
.tl-tab {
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
.tl-tab.active {
  background: #ffffff;
  border-color: #dfd3c6;
  color: #9f4a27;
}
.tl-stack {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.tl-card {
  background: #ffffff;
  border: 1px solid #e7dfd6;
  border-radius: 12px;
  padding: 16px 18px;
}
.tl-grid-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}
@media (max-width: 860px) {
  .tl-grid-2 {
    grid-template-columns: 1fr;
  }
}
.tl-box {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 16px;
  border: 1.5px dashed #d3c4b5;
  border-radius: 10px;
  background: #fcfaf7;
  cursor: pointer;
}
.tl-box:hover {
  border-color: #b25432;
  background: #fdf6f1;
}
.tl-box-k {
  font-size: 12px;
  font-weight: 600;
  color: #8c4627;
}
.tl-box-v {
  font-size: 13.5px;
  color: #2b211b;
  word-break: break-all;
}
.tl-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-top: 12px;
  flex-wrap: wrap;
}
.tl-muted {
  font-size: 12.5px;
  color: #7c6f64;
}
.tl-metrics {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 10px;
}
.tl-metric {
  background: #fff;
  border: 1px solid #e7dfd6;
  border-radius: 10px;
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.tl-metric span {
  font-size: 12px;
  color: #7c6f64;
}
.tl-metric strong {
  font-size: 18px;
  color: #241b15;
}
.tl-metric strong.ok {
  color: #15803d;
}
.tl-metric strong.warn {
  color: #b45309;
}
.tl-metric strong.bad {
  color: #b91c1c;
}
.tl-h3 {
  margin: 0 0 10px;
  font-size: 15px;
  font-weight: 700;
  color: #241b15;
}
.tl-ok-box {
  padding: 12px 14px;
  border-radius: 8px;
  background: #f0fdf4;
  border: 1px solid #bbf7d0;
  color: #166534;
  font-size: 13.5px;
}
.tl-findings {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.tl-finding {
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid #efe7de;
  background: #fffdfb;
}
.tl-finding.blocker {
  border-left: 3px solid #dc2626;
}
.tl-finding.warning {
  border-left: 3px solid #d97706;
}
.tl-f-top {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.tl-f-detail {
  font-size: 13px;
  color: #362a22;
  margin-top: 5px;
}
.tl-f-sug {
  font-size: 12px;
  color: #8c4627;
  margin-top: 4px;
}
.tl-legend {
  display: flex;
  gap: 14px;
  font-size: 12px;
  color: #6d6157;
  margin-bottom: 10px;
  flex-wrap: wrap;
}
.dot {
  display: inline-block;
  width: 10px;
  height: 10px;
  border-radius: 3px;
  margin-right: 4px;
  vertical-align: middle;
}
.dot.sealed {
  background: #dcfce7;
  border: 1px solid #16a34a;
}
.dot.missing {
  background: #fee2e2;
  border: 1px solid #dc2626;
}
.dot.blank {
  background: #fef3c7;
  border: 1px solid #d97706;
}
.dot.plain {
  background: #f5f1ec;
  border: 1px solid #d6ccc2;
}
.tl-page-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}
.tl-pg-cell {
  width: 44px;
  text-align: center;
  padding: 4px 0;
  font-size: 11.5px;
  border-radius: 6px;
  background: #f5f1ec;
  border: 1px solid #e2d9cf;
  color: #52473e;
  cursor: default;
}
.tl-pg-cell.sealed {
  background: #dcfce7;
  border-color: #86efac;
  color: #166534;
  font-weight: 600;
}
.tl-pg-cell.missing {
  background: #fee2e2;
  border-color: #f87171;
  color: #991b1b;
  font-weight: 700;
}
.tl-pg-cell.blank {
  background: #fef3c7;
  border-color: #fbbf24;
  color: #92400e;
}
.tl-preset-row {
  display: flex;
  gap: 6px;
  margin-top: 10px;
  flex-wrap: wrap;
}
.tl-pill {
  border: 1px solid #dfd5ca;
  background: #faf7f3;
  padding: 4px 10px;
  border-radius: 999px;
  font-size: 12px;
  cursor: pointer;
  color: #594e45;
}
.tl-pill.active {
  background: #9f4a27;
  border-color: #9f4a27;
  color: #fff;
}
.tl-result-box {
  margin-top: 14px;
  padding: 12px 14px;
  border-radius: 10px;
  background: #faf7f3;
  border: 1px solid #e7dfd6;
}
.tl-res-line {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.tl-dl-row {
  display: flex;
  gap: 10px;
  margin-top: 10px;
  flex-wrap: wrap;
}
.tl-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 32px;
  padding: 0 13px;
  border-radius: 7px;
  font-size: 13px;
  font-weight: 500;
  color: #362a22;
  background: #ffffff;
  border: 1px solid #d9cdc1;
  text-decoration: none;
  cursor: pointer;
  transition: all 0.15s ease;
}
.tl-btn:hover {
  color: #9f4a27;
  border-color: #c98f73;
  background: #fff9f5;
}
.tl-btn-primary {
  background: #9f4a27;
  border-color: #9f4a27;
  color: #ffffff;
}
.tl-btn-primary:hover {
  background: #873d1e;
  border-color: #873d1e;
  color: #ffffff;
}
.tl-hist-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.tl-hist-title-group {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.tl-hist-title {
  margin: 0;
  font-size: 15px;
  font-weight: 700;
  color: #241b15;
}
.tl-hist-filters {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.tl-search {
  border: 1px solid #dfd4c9;
  border-radius: 7px;
  padding: 5px 10px;
  font-size: 12.5px;
  width: 210px;
  color: #2c221b;
  background: #fffdfb;
}
.tl-empty {
  padding: 26px 12px;
  text-align: center;
  color: #84776c;
  font-size: 13px;
}
.tl-table-wrap {
  overflow-x: auto;
}
.tl-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
.tl-table th,
.tl-table td {
  padding: 10px 10px;
  border-bottom: 1px solid #f0e9e1;
  text-align: left;
  vertical-align: middle;
}
.tl-table th {
  font-size: 12px;
  font-weight: 600;
  color: #71645a;
  background: #faf7f3;
}
.tl-table tbody tr.is-active {
  background: #fff8f2;
}
.tl-rec-title {
  font-weight: 600;
  color: #241b15;
  word-break: break-all;
}
.tl-rec-summary {
  font-size: 12.5px;
  color: #4b4037;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 2px;
}
.tl-row-ops {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-wrap: nowrap;
  white-space: nowrap;
}
.tl-op-btn {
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
.tl-op-btn:hover {
  color: #9f4a27;
  border-color: #c98f73;
  background: #fff9f5;
}
.tl-op-btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
.tl-op-btn-accent {
  color: #9f4a27;
  border-color: #dfbaa6;
  background: #fff8f3;
}
.tl-op-btn-accent:hover {
  color: #ffffff;
  border-color: #9f4a27;
  background: #9f4a27;
}
.tl-op-btn-danger {
  color: #b91c1c;
  border-color: transparent;
  background: transparent;
  padding: 0 7px;
}
.tl-op-btn-danger:hover {
  color: #991b1b;
  border-color: #f4c2c2;
  background: #fef2f2;
}
.tl-err-text {
  color: #b91c1c;
  font-size: 13px;
}
.tl-busy-strip {
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: 9px;
  background: #fff8f2;
  border: 1px solid #ebd5c3;
}
.tl-busy-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12.5px;
  color: #4b3223;
  flex-wrap: wrap;
}
.tl-busy-time {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-weight: 700;
  color: #b4532a;
}
.tl-spin {
  width: 12px;
  height: 12px;
  border-radius: 50%;
  border: 2px solid #e7c9b3;
  border-top-color: #b4532a;
  animation: tl-spin 0.8s linear infinite;
  display: inline-block;
  vertical-align: -1px;
  margin-right: 5px;
}
@keyframes tl-spin {
  to {
    transform: rotate(360deg);
  }
}
.tl-busy-bar {
  margin-top: 8px;
  height: 5px;
  border-radius: 999px;
  background: #efe3d6;
  overflow: hidden;
  position: relative;
}
.tl-busy-indet {
  width: 38%;
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, #c66235 0%, #a84722 100%);
  animation: tl-slide 1.5s ease-in-out infinite;
}
@keyframes tl-slide {
  0% {
    transform: translateX(-110%);
  }
  100% {
    transform: translateX(300%);
  }
}
</style>
