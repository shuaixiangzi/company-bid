<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { api } from '@/api/client';
import type { TenderPageComposition } from '@/api/types';
import Icon from '@/components/Icon.vue';

const props = defineProps<{ projectId: string; inputId: string; usesTenderOcr: boolean }>();
const composition = ref<TenderPageComposition | null>(null);
const loading = ref(true);
const failed = ref(false);
const controller = new AbortController();

const uncachedPages = computed(() => composition.value
  ? composition.value.image_only_pages_count - composition.value.cached_ocr_pages_count
  : 0,
);

onMounted(async () => {
  try {
    composition.value = await api.getTenderPageComposition(props.projectId, props.inputId, controller.signal);
  } catch {
    if (!controller.signal.aborted) failed.value = true;
  } finally {
    if (!controller.signal.aborted) loading.value = false;
  }
});

onUnmounted(() => controller.abort());
</script>

<template>
  <p v-if="loading" class="composition-note subtle" role="status">正在检测 PDF 扫描页…</p>
  <p v-else-if="failed" class="composition-note subtle" role="status">暂未取得 PDF 页数构成，制作时将重新检查原件。</p>
  <div
    v-else-if="composition && composition.image_only_pages_count"
    class="composition-pill"
    role="status"
    data-testid="tender-scan-notice"
  >
    <Icon name="file" :size="13" />
    <span>
      扫描件 {{ composition.image_only_pages_count }}/{{ composition.total_pages }} 页 ·
      <template v-if="usesTenderOcr && uncachedPages">
        制作时自动识图<template v-if="composition.cached_ocr_pages_count">（已缓存 {{ composition.cached_ocr_pages_count }} 页）</template>
      </template>
      <template v-else-if="usesTenderOcr">已全部缓存，制作时直接复用</template>
      <template v-else>正式制作时自动识图</template>
    </span>
  </div>
</template>

<style scoped>
.composition-note {
  margin: 6px 0 0;
  font-size: 12px;
}

.composition-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-top: 6px;
  padding: 3px 9px;
  border-radius: 6px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  color: var(--ink-secondary);
  font-size: 12px;
}

.composition-pill > svg {
  flex: none;
  color: var(--info);
}
</style>
