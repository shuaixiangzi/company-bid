<script setup lang="ts">
import { computed } from 'vue';
import type { WordDownloadPayload } from '@/api/assistantTypes';
import Icon from '@/components/Icon.vue';
import { companySourceUrl } from '@/utils/materialPreview';
const props = defineProps<{ payload: WordDownloadPayload }>();
const source = computed(() => companySourceUrl(props.payload.download_url));
</script>

<template>
  <article class="assistant-word-download" data-testid="assistant-word-download-card">
    <div class="assistant-word-info"><span class="assistant-word-icon"><Icon name="file" :size="23" /></span>
      <div><h3>{{ payload.filename }}</h3><p>{{ payload.mode === 'template' ? '参考表格格式' : '默认公司格式' }} · 收录 {{ payload.group_count }} 套档案 · {{ payload.include_gap_note ? '附待核提醒' : '无附加待核提醒' }}</p></div>
    </div>
    <a v-if="source" class="btn btn-primary" :href="source"><Icon name="download" :size="15" /> 下载 Word</a>
  </article>
</template>
