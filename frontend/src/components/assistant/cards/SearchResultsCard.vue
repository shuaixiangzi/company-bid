<script setup lang="ts">
import { computed } from 'vue';
import type { AssistantAction, AssistantCardOf } from '@/api/assistantTypes';
import type { ArchiveSearchMatch } from '@/api/types';
import Icon from '@/components/Icon.vue';
import { archiveFactLabel, archiveProofLabels } from '@/utils/archiveFields';
import { categoryLabel } from '@/utils/format';
import { companySourceUrl, type MaterialPreview } from '@/utils/materialPreview';

const props = defineProps<{ card: AssistantCardOf<'search_results'>; selected: string[]; disabled: boolean }>();
const emit = defineEmits<{ action: [action: AssistantAction]; group: [group: ArchiveSearchMatch]; preview: [target: MaterialPreview]; attach: [] }>();
const matches = computed(() => props.card.payload.items);
const tags = computed(() => {
  const plan = props.card.payload.plan;
  return [
    ...plan.categories.map(categoryLabel), ...plan.keywords, ...plan.require_flags.map(flag => `须有${archiveProofLabels[flag] || flag}`),
    plan.year_from && plan.year_to ? `${plan.year_from}–${plan.year_to} 年` : plan.year_from ? `${plan.year_from} 年起` : plan.year_to ? `截至 ${plan.year_to} 年` : '',
    plan.min_amount_wan != null ? `金额至少 ${plan.min_amount_wan} 万元` : '',
    ({ relevance: '按相关度排序', year_desc: '年份从新到旧', amount_desc: '金额从高到低', title_asc: '按标题排序' })[plan.sort_by],
  ].filter(Boolean);
});
const allSelected = computed(() => matches.value.every(match => props.selected.includes(match.group_key)));

function gapLines(gaps: string[]): string[] {
  const missing: string[] = [];
  const other: string[] = [];
  for (const gap of gaps) {
    const match = /^档案未标注(.+)，请核对原件$/u.exec(gap);
    if (match) missing.push(match[1]);
    else other.push(gap);
  }
  return missing.length ? [`档案未标注${missing.join('、')}，请核对原件`, ...other] : other;
}

function move(key: string, delta: number) {
  const keys = [...props.selected];
  const index = keys.indexOf(key);
  const next = index + delta;
  if (index < 0 || next < 0 || next >= keys.length) return;
  [keys[index], keys[next]] = [keys[next], keys[index]];
  emit('action', { action: 'reorder_selection', payload: { group_keys: keys } });
}
function preview(item: ArchiveSearchMatch['materials'][number]) {
  const sourceUrl = companySourceUrl(item.file_url);
  if (sourceUrl) emit('preview', { name: item.name, materialId: item.material_id, format: item.format, sourceUrl, description: item.page_role });
}
</script>

<template>
  <section class="assistant-card" data-testid="assistant-search-results-card">
    <header class="assistant-card-head"><div class="assistant-row"><h3>命中 {{ card.payload.total }} 套启用档案</h3><span class="badge badge-brand">已选 {{ selected.length }} 套</span></div>
      <div class="assistant-row">
        <button type="button" class="btn btn-secondary btn-sm" :disabled="disabled || allSelected" @click="emit('action', { action: 'select_all_search', card_id: card.card_id, payload: { group_keys: matches.map(item => item.group_key) } })">全选当前结果</button>
        <button type="button" class="btn btn-ghost btn-sm" :disabled="disabled || !selected.length" @click="emit('action', { action: 'clear_selection', payload: {} })">清空已选</button>
      </div>
    </header>
    <div class="assistant-card-body">
      <div v-if="tags.length" class="assistant-interpreted" data-testid="archive-interpreted-plan"><strong>筛选条件</strong><span v-for="tag in tags" :key="tag" class="badge badge-info">{{ tag }}</span></div>
      <p v-if="!matches.length" class="field-hint">当前启用档案中没有符合条件的套包。</p>
      <article v-for="item in matches" :key="item.group_key" class="assistant-match" :class="{ selected: selected.includes(item.group_key) }" data-testid="archive-search-match">
        <div class="assistant-match-top">
          <div class="assistant-row">
            <input type="checkbox" :aria-label="`选用 ${item.title}`" :disabled="disabled" :checked="selected.includes(item.group_key)"
              @change="emit('action', { action: 'toggle_selection', card_id: card.card_id, payload: { group_key: item.group_key } })" />
            <button type="button" class="assistant-text-button" @click="emit('group', item)">{{ item.title }}</button>
            <span class="badge badge-muted">{{ categoryLabel(item.category) }}</span>
          </div>
          <div v-if="selected.includes(item.group_key)" class="assistant-row"><span class="badge badge-brand">工作篮 {{ selected.indexOf(item.group_key) + 1 }}</span>
            <button type="button" class="btn btn-ghost btn-sm" :aria-label="`上移 ${item.title}`" :disabled="disabled || selected[0] === item.group_key" @click="move(item.group_key, -1)">上移</button>
            <button type="button" class="btn btn-ghost btn-sm" :aria-label="`下移 ${item.title}`" :disabled="disabled || selected[selected.length - 1] === item.group_key" @click="move(item.group_key, 1)">下移</button>
          </div>
        </div>
        <div class="assistant-match-details">
          <div v-if="item.match_reason" class="field-hint">{{ item.match_reason }}</div>
          <div v-if="Object.keys(item.facts).length" class="assistant-row"><span v-for="(value, key) in item.facts" :key="key" class="assistant-fact-pill">{{ archiveFactLabel(key) }} <strong>{{ Array.isArray(value) ? value.join('、') : typeof value === 'boolean' ? value ? '有' : '无' : value }}</strong></span></div>
          <div v-if="item.known_gaps.length" class="assistant-match-gaps" data-testid="archive-match-gaps"><strong>待核</strong><span v-for="gap in gapLines(item.known_gaps)" :key="gap">{{ gap }}</span></div>
          <div class="assistant-row"><button v-for="file in item.materials" :key="file.material_id" type="button" class="assistant-file-button" @click="preview(file)">
            <Icon name="file" :size="13" /> {{ file.name }}<small v-if="file.page_role">{{ file.page_role }}</small>
          </button></div>
        </div>
      </article>
    </div>
    <footer class="assistant-card-foot">
      <button type="button" class="btn btn-secondary btn-sm" @click="emit('attach')">添加参考 .docx</button>
      <button type="button" class="btn btn-primary btn-sm" :disabled="disabled || !selected.length" @click="emit('action', { action: 'export_word', payload: { mode: 'default', include_gap_note: true } })">按默认格式导 Word</button>
    </footer>
  </section>
</template>
