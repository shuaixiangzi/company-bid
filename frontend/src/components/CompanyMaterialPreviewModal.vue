<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import Icon from '@/components/Icon.vue';
import { companySourceUrl, imageFormat, type MaterialPreview } from '@/utils/materialPreview';

const props = defineProps<{ target: MaterialPreview }>();
const emit = defineEmits<{ close: []; detail: [materialId: string] }>();
const source = computed(() => companySourceUrl(props.target.sourceUrl));
const download = computed(() => props.target.downloadUrl && companySourceUrl(props.target.downloadUrl));
const closeButton = ref<HTMLButtonElement | null>(null);
onMounted(() => closeButton.value?.focus());
</script>

<template>
  <Teleport to="body">
    <div class="modal-backdrop" @click.self="emit('close')" @keydown.esc.stop="emit('close')">
      <section class="modal-panel wide" role="dialog" aria-modal="true" aria-label="原件预览" data-testid="company-material-preview">
        <header class="modal-header preview-header">
          <div><h3 class="card-title">{{ target.name }}</h3><div v-if="target.description" class="field-hint">{{ target.description }}</div></div>
          <div class="preview-actions">
            <a v-if="source" class="btn btn-secondary btn-sm" :href="source" target="_blank" rel="noopener">新标签打开原图</a>
            <a v-if="download" class="btn btn-secondary btn-sm" :href="download"><Icon name="download" :size="14" /> 下载原件</a>
            <button v-if="target.materialId" type="button" class="btn btn-ghost btn-sm" @click="emit('detail', target.materialId)">查看资料详情</button>
            <button ref="closeButton" type="button" class="btn btn-ghost btn-sm" aria-label="关闭" @click="emit('close')"><Icon name="x" :size="16" /></button>
          </div>
        </header>
        <div class="modal-body">
          <div v-if="source && (imageFormat(target.format) || target.format === 'pdf')" class="preview-stage">
            <img v-if="imageFormat(target.format)" :src="source" :alt="target.name" />
            <iframe v-else :src="source" :title="target.name" />
          </div>
          <div v-else class="empty-state">{{ source ? '当前格式请下载原件后查看。' : '原件暂时无法预览。' }}</div>
        </div>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.preview-header { flex-wrap: wrap; gap: 8px 14px; }
.preview-actions { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.preview-stage { background: var(--ink-primary); padding: 16px; }
.preview-stage img { max-height: 66vh; max-width: 100%; object-fit: contain; }
.preview-stage iframe { min-height: 60vh; width: 100%; }
</style>
