<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue';
import { api, ApiError } from '@/api/client';
import Icon from '@/components/Icon.vue';
import { companySourceUrl, imageFormat, materialFileReference, materialPreview, type MaterialPreview, type MaterialPreviewTarget } from '@/utils/materialPreview';

const props = defineProps<{ target: MaterialPreviewTarget; canApprove?: boolean; approving?: boolean }>();
const emit = defineEmits<{ close: []; detail: [materialId: string]; approve: [] }>();
const file = ref<MaterialPreview>();
const error = ref('');
const source = computed(() => companySourceUrl(file.value?.sourceUrl ?? props.target.sourceUrl));
const download = computed(() => {
  const item = file.value;
  if (!item) return undefined;
  if (item.downloadUrl) return companySourceUrl(item.downloadUrl);
  const reference = materialFileReference(item.sourceUrl);
  return reference && api.materialFileUrl(reference.materialId, { version: reference.version, download: true });
});
watch(() => props.target, async (target, _, onCleanup) => {
  error.value = '';
  if ('format' in target) {
    file.value = target;
    return;
  }
  file.value = undefined;
  let active = true;
  onCleanup(() => { active = false; });
  try {
    const detail = await api.getMaterial(target.materialId);
    if (!active) return;
    const version = target.version === undefined ? detail : detail.versions.find(row => row.version === target.version);
    if (version) file.value = materialPreview(version);
    else error.value = `找不到对话引用的原件版本 v${target.version}。`;
  } catch (err) {
    if (active) error.value = err instanceof ApiError ? err.message : '无法读取原件信息，请稍后再试。';
  }
}, { immediate: true });
const closeButton = ref<HTMLButtonElement | null>(null);
onMounted(() => closeButton.value?.focus());
</script>

<template>
  <Teleport to="body">
    <div class="modal-backdrop" @click.self="emit('close')" @keydown.esc.stop="emit('close')">
      <section class="modal-panel wide" role="dialog" aria-modal="true" aria-label="原件预览" data-testid="company-material-preview">
        <header class="modal-header preview-header">
          <div><h3 class="card-title">{{ file?.name || '原件预览' }}</h3><div v-if="file?.description" class="field-hint">{{ file.description }}</div></div>
          <div class="preview-actions">
            <button
              v-if="canApprove"
              type="button"
              class="btn btn-primary btn-sm"
              :disabled="approving"
              @click="emit('approve')"
            >
              {{ approving ? '启用中…' : '核对通过并启用' }}
            </button>
            <a v-if="source" class="btn btn-secondary btn-sm" :href="source" target="_blank" rel="noopener">在新标签页打开原件</a>
            <a v-if="download" class="btn btn-secondary btn-sm" :href="download"><Icon name="download" :size="14" /> 下载原件</a>
            <button v-if="target.materialId" type="button" class="btn btn-ghost btn-sm" @click="emit('detail', target.materialId)">查看资料详情</button>
            <button ref="closeButton" type="button" class="btn btn-ghost btn-sm" aria-label="关闭" @click="emit('close')"><Icon name="x" :size="16" /></button>
          </div>
        </header>
        <div class="modal-body">
          <div v-if="error" class="banner banner-danger" role="alert">{{ error }}</div>
          <div v-else-if="!file" class="empty-state" role="status">正在读取原件信息…</div>
          <div v-else-if="source && (imageFormat(file.format) || file.format === 'pdf')" class="preview-stage">
            <img v-if="imageFormat(file.format)" :src="source" :alt="file.name" @error="error = '原图加载失败，可在新标签页打开原件查看。'" />
            <iframe v-else :src="source" :title="file.name" />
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
.preview-stage { background: #ede7dc; padding: 16px; }
.preview-stage img { max-height: 66vh; max-width: 100%; object-fit: contain; background: #ffffff; box-shadow: 0 6px 20px rgba(36, 27, 20, 0.14); }
.preview-stage iframe { min-height: 60vh; width: 100%; }
</style>
