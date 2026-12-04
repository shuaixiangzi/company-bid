<script setup lang="ts">
import { computed, ref } from 'vue';
import { api, ApiError } from '@/api/client';
import type {
  ArchiveExportField, ArchiveExportRequest, ArchiveExportTemplate, ArchiveSearchMatch,
  ArchiveSearchResult,
} from '@/api/types';
import Icon from '@/components/Icon.vue';
import { categoryLabel } from '@/utils/format';

const emit = defineEmits<{
  'open-material': [materialId: string];
  'open-preview': [materialId: string];
}>();
const query = ref('');
const result = ref<ArchiveSearchResult | null>(null);
const selectedKeys = ref<string[]>([]);
const busy = ref<'search' | 'template' | 'export' | null>(null);
const searchError = ref('');
const exportError = ref('');
const status = ref('');
const title = ref('公司档案汇总');
const mode = ref<ArchiveExportRequest['mode']>('default');
const attachmentMode = ref<ArchiveExportRequest['attachment_mode']>('none');
const includeGapNote = ref(true);
const templateFile = ref<File | null>(null);
const template = ref<ArchiveExportTemplate | null>(null);
const templateSelectionKey = ref('');
const tableIndex = ref(0);
const mappings = ref<Record<number, ArchiveExportField[]>>({});

const examples = ['近五年巡检业绩', '有验收且有发票的业绩', '有社保证明的人员'];
const fieldLabels: Record<ArchiveExportField, string> = {
  seq: '序号', title: '档案标题', owner: '业主', amount: '合同金额（万元）', sign_year: '签订年份', sign_date: '签订日期',
  service_scope: '服务范围', person_name: '人员姓名', certificate: '证书名称', certificate_level: '证书等级',
  certificate_no: '证书编号', issuing_authority: '发证机关', social_security: '社保时段', audit_year: '审计年度',
  audit_firm: '会计师事务所', valid_through: '有效期至', missing_gaps: '缺件提醒', blank_pending: '留待补',
};
const flagLabels: Record<string, string> = {
  has_cover: '首页', has_scope: '范围页', has_contract_stamp: '合同签章', has_invoice: '发票', has_acceptance: '验收',
  has_award_notice: '中标通知', has_social_security: '社保证明', has_labor_contract: '劳动合同', has_user_proof: '用户证明',
};
const sortLabels = { relevance: '按相关度排序', year_desc: '年份从新到旧', amount_desc: '金额从高到低', title_asc: '按标题排序' };
const resultByKey = computed(() => new Map(result.value?.matches.map(group => [group.group_key, group])));
const selected = computed(() => selectedKeys.value.map(key => resultByKey.value.get(key))
  .filter((group): group is ArchiveSearchMatch => !!group));
const selectionKey = computed(() => JSON.stringify([...selectedKeys.value].sort()));
const currentTemplate = computed(() => templateSelectionKey.value === selectionKey.value ? template.value : null);
const activeTable = computed(() => currentTemplate.value?.tables.find(table => table.table_index === tableIndex.value));
const interpreted = computed(() => {
  const plan = result.value?.interpreted_plan;
  if (!plan) return [];
  const dates = plan.year_from !== null && plan.year_to !== null ? `${plan.year_from}–${plan.year_to} 年`
    : plan.year_from !== null ? `${plan.year_from} 年起`
    : plan.year_to !== null ? `截至 ${plan.year_to} 年` : '';
  return [
    ...plan.categories.map(categoryLabel),
    ...plan.keywords,
    dates,
    ...plan.require_flags.map(flag => `须有${flagLabels[flag] ?? flag}`),
    sortLabels[plan.sort_by],
    plan.target_count !== null ? `目标 ${plan.target_count} 套` : '',
  ].filter(Boolean);
});

function resetTemplate() {
  template.value = null;
  templateSelectionKey.value = '';
  tableIndex.value = 0;
  mappings.value = {};
}

async function search() {
  if (!query.value.trim() || busy.value) return;
  busy.value = 'search';
  searchError.value = '';
  exportError.value = '';
  status.value = '';
  try {
    result.value = await api.searchArchive(query.value.trim());
    selectedKeys.value = [];
    templateFile.value = null;
    resetTemplate();
  } catch (err) {
    searchError.value = err instanceof ApiError ? err.message : '无法查库，请重试。';
  } finally {
    busy.value = null;
  }
}

function toggleGroup(key: string) {
  if (selectedKeys.value.includes(key)) selectedKeys.value = selectedKeys.value.filter(value => value !== key);
  else selectedKeys.value = [...selectedKeys.value, key];
  exportError.value = '';
  status.value = '';
}

function moveGroup(from: number, delta: number) {
  const to = from + delta;
  if (to < 0 || to >= selectedKeys.value.length) return;
  const [key] = selectedKeys.value.splice(from, 1);
  selectedKeys.value.splice(to, 0, key);
}

function chooseTemplate(event: Event) {
  const input = event.target as HTMLInputElement;
  templateFile.value = input.files?.[0] ?? null;
  resetTemplate();
  exportError.value = '';
  status.value = '';
}

async function inspectTemplate() {
  if (!templateFile.value || !selectedKeys.value.length || busy.value) return;
  if (!/\.docx$/i.test(templateFile.value.name)) {
    exportError.value = '请选择参考格式 .docx 文件。';
    return;
  }
  busy.value = 'template';
  exportError.value = '';
  status.value = '';
  try {
    const inspected = await api.inspectArchiveTemplate(templateFile.value, selectedKeys.value);
    template.value = inspected;
    templateSelectionKey.value = selectionKey.value;
    tableIndex.value = inspected.tables[0]?.table_index ?? 0;
    mappings.value = Object.fromEntries(inspected.tables.map(table => {
      const suggested = inspected.column_mappings.find(mapping => mapping.table_index === table.table_index)?.fields;
      const fields = Array.from({ length: table.column_count }, (_, index) => suggested?.[index] ?? 'blank_pending');
      return [table.table_index, fields];
    }));
  } catch (err) {
    exportError.value = err instanceof ApiError ? err.message : '无法解析参考格式，请重试。';
  } finally {
    busy.value = null;
  }
}

async function downloadWord() {
  if (!selectedKeys.value.length || !title.value.trim() || busy.value) return;
  if (mode.value === 'template' && !activeTable.value) {
    exportError.value = '请先解析参考格式并选定目标表格。';
    return;
  }
  const usesTemplate = mode.value === 'template';
  busy.value = 'export';
  exportError.value = '';
  status.value = '';
  try {
    const file = await api.exportArchiveWord({
      title: title.value.trim(), group_keys: selectedKeys.value, mode: mode.value,
      template_id: usesTemplate ? currentTemplate.value?.template_id ?? null : null,
      table_index: usesTemplate ? tableIndex.value : 0,
      column_mappings: usesTemplate ? mappings.value[tableIndex.value] : null,
      attachment_mode: attachmentMode.value, include_gap_note: includeGapNote.value,
    });
    const url = URL.createObjectURL(file.blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = file.filename;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30_000);
    status.value = `已生成 ${file.filename}`;
  } catch (err) {
    exportError.value = err instanceof ApiError ? err.message : '生成 Word 失败，请重试。';
  } finally {
    busy.value = null;
  }
}
</script>

<template>
  <div class="stack-md">
    <form class="stack-sm" @submit.prevent="search">
      <label class="field">
        <span class="field-label">查找需要的资料</span>
        <input v-model="query" class="input" type="search" maxlength="500" :disabled="!!busy" placeholder="输入资料类型、年份或所需证明" />
      </label>
      <div class="archive-search-actions">
        <button type="submit" class="btn btn-primary" :disabled="!query.trim() || !!busy">{{ busy === 'search' ? '正在查库…' : '搜索档案' }}</button>
        <button v-for="example in examples" :key="example" type="button" class="btn btn-secondary btn-sm" :disabled="!!busy" @click="query = example">{{ example }}</button>
      </div>
      <div v-if="searchError" class="banner banner-danger" role="alert">{{ searchError }}</div>
    </form>

    <template v-if="result">
      <section class="stack-sm" aria-labelledby="archive-matches-title">
        <div class="archive-search-actions">
          <h3 id="archive-matches-title" class="card-title">命中 {{ result.total_matched }} 套档案</h3>
          <span v-if="result.total_matched > result.matches.length" class="field-hint">显示 {{ result.matches.length }} 套</span>
        </div>
        <div v-if="interpreted.length" class="archive-search-actions" data-testid="archive-interpreted-plan">
          <span class="field-hint">筛选条件</span>
          <span v-for="(condition, index) in interpreted" :key="index" class="badge badge-muted">{{ condition }}</span>
        </div>
        <p v-if="!result.matches.length" class="field-hint" role="status">当前启用档案中没有符合条件的套包。</p>
        <article v-for="group in result.matches" :key="group.group_key" class="archive-match stack-sm" data-testid="archive-search-match">
          <div class="archive-search-actions">
            <label class="archive-select-group">
              <input type="checkbox" :checked="selectedKeys.includes(group.group_key)" :disabled="!!busy"
                :aria-label="`选用 ${group.title}`" @change="toggleGroup(group.group_key)" />
            </label>
            <button v-if="group.materials.length" type="button" class="archive-result-link" @click="emit('open-material', group.materials[0].material_id)">{{ group.title }}</button>
            <strong v-else>{{ group.title }}</strong>
            <span class="badge badge-muted">{{ categoryLabel(group.category) }}</span>
          </div>
          <p v-if="group.match_reason" class="field-hint archive-match-reason">{{ group.match_reason }}</p>
          <dl v-if="Object.keys(group.facts).length" class="archive-match-facts">
            <template v-for="(value, key) in group.facts" :key="key">
              <div><dt>{{ fieldLabels[key as ArchiveExportField] || key }}</dt><dd>{{ Array.isArray(value) ? value.join('、') : typeof value === 'boolean' ? value ? '有' : '无' : value }}</dd></div>
            </template>
          </dl>
          <div v-if="group.known_gaps.length" class="archive-search-actions archive-match-extra">
            <span class="field-hint">缺件</span>
            <span v-for="gap in group.known_gaps" :key="gap" class="badge badge-warning">{{ gap }}</span>
          </div>
          <ul v-if="group.materials.length" class="archive-materials archive-match-extra">
            <li v-for="material in group.materials" :key="material.material_id">
              <button type="button" class="archive-result-link" @click="emit('open-preview', material.material_id)">
                <Icon name="file" :size="14" /> {{ material.name }}
              </button>
              <span v-if="material.page_role" class="field-hint">{{ material.page_role }}</span>
            </li>
          </ul>
        </article>
      </section>

      <form v-if="selected.length" class="stack-md archive-export" @submit.prevent="downloadWord">
        <h3 class="card-title">导出 Word · {{ selected.length }} 套</h3>
        <ol class="archive-export-order" aria-label="导出套包顺序">
          <li v-for="(group, index) in selected" :key="group.group_key" class="archive-order-row">
            <span>{{ group.title }}</span>
            <div class="archive-search-actions">
              <button type="button" class="btn btn-ghost btn-sm" :disabled="index === 0 || !!busy" :aria-label="`上移 ${group.title}`" @click="moveGroup(index, -1)">上移</button>
              <button type="button" class="btn btn-ghost btn-sm" :disabled="index === selected.length - 1 || !!busy" :aria-label="`下移 ${group.title}`" @click="moveGroup(index, 1)">下移</button>
            </div>
          </li>
        </ol>
        <fieldset class="archive-export-fields stack-md" :disabled="!!busy">
          <div class="grid-2">
            <label class="field"><span class="field-label">Word 文件名</span><input v-model="title" class="input" maxlength="180" required /></label>
            <label class="field"><span class="field-label">附图方式</span>
              <select v-model="attachmentMode" class="select">
                <option value="none">不附图</option>
                <option value="key_pages">仅关键页</option>
                <option value="all_pages">附全部原图</option>
              </select>
            </label>
          </div>
          <div class="archive-search-actions">
            <label><input v-model="mode" type="radio" value="default" /> 默认公司格式</label>
            <label><input v-model="mode" type="radio" value="template" /> 参考格式 .docx</label>
          </div>
          <div v-show="mode === 'template'" class="stack-sm">
            <label class="field"><span class="field-label">参考格式文件</span><input type="file" class="input" accept=".docx" @change="chooseTemplate" /></label>
            <div v-if="templateFile" class="archive-search-actions">
              <span class="field-hint">{{ templateFile.name }}</span>
              <button type="button" class="btn btn-secondary" @click="inspectTemplate">{{ busy === 'template' ? '正在解析表格…' : '解析参考表格' }}</button>
            </div>
            <p v-if="template && !currentTemplate" class="field-hint" role="status">套包选择已变更，请重新解析参考表格。</p>
            <template v-if="currentTemplate">
              <label v-if="currentTemplate.tables.length" class="field"><span class="field-label">目标表格</span>
                <select v-model="tableIndex" class="select">
                  <option v-for="table in currentTemplate.tables" :key="table.table_index" :value="table.table_index">
                    表格 {{ table.table_index + 1 }} · {{ table.row_count }} 行 × {{ table.column_count }} 列
                  </option>
                </select>
              </label>
              <p v-else class="field-hint" role="status">参考格式中没有可填充的原生表格。</p>
            </template>
            <div v-if="activeTable" class="table-wrap">
              <table class="table" data-testid="archive-column-mappings">
                <thead><tr><th scope="col">参考表列名</th><th scope="col">样例</th><th scope="col">填入档案字段</th></tr></thead>
                <tbody>
                  <tr v-for="(_, index) in activeTable.column_count" :key="index">
                    <td>{{ activeTable.headers[index] || `第 ${index + 1} 列` }}</td>
                    <td>{{ activeTable.sample_rows.map(row => row[index]).filter(Boolean).join(' / ') || '—' }}</td>
                    <td><select v-model="mappings[activeTable.table_index][index]" class="select"
                      :aria-label="`${activeTable.headers[index] || `第 ${index + 1} 列`}，第 ${index + 1} 列映射`">
                      <option v-for="(label, field) in fieldLabels" :key="field" :value="field">{{ label }}</option>
                    </select></td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
          <label><input v-model="includeGapNote" type="checkbox" /> 在文末附缺件提醒</label>
        </fieldset>
        <div class="archive-search-actions">
          <button type="submit" class="btn btn-primary" :disabled="!!busy || !title.trim() || (mode === 'template' && !activeTable)">
            <Icon name="download" :size="16" /> {{ busy === 'export' ? '正在生成 Word…' : '生成并下载 Word' }}
          </button>
        </div>
        <div v-if="exportError" class="banner banner-danger" role="alert">{{ exportError }}</div>
        <div v-if="status" class="banner banner-success" role="status">{{ status }}</div>
      </form>
    </template>
  </div>
</template>

<style scoped>
.archive-search-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; }
.archive-match { border: 1px solid var(--border-hairline); padding: 11px 14px; border-radius: var(--radius-md); }
.archive-select-group { display: flex; align-items: center; }
.archive-result-link { display: inline-flex; align-items: center; gap: 5px; background: none; border: 0; color: var(--brand-ink); padding: 0; text-align: left; font-weight: 650; cursor: pointer; overflow-wrap: anywhere; }
.archive-result-link:hover { text-decoration: underline; }
.archive-match-reason, .archive-match-facts, .archive-match-extra { margin: 0 0 0 23px; }
.archive-match-facts { display: flex; flex-wrap: wrap; gap: 4px 12px; }
.archive-match-facts div { display: flex; gap: 4px; }
.archive-match-facts dt { font-size: 12px; color: var(--ink-muted); }
.archive-match-facts dd { margin: 0; font-size: 12px; }
.archive-materials { padding: 0; list-style: none; display: flex; flex-wrap: wrap; gap: 8px 14px; }
.archive-materials li { display: inline-flex; flex-wrap: wrap; gap: 4px; align-items: center; }
.archive-export { border-top: 1px solid var(--border-hairline); padding-top: 14px; }
.archive-export-order { margin: 0; padding-left: 1.75rem; }
.archive-order-row { border-bottom: 1px solid var(--border-hairline); padding: 4px 0; }
.archive-order-row .archive-search-actions { display: inline-flex; margin-left: 6px; }
.archive-export-fields { min-width: 0; border: 0; padding: 0; }
</style>
