<script setup lang="ts">
import { ref, watch } from 'vue';
import { Input, InputNumber, Textarea } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import { useToast } from '@/stores/toast';

const props = withDefaults(
  defineProps<{
    entityId: string;
    title: string;
    editable?: boolean;
    showClose?: boolean;
  }>(),
  {
    editable: false,
    showClose: true,
  },
);

const emit = defineEmits<{
  close: [];
  saved: [count: number];
}>();

interface EditableSubItemRow {
  sub_item_id: string | null;
  discipline_tag: string;
  title_or_summary: string;
  amount_wan: number | null;
  source_pages_text: string;
  source_quote: string;
}

const toast = useToast();
const loading = ref(false);
const saving = ref(false);
const errorText = ref('');
const rows = ref<EditableSubItemRow[]>([]);

async function loadSubItems() {
  if (!props.entityId) return;
  loading.value = true;
  errorText.value = '';
  rows.value = [];
  try {
    const resp = await api.getArchiveEntityPages(props.entityId, { page: 1, page_size: 20 });
    rows.value = resp.sub_items.map((si) => ({
      sub_item_id: si.sub_item_id,
      discipline_tag: si.discipline_tag || '',
      title_or_summary: si.title_or_summary || '',
      amount_wan: si.amount_wan != null ? Number(si.amount_wan) : null,
      source_pages_text: (si.source_pages || []).join(','),
      source_quote: si.source_quote || '',
    }));
  } catch (err) {
    errorText.value = err instanceof ApiError ? err.message : '加载综合合同分项失败。';
  } finally {
    loading.value = false;
  }
}

watch(
  () => props.entityId,
  (id) => {
    if (id) void loadSubItems();
  },
  { immediate: true },
);

function addSubItemRow() {
  rows.value.push({
    sub_item_id: null,
    discipline_tag: '',
    title_or_summary: '',
    amount_wan: null,
    source_pages_text: '',
    source_quote: '',
  });
}

function removeSubItemRow(index: number) {
  rows.value.splice(index, 1);
}

function parsePageList(text: string): number[] {
  const out: number[] = [];
  for (const part of text.split(/[,，、\s]+/u)) {
    const n = Number.parseInt(part.trim(), 10);
    if (Number.isInteger(n) && n >= 1 && !out.includes(n)) out.push(n);
  }
  return out;
}

async function handleSave() {
  if (!props.editable || saving.value || !props.entityId) return;
  let cleaned: Array<{
    sub_item_id: string | null;
    discipline_tag: string | null;
    title_or_summary: string;
    amount_wan: number | null;
    source_pages: number[];
    source_quote: string | null;
  }>;
  try {
    cleaned = rows.value
      .map((row) => {
        const summary = row.title_or_summary.trim();
        if (!summary) return null;
        const amt = row.amount_wan === null || row.amount_wan === undefined ? null : Number(row.amount_wan);
        if (amt !== null && (!Number.isFinite(amt) || amt < 0)) {
          throw new Error(`分项金额格式无效：${row.amount_wan}`);
        }
        return {
          sub_item_id: row.sub_item_id || null,
          discipline_tag: row.discipline_tag.trim() || null,
          title_or_summary: summary,
          amount_wan: amt,
          source_pages: parsePageList(row.source_pages_text),
          source_quote: row.source_quote.trim() || null,
        };
      })
      .filter((x): x is NonNullable<typeof x> => x !== null);
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '分项格式有误。');
    return;
  }

  saving.value = true;
  errorText.value = '';
  try {
    const res = await api.replaceArchiveEntitySubItems(props.entityId, cleaned);
    toast.success(`已保存 ${res.count} 条综合合同分项并同步多粒度检索向量。`);
    emit('saved', res.count);
  } catch (err) {
    errorText.value = err instanceof ApiError ? err.message : '保存综合合同分项失败。';
    toast.error(errorText.value);
  } finally {
    saving.value = false;
  }
}

defineExpose({ saving });
</script>

<template>
  <div class="subitems-pane-wrap" data-testid="contract-sub-items-modal">
    <div class="modal-body stack-sm" style="max-height: 64vh; overflow-y: auto">
      <div v-if="errorText" class="banner banner-danger" role="alert">{{ errorText }}</div>
      <div v-if="loading" class="empty-state">
        <span class="spinner" /> 正在加载分项…
      </div>
      <template v-else>
        <div class="subtle" style="font-size: 12px; margin-bottom: 4px">
          每个分项会生成独立短向量（MaxSim 精确归并），只写“实际实施的内容”（避免写“不含某某服务”）。保存后保留历史版本快照，不改动旧标书运行。
        </div>
        <div v-if="!rows.length" class="empty-state" style="padding: 20px">
          暂未录入综合合同分项。
        </div>
        <div
          v-for="(row, idx) in rows"
          :key="idx"
          style="border: 1px solid var(--border-hairline); background: var(--bg-subtle); border-radius: var(--radius-md); padding: 12px 14px"
        >
          <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px">
            <strong style="font-size: 12.5px">分项 #{{ idx + 1 }}</strong>
            <button
              v-if="editable"
              type="button"
              class="btn btn-ghost btn-sm"
              style="color: var(--danger)"
              @click="removeSubItemRow(idx)"
            >
              删除
            </button>
          </div>
          <div class="grid-2" style="gap: 10px; margin-bottom: 8px">
            <div class="field">
              <label class="field-label" style="font-size: 11.5px">专业标签</label>
              <Input
                v-model:value="row.discipline_tag"
                :disabled="!editable"
                placeholder="如：交流排流 / 深井阳极 / 外检测"
              />
            </div>
            <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px">
              <div class="field">
                <label class="field-label" style="font-size: 11.5px">分项金额（万元）</label>
                <InputNumber
                  :value="row.amount_wan ?? undefined"
                  :min="0"
                  :disabled="!editable"
                  style="width: 100%"
                  placeholder="选填"
                  @update:value="(v) => (row.amount_wan = v === null || v === undefined ? null : Number(v))"
                />
              </div>
              <div class="field">
                <label class="field-label" style="font-size: 11.5px">来源页码</label>
                <Input
                  v-model:value="row.source_pages_text"
                  :disabled="!editable"
                  placeholder="如 12,13"
                />
              </div>
            </div>
          </div>
          <div class="field">
            <label class="field-label" style="font-size: 11.5px">分项内容摘要</label>
            <Textarea
              v-model:value="row.title_or_summary"
              :rows="2"
              :disabled="!editable"
              placeholder="分项内容摘要（必填，例如：500kV高压输电走廊并行段固态去耦合器安装调试与锌带接地极施工）"
            />
          </div>
        </div>
        <div v-if="editable">
          <button type="button" class="btn btn-secondary btn-sm" @click="addSubItemRow">
            + 新增分项
          </button>
        </div>
      </template>
    </div>

    <footer class="modal-footer">
      <button v-if="showClose" type="button" class="btn btn-secondary" :disabled="saving" @click="emit('close')">
        {{ editable ? '关闭' : '关闭' }}
      </button>
      <button
        v-if="editable"
        type="button"
        class="btn btn-primary"
        :disabled="loading || saving"
        @click="handleSave"
      >
        <span v-if="saving" class="spinner" />
        <span>{{ saving ? '正在保存并同步向量…' : '保存分项' }}</span>
      </button>
    </footer>
  </div>
</template>

<style scoped>
.subitems-pane-wrap {
  display: flex;
  flex-direction: column;
  min-height: 0;
}
</style>
