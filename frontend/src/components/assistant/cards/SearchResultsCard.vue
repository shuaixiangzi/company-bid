<script setup lang="ts">
import { computed, ref } from 'vue';
import { Alert, Button, Card, Dropdown, Empty, Menu, Space, Tag } from 'ant-design-vue';
import type { AssistantAction, AssistantCardOf } from '@/api/assistantTypes';
import type { ArchiveSearchMatch } from '@/api/types';
import Icon from '@/components/Icon.vue';
import { archiveFactLabel, archiveFactValue, archiveProofLabels } from '@/utils/archiveFields';
import { categoryLabel } from '@/utils/format';
import { companySourceUrl, type MaterialPreview } from '@/utils/materialPreview';

const DEFAULT_VISIBLE = 4;

const props = defineProps<{
  card: AssistantCardOf<'search_results'>;
  selected: string[];
  disabled: boolean;
  adoptable?: boolean;
  adoptedPerformanceKeys?: string[];
  adoptedPersonnelRoles?: Record<string, string[]>;
  rolePresets?: string[];
}>();
const emit = defineEmits<{
  action: [action: AssistantAction];
  group: [group: ArchiveSearchMatch];
  preview: [target: MaterialPreview];
  attach: [];
  adopt: [payload: { item: ArchiveSearchMatch; role?: string }];
}>();

const adoptRoles = computed(() =>
  props.rolePresets?.length
    ? props.rolePresets
    : ['项目负责人（项目经理）', '技术负责人', '安全负责人（安全员）', '授权委托人', '现场施工/检测员'],
);

const expanded = ref(false);
const matches = computed(() => props.card.payload.items);

const visibleMatches = computed(() => {
  if (expanded.value || matches.value.length <= DEFAULT_VISIBLE) return matches.value;
  // Always keep already-selected basket items visible alongside the top results.
  const selectedSet = new Set(props.selected);
  const prioritized = matches.value.filter((item) => selectedSet.has(item.group_key));
  const rest = matches.value.filter((item) => !selectedSet.has(item.group_key));
  const merged = [...prioritized, ...rest];
  return merged.slice(0, Math.max(DEFAULT_VISIBLE, prioritized.length));
});

const hiddenCount = computed(() => Math.max(0, matches.value.length - visibleMatches.value.length));

const tags = computed(() => {
  const plan = props.card.payload.plan;
  return [
    ...plan.categories.map(categoryLabel),
    ...plan.keywords,
    ...plan.require_flags.map((flag) => `须有${archiveProofLabels[flag] || flag}`),
    plan.year_from && plan.year_to
      ? `${plan.year_from}–${plan.year_to} 年`
      : plan.year_from
        ? `${plan.year_from} 年起`
        : plan.year_to
          ? `截至 ${plan.year_to} 年`
          : '',
    plan.min_amount_wan != null ? `金额至少 ${plan.min_amount_wan} 万元` : '',
    {
      relevance: '按相关度排序',
      year_desc: '年份从新到旧',
      amount_desc: '金额从高到低',
      title_asc: '按标题排序',
    }[plan.sort_by],
  ].filter(Boolean);
});

const allSelected = computed(() => matches.value.every((match) => props.selected.includes(match.group_key)));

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
  if (sourceUrl) {
    emit('preview', {
      name: item.name,
      materialId: item.material_id,
      format: item.format,
      sourceUrl,
      description: item.page_role,
    });
  }
}
</script>

<template>
  <section class="assistant-card-shell" data-testid="assistant-search-results-card">
    <Card size="small" class="assistant-ax-card">
      <template #title>
        <Space :size="8" wrap align="center">
          <span class="assistant-card-heading">找到 {{ card.payload.total }} 套可用成套资料</span>
          <Tag color="volcano" :bordered="false">已选 {{ selected.length }} 套</Tag>
        </Space>
      </template>
      <template #extra>
        <Space :size="6" wrap>
          <Button
            size="small"
            :disabled="disabled || allSelected"
            @click="
              emit('action', {
                action: 'select_all_search',
                card_id: card.card_id,
                payload: { group_keys: matches.map((item) => item.group_key) },
              })
            "
          >
            全选当前结果
          </Button>
          <Button
            type="text"
            size="small"
            :disabled="disabled || !selected.length"
            @click="emit('action', { action: 'clear_selection', payload: {} })"
          >
            清空已选
          </Button>
        </Space>
      </template>

      <div class="assistant-card-body-inner">
        <div v-if="tags.length || card.payload.active_filters?.length" class="assistant-interpreted" data-testid="archive-interpreted-plan">
          <strong>筛选条件</strong>
          <Tag v-for="tag in tags" :key="tag" color="cyan" :bordered="false">{{ tag }}</Tag>
          <Tag
            v-if="card.payload.retrieval_mode === 'degraded_local'"
            color="orange"
            :bordered="false"
          >
            本地降级检索
          </Tag>
        </div>

        <Alert
          v-if="card.payload.low_confidence_hint"
          type="info"
          show-icon
          :message="card.payload.low_confidence_hint"
          style="margin-bottom: 8px"
        />

        <Empty
          v-if="!matches.length"
          :image="Empty.PRESENTED_IMAGE_SIMPLE"
          description="当前没有符合条件的成套资料。"
        />

        <article
          v-for="item in visibleMatches"
          :key="item.group_key"
          class="assistant-match"
          :class="{ selected: selected.includes(item.group_key) }"
          data-testid="archive-search-match"
        >
          <div class="assistant-match-top">
            <div class="assistant-row">
              <input
                type="checkbox"
                :aria-label="`选用 ${item.title}`"
                :disabled="disabled"
                :checked="selected.includes(item.group_key)"
                @change="
                  emit('action', {
                    action: 'toggle_selection',
                    card_id: card.card_id,
                    payload: { group_key: item.group_key },
                  })
                "
              />
              <button type="button" class="assistant-text-button" @click="emit('group', item)">
                {{ item.title }}
              </button>
              <Tag :bordered="false">{{ categoryLabel(item.category) }}</Tag>
            </div>
            <Space :size="6" align="center" wrap>
              <template v-if="adoptable && item.category === 'performance_contract'">
                <Button
                  size="small"
                  :type="adoptedPerformanceKeys?.includes(item.group_key) ? 'default' : 'primary'"
                  data-testid="adopt-performance-btn"
                  @click="emit('adopt', { item })"
                >
                  {{ adoptedPerformanceKeys?.includes(item.group_key) ? '✓ 已采纳到本项目' : '采纳到本项目' }}
                </Button>
              </template>
              <template v-else-if="adoptable && item.category === 'personnel_social_security'">
                <Dropdown :trigger="['click']" placement="bottomRight">
                  <Button
                    size="small"
                    :type="(adoptedPersonnelRoles?.[item.group_key]?.length || 0) > 0 ? 'default' : 'primary'"
                    data-testid="adopt-personnel-btn"
                  >
                    {{
                      (adoptedPersonnelRoles?.[item.group_key]?.length || 0) > 0
                        ? `✓ 已采纳（${adoptedPersonnelRoles?.[item.group_key]?.[0]}） ▾`
                        : '采纳到本项目 ▾'
                    }}
                  </Button>
                  <template #overlay>
                    <Menu>
                      <Menu.Item
                        v-for="role in adoptRoles"
                        :key="role"
                        @click="emit('adopt', { item, role })"
                      >
                        {{ adoptedPersonnelRoles?.[item.group_key]?.includes(role) ? `✓ ${role}` : `设为：${role}` }}
                      </Menu.Item>
                    </Menu>
                  </template>
                </Dropdown>
              </template>
              <template v-if="selected.includes(item.group_key)">
                <Tag color="volcano">已选第 {{ selected.indexOf(item.group_key) + 1 }} 项</Tag>
                <Button
                  size="small"
                  :aria-label="`上移 ${item.title}`"
                  :disabled="disabled || selected[0] === item.group_key"
                  @click="move(item.group_key, -1)"
                >
                  上移
                </Button>
                <Button
                  size="small"
                  :aria-label="`下移 ${item.title}`"
                  :disabled="disabled || selected[selected.length - 1] === item.group_key"
                  @click="move(item.group_key, 1)"
                >
                  下移
                </Button>
              </template>
            </Space>
          </div>

          <div class="assistant-match-details">
            <div v-if="item.match_reason" class="field-hint">{{ item.match_reason }}</div>
            <div
              v-if="item.matched_sub_item"
              class="field-hint"
              style="padding: 4px 8px; border-left: 2px solid #1677ff; background: rgba(22, 119, 255, 0.05); margin: 4px 0"
              data-testid="archive-matched-sub-item"
            >
              <strong>命中分项：</strong>
              <span>{{ item.matched_sub_item.snippet }}</span>
              <span v-if="item.matched_sub_item.source_pages?.length" class="subtle">
                （原件第 {{ item.matched_sub_item.source_pages.join('、') }} 页）
              </span>
            </div>
            <div v-if="Object.keys(item.facts).length" class="assistant-row">
              <span v-for="(value, key) in item.facts" :key="key" class="assistant-fact-pill">
                {{ archiveFactLabel(key) }}
                <strong>{{ archiveFactValue(key, value) }}</strong>
              </span>
            </div>
            <Alert
              v-if="item.known_gaps.length"
              type="warning"
              show-icon
              class="assistant-match-gaps-alert"
              data-testid="archive-match-gaps"
            >
              <template #message>
                <span class="assistant-match-gaps-inline">
                  <strong>待核</strong>
                  <span v-for="gap in gapLines(item.known_gaps)" :key="gap">{{ gap }}</span>
                </span>
              </template>
            </Alert>
            <div class="assistant-row">
              <button
                v-for="file in item.materials"
                :key="file.material_id"
                type="button"
                class="assistant-file-button"
                @click="preview(file)"
              >
                <Icon name="file" :size="13" /> {{ file.name }}<small v-if="file.page_role">{{ file.page_role }}</small>
              </button>
            </div>
          </div>
        </article>

        <Button
          v-if="hiddenCount > 0 || (expanded && matches.length > DEFAULT_VISIBLE)"
          class="assistant-expand-btn"
          @click="expanded = !expanded"
        >
          {{ expanded ? '收起部分资料' : `展开其余 ${hiddenCount} 套资料（共 ${matches.length} 套）` }}
        </Button>
      </div>

      <footer class="assistant-card-foot">
        <Button size="small" @click="emit('attach')">
          <template #icon><Icon name="attachment" :size="13" /></template>
          添加参考 .docx
        </Button>
        <Button
          type="primary"
          size="small"
          :disabled="disabled || !selected.length"
          @click="emit('action', { action: 'export_word', payload: { mode: 'default', include_gap_note: true } })"
        >
          按默认格式导 Word
        </Button>
      </footer>
    </Card>
  </section>
</template>
