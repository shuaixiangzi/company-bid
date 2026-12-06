<script setup lang="ts">
import { computed } from 'vue';
import { Button, Space, Tag } from 'ant-design-vue';
import type { WordDownloadPayload } from '@/api/assistantTypes';
import Icon from '@/components/Icon.vue';
import { companySourceUrl } from '@/utils/materialPreview';

const props = defineProps<{ payload: WordDownloadPayload }>();
const source = computed(() => companySourceUrl(props.payload.download_url));
</script>

<template>
  <article class="assistant-word-download" data-testid="assistant-word-download-card">
    <div class="assistant-word-info">
      <span class="assistant-word-icon"><Icon name="file" :size="23" /></span>
      <div>
        <h3>{{ payload.filename }}</h3>
        <Space :size="6" wrap class="assistant-word-meta">
          <Tag :bordered="false" class="assistant-hero-tag">
            {{ payload.mode === 'template' ? '参考表格格式' : '默认公司格式' }}
          </Tag>
          <span>收录 {{ payload.group_count }} 套资料</span>
          <span>·</span>
          <span>{{ payload.include_gap_note ? '附待核提醒' : '无附加待核提醒' }}</span>
        </Space>
      </div>
    </div>
    <Button v-if="source" type="primary" :href="source">
      <template #icon><Icon name="download" :size="15" /></template>
      下载 Word
    </Button>
  </article>
</template>
