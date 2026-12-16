<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { Button, Card, Checkbox, Input, Select, SelectOption, Tag } from 'ant-design-vue';
import type { AssistantAction, AssistantCardOf, TemplateSettings } from '@/api/assistantTypes';
import { archiveFieldLabels } from '@/utils/archiveFields';

const props = defineProps<{ card: AssistantCardOf<'template_mapping'>; selectedCount: number; disabled: boolean }>();
const emit = defineEmits<{ action: [request: AssistantAction] }>();

const payload = computed(() => props.card.payload);
const settings = ref<TemplateSettings>({
  table_index: 0,
  fields: [],
  title: '',
  attachment_mode: 'none',
  include_gap_note: true,
});
const activeTable = computed(() => payload.value.tables.find((table) => table.table_index === settings.value.table_index));
const labels = computed(() => ({ ...archiveFieldLabels, ...payload.value.field_labels }));
const canEdit = computed(() => !props.disabled && !props.card.resolved);
let saved = '';

watch(
  () =>
    JSON.stringify([
      payload.value.template_id,
      payload.value.table_index,
      payload.value.fields,
      payload.value.title,
      payload.value.attachment_mode,
      payload.value.include_gap_note,
    ]),
  () => {
    const { table_index, fields, title, attachment_mode, include_gap_note } = payload.value;
    settings.value = { table_index, fields: [...fields], title, attachment_mode, include_gap_note };
    saved = JSON.stringify(settings.value);
  },
  { immediate: true },
);

function selectTable(tableIndex: number) {
  if (!canEdit.value || settings.value.table_index === tableIndex) return;
  settings.value.table_index = tableIndex;
  chooseTable();
}

function mappedColumnCount(tableIndex: number): number {
  const fields = tableIndex === settings.value.table_index
    ? settings.value.fields
    : (payload.value.column_mappings.find((item) => item.table_index === tableIndex)?.fields ?? []);
  return fields.filter((f) => f && f !== 'blank_pending').length;
}

function chooseTable() {
  const fields = payload.value.column_mappings.find((item) => item.table_index === settings.value.table_index)?.fields;
  settings.value.fields = Array.from(
    { length: activeTable.value?.column_count ?? 0 },
    (_, index) => fields?.[index] ?? 'blank_pending',
  );
  persist();
}

function persist() {
  if (!canEdit.value || !settings.value.title.trim() || JSON.stringify(settings.value) === saved) return;
  emit('action', {
    action: 'patch_template_mapping',
    card_id: props.card.card_id,
    payload: { ...settings.value, template_id: payload.value.template_id },
  });
}

function persistTitle(event: FocusEvent) {
  if (event.relatedTarget instanceof HTMLButtonElement && event.relatedTarget.type === 'submit') return;
  persist();
}

function exportWord() {
  if (!canEdit.value || !activeTable.value || !props.selectedCount || !settings.value.title.trim()) return;
  emit('action', {
    action: 'export_word',
    card_id: props.card.card_id,
    payload: {
      mode: 'template',
      title: settings.value.title,
      attachment_mode: settings.value.attachment_mode,
      include_gap_note: settings.value.include_gap_note,
    },
  });
}
</script>

<template>
  <section class="assistant-card-shell" data-testid="assistant-template-mapping-card">
    <form @submit.prevent="exportWord">
      <Card size="small" class="assistant-ax-card">
        <template #title>
          <span class="assistant-card-heading">参考表格填写对照</span>
        </template>
        <template #extra>
          <Tag color="cyan" :bordered="false">{{ payload.filename }}</Tag>
        </template>

        <div class="assistant-card-body-inner">
          <div v-if="payload.tables.length > 1" class="assistant-table-tabs" role="tablist" aria-label="参考模板表格列表">
            <button
              v-for="table in payload.tables"
              :key="table.table_index"
              type="button"
              role="tab"
              class="assistant-table-tab"
              :class="{ active: settings.table_index === table.table_index }"
              :aria-selected="settings.table_index === table.table_index"
              :disabled="!canEdit"
              @click="selectTable(table.table_index)"
            >
              <span>表格 {{ table.table_index + 1 }}</span>
              <span class="assistant-table-tab-meta">
                {{ table.row_count }}×{{ table.column_count }} · 已映 {{ mappedColumnCount(table.table_index) }} 列
              </span>
            </button>
          </div>
          <div v-else class="field">
            <span class="field-label">目标表格</span>
            <Select v-model:value="settings.table_index" size="small" style="width: 100%" :disabled="!canEdit" @change="chooseTable">
              <SelectOption v-for="table in payload.tables" :key="table.table_index" :value="table.table_index">
                表格 {{ table.table_index + 1 }} · {{ table.row_count }} 行 × {{ table.column_count }} 列
              </SelectOption>
            </Select>
          </div>

          <div v-if="activeTable" class="assistant-table-wrap">
            <table class="table" data-testid="archive-column-mappings">
              <thead>
                <tr>
                  <th>参考表列名</th>
                  <th>原表样例</th>
                  <th>填入档案字段</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(_, index) in activeTable.column_count" :key="index">
                  <td>{{ activeTable.headers[index] || `第 ${index + 1} 列` }}</td>
                  <td>{{ activeTable.sample_rows.map((row) => row[index]).filter(Boolean).join(' / ') || '—' }}</td>
                  <td>
                    <Select
                      v-model:value="settings.fields[index]"
                      size="small"
                      style="width: 100%"
                      :status="settings.fields[index] === 'blank_pending' ? 'warning' : undefined"
                      :aria-label="`${activeTable.headers[index] || `第 ${index + 1} 列`}，第 ${index + 1} 列映射`"
                      :disabled="!canEdit"
                      @change="persist"
                    >
                      <SelectOption v-for="(label, key) in labels" :key="key" :value="key">{{ label }}</SelectOption>
                    </Select>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>

          <div class="assistant-config-grid">
            <div class="field">
              <span class="field-label">Word 文件名</span>
              <Input
                v-model:value="settings.title"
                :disabled="!canEdit"
                :maxlength="180"
                @blur="persistTitle"
              />
            </div>
            <div class="field">
              <span class="field-label">附图方式</span>
              <Select v-model:value="settings.attachment_mode" style="width: 100%" :disabled="!canEdit" @change="persist">
                <SelectOption value="none">不附图</SelectOption>
                <SelectOption value="key_pages">仅关键页</SelectOption>
                <SelectOption value="all_pages">附全部原图</SelectOption>
              </Select>
            </div>
          </div>
        </div>

        <footer class="assistant-card-foot">
          <Checkbox v-model:checked="settings.include_gap_note" :disabled="!canEdit" @change="persist">
            在文末附待核提醒
          </Checkbox>
          <Button
            type="primary"
            html-type="submit"
            :disabled="!activeTable || !selectedCount || !canEdit || !settings.title.trim()"
          >
            生成并下载 Word
          </Button>
        </footer>
      </Card>
    </form>
  </section>
</template>

<style scoped>
.assistant-table-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.assistant-table-tab {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  border-radius: 8px;
  border: 1px solid var(--border-hairline, #e5ddd0);
  background: #faf6f0;
  color: #52453a;
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  transition: border-color 0.15s ease, background-color 0.15s ease, color 0.15s ease;
}
.assistant-table-tab:hover:not(:disabled) {
  border-color: #d6a48e;
  color: #241b14;
}
.assistant-table-tab.active {
  background: #fcf0eb;
  border-color: #c2532d;
  color: #9e3e1d;
  font-weight: 600;
}
.assistant-table-tab-meta {
  font-size: 11.5px;
  opacity: 0.78;
}
</style>
