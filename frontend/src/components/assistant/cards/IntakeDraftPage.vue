<script setup lang="ts">
import { computed } from 'vue';
import { Button, Space, Tag } from 'ant-design-vue';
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
  cached: '已识别（免费）',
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
        <label class="assistant-row">
          <input v-model="item.include" type="checkbox" :disabled="disabled" /> 收录本页
        </label>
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
          <label class="field">
            <span class="field-label">
              页面角色<span v-if="item.page_role" class="assistant-filled-dot" aria-hidden="true" />
            </span>
            <select v-model="item.page_role" class="ax-select" :class="{ filled: item.page_role }" :disabled="disabled">
              <option value="">待核对</option>
              <option v-if="item.page_role && !roles.includes(item.page_role)" :value="item.page_role">
                {{ item.page_role }}
              </option>
              <option v-for="role in roles" :key="role" :value="role">{{ role }}</option>
            </select>
          </label>
          <label class="field">
            <span class="field-label">生效日期</span>
            <input
              v-model="item.valid_from"
              type="date"
              class="ax-input"
              :class="{ filled: item.valid_from }"
              :disabled="disabled"
            />
          </label>
          <label class="field">
            <span class="field-label">有效期至</span>
            <input
              v-model="item.valid_through"
              type="date"
              class="ax-input"
              :class="{ filled: item.valid_through }"
              :disabled="disabled"
            />
          </label>
        </div>

        <div v-if="fields.length" class="assistant-draft-facts-box">
          <div class="assistant-draft-facts-title">关键信息核对</div>
          <div class="assistant-draft-fields-grid">
            <label v-for="field in fields" :key="field.key" class="field">
              <span class="field-label">
                {{ field.label }}<span v-if="factText(field.key)" class="assistant-filled-dot" aria-hidden="true" />
              </span>
              <select
                v-if="field.kind === 'boolean'"
                class="ax-select"
                :class="{ filled: factText(field.key) }"
                :value="factText(field.key)"
                :disabled="disabled"
                @change="changeFact(field.key, field.kind, $event)"
              >
                <option value="">待核对</option>
                <option value="true">有</option>
                <option value="false">无</option>
              </select>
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
            </label>
          </div>
        </div>
      </template>
    </div>
  </article>
</template>
