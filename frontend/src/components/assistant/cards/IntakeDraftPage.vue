<script setup lang="ts">
import { computed } from 'vue';
import { Button, Checkbox, DatePicker, Select, SelectOption, Space, Tag } from 'ant-design-vue';
import type { ArchiveIntakeItem, MaterialCategory } from '@/api/types';
import { STRUCTURED_FACT_SCHEMAS } from '@/utils/format';
import { companySourceUrl, companyThumbUrl, type MaterialPreview } from '@/utils/materialPreview';

const props = defineProps<{
  item: ArchiveIntakeItem;
  category: MaterialCategory;
  roles: string[];
  labels: Record<string, string>;
  disabled: boolean;
}>();

const emit = defineEmits<{ preview: [target: MaterialPreview] }>();

const fields = computed(() => {
  const byKey = new Map(
    STRUCTURED_FACT_SCHEMAS[props.category]
      .filter((field) => field.key in props.labels)
      .map((field) => [field.key, field]),
  );
  for (const [key, value] of Object.entries(props.item.structured_facts)) {
    if (key in props.labels && !byKey.has(key)) {
      byKey.set(key, {
        key,
        label: props.labels[key],
        kind: typeof value === 'boolean' ? 'boolean' : typeof value === 'number' ? 'number' : 'text',
      });
    }
  }
  return [...byKey.values()];
});

const source = computed(() => companySourceUrl(props.item.preview_url));
const thumbSource = computed(() => companyThumbUrl(props.item.preview_url));
const statuses = {
  native: '可直接读取',
  cached: '已识别（复用缓存）',
  pending: '待核对',
  simulated: '待核对',
  recognized: '已识别',
  failed: '识别失败，待手填',
};

function preview() {
  if (source.value) {
    emit('preview', {
      name: props.item.name || props.item.filename,
      description: props.item.filename,
      format: 'png',
      sourceUrl: source.value,
    });
  }
}

function factText(key: string): string {
  const value = props.item.structured_facts[key];
  return Array.isArray(value) ? value.join('、') : String(value ?? '');
}

function setBooleanFact(key: string, val: string) {
  props.item.structured_facts[key] = !val ? null : val === 'true';
}

function changeFact(key: string, kind: string, event: Event) {
  const value = (event.target as HTMLInputElement).value.trim();
  props.item.structured_facts[key] = !value
    ? null
    : kind === 'number'
      ? Number(value)
      : kind === 'boolean'
        ? value === 'true'
        : Array.isArray(props.item.structured_facts[key])
          ? value
              .split(/[、，,]/)
              .map((part) => part.trim())
              .filter(Boolean)
          : value;
}
</script>

<template>
  <article class="assistant-draft-page" :class="{ excluded: !item.include }" data-testid="archive-intake-item">
    <div class="assistant-draft-image">
      <button type="button" class="assistant-thumb-image" :aria-label="`预览 ${item.filename}`" @click="preview">
        <img :src="thumbSource" :alt="`${item.filename} 原件预览`" loading="lazy" decoding="async" />
      </button>
      <Button size="small" block @click="preview">放大核对</Button>
    </div>

    <div class="stack-sm assistant-draft-fields">
      <div class="assistant-draft-page-head">
        <Checkbox v-model:checked="item.include" :disabled="disabled">收录本页</Checkbox>
        <Space :size="6" align="center" wrap>
          <span class="field-hint mono">{{ item.filename }}</span>
          <Tag
            :color="item.ocr_status === 'failed' ? 'warning' : item.ocr_status === 'recognized' ? 'success' : 'default'"
            :bordered="false"
            :title="item.ocr_error_code || undefined"
          >
            {{ statuses[item.ocr_status] }}
          </Tag>
        </Space>
      </div>

      <div v-if="!item.include" class="field-hint">已取消勾选，本页将跳过，不会写入档案库。</div>

      <template v-else>
        <div class="assistant-draft-fields-grid">
          <label class="field">
            <span class="field-label">
              资料名称<span v-if="item.name" class="assistant-filled-dot" aria-hidden="true" />
            </span>
            <input
              v-model="item.name"
              class="ax-input"
              :class="{ filled: item.name }"
              maxlength="200"
              :disabled="disabled"
            />
          </label>
          <div class="field">
            <span class="field-label">
              页面角色<span v-if="item.page_role" class="assistant-filled-dot" aria-hidden="true" />
            </span>
            <Select v-model:value="item.page_role" size="small" style="width: 100%" :disabled="disabled">
              <SelectOption value="">待核对</SelectOption>
              <SelectOption v-if="item.page_role && !roles.includes(item.page_role)" :value="item.page_role">
                {{ item.page_role }}
              </SelectOption>
              <SelectOption v-for="role in roles" :key="role" :value="role">{{ role }}</SelectOption>
            </Select>
          </div>
          <div class="field">
            <span class="field-label">生效日期</span>
            <DatePicker
              size="small"
              :value="item.valid_from || undefined"
              value-format="YYYY-MM-DD"
              placeholder="选择日期"
              style="width: 100%"
              :disabled="disabled"
              @update:value="(v) => (item.valid_from = typeof v === 'string' ? v : '')"
            />
          </div>
          <div class="field">
            <span class="field-label">有效期至</span>
            <DatePicker
              size="small"
              :value="item.valid_through || undefined"
              value-format="YYYY-MM-DD"
              placeholder="选择日期"
              style="width: 100%"
              :disabled="disabled"
              @update:value="(v) => (item.valid_through = typeof v === 'string' ? v : '')"
            />
          </div>
        </div>

        <div v-if="fields.length" class="assistant-draft-facts-box">
          <div class="assistant-draft-facts-title">关键信息核对</div>
          <div class="assistant-draft-fields-grid">
            <div v-for="field in fields" :key="field.key" class="field">
              <span class="field-label">
                {{ field.label }}<span v-if="factText(field.key)" class="assistant-filled-dot" aria-hidden="true" />
              </span>
              <Select
                v-if="field.kind === 'boolean'"
                size="small"
                style="width: 100%"
                :value="factText(field.key)"
                :disabled="disabled"
                @update:value="(v) => setBooleanFact(field.key, String(v ?? ''))"
              >
                <SelectOption value="">待核对</SelectOption>
                <SelectOption value="true">有</SelectOption>
                <SelectOption value="false">无</SelectOption>
              </Select>
              <input
                v-else
                class="ax-input"
                :class="{ filled: factText(field.key) }"
                :type="field.kind"
                :step="field.kind === 'number' ? 'any' : undefined"
                :value="factText(field.key)"
                :disabled="disabled"
                @change="changeFact(field.key, field.kind, $event)"
              />
            </div>
          </div>
        </div>
      </template>
    </div>
  </article>
</template>
