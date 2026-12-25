<script setup lang="ts">
import { computed } from 'vue';
import type { WritingHabitVisualConfig } from '@/api/types';

const props = withDefaults(defineProps<{
  title: string;
  triggerHint?: string;
  guidance?: string;
  visualConfig: WritingHabitVisualConfig;
  compact?: boolean;
}>(), {
  triggerHint: '',
  guidance: '',
  compact: false,
});

const kind = computed(() => props.visualConfig?.kind || 'custom_rule');

const proofCardColumns = computed(() => {
  const cols = props.visualConfig?.columns;
  if (Array.isArray(cols) && cols.length) {
    return cols
      .filter((c) => c && String(c.label || '').trim())
      .map((c) => ({
        label: String(c.label || '').trim(),
        sample: String(c.sample || '').trim() || `示例${String(c.label || '').trim()}`,
      }));
  }
  return [
    { label: '姓名', sample: '王力志' },
    { label: '职务', sample: '项目经理' },
  ];
});

const proofCardRepeat = computed(() => props.visualConfig?.repeat_header !== false);
const proofCardRoles = computed(() => (props.visualConfig?.role_order || []).filter(Boolean));

const gridColCount = computed(() => {
  const n = Number(props.visualConfig?.columns);
  return Number.isFinite(n) && n >= 1 && n <= 3 ? Math.round(n) : 2;
});

const gridCells = computed(() => {
  const raw = props.visualConfig?.cells;
  if (Array.isArray(raw) && raw.length) return raw;
  return [
    { label: '法定代表人身份证正面', placeholder: '【待办-P0：粘贴法定代表人身份证正面复印件并盖公章】' },
    { label: '法定代表人身份证反面', placeholder: '【待办-P0：粘贴法定代表人身份证反面复印件并盖公章】' },
  ];
});

const gridBoxHeightPx = computed(() => {
  const cm = Number(props.visualConfig?.min_row_height_cm) || 5.2;
  const clamped = Math.max(2.0, Math.min(6.0, cm));
  return props.compact ? Math.round(clamped * 12) : Math.round(clamped * 20);
});

const orderedItems = computed(() => {
  const raw = props.visualConfig?.items;
  if (Array.isArray(raw) && raw.length) return raw.filter((it) => it && String(it.title || '').trim());
  return [];
});

const summaryCols = computed(() => {
  const raw = props.visualConfig?.summary_columns;
  if (Array.isArray(raw) && raw.length) return raw;
  return ['序号', '项目名称', '委托人', '合同金额', '签订时间', '备注'];
});

const perfPrefix = computed(() => String(props.visualConfig?.item_prefix || '业绩').trim() || '业绩');
</script>

<template>
  <div class="word-stage" :class="{ 'is-compact': compact }">
    <div class="word-sheet">
      <!-- 1. Proof Card (e.g. 3x2 repeating header personnel proof card) -->
      <template v-if="kind === 'proof_card'">
        <div v-if="!compact && proofCardRoles.length" class="word-meta-strip">
          排布顺序：{{ proofCardRoles.join(' → ') }}
        </div>
        <div class="word-h2">
          {{ proofCardColumns[1]?.sample || '拟派人员' }}—{{ proofCardColumns[0]?.sample || '王力志' }}
        </div>
        <table class="word-tbl">
          <thead>
            <tr>
              <th v-for="(col, idx) in proofCardColumns" :key="`h-${idx}`">{{ col.label }}</th>
            </tr>
            <tr class="word-tbl-val-hdr">
              <td v-for="(col, idx) in proofCardColumns" :key="`v-${idx}`">{{ col.sample }}</td>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td :colspan="proofCardColumns.length" class="word-scan-cell">
                <div class="word-scan-box">
                  <div class="word-scan-bar" />
                  <div class="word-scan-title">执业资格证书 / 职称证书扫描件</div>
                  <div class="word-scan-lines"><span /><span /></div>
                  <div class="word-seal" />
                </div>
              </td>
            </tr>
          </tbody>
        </table>

        <!-- Page break indicator demonstrating cross-page repeating header -->
        <div class="word-page-break">
          <span>{{ proofCardRepeat ? '第 2 页 · 跨页自动重复表头' : '第 2 页 · 表头不重复' }}</span>
        </div>
        <table class="word-tbl">
          <thead v-if="proofCardRepeat">
            <tr class="word-repeat-tint">
              <th v-for="(col, idx) in proofCardColumns" :key="`rh-${idx}`">{{ col.label }}</th>
            </tr>
            <tr class="word-tbl-val-hdr word-repeat-tint">
              <td v-for="(col, idx) in proofCardColumns" :key="`rv-${idx}`">{{ col.sample }}</td>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td :colspan="proofCardColumns.length" class="word-scan-cell">
                <div class="word-scan-box is-short">
                  <div class="word-scan-title">社保缴费证明 / 劳动合同扫描件</div>
                  <div v-if="!compact && visualConfig.missing_placeholder" class="word-todo" style="margin-top: 6px">
                    {{ visualConfig.missing_placeholder }}
                  </div>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </template>

      <!-- 2. Image Grid (e.g. 2-column side-by-side ID card paste box) -->
      <template v-else-if="kind === 'image_grid'">
        <div class="word-h2">附：身份证明复印件粘贴区</div>
        <div
          class="word-grid-tbl"
          :style="{ gridTemplateColumns: `repeat(${gridColCount}, minmax(0, 1fr))` }"
        >
          <div
            v-for="(cell, idx) in (compact ? gridCells.slice(0, 4) : gridCells)"
            :key="idx"
            class="word-grid-cell"
            :style="{ minHeight: `${gridBoxHeightPx}px` }"
          >
            <div v-if="cell.label" class="word-grid-label">{{ cell.label }}</div>
            <div class="word-id-frame">
              <span v-if="cell.placeholder" class="word-todo">{{ cell.placeholder }}</span>
              <span v-else class="word-muted-note">粘贴对应扫描件并加盖公章</span>
            </div>
          </div>
        </div>
        <div v-if="!compact" class="word-footnote">
          当前布局：{{ gridColCount }} 列并排 · 单格保底高度 {{ Number(visualConfig.min_row_height_cm || 5.2).toFixed(1) }} cm
        </div>
      </template>

      <!-- 3. Ordered Sections (qualifications / credit websites / financial audit) -->
      <template v-else-if="kind === 'ordered_sections'">
        <div v-if="visualConfig.lead_section" class="word-sec-row is-lead">
          <div class="word-h2">（一）{{ visualConfig.lead_section }}</div>
          <div v-if="!compact" class="word-p">
            <span class="word-todo">【待办-P2：按招标原件口径核签承诺函并加盖公章】</span>
          </div>
        </div>
        <div
          v-for="(item, idx) in (compact ? orderedItems.slice(0, 4) : orderedItems)"
          :key="idx"
          class="word-sec-row"
        >
          <div class="word-h2">
            <span class="word-sec-num">{{ idx + 1 }}.</span> {{ item.title }}
          </div>
          <div class="word-sec-note">
            <span class="word-mini-scan-tag">原件 / 截图位</span>
            <span v-if="item.note">{{ item.note }}</span>
          </div>
        </div>
        <div v-if="compact && orderedItems.length > 4" class="word-more-hint">
          ……共 {{ orderedItems.length }} 项独立子标题（自动进入目录）
        </div>
      </template>

      <!-- 4A. Paired Layout: Resume + Proof Card -->
      <template v-else-if="kind === 'paired_layout' && visualConfig.variant === 'resume_and_card'">
        <div class="word-h2">1. 项目经理—王力志</div>
        <table class="word-tbl word-tbl-sm">
          <tbody>
            <tr>
              <th>姓 名</th>
              <td>{{ visualConfig.prefill_known_facts !== false ? '王力志' : '' }}</td>
              <th>年 龄</th>
              <td><span class="word-todo">【待办-P2：核填】</span></td>
            </tr>
            <tr>
              <th>职 称</th>
              <td>{{ visualConfig.prefill_known_facts !== false ? '工程师' : '' }}</td>
              <th>建造师证号</th>
              <td>{{ visualConfig.prefill_known_facts !== false ? '鲁2372022202270996' : '（空白）' }}</td>
            </tr>
          </tbody>
        </table>
        <div v-if="visualConfig.pair_detail_and_proof !== false" class="word-pair-connector">
          ↓ 紧跟该人员 3×2 跨页表头证照卡（表与证照不分离）
        </div>
        <table v-if="visualConfig.pair_detail_and_proof !== false" class="word-tbl word-tbl-sm">
          <thead>
            <tr><th>姓名</th><th>职务</th></tr>
            <tr class="word-tbl-val-hdr"><td>王力志</td><td>项目经理</td></tr>
          </thead>
          <tbody>
            <tr><td colspan="2" class="word-scan-mini">二级建造师证 · 安考B证 · 社保原件</td></tr>
          </tbody>
        </table>
      </template>

      <!-- 4B. Paired Layout: Performance Showcase -->
      <template v-else-if="kind === 'paired_layout'">
        <div class="word-h2">（一）近年完成的类似项目汇总表</div>
        <table class="word-tbl word-tbl-sm">
          <thead>
            <tr>
              <th v-for="(c, idx) in summaryCols.slice(0, compact ? 4 : 6)" :key="idx">{{ c }}</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td>1</td>
              <td>XX分公司阴极保护整改项目</td>
              <td v-if="(compact ? 4 : 6) >= 3">国家管网XX分公司</td>
              <td v-if="(compact ? 4 : 6) >= 4">116.2万元</td>
              <td v-if="!compact && summaryCols.length >= 5">2025-04</td>
              <td v-if="!compact && summaryCols.length >= 6">附合同/验收</td>
            </tr>
          </tbody>
        </table>
        <div class="word-h2" style="margin-top: 8px">（二）{{ perfPrefix }}1：XX分公司阴极保护整改项目</div>
        <div class="word-paired-flow">
          <span v-if="visualConfig.pair_detail_and_proof !== false" class="word-flow-pill">① 单项目情况表</span>
          <span v-if="visualConfig.pair_detail_and_proof !== false" class="word-flow-arrow">→</span>
          <span class="word-flow-pill">② 合同首页/范围/签章</span>
          <span class="word-flow-arrow">→</span>
          <span class="word-flow-pill">③ 验收/发票原件</span>
        </div>
        <div v-if="!compact && visualConfig.separate_buckets !== false" class="word-footnote">
          资格业绩、商务评分业绩与项目经理业绩独立分区，序号与汇总表严格 1 对 1
        </div>
      </template>

      <!-- 5. Review Index Hyperlinks -->
      <template v-else-if="kind === 'index_links'">
        <div class="word-h2">初步评审索引表（动态链接与页码域）</div>
        <table class="word-tbl word-tbl-sm">
          <thead>
            <tr>
              <th>评审因素</th>
              <th>偏离情况</th>
              <th>对应位置与页码</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td>营业执照</td>
              <td>
                <span v-if="visualConfig.keep_deviation_todo !== false" class="word-todo">【待办-P1：核对】</span>
                <span v-else>响应</span>
              </td>
              <td>
                <span class="word-link">
                  {{ visualConfig.link_granularity === 'chapter' ? '八、营业执照与资质' : '（一）营业执照' }}
                </span>（第 18 页）
              </td>
            </tr>
            <tr>
              <td>项目经理资格</td>
              <td>
                <span v-if="visualConfig.keep_deviation_todo !== false" class="word-todo">【待办-P1：核对】</span>
                <span v-else>响应</span>
              </td>
              <td>
                <span class="word-link">
                  {{ visualConfig.link_granularity === 'chapter' ? '十五、项目管理机构' : '1. 项目经理简历与证照' }}
                </span>（第 52 页）
              </td>
            </tr>
          </tbody>
        </table>
      </template>

      <!-- 6. Custom Plain-Chinese Rule -->
      <template v-else>
        <div class="word-h2">{{ title || '自定义写标习惯' }}</div>
        <div v-if="triggerHint" class="word-p"><strong>适用场景：</strong>{{ triggerHint }}</div>
        <div class="word-p" style="white-space: pre-wrap">
          {{ visualConfig.extra_notes || guidance || '（填写期望的排版或编写要求后，此处显示规范说明）' }}
        </div>
      </template>
    </div>
  </div>
</template>

<style scoped>
.word-stage {
  background: #f3f1ec;
  border: 1px solid #e4dfd6;
  border-radius: 10px;
  padding: 14px;
}

.word-stage.is-compact {
  padding: 10px;
}

.word-sheet {
  background: #ffffff;
  border: 1px solid #dcd7ce;
  border-radius: 4px;
  box-shadow: 0 2px 8px rgba(32, 26, 18, 0.06);
  padding: 16px 18px;
  color: #1f1f1f;
  font-family: 'SimSun', 'STSong', 'Songti SC', Georgia, serif;
  font-size: 12px;
  line-height: 1.55;
}

.is-compact .word-sheet {
  padding: 11px 12px;
  font-size: 11px;
  line-height: 1.45;
}

.word-meta-strip {
  font-family: system-ui, -apple-system, sans-serif;
  font-size: 11px;
  color: #6b645c;
  background: #faf8f4;
  border: 1px dashed #ddd6ca;
  border-radius: 6px;
  padding: 4px 8px;
  margin-bottom: 8px;
}

.word-h2 {
  font-weight: 700;
  font-size: 13px;
  color: #141414;
  margin-bottom: 6px;
}

.is-compact .word-h2 {
  font-size: 11.5px;
  margin-bottom: 4px;
}

.word-p {
  margin: 4px 0;
  color: #2c2c2c;
}

.word-tbl {
  width: 100%;
  border-collapse: collapse;
  table-layout: fixed;
  margin: 4px 0;
}

.word-tbl th,
.word-tbl td {
  border: 1px solid #333;
  padding: 4px 6px;
  text-align: center;
  vertical-align: middle;
  word-break: break-word;
}

.word-tbl th {
  font-weight: 700;
  background: #fafafa;
}

.word-tbl-sm th,
.word-tbl-sm td {
  padding: 3px 5px;
  font-size: 11px;
}

.is-compact .word-tbl th,
.is-compact .word-tbl td {
  padding: 2px 4px;
  font-size: 10.5px;
}

.word-tbl-val-hdr td {
  font-weight: 400;
  background: #ffffff;
}

.word-repeat-tint th,
.word-repeat-tint td {
  background: #fff9ef;
}

.word-scan-cell {
  padding: 8px !important;
  background: #ffffff;
}

.is-compact .word-scan-cell {
  padding: 5px !important;
}

.word-scan-box {
  position: relative;
  border: 1px solid #d7d1c7;
  background: #fbfaf7;
  padding: 12px 10px;
  min-height: 66px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 5px;
}

.is-compact .word-scan-box {
  min-height: 40px;
  padding: 6px 8px;
}

.word-scan-box.is-short {
  min-height: 44px;
}

.is-compact .word-scan-box.is-short {
  min-height: 28px;
}

.word-scan-bar {
  width: 52%;
  height: 4px;
  border-radius: 2px;
  background: #c84b31;
  opacity: 0.7;
}

.word-scan-title {
  font-family: system-ui, -apple-system, sans-serif;
  font-size: 11px;
  color: #5a544c;
  font-weight: 500;
}

.is-compact .word-scan-title {
  font-size: 10px;
}

.word-scan-lines {
  display: flex;
  flex-direction: column;
  gap: 4px;
  width: 60%;
}

.word-scan-lines span {
  height: 4px;
  border-radius: 2px;
  background: #e5e0d7;
}

.word-scan-lines span:last-child {
  width: 72%;
}

.word-seal {
  position: absolute;
  right: 12px;
  bottom: 8px;
  width: 24px;
  height: 24px;
  border-radius: 50%;
  border: 2px solid rgba(196, 45, 45, 0.55);
}

.is-compact .word-seal {
  width: 16px;
  height: 16px;
  right: 8px;
  bottom: 5px;
}

.word-page-break {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 8px 0 6px;
  font-family: system-ui, -apple-system, sans-serif;
  font-size: 10.5px;
  color: #9a5b13;
}

.word-page-break::before,
.word-page-break::after {
  content: '';
  flex: 1;
  border-top: 1px dashed #d6a468;
}

.word-grid-tbl {
  display: grid;
  border-top: 1px solid #333;
  border-left: 1px solid #333;
}

.word-grid-cell {
  border-right: 1px solid #333;
  border-bottom: 1px solid #333;
  padding: 6px 8px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  text-align: center;
}

.word-grid-label {
  font-weight: 700;
  font-size: 11.5px;
  color: #1f1f1f;
}

.is-compact .word-grid-label {
  font-size: 10.5px;
}

.word-id-frame {
  width: 100%;
  padding: 6px 4px;
  border: 1px dashed #c7c0b5;
  background: #fcfbf9;
  border-radius: 3px;
}

.word-todo {
  display: inline;
  background: #fff200;
  color: #c00000;
  font-weight: 700;
  padding: 0 2px;
  font-size: 10.5px;
}

.word-muted-note {
  font-family: system-ui, -apple-system, sans-serif;
  font-size: 10.5px;
  color: #7a7369;
}

.word-footnote {
  margin-top: 8px;
  font-family: system-ui, -apple-system, sans-serif;
  font-size: 11px;
  color: #7c756c;
  text-align: right;
}

.word-sec-row {
  padding: 4px 0;
  border-bottom: 1px dashed #ece7de;
}

.word-sec-row:last-of-type {
  border-bottom: none;
}

.word-sec-row.is-lead {
  background: #fcfaf6;
  padding: 5px 8px;
  border-radius: 4px;
  margin-bottom: 4px;
  border-bottom: none;
}

.word-sec-num {
  color: #9a5b13;
  margin-right: 2px;
}

.word-sec-note {
  display: flex;
  align-items: center;
  gap: 6px;
  font-family: system-ui, -apple-system, sans-serif;
  font-size: 11px;
  color: #6d665d;
  padding-left: 14px;
}

.is-compact .word-sec-note {
  font-size: 10px;
}

.word-mini-scan-tag {
  font-size: 10px;
  padding: 0 5px;
  border-radius: 3px;
  background: #f1ede6;
  color: #5f574d;
  flex-shrink: 0;
}

.word-more-hint {
  margin-top: 4px;
  font-family: system-ui, -apple-system, sans-serif;
  font-size: 10.5px;
  color: #7b746a;
  text-align: right;
}

.word-pair-connector {
  margin: 5px 0;
  text-align: center;
  font-family: system-ui, -apple-system, sans-serif;
  font-size: 10.5px;
  color: #9a5b13;
  font-weight: 600;
}

.word-scan-mini {
  font-family: system-ui, -apple-system, sans-serif;
  font-size: 10.5px;
  color: #635c53;
  background: #fbfaf7;
  padding: 6px !important;
}

.word-paired-flow {
  display: flex;
  align-items: center;
  gap: 5px;
  flex-wrap: wrap;
  margin-top: 4px;
  font-family: system-ui, -apple-system, sans-serif;
}

.word-flow-pill {
  font-size: 10.5px;
  padding: 2px 7px;
  border-radius: 4px;
  background: #f6f3ed;
  border: 1px solid #dfd9ce;
  color: #3a352f;
}

.word-flow-arrow {
  color: #9a5b13;
  font-weight: 700;
  font-size: 11px;
}

.word-link {
  color: #0563c1;
  text-decoration: underline;
}
</style>
