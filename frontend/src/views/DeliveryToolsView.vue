<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue';
import { Button, Modal, Tag } from 'ant-design-vue';
import { api } from '@/api/client';
import type {
  DeliveryToolRecordSummary,
  DeliveryToolType,
  WpsChangeReport,
  WpsDeliverResponse,
  WpsTocChangeItem,
} from '@/api/types';
import Icon from '@/components/Icon.vue';
import { useDeliveryToolTasks } from '@/stores/deliveryToolTasks';
import { formatBytes, formatTime } from '@/utils/format';

const {
  activeTab,
  dualWord,
  dualPdf,
  wpsFile,
  slimFile,
  slimPreset,
  dualLoading,
  dualResult,
  wpsLoading,
  wpsResult,
  wpsDetailOpen,
  wpsDetailLoading,
  wpsDetailTitle,
  wpsDetailCreatedAt,
  wpsDetailRecordId,
  wpsDetailResult,
  wpsDetailOutputs,
  wpsDetailIsLegacy,
  slimLoading,
  slimResult,
  historyRecords,
  historyLoading,
  historyError,
  historyTypeFilter,
  historySearch,
  loadingReportId,
  activeHistoryRecordId,
  runningTasks,
  dualElapsedText,
  wpsElapsedText,
  slimElapsedText,
  isDualServerRunning,
  isWpsServerRunning,
  isSlimServerRunning,
  filteredHistory,
  setDualWord,
  setDualPdf,
  setWpsFile,
  setSlimFile,
  startDualCompare,
  startWpsDeliver,
  startBidCompress,
  loadHistory,
  openDualCompareRecord,
  openWpsCurrentDetail,
  openWpsHistoryDetail,
  closeWpsDetail,
  deleteDeliveryToolRecord,
  resetHistoryFilters,
  syncActiveDeliveryTasks,
} = useDeliveryToolTasks();

function pickSingle(ev: Event, setter: (f: File) => void) {
  const input = ev.target as HTMLInputElement;
  if (input.files && input.files[0]) {
    setter(input.files[0]);
  }
  input.value = '';
}

function handleDualWordPick(ev: Event) {
  pickSingle(ev, setDualWord);
}

function handleDualPdfPick(ev: Event) {
  pickSingle(ev, setDualPdf);
}

function handleWpsFilePick(ev: Event) {
  pickSingle(ev, setWpsFile);
}

function handleSlimFilePick(ev: Event) {
  pickSingle(ev, setSlimFile);
}

function handleDualCompare() {
  void startDualCompare();
}

function handleWpsDeliver() {
  void startWpsDeliver();
}

function handleCompress() {
  void startBidCompress();
}

function wpsResultHasErrors(res: WpsDeliverResponse): boolean {
  return res.status === 'warning' || (res.field_errors?.length ?? 0) > 0;
}

const slimNoGain = computed(() => {
  const r = slimResult.value;
  if (!r) return false;
  return Number(r.saved_bytes ?? 0) <= 0 || Number(r.saved_pct ?? 0) <= 0;
});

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
    const tocChanged = Number(s.toc_changed_count ?? 0);
    const fieldChanged = Number(s.field_changed_count ?? 0);
    const tocBase = s.toc_entry_count != null ? `目录 ${s.toc_entry_count} 条` : '';
    const tocDiff = [
      tocChanged > 0 && `${tocChanged} 处页码更新`,
      s.toc_added_count > 0 && `新增 ${s.toc_added_count} 条`,
      s.toc_removed_count > 0 && `移除 ${s.toc_removed_count} 条`,
    ].filter(Boolean).join('、');
    const toc = tocDiff ? `${tocBase || '目录'}（${tocDiff}）` : tocBase;
    const fieldDiff = fieldChanged > 0 ? `域值更新 ${fieldChanged} 处` : '';
    const errs = s.field_errors_count ?? 0;
    const check = errs > 0 ? `${errs} 处域错待修正` : isWpsHistoryWarning(rec)
      ? String(s.error_reason || '域核验异常，请人工复核') : '未检出域错，请人工复核';
    const body = s.body_text_unchanged === false ? '正文有差异' : s.body_text_unchanged === null ? '差异未核实' : '';
    return [pages ? `${pages} 页` : '', toc, fieldDiff, body, check].filter(Boolean).join(' · ');
  }
  const orig = Number(s.original_bytes || 0);
  const comp = Number(s.compressed_bytes || 0);
  const pctNum = Number(s.saved_pct ?? 0);
  const delta = pctNum > 0 ? ` (-${s.saved_pct}%)` : '（体积未降）';
  const imgs = s.images_seen ? `重压 ${s.images_compressed ?? 0}/${s.images_seen} 图` : '';
  return [`${formatBytes(orig)} → ${formatBytes(comp)}${delta}`, imgs].filter(Boolean).join(' · ');
}

function confirmDeleteRecord(rec: DeliveryToolRecordSummary) {
  Modal.confirm({
    title: '删除此条处理记录？',
    content: `将移除「${rec.title}」的记录，并同步清理服务端暂存的目录更新/瘦身结果文件以释放空间。`,
    okText: '确认删除',
    okButtonProps: { danger: true },
    cancelText: '取消',
    async onOk() {
      await deleteDeliveryToolRecord(rec.record_id);
    },
  });
}

function wpsOutputHref(kind: 'docx' | 'pdf', res: WpsDeliverResponse, outputs = res.outputs): string | undefined {
  if (res.record_id && outputs?.some((o) => o.output_id === kind && o.available)) {
    return api.deliveryToolRecordOutputUrl(res.record_id, kind);
  }
  const tok = kind === 'docx' ? res.docx_download_id : res.pdf_download_id;
  return tok ? api.deliveryToolDownloadUrl(tok) : undefined;
}

function slimOutputHref(): string {
  const res = slimResult.value;
  if (!res) return '#';
  if (res.record_id && res.outputs?.some((o) => o.output_id === 'compressed' && o.available)) {
    return api.deliveryToolRecordOutputUrl(res.record_id, 'compressed');
  }
  return api.deliveryToolDownloadUrl(res.download_id);
}

const detailTab = ref<'toc' | 'fields' | 'body'>('toc');
const tocOnlyChanged = ref(true);

const wpsDetailReport = computed<WpsChangeReport | null>(() => {
  const report = wpsDetailResult.value?.change_report;
  return report && !report.parse_warning ? report : null;
});

watch(wpsDetailOpen, (open) => {
  if (open) {
    detailTab.value = 'toc';
    tocOnlyChanged.value = true;
  }
});

function wpsChangeSummaryText(report: WpsChangeReport): string {
  if (report.parse_warning) return report.parse_warning;
  const toc = report.toc;
  const pageChanged = Number(toc.page_changed_count || 0);
  const added = Number(toc.added_count || 0);
  const removed = Number(toc.removed_count || 0);
  const tocChanged = pageChanged + added + removed;
  const fieldChanged = Number(report.fields.changed_count || 0);
  const parts: string[] = [];
  if (tocChanged === 0 && fieldChanged === 0) {
    parts.push(toc.has_toc ? '目录页码与可对照的域值均无变化' : '未检出目录条目，未发现域值变化');
  } else {
    if (tocChanged > 0) {
      const tocDetail: string[] = [];
      if (pageChanged > 0) tocDetail.push(`${pageChanged} 处页码更新`);
      if (added > 0) tocDetail.push(`${added} 条新增`);
      if (removed > 0) tocDetail.push(`${removed} 条移除`);
      parts.push(`目录 ${tocDetail.join('、')}`);
    }
    if (fieldChanged > 0) parts.push(`域值更新 ${fieldChanged} 处`);
  }
  if (report.body_text.unchanged) {
    parts.push('非域正文未改动');
  } else {
    parts.push(`非域正文检出 ${report.body_text.changed_paragraph_count} 处段落差异`);
  }
  return parts.join(' · ');
}

const tocChangedCount = computed(() => {
  const toc = wpsDetailReport.value?.toc;
  if (!toc) return 0;
  return Number(toc.page_changed_count || 0) + Number(toc.added_count || 0) + Number(toc.removed_count || 0);
});
const tocVisibleItems = computed<WpsTocChangeItem[]>(() => {
  const toc = wpsDetailReport.value?.toc;
  if (!toc) return [];
  if (!tocOnlyChanged.value) return toc.items;
  return toc.items.filter((item) => item.status !== 'unchanged');
});

function tocStatusLabel(status: WpsTocChangeItem['status']): string {
  if (status === 'page_changed') return '页码更新';
  if (status === 'added') return '新增';
  if (status === 'removed') return '移除';
  return '未变';
}

function tocStatusClass(status: WpsTocChangeItem['status']): string {
  if (status === 'page_changed') return 'changed';
  if (status === 'added') return 'added';
  if (status === 'removed') return 'removed';
  return 'unchanged';
}

function tocTitleStyle(item: WpsTocChangeItem): Record<string, string> {
  const level = item.level == null ? 1 : Math.min(9, Math.max(1, item.level));
  return { paddingLeft: `min(25%, ${(level - 1) * 14}px)` };
}

function fieldTypeDisplay(label: string, fieldType: string): string {
  const l = String(label || '').trim();
  const t = String(fieldType || '').trim();
  if (!l) return t || '未知域';
  if (!t || l === t) return l;
  return `${l}（${t}）`;
}

const wpsDetailCurrentPages = computed<number | null>(() => {
  const report = wpsDetailReport.value;
  if (report && report.refreshed_page_count != null) return report.refreshed_page_count;
  const pages = wpsDetailResult.value?.page_count;
  return typeof pages === 'number' ? pages : null;
});
const wpsDetailTocCount = computed<number | null>(() => {
  const report = wpsDetailReport.value;
  if (report) return report.toc.refreshed_count;
  const count = wpsDetailResult.value?.toc_entry_count;
  return typeof count === 'number' ? count : null;
});
const wpsDetailFieldErrorCount = computed(() => wpsDetailResult.value?.field_errors?.length ?? 0);

function pageDeltaText(delta: number): string {
  if (delta > 0) return `+${delta} 页`;
  if (delta < 0) return `${delta} 页`;
  return '页数不变';
}

function pageDeltaClass(delta: number): string {
  if (delta > 0) return 'up';
  if (delta < 0) return 'down';
  return 'same';
}

const detailDownloads = computed(() => {
  const res = wpsDetailResult.value;
  if (!res) return [];
  return (['docx', 'pdf'] as const).map((kind) => ({
    kind,
    href: wpsOutputHref(kind, res, wpsDetailOutputs.value),
    label: kind === 'docx' ? 'Word' : 'PDF',
    bytes: kind === 'docx' ? res.refreshed_docx_bytes : res.refreshed_pdf_bytes,
  })).filter((item) => item.href);
});

onMounted(() => {
  void syncActiveDeliveryTasks();
  void loadHistory();
});
</script>

<template>
  <div class="tools-page">
    <div class="tl-head">
      <div>
        <h1 class="tl-title">交标最后一公里工具箱</h1>
        <p class="tl-sub">全部纯本地确定性执行：盖章扫描双稿比对、WPS 刷目录导 PDF、超大标书瘦身。</p>
      </div>
    </div>

    <div v-if="runningTasks.length > 0" class="tl-running-banner" role="status" aria-live="polite">
      <div class="tl-running-head">
        <span class="tl-running-title"><i class="tl-spin" /> 后台正在进行中的任务（{{ runningTasks.length }}）</span>
        <span class="tl-running-hint">后台持续处理中，切换页面或标签页不会中断</span>
      </div>
      <div class="tl-running-list">
        <div v-for="task in runningTasks" :key="task.key" class="tl-running-item">
          <span class="tl-running-type">{{ task.toolLabel }}</span>
          <span class="tl-running-name" :title="task.title">{{ task.title }}</span>
          <span class="tl-running-elapsed">已用 {{ task.elapsedText }}</span>
          <button
            v-if="activeTab !== task.tab"
            type="button"
            class="tl-running-jump"
            @click="activeTab = task.tab"
          >
            查看所在页签
          </button>
        </div>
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
          <Button
            type="primary"
            :loading="dualLoading || isDualServerRunning"
            :disabled="!dualWord || !dualPdf || dualLoading || isDualServerRunning"
            @click="handleDualCompare"
          >
            开始双稿比对
          </Button>
        </div>
        <div v-if="dualLoading || isDualServerRunning" class="tl-busy-strip" role="status">
          <div class="tl-busy-top">
            <span><i class="tl-spin" /> 正在上传并逐页渲染扫描 PDF 检测红章、骑缝章、空白页与双稿差异…</span>
            <span class="tl-busy-time">已用 {{ dualElapsedText }}</span>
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
          <Button
            type="primary"
            :loading="wpsLoading || isWpsServerRunning"
            :disabled="!wpsFile || wpsLoading || isWpsServerRunning"
            @click="handleWpsDeliver"
          >
            刷目录并导出 PDF
          </Button>
        </div>
        <div v-if="wpsLoading || isWpsServerRunning" class="tl-busy-strip" role="status">
          <div class="tl-busy-top">
            <span><i class="tl-spin" /> 正在调用 WPS 刷新目录页码、核验域错误并导出 Word / PDF（大文件约需 20～90 秒）…</span>
            <span class="tl-busy-time">已用 {{ wpsElapsedText }}</span>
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
            <div v-if="wpsResult.change_report" class="tl-change-summary">
              <span class="tl-change-summary-dot" />
              <span>{{ wpsChangeSummaryText(wpsResult.change_report) }}</span>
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
              <button type="button" class="tl-btn tl-btn-accent" @click="openWpsCurrentDetail()">
                <Icon name="diff" :size="13" />
                <span>查看改动详情</span>
              </button>
              <a
                v-if="wpsOutputHref('docx', wpsResult)"
                class="tl-btn"
                :href="wpsOutputHref('docx', wpsResult)"
                download
              >
                <Icon name="download" :size="13" />
                <span>{{ wpsResultHasErrors(wpsResult) ? '下载待修正 Word' : '下载已刷域 Word' }} ({{ formatBytes(wpsResult.refreshed_docx_bytes || 0) }})</span>
              </a>
              <a
                v-if="wpsOutputHref('pdf', wpsResult)"
                class="tl-btn tl-btn-primary"
                :href="wpsOutputHref('pdf', wpsResult)"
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
          <Button
            type="primary"
            :loading="slimLoading || isSlimServerRunning"
            :disabled="!slimFile || slimLoading || isSlimServerRunning"
            @click="handleCompress"
          >
            开始压缩瘦身
          </Button>
        </div>
        <div v-if="slimLoading || isSlimServerRunning" class="tl-busy-strip" role="status">
          <div class="tl-busy-top">
            <span><i class="tl-spin" /> 正在逐张重压内嵌扫描图并重组 OOXML / PDF 打包…</span>
            <span class="tl-busy-time">已用 {{ slimElapsedText }}</span>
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
                  <button
                    v-if="rec.tool_type === 'wps_deliver' && (rec.status === 'completed' || rec.status === 'warning')"
                    type="button"
                    class="tl-op-btn tl-op-btn-accent"
                    :disabled="wpsDetailLoading && wpsDetailRecordId === rec.record_id"
                    @click="openWpsHistoryDetail(rec)"
                  >
                    {{ wpsDetailLoading && wpsDetailRecordId === rec.record_id ? '加载中…' : '改动详情' }}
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

    <Modal
      v-model:open="wpsDetailOpen"
      width="880px"
      :z-index="1210"
      centered
      destroy-on-close
      :footer="null"
      wrap-class-name="tl-wps-detail-modal"
      @cancel="closeWpsDetail"
    >
      <template #title>
        <div class="tl-wps-modal-title">
          <div class="tl-wps-modal-title-main">
            <Icon name="diff" :size="16" />
            <span>WPS 刷目录改动详情</span>
          </div>
          <div class="tl-wps-modal-sub">
            <span class="tl-wps-modal-file" :title="wpsDetailTitle">{{ wpsDetailTitle || '未命名文件' }}</span>
            <span v-if="wpsDetailCreatedAt" class="tl-muted">· 处理时间 {{ formatTime(wpsDetailCreatedAt) }}</span>
          </div>
        </div>
      </template>

      <div class="tl-wps-detail">
        <div v-if="wpsDetailLoading" class="tl-detail-loading" role="status">
          <i class="tl-spin" /> 正在读取改动详情…
        </div>
        <template v-else-if="wpsDetailResult">
          <div class="tl-detail-metrics">
            <div class="tl-detail-metric">
              <span class="tl-detail-metric-label">文档页数</span>
              <template v-if="wpsDetailReport && wpsDetailReport.original_page_count != null">
                <strong class="tl-detail-metric-val">
                  原 {{ wpsDetailReport.original_page_count }} 页 → 现 {{ wpsDetailCurrentPages ?? '-' }} 页
                </strong>
                <span
                  v-if="wpsDetailReport.page_delta != null"
                  class="tl-detail-delta"
                  :class="pageDeltaClass(wpsDetailReport.page_delta)"
                >
                  {{ pageDeltaText(wpsDetailReport.page_delta) }} · 原页数取自文档属性
                </span>
              </template>
              <template v-else>
                <strong class="tl-detail-metric-val">共 {{ wpsDetailCurrentPages ?? '-' }} 页</strong>
                <span class="tl-detail-metric-sub">原件页数未知</span>
              </template>
            </div>

            <div class="tl-detail-metric">
              <span class="tl-detail-metric-label">目录变动</span>
              <template v-if="wpsDetailReport">
                <template v-if="wpsDetailReport.toc.has_toc">
                  <strong class="tl-detail-metric-val">刷新后 {{ wpsDetailReport.toc.refreshed_count }} 条</strong>
                  <span class="tl-detail-metric-sub">
                    更新 {{ wpsDetailReport.toc.page_changed_count }} · 新增 {{ wpsDetailReport.toc.added_count }} · 移除 {{ wpsDetailReport.toc.removed_count }}
                  </span>
                </template>
                <strong v-else class="tl-detail-metric-val tl-muted-strong">未检出自动目录</strong>
              </template>
              <template v-else>
                <strong v-if="wpsDetailTocCount != null && wpsDetailTocCount > 0" class="tl-detail-metric-val">共 {{ wpsDetailTocCount }} 条</strong>
                <strong v-else-if="wpsDetailTocCount === 0" class="tl-detail-metric-val tl-muted-strong">未检出自动目录</strong>
                <strong v-else class="tl-detail-metric-val tl-muted-strong">未记录目录数</strong>
                <span class="tl-detail-metric-sub">无逐条对照</span>
              </template>
            </div>

            <div class="tl-detail-metric">
              <span class="tl-detail-metric-label">Word 域刷新</span>
              <template v-if="wpsDetailReport">
                <strong class="tl-detail-metric-val tl-detail-metric-val-sm">
                  {{ wpsDetailReport.fields.changed_count }} 处值更新
                </strong>
                <span class="tl-detail-metric-sub">
                  共 {{ wpsDetailReport.fields.total_count }} 个域<template v-if="wpsDetailReport.fields.skipped_risky_types.length"> · {{ wpsDetailReport.fields.skipped_risky_types.length }} 类高危域</template>
                </span>
              </template>
              <template v-else>
                <strong class="tl-detail-metric-val tl-muted-strong">无域值对照</strong>
                <span class="tl-detail-metric-sub">检出 {{ wpsDetailFieldErrorCount }} 处域错</span>
              </template>
            </div>

            <div class="tl-detail-metric">
              <span class="tl-detail-metric-label">正文文字核对</span>
              <template v-if="wpsDetailReport">
                <strong v-if="wpsDetailReport.body_text.unchanged" class="tl-detail-metric-val ok">非域正文未改动</strong>
                <strong v-else class="tl-detail-metric-val warn">
                  检出 {{ wpsDetailReport.body_text.changed_paragraph_count }} 处段落差异
                </strong>
                <span class="tl-detail-metric-sub">排除目录与动态域结果后比对</span>
              </template>
              <template v-else>
                <strong class="tl-detail-metric-val tl-muted-strong">正文未核实</strong>
              </template>
            </div>
          </div>

          <div v-if="wpsDetailResult.field_errors?.length" class="tl-detail-err-box">
            <div class="tl-detail-err-title">
              域核验发现 {{ wpsDetailResult.field_errors.length }} 处域错，请下载文件后按页号人工核对修正：
            </div>
            <ul class="tl-detail-err-list">
              <li v-for="(fe, idx) in wpsDetailResult.field_errors" :key="idx">
                第 {{ fe.page }} 页：{{ fe.snippet }}
              </li>
            </ul>
          </div>
          <div v-else-if="wpsResultHasErrors(wpsDetailResult)" class="tl-detail-warn-box">
            {{ wpsDetailResult.error_reason || '域核验异常，请人工检查目录和页码。' }}
          </div>
          <div v-else class="tl-detail-calm-box">
            未检出典型域错。结果仅供辅助核对，交标前请人工抽查目录与关键页。
          </div>

          <div v-if="wpsDetailIsLegacy" class="tl-detail-legacy">
            这条历史记录未保存逐条差异。如需对照，请使用原 Word 重新刷新目录。
          </div>
          <div v-else-if="wpsDetailResult.change_report?.parse_warning" class="tl-detail-warn-box" role="alert">
            <strong>未能完成前后对照</strong>
            <div>{{ wpsDetailResult.change_report.parse_warning }}</div>
            <ol v-if="wpsDetailResult.change_report.operations.length" class="tl-ops-list">
              <li v-for="(op, i) in wpsDetailResult.change_report.operations" :key="i">{{ op }}</li>
            </ol>
          </div>

          <template v-if="wpsDetailReport">
            <div class="tl-detail-tabs" role="tablist">
              <button
                type="button"
                role="tab"
                class="tl-detail-tab"
                :class="{ active: detailTab === 'toc' }"
                :aria-selected="detailTab === 'toc'"
                @click="detailTab = 'toc'"
              >
                目录变动
                <span class="tl-detail-tab-badge">
                  {{ wpsDetailReport.toc.has_toc ? `${tocChangedCount} 处变化` : '无条目' }}
                </span>
              </button>
              <button
                type="button"
                role="tab"
                class="tl-detail-tab"
                :class="{ active: detailTab === 'fields' }"
                :aria-selected="detailTab === 'fields'"
                @click="detailTab = 'fields'"
              >
                域刷新明细
                <span v-if="wpsDetailReport.fields.changed_count > 0" class="tl-detail-tab-badge warn">
                  {{ wpsDetailReport.fields.changed_count }} 处更新
                </span>
                <span v-else class="tl-detail-tab-badge">{{ wpsDetailReport.fields.total_count }} 域</span>
              </button>
              <button
                type="button"
                role="tab"
                class="tl-detail-tab"
                :class="{ active: detailTab === 'body' }"
                :aria-selected="detailTab === 'body'"
                @click="detailTab = 'body'"
              >
                正文与执行说明
                <span class="tl-detail-tab-badge" :class="wpsDetailReport.body_text.unchanged ? 'ok' : 'warn'">
                  {{ wpsDetailReport.body_text.unchanged ? '文字一致' : `${wpsDetailReport.body_text.changed_paragraph_count} 处差异` }}
                </span>
              </button>
            </div>

            <div v-if="detailTab === 'toc'" class="tl-detail-pane">
              <template v-if="wpsDetailReport.toc.has_toc">
                <div class="tl-detail-toolbar">
                  <div class="tl-pill-group">
                    <button
                      type="button"
                      class="tl-pill"
                      :class="{ active: tocOnlyChanged }"
                      :aria-pressed="tocOnlyChanged"
                      @click="tocOnlyChanged = true"
                    >
                      仅看有变化 ({{ tocChangedCount }})
                    </button>
                    <button
                      type="button"
                      class="tl-pill"
                      :class="{ active: !tocOnlyChanged }"
                      :aria-pressed="!tocOnlyChanged"
                      @click="tocOnlyChanged = false"
                    >
                      {{ wpsDetailReport.toc.truncated ? '全部已列条目' : '查看全部' }} ({{ wpsDetailReport.toc.items.length }})
                    </button>
                  </div>
                  <span v-if="wpsDetailReport.toc.truncated" class="tl-muted">
                    最多列出 300 条，优先展示有变化的条目。
                  </span>
                </div>
                <div v-if="tocChangedCount === 0 && tocOnlyChanged" class="tl-detail-calm-box">
                  自动目录共 {{ wpsDetailReport.toc.refreshed_count }} 条，未发现页码变化。切换筛选可浏览目录条目。
                </div>
                <div v-else-if="!tocVisibleItems.length" class="tl-detail-empty-box">
                  当前筛选条件下暂无可展示的目录条目。
                </div>
                <div v-else class="tl-detail-table-wrap">
                  <table class="tl-detail-table tl-toc-table">
                    <thead>
                      <tr>
                        <th>状态</th>
                        <th>目录标题</th>
                        <th>原页码</th>
                        <th>新页码</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr v-for="(item, idx) in tocVisibleItems" :key="`${item.status}-${idx}`">
                        <td>
                          <span class="tl-status-tag" :class="tocStatusClass(item.status)">
                            {{ tocStatusLabel(item.status) }}
                          </span>
                        </td>
                        <td>
                          <div class="tl-toc-title" :style="tocTitleStyle(item)">{{ item.title || '（无标题）' }}</div>
                        </td>
                        <td class="tl-page-cell">{{ item.old_page ?? '—' }}</td>
                        <td class="tl-page-cell">{{ item.new_page ?? '—' }}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </template>
              <div v-else class="tl-detail-empty-box">
                未检出可对照的自动目录条目。如使用手工目录，请对照导出的 PDF 检查页码。
              </div>
            </div>

            <div v-else-if="detailTab === 'fields'" class="tl-detail-pane">
              <div v-if="wpsDetailReport.fields.by_type.length" class="tl-field-type-list">
                <span
                  v-for="ft in wpsDetailReport.fields.by_type"
                  :key="ft.field_type"
                  class="tl-type-pill"
                  :class="{ 'has-change': ft.changed > 0 }"
                >
                  {{ fieldTypeDisplay(ft.label, ft.field_type) }} {{ ft.total }} 个<template v-if="ft.changed > 0"> · {{ ft.changed }} 个变化</template>
                </span>
              </div>
              <div v-else class="tl-detail-calm-box">未检出可用 Word 域。</div>

              <div v-if="wpsDetailReport.fields.skipped_risky_types.length" class="tl-detail-warn-box">
                <div class="tl-detail-warn-title">高危域跳过保护</div>
                <div>为避免弹窗阻塞，刷新时会尝试锁定以下类型的域。数量按文档检出，实际跳过情况请人工核对。</div>
                <div class="tl-detail-warn-list">
                  <span
                    v-for="risk in wpsDetailReport.fields.skipped_risky_types"
                    :key="risk.field_type"
                    class="tl-risk-pill"
                  >
                    {{ fieldTypeDisplay(risk.label, risk.field_type) }} × {{ risk.count }}
                  </span>
                </div>
              </div>

              <h4 class="tl-detail-h4">
                域值对照（{{ wpsDetailReport.fields.changed_samples_truncated ? '仅展示前 ' : '' }}{{ wpsDetailReport.fields.changed_samples.length }} 条）
              </h4>
              <p class="tl-muted">只计入能按位置、指令和出现顺序配对的域。整块目录的变化单独列在「目录变动」中。</p>
              <div v-if="wpsDetailReport.fields.changed_samples.length" class="tl-detail-table-wrap">
                <table class="tl-detail-table tl-field-table">
                  <thead>
                    <tr>
                      <th style="width: 58px">位置</th>
                      <th style="width: 116px">域类型</th>
                      <th>原值 → 新值</th>
                      <th style="width: 190px">域指令</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="(fs, idx) in wpsDetailReport.fields.changed_samples" :key="idx">
                      <td class="tl-nowrap">{{ fs.location || '正文' }}</td>
                      <td>
                        <div class="tl-field-type-name">{{ fieldTypeDisplay(fs.label, fs.field_type) }}</div>
                      </td>
                      <td>
                        <div class="tl-val-before" :title="fs.before">{{ fs.before || '（空）' }}</div>
                        <div class="tl-val-arrow">→</div>
                        <div class="tl-val-after" :title="fs.after">{{ fs.after || '（空）' }}</div>
                      </td>
                      <td>
                        <code class="tl-field-instr" :title="fs.instruction">{{ fs.instruction || '—' }}</code>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <div v-else class="tl-detail-calm-box">
                未发现可对照的域值变化。
              </div>
            </div>

            <div v-else class="tl-detail-pane">
              <h4 class="tl-detail-h4">文件体积对照</h4>
              <div class="tl-size-flow">
                <div class="tl-size-item">
                  <span>原 Word</span>
                  <strong>{{ formatBytes(wpsDetailReport.original_docx_bytes) }}</strong>
                </div>
                <span class="tl-size-arrow">→</span>
                <div class="tl-size-item">
                  <span>已刷域 Word</span>
                  <strong>{{ formatBytes(wpsDetailReport.refreshed_docx_bytes) }}</strong>
                </div>
                <span class="tl-size-arrow">+</span>
                <div class="tl-size-item">
                  <span>导出 PDF</span>
                  <strong>{{ formatBytes(wpsDetailReport.refreshed_pdf_bytes) }}</strong>
                </div>
              </div>

              <h4 class="tl-detail-h4">非域正文核对</h4>
              <div
                class="tl-detail-body-summary"
                :class="wpsDetailReport.body_text.unchanged ? 'ok' : 'warn'"
              >
                <strong>
                  {{ wpsDetailReport.body_text.unchanged ? '非域正文未改动' : `检出 ${wpsDetailReport.body_text.changed_paragraph_count} 处段落差异` }}
                </strong>
                <span>
                  原 {{ wpsDetailReport.body_text.original_paragraph_count }} 段 · 现 {{ wpsDetailReport.body_text.refreshed_paragraph_count }} 段
                </span>
              </div>
              <div class="tl-muted">核对正文与表格文字时合并连续空白，忽略空段、目录和动态域结果。图片、版式及页眉页脚请另行核对。</div>
              <template v-if="!wpsDetailReport.body_text.unchanged">
                <div v-if="wpsDetailReport.body_text.changed_paragraph_count > wpsDetailReport.body_text.changed_samples.length" class="tl-muted">
                  下表展示前 {{ wpsDetailReport.body_text.changed_samples.length }} 处差异片段。
                </div>
                <div
                  v-if="wpsDetailReport.body_text.changed_samples.length"
                  class="tl-detail-table-wrap"
                  style="margin-top: 8px"
                >
                  <table class="tl-detail-table">
                    <thead>
                      <tr>
                        <th style="width: 64px">序号</th>
                        <th>原段落</th>
                        <th>刷新后段落</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr
                        v-for="(bs, idx) in wpsDetailReport.body_text.changed_samples"
                        :key="`${bs.index}-${idx}`"
                      >
                        <td class="tl-nowrap">#{{ bs.index }}</td>
                        <td class="tl-diff-before">{{ bs.before || '（空）' }}</td>
                        <td class="tl-diff-after">{{ bs.after || '（空）' }}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
                <div v-else class="tl-detail-empty-box" style="margin-top: 8px">
                  未采集到具体差异段落样本，请下载文件后人工核对正文。
                </div>
              </template>

              <h4 class="tl-detail-h4">本次执行步骤（{{ wpsDetailReport.operations.length }}）</h4>
              <ol v-if="wpsDetailReport.operations.length" class="tl-ops-list">
                <li v-for="(op, idx) in wpsDetailReport.operations" :key="idx">{{ op }}</li>
              </ol>
              <div v-else class="tl-muted">未提供执行步骤记录。</div>

            </div>
          </template>

          <div class="tl-detail-dlbar">
            <div class="tl-detail-dl-note">
              <strong>文件下载</strong>
              <span class="tl-muted">刷新后的文件请人工复核目录与关键页后再使用</span>
            </div>
            <div class="tl-detail-dl-actions">
              <a v-for="item in detailDownloads" :key="item.kind" class="tl-btn"
                 :class="{ 'tl-btn-primary': item.kind === 'pdf' }" :href="item.href" download>
                <Icon name="download" :size="13" />
                <span>下载 {{ item.label }}<template v-if="item.bytes != null">（{{ formatBytes(item.bytes) }}）</template></span>
              </a>
              <span v-if="!detailDownloads.length" class="tl-muted">该记录暂无可下载文件或文件已过期。</span>
            </div>
          </div>
        </template>
        <div v-else class="tl-detail-empty-box">暂无可展示的改动详情。</div>
      </div>
    </Modal>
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
.tl-running-banner {
  padding: 12px 14px;
  border-radius: 12px;
  background: #fff8f2;
  border: 1px solid #ebd5c3;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.tl-running-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.tl-running-title {
  display: inline-flex;
  align-items: center;
  font-size: 13px;
  font-weight: 700;
  color: #4b3223;
}
.tl-running-hint {
  font-size: 12px;
  color: #7c6f64;
}
.tl-running-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.tl-running-item {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 12.5px;
  color: #362a22;
}
.tl-running-type {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 8px;
  border-radius: 999px;
  background: #f6e4d5;
  color: #8c4627;
  font-size: 11.5px;
  font-weight: 600;
  flex-shrink: 0;
}
.tl-running-name {
  font-weight: 600;
  color: #241b15;
  word-break: break-all;
  min-width: 0;
}
.tl-running-elapsed {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-weight: 700;
  color: #b4532a;
}
.tl-running-jump {
  margin-left: auto;
  border: 1px solid #dfbaa6;
  background: #ffffff;
  color: #9f4a27;
  padding: 4px 10px;
  border-radius: 7px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}
.tl-running-jump:hover {
  background: #9f4a27;
  border-color: #9f4a27;
  color: #ffffff;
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
.tl-btn-accent,
.tl-op-btn-accent {
  color: #9f4a27;
  border-color: #dfbaa6;
  background: #fff8f3;
}
.tl-btn-accent:hover,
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
.tl-change-summary {
  display: flex;
  gap: 8px;
  align-items: baseline;
  margin-top: 10px;
  font-size: 13px;
  color: #703619;
  font-weight: 600;
}
.tl-change-summary-dot { flex: none; width: 7px; height: 7px; border-radius: 50%; background: #b25432; }
.tl-wps-modal-title { padding-right: 30px; color: #241b15; }
.tl-wps-modal-title-main, .tl-wps-modal-sub, .tl-detail-tabs, .tl-detail-toolbar, .tl-pill-group,
.tl-field-type-list, .tl-detail-warn-list, .tl-size-flow, .tl-detail-body-summary,
.tl-detail-dlbar, .tl-detail-dl-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.tl-wps-modal-title-main { font-size: 18px; }
.tl-wps-modal-title-main svg { color: #9f4a27; }
.tl-wps-modal-sub { margin: 4px 0 14px; font-size: 13px; color: #594e45; font-weight: 400; gap: 2px 8px; }
.tl-wps-modal-file { max-width: 100%; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.tl-wps-detail {
  --line: #e7dfd6;
  --accent: #9f4a27;
  --paper: #fbf8f4;
  color: #362a22;
  font-size: 13px;
  line-height: 1.55;
  font-variant-numeric: tabular-nums;
  overflow-wrap: anywhere;
}
.tl-wps-detail .tl-muted, .tl-detail-metric-sub { font-size: 12px; color: #706258; }
.tl-detail-loading, .tl-detail-empty-box { padding: 28px 12px; text-align: center; color: #6d6157; }
.tl-detail-metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; }
.tl-detail-metric {
  display: grid;
  gap: 4px;
  align-content: start;
  padding: 11px 12px;
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 9px;
}
.tl-detail-metric-label { color: #6d6157; }
.tl-detail-metric-val { color: #241b15; font-size: 16px; }
.tl-muted-strong { font-size: 14px; color: #66584c; }
.tl-detail-delta { font-size: 12px; color: #6d6157; }
.tl-detail-delta.up, .tl-detail-delta.down { color: var(--accent); font-weight: 600; }
.tl-wps-detail .ok, .tl-val-after, .tl-diff-after { color: #16643b; }
.tl-wps-detail .warn { color: #994a08; }
.tl-detail-calm-box, .tl-detail-warn-box, .tl-detail-err-box, .tl-detail-legacy {
  padding: 9px 12px;
  border-radius: 7px;
  margin: 10px 0;
}
.tl-detail-calm-box { color: #555e61; background: #f3f6f6; }
.tl-detail-warn-box, .tl-detail-legacy { color: #874309; background: #fff5df; }
.tl-detail-err-box { color: #9e2828; background: #fff0ee; }
.tl-detail-warn-title, .tl-detail-err-title { font-weight: 600; }
.tl-detail-err-list, .tl-ops-list { margin: 5px 0 0; padding-left: 20px; }
.tl-detail-err-list { max-height: 108px; overflow: auto; }
.tl-detail-tabs { gap: 18px; border-bottom: 1px solid var(--line); }
.tl-detail-tab {
  display: inline-flex;
  gap: 6px;
  align-items: center;
  border: none;
  border-bottom: 2px solid transparent;
  background: transparent;
  padding: 9px 1px;
  cursor: pointer;
  color: #594e45;
  font-size: 14px;
  font-weight: 600;
}
.tl-detail-tab:hover, .tl-detail-tab.active { color: var(--accent); }
.tl-detail-tab.active { border-bottom-color: currentColor; }
.tl-detail-tab-badge, .tl-status-tag, .tl-type-pill, .tl-risk-pill {
  font-size: 12px;
  font-weight: 500;
  line-height: 1.7;
  padding: 1px 7px;
  background: #f3efeb;
  border-radius: 5px;
}
.tl-detail-pane { padding: 14px 2px 4px; max-height: clamp(210px, 100dvh - 430px, 480px); overflow: auto; }
.tl-detail-toolbar, .tl-detail-body-summary, .tl-detail-dlbar { justify-content: space-between; }
.tl-detail-toolbar { margin-bottom: 10px; }
.tl-detail-table-wrap { border: 1px solid var(--line); border-radius: 8px; overflow: auto; max-height: 34vh; }
.tl-detail-table { width: 100%; min-width: 430px; table-layout: fixed; border-spacing: 0; }
.tl-detail-table th, .tl-detail-table td { padding: 9px 10px; vertical-align: middle; text-align: left; }
.tl-detail-table th { position: sticky; top: 0; background: #f6f1eb; color: #645649; font-size: 12px; }
.tl-detail-table td { border-top: 1px solid #f0e9e1; }
.tl-detail-table tbody tr:hover { background: var(--paper); }
.tl-toc-table th:first-child { width: 90px; }
.tl-toc-table th:nth-child(n+3) { width: 78px; }
.tl-status-tag.changed, .tl-type-pill.has-change, .tl-detail-tab.active .tl-detail-tab-badge { color: #904121; background: #f9e6d7; }
.tl-status-tag.added { color: #16643b; background: #e3f5eb; }
.tl-status-tag.removed { color: #a1332c; background: #ffe8e6; }
.tl-page-cell, .tl-field-instr { font-family: ui-monospace, Consolas, monospace; }
.tl-page-cell:last-child { font-weight: 600; }
.tl-detail-h4 { margin: 14px 0 7px; font-size: 14px; color: #362a22; }
.tl-detail-h4:first-child { margin-top: 0; }
.tl-detail-warn-list { margin-top: 6px; }
.tl-risk-pill { background: #fff; }
.tl-field-table { min-width: 550px; }
.tl-field-instr, .tl-field-type-name { font-size: 12px; color: #594e45; }
.tl-val-before, .tl-val-after, .tl-val-arrow { display: inline; }
.tl-val-before, .tl-diff-before { color: #98402e; }
.tl-val-arrow { margin: 0 6px; color: #7c6f64; }
.tl-size-flow { background: var(--paper); border-radius: 7px; padding: 10px 14px; }
.tl-size-item { flex: 1; display: flex; align-items: baseline; flex-wrap: wrap; justify-content: center; gap: 0 8px; }
.tl-size-arrow, .tl-size-item span { color: #6d6157; }
.tl-ops-list li { margin-bottom: 5px; }
.tl-ops-list li::marker { font-weight: 600; color: var(--accent); }
.tl-detail-dlbar { border-top: 1px solid var(--line); margin-top: 12px; padding-top: 14px; }
.tl-detail-dl-note { display: grid; gap: 2px; }
@media (max-width: 760px) {
  .tl-detail-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .tl-detail-metric { padding: 8px; gap: 2px; }
  .tl-detail-metric-val { font-size: 14px; }
  .tl-detail-tabs { justify-content: space-between; gap: 2px; }
  .tl-detail-tab { font-size: 13px; }
  .tl-detail-tab-badge, .tl-detail-dl-note { display: none; }
  .tl-toc-table { min-width: 0; font-size: 12px; }
  .tl-toc-table th, .tl-toc-table td { padding: 8px 4px; }
  .tl-toc-table th:first-child { width: 66px; }
  .tl-toc-table th:nth-child(n+3) { width: 48px; }
  .tl-status-tag { padding: 1px 4px; }
  .tl-detail-dl-actions { width: 100%; }
  .tl-detail-dl-actions a { flex: auto; }
  .tl-size-item { flex-direction: column; align-items: center; font-size: 12px; }
}
</style>
