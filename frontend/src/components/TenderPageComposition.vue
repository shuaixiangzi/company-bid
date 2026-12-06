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
    class="banner banner-info composition-banner"
    role="status"
    data-testid="tender-scan-notice"
  >
    <Icon name="file" :size="15" />
    <div>
      <strong>检测到 {{ composition.image_only_pages_count }}/{{ composition.total_pages }} 页为扫描图</strong>
      <span v-if="composition.cached_ocr_pages_count"> · 已识别过 {{ composition.cached_ocr_pages_count }} 页（免重复识别）</span>
      <div v-if="usesTenderOcr && uncachedPages">开始制作时，将自动识别这 {{ uncachedPages }} 页扫描图里的文字（识别过的页面下次免费复用）。</div>
      <div v-else-if="usesTenderOcr">这些扫描页此前已识别过，本次制作将免费直接复用。</div>
      <div v-else>正式制作时会自动识别扫描页文字，并免费复用已识别页面。</div>
    </div>
  </div>
</template>

<style scoped>
.composition-note {
  margin: 8px 0 0;
  font-size: 12px;
}

.composition-banner {
  margin-top: 8px;
  font-size: 12px;
  align-items: flex-start;
}

.composition-banner > svg {
  flex: none;
  margin-top: 2px;
}
</style>
