<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { Checkbox, InputNumber, Select, SelectOption } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type { DriveSyncPreviewResponse, DriveSyncRootInfo } from '@/api/types';
import Icon from '@/components/Icon.vue';
import { useToast } from '@/stores/toast';

const props = defineProps<{
  open: boolean;
}>();

const emit = defineEmits<{
  close: [];
  applied: [];
  openBatchEnrich: [];
}>();

const toast = useToast();
const loadingRoots = ref(false);
const configured = ref(false);
const roots = ref<DriveSyncRootInfo[]>([]);
const sourcePath = ref('');
const ledgerPath = ref('');
const hotSinceYear = ref(2023);
const hotOnly = ref(false);
const runningPreview = ref(false);
const runningApply = ref(false);
const errorText = ref('');
const report = ref<DriveSyncPreviewResponse | null>(null);

const isApplied = computed(
  () => report.value?.mode === 'apply' && Boolean(report.value?.apply_counts),
);

const modalHeading = computed(() => {
  if (isApplied.value && report.value?.apply_counts) {
    return `目录增量同步已完成（更新 ${report.value.apply_counts.touched_contracts} 份合同）`;
  }
  return '合同目录智能分拣 ＋ 台账增量同步';
});

const allFolderOptions = computed(() => {
  const out: Array<{ label: string; value: string }> = [];
  for (const r of roots.value) {
    out.push({ label: `[根目录] ${r.name} (${r.root})`, value: r.root });
    for (const sub of r.subfolders) {
      const seg = sub.split(/[\\/]/).pop() || sub;
      out.push({ label: `└─ ${seg}`, value: sub });
    }
  }
  return out;
});

const allLedgerOptions = computed(() => {
  const out: string[] = [];
  for (const r of roots.value) {
    for (const l of r.ledgers) out.push(l);
  }
  return out;
});

async function loadRoots() {
  loadingRoots.value = true;
  errorText.value = '';
  report.value = null;
  try {
    const res = await api.getDriveSyncRoots();
    configured.value = res.configured;
    roots.value = res.roots;
    if (res.roots.length && !sourcePath.value) {
      sourcePath.value = res.roots[0].root;
    }
    if (allLedgerOptions.value.length && !ledgerPath.value) {
      ledgerPath.value = allLedgerOptions.value[0];
    }
  } catch (err) {
    errorText.value = err instanceof ApiError ? err.message : '加载可同步目录配置失败。';
  } finally {
    loadingRoots.value = false;
  }
}

function resetToConfigure() {
  report.value = null;
  errorText.value = '';
}

watch(() => props.open, (isOpen) => {
  if (isOpen) void loadRoots();
});

watch([sourcePath, ledgerPath, hotSinceYear, hotOnly], () => {
  if (report.value && report.value.mode === 'dry_run') {
    report.value = null;
  }
});

async function handlePreview() {
  if (!sourcePath.value.trim() || runningPreview.value) return;
  runningPreview.value = true;
  errorText.value = '';
  try {
    report.value = await api.previewDriveSync({
      source_path: sourcePath.value.trim(),
      ledger_path: ledgerPath.value.trim() || null,
      hot_since_year: hotSinceYear.value,
      hot_only: hotOnly.value,
    });
  } catch (err) {
    errorText.value = err instanceof ApiError ? err.message : '目录体检预览失败。';
  } finally {
    runningPreview.value = false;
  }
}

async function handleApply() {
  if (!sourcePath.value.trim() || runningApply.value) return;
  runningApply.value = true;
  errorText.value = '';
  try {
    const res = await api.applyDriveSync({
      source_path: sourcePath.value.trim(),
      ledger_path: ledgerPath.value.trim() || null,
      hot_since_year: hotSinceYear.value,
      hot_only: hotOnly.value,
    });
    report.value = res;
    const ac = res.apply_counts;
    toast.success(
      `目录增量同步完成`,
      ac
        ? `新增 ${ac.created_files} 件，复用已有 ${ac.reused_files} 件，更新 ${ac.touched_contracts} 份合同`
        : undefined,
    );
    emit('applied');
  } catch (err) {
    errorText.value = err instanceof ApiError ? err.message : '执行目录增量同步失败。';
  } finally {
    runningApply.value = false;
  }
}
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="modal-backdrop" @click.self="!runningApply && emit('close')" @keydown.esc.stop="!runningApply && emit('close')">
      <section
        class="modal-panel wide"
        style="max-width: 960px; width: 95vw"
        role="dialog"
        aria-modal="true"
        aria-label="合同目录智能分拣同步"
        data-testid="drive-sync-modal"
      >
        <header class="modal-header">
          <div>
            <h3 class="card-title">{{ modalHeading }}</h3>
            <div class="subtle" style="font-size: 12px; margin-top: 2px">
              <template v-if="isApplied">
                文件已写入公司档案中心并刷新列表，可返回档案列表查看，或直接进入下一步 AI 批量识别。
              </template>
              <template v-else>
                原盘严格只读 · 自动收编五件套 · 跳过备货单/报价单/竣工分册 · 自动去重 `_页面_xxx.jpg` 和同名副本图 · PDF 原样懒入库
              </template>
            </div>
          </div>
          <button type="button" class="btn btn-ghost btn-sm" :disabled="runningApply" @click="emit('close')">
            <Icon name="x" :size="16" />
          </button>
        </header>

        <div class="modal-body stack-md" style="max-height: 74vh; overflow-y: auto">
          <div v-if="errorText" class="banner banner-danger" role="alert">{{ errorText }}</div>
          <div v-if="loadingRoots" class="empty-state"><span class="spinner" /> 正在检测受控同步目录…</div>

          <template v-else-if="!configured">
            <div class="banner banner-info">
              <Icon name="shield" :size="16" />
              <div>
                <strong>当前服务端未开放网页本地目录白名单（安全默认）。</strong>
                <div style="margin-top: 4px; font-size: 12.5px">
                  如需在网页直接体验目录扫描，请通过环境变量 <code>COMPANY_BID_SYNC_ALLOWED_ROOTS</code> 指定允许的只读根目录，或在服务器直接运行命令行脚本：
                </div>
              </div>
            </div>
            <pre class="code-block">.\scripts\sync_contract_drive.ps1 -Source "D:\2012年开始合同扫描件" -Ledger "D:\合同统计\合同台账.xlsx" -HotSince 2023</pre>
          </template>

          <template v-else>
            <!-- PHASE 1: Configuration & Preview (hidden once apply succeeds) -->
            <template v-if="!isApplied">
              <div
                v-if="allFolderOptions.length <= 1 && allLedgerOptions.length === 0"
                class="banner banner-info"
                style="font-size: 12.5px"
              >
                <Icon name="folder" :size="16" />
                <div>
                  <strong>同步根目录已启用，但目前目录为空。</strong>
                  请将合同扫描件文件夹及台账（<code>.xlsx</code> / <code>.csv</code>）拷贝或只读挂载至服务器同步目录（如 <code>/home/docker/app/bid-2/import/</code>），刷新后即可在下方下拉框直接选择并一键入库。
                </div>
              </div>
              <div class="grid-2">
                <div class="field">
                  <label class="field-label">待扫描合同目录（严格只读）*</label>
                  <Select v-model:value="sourcePath" style="width: 100%">
                    <SelectOption v-for="opt in allFolderOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</SelectOption>
                  </Select>
                </div>
                <div class="field">
                  <label class="field-label">合同统计台账（可选，.xlsx / .csv）</label>
                  <Select v-model:value="ledgerPath" style="width: 100%">
                    <SelectOption value="">不挂接台账（仅按目录与文件名建档）</SelectOption>
                    <SelectOption v-for="l in allLedgerOptions" :key="l" :value="l">{{ l.split(/[\\/]/).pop() }} ({{ l }})</SelectOption>
                  </Select>
                </div>
              </div>

              <div style="display: flex; align-items: center; gap: 16px; flex-wrap: wrap">
                <div style="display: flex; align-items: center; gap: 8px">
                  <label class="field-label" style="margin: 0">热区起始年份：</label>
                  <InputNumber v-model:value="hotSinceYear" :min="2000" :max="2035" :precision="0" style="width: 100px" />
                </div>
                <Checkbox v-model:checked="hotOnly">
                  本次仅同步热区年份（跳过更早历史冷档）
                </Checkbox>
                <button
                  type="button"
                  class="btn btn-secondary"
                  style="margin-left: auto"
                  :disabled="runningPreview || runningApply"
                  data-testid="drive-sync-preview-btn"
                  @click="handlePreview"
                >
                  <span v-if="runningPreview" class="spinner" />
                  <span>{{ runningPreview ? '正在只读体检…' : '1. 只读分拣预览（零写入）' }}</span>
                </button>
              </div>
            </template>

            <template v-if="report">
              <div class="banner" :class="isApplied ? 'banner-success' : 'banner-info'">
                <Icon :name="isApplied ? 'check' : 'shield'" :size="16" />
                <div style="font-size: 12.5px">
                  <template v-if="isApplied && report.apply_counts">
                    <strong>已完成增量同步（耗时 {{ report.apply_counts.elapsed_seconds }}s）：</strong>
                    新增核心文件 <b>{{ report.apply_counts.created_files }}</b> 件，复用已有 <b>{{ report.apply_counts.reused_files }}</b> 件，
                    更新 <b>{{ report.apply_counts.touched_contracts }}</b> 份合同（已保护 {{ report.apply_counts.preserved_verified_contracts }} 份人工已核定卡片不被覆盖）。
                    <div class="subtle mono" style="font-size: 11.5px; margin-top: 3px">
                      同步目录：{{ sourcePath }}
                    </div>
                  </template>
                  <template v-else>
                    <strong>只读预览就绪（耗时 {{ report.counts.elapsed_seconds }}s）：</strong>
                    发现 <b>{{ report.counts.discovered_contracts }}</b> 份合同（热区 {{ report.counts.hot_contracts }} / 历史冷档 {{ report.counts.cold_contracts }}），
                    待新增 <b>{{ report.counts.new_files_to_import }}</b> 件，复用已有 <b>{{ report.counts.already_in_archive_files }}</b> 件。
                  </template>
                </div>
              </div>

              <div v-if="isApplied && report.apply_counts" class="sync-kpi-grid">
                <div class="kpi-tile">
                  <div class="kpi-label">新增核心文件</div>
                  <div class="sync-kpi-num">{{ report.apply_counts.created_files }}</div>
                  <div class="subtle" style="font-size: 11.5px">复用已有 {{ report.apply_counts.reused_files }} 件</div>
                </div>
                <div class="kpi-tile">
                  <div class="kpi-label">更新合同套包</div>
                  <div class="sync-kpi-num">{{ report.apply_counts.touched_contracts }}</div>
                  <div class="subtle" style="font-size: 11.5px">
                    已保护人工核定 {{ report.apply_counts.preserved_verified_contracts }} 份
                  </div>
                </div>
                <div class="kpi-tile">
                  <div class="kpi-label">已跳过噪音过程件</div>
                  <div class="sync-kpi-num">{{ report.counts.skipped_clutter_files }}</div>
                  <div class="subtle" style="font-size: 11.5px">备货单 / 报价单 / 竣工分册等</div>
                </div>
                <div class="kpi-tile">
                  <div class="kpi-label">已去重图像</div>
                  <div class="sync-kpi-num">{{ report.counts.skipped_duplicate_page_exports + report.counts.skipped_twin_images }}</div>
                  <div class="subtle" style="font-size: 11.5px">
                    页图 {{ report.counts.skipped_duplicate_page_exports }} · 同名副本 {{ report.counts.skipped_twin_images }}
                  </div>
                </div>
              </div>

              <div v-else class="sync-kpi-grid">
                <div class="kpi-tile">
                  <div class="kpi-label">台账对齐</div>
                  <div class="sync-kpi-num">{{ report.counts.matched_with_ledger }}</div>
                  <div class="subtle" style="font-size: 11.5px">
                    仅目录 {{ report.counts.folder_only_no_ledger }} · 仅台账 {{ report.counts.ledger_only_no_folder }}
                  </div>
                </div>
                <div class="kpi-tile">
                  <div class="kpi-label">收编核心件（PDF原样）</div>
                  <div class="sync-kpi-num">{{ report.counts.core_files_selected }}</div>
                  <div class="subtle" style="font-size: 11.5px">合计仅 {{ report.counts.core_total_mb }} MB</div>
                </div>
                <div class="kpi-tile">
                  <div class="kpi-label">自动跳过噪音过程件</div>
                  <div class="sync-kpi-num">{{ report.counts.skipped_clutter_files }}</div>
                  <div class="subtle" style="font-size: 11.5px">备货单 / 报价单 / 竣工分册等</div>
                </div>
                <div class="kpi-tile">
                  <div class="kpi-label">自动同源去重图像</div>
                  <div class="sync-kpi-num">{{ report.counts.skipped_duplicate_page_exports + report.counts.skipped_twin_images }}</div>
                  <div class="subtle" style="font-size: 11.5px">
                    页图 {{ report.counts.skipped_duplicate_page_exports }} · 同名副本 {{ report.counts.skipped_twin_images }}
                  </div>
                </div>
              </div>

              <div>
                <div style="font-weight: 600; font-size: 13px; margin-bottom: 6px">
                  {{ isApplied ? '本次同步合同明细' : '典型合同分拣明细（优先展示含去重/过滤的复杂目录）' }}
                </div>
                <div class="table-wrap" style="max-height: 260px; overflow-y: auto">
                  <table class="table">
                    <thead>
                      <tr>
                        <th>合同与路径</th>
                        <th style="width: 90px">年份/分层</th>
                        <th style="width: 110px; text-align: right">金额</th>
                        <th>收编核心件</th>
                        <th style="width: 155px">过滤与去重</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr v-for="s in report.samples.slice(0, 20)" :key="s.group_key">
                        <td>
                          <div style="font-weight: 600; font-size: 12.5px">{{ s.title }}</div>
                          <div class="subtle mono" style="font-size: 11px">{{ s.rel_folder }}</div>
                        </td>
                        <td>
                          <span class="mono">{{ s.sign_year || '—' }}</span>
                          <span class="badge" :class="s.tier === 'hot' ? 'badge-brand' : 'badge-muted'" style="margin-left: 4px">
                            {{ s.tier === 'hot' ? '热区' : '冷档' }}
                          </span>
                        </td>
                        <td style="text-align: right" class="mono">
                          {{ s.amount_wan != null ? `${s.amount_wan} 万` : '—' }}
                        </td>
                        <td style="font-size: 12px">
                          <span v-for="(f, i) in s.selected_files" :key="i" class="badge badge-muted" style="margin: 1px 3px 1px 0">
                            {{ f.role }}
                          </span>
                        </td>
                        <td style="font-size: 11.5px" class="subtle">
                          <span v-if="s.skipped_clutter_count">噪音 -{{ s.skipped_clutter_count }} </span>
                          <span v-if="s.skipped_dup_pages_count">页图 -{{ s.skipped_dup_pages_count }} </span>
                          <span v-if="s.skipped_twin_images_count">副本 -{{ s.skipped_twin_images_count }}</span>
                          <span v-if="!s.skipped_clutter_count && !s.skipped_dup_pages_count && !s.skipped_twin_images_count">—</span>
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </div>
            </template>
          </template>
        </div>

        <footer class="modal-footer">
          <template v-if="isApplied">
            <button
              type="button"
              class="btn btn-ghost"
              style="margin-right: auto"
              @click="resetToConfigure"
            >
              继续同步其他目录
            </button>
            <button
              v-if="(report?.apply_counts?.touched_contracts ?? 0) > 0 || (report?.apply_counts?.created_files ?? 0) > 0"
              type="button"
              class="btn btn-secondary"
              data-testid="drive-sync-enrich-btn"
              @click="emit('openBatchEnrich')"
            >
              <Icon name="play" :size="14" />
              <span>立即 AI 批量识别 →</span>
            </button>
            <button
              type="button"
              class="btn btn-primary"
              data-testid="drive-sync-done-btn"
              @click="emit('close')"
            >
              完成并返回档案列表
            </button>
          </template>
          <template v-else>
            <button type="button" class="btn btn-secondary" :disabled="runningApply" @click="emit('close')">关闭</button>
            <button
              v-if="configured && report"
              type="button"
              class="btn btn-primary"
              :disabled="runningApply || runningPreview"
              data-testid="drive-sync-apply-btn"
              @click="handleApply"
            >
              <span v-if="runningApply" class="spinner" />
              <span>
                {{
                  runningApply
                    ? '正在增量写入并建立主档索引…'
                    : report.counts.new_files_to_import > 0
                      ? `2. 确认增量入库（新增 ${report.counts.new_files_to_import} 件）`
                      : '2. 确认增量入库（刷新台账信息）'
                }}
              </span>
            </button>
          </template>
        </footer>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.sync-kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}
.sync-kpi-num {
  font-size: 22px;
  font-weight: 700;
  margin: 4px 0 2px;
}
@media (max-width: 780px) {
  .sync-kpi-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
