<script setup lang="ts">
import { computed } from 'vue';
import type { ArchiveIntakeItem, MaterialCategory } from '@/api/types';
import { STRUCTURED_FACT_SCHEMAS } from '@/utils/format';
import { companySourceUrl, type MaterialPreview } from '@/utils/materialPreview';

const props = defineProps<{ item: ArchiveIntakeItem; category: MaterialCategory; roles: string[]; labels: Record<string, string>; disabled: boolean }>();
const emit = defineEmits<{ preview: [target: MaterialPreview] }>();
const fields = computed(() => {
  const byKey = new Map(STRUCTURED_FACT_SCHEMAS[props.category].filter(field => field.key in props.labels).map(field => [field.key, field]));
  for (const [key, value] of Object.entries(props.item.structured_facts)) {
    if (key in props.labels && !byKey.has(key)) byKey.set(key, { key, label: props.labels[key], kind: typeof value === 'boolean' ? 'boolean' : typeof value === 'number' ? 'number' : 'text' });
  }
  return [...byKey.values()];
});
const source = computed(() => companySourceUrl(props.item.preview_url));
const statuses = { native: '原生文字', cached: '复用 OCR', pending: '待核对', simulated: '待核对', recognized: '已识别', failed: '识别失败，待手填' };
function preview() {
  if (source.value) emit('preview', { name: props.item.name || props.item.filename, description: props.item.filename, format: 'png', sourceUrl: source.value });
}
function factText(key: string): string {
  const value = props.item.structured_facts[key];
  return Array.isArray(value) ? value.join('、') : String(value ?? '');
}
function changeFact(key: string, kind: string, event: Event) {
  const value = (event.target as HTMLInputElement).value.trim();
  props.item.structured_facts[key] = !value ? null : kind === 'number' ? Number(value) : kind === 'boolean' ? value === 'true'
    : Array.isArray(props.item.structured_facts[key]) ? value.split(/[、，,]/).map(part => part.trim()).filter(Boolean) : value;
}
</script>

<template>
  <article class="assistant-draft-page" data-testid="archive-intake-item">
    <div class="assistant-draft-image">
      <button type="button" class="assistant-thumb-image" :aria-label="`预览 ${item.filename}`" @click="preview"><img :src="source" :alt="`${item.filename} 原件预览`" loading="lazy" /></button>
      <button type="button" class="btn btn-secondary btn-sm" @click="preview">放大核对</button>
    </div>
    <div class="stack-sm assistant-draft-fields">
      <div class="assistant-draft-page-head">
        <label class="assistant-row"><input v-model="item.include" type="checkbox" :disabled="disabled" /> 收录本页</label>
        <span class="field-hint">{{ item.filename }}</span><span class="badge" :class="item.ocr_status === 'failed' ? 'badge-warning' : 'badge-muted'" :title="item.ocr_error_code || undefined">{{ statuses[item.ocr_status] }}</span>
      </div>
      <div v-if="item.include" class="assistant-draft-fields-grid">
        <label class="field"><span class="field-label">资料名称</span><input v-model="item.name" class="input" :class="{ filled: item.name }" maxlength="200" :disabled="disabled" /></label>
        <label class="field"><span class="field-label">页面角色</span><select v-model="item.page_role" class="select" :class="{ filled: item.page_role }" :disabled="disabled">
          <option value="">待核对</option><option v-if="item.page_role && !roles.includes(item.page_role)" :value="item.page_role">{{ item.page_role }}</option>
          <option v-for="role in roles" :key="role" :value="role">{{ role }}</option>
        </select></label>
        <label class="field"><span class="field-label">生效日期</span><input v-model="item.valid_from" type="date" class="input" :class="{ filled: item.valid_from }" :disabled="disabled" /></label>
        <label class="field"><span class="field-label">有效期至</span><input v-model="item.valid_through" type="date" class="input" :class="{ filled: item.valid_through }" :disabled="disabled" /></label>
        <label v-for="field in fields" :key="field.key" class="field"><span class="field-label">{{ field.label }}</span>
          <select v-if="field.kind === 'boolean'" class="select" :class="{ filled: factText(field.key) }" :value="factText(field.key)" :disabled="disabled" @change="changeFact(field.key, field.kind, $event)"><option value="">待核对</option><option value="true">有</option><option value="false">无</option></select>
          <input v-else class="input" :class="{ filled: factText(field.key) }" :type="field.kind" :step="field.kind === 'number' ? 'any' : undefined" :value="factText(field.key)" :disabled="disabled" @change="changeFact(field.key, field.kind, $event)" />
        </label>
      </div>
    </div>
  </article>
</template>
