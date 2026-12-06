<script setup lang="ts">
import { computed } from 'vue';
import { Button, Space, Tag } from 'ant-design-vue';
import type { WordDownloadPayload } from '@/api/assistantTypes';
import Icon from '@/components/Icon.vue';
import { formatBytes } from '@/utils/format';
import { companySourceUrl } from '@/utils/materialPreview';

const props = defineProps<{ payload: WordDownloadPayload }>();
const source = computed(() => companySourceUrl(props.payload.download_url));
const isZip = computed(() => props.payload.mode === 'zip');
const modeLabel = computed(() =>
  props.payload.mode === 'zip'
    ? '原件打包 ZIP'
    : props.payload.mode === 'template'
      ? '参考表格格式'
      : '默认公司格式',
);
</script>

<template>
  <article class="assistant-word-download" data-testid="assistant-word-download-card">
    <div class="assistant-word-info">
      <span class="assistant-word-icon"><Icon :name="isZip ? 'package' : 'file'" :size="23" /></span>
      <div>
        <h3>{{ payload.filename }}</h3>
        <Space :size="6" wrap class="assistant-word-meta">
          <Tag :color="isZip ? 'volcano' : undefined" :bordered="false" :class="isZip ? '' : 'assistant-hero-tag'">
            {{ modeLabel }}
          </Tag>
          <span>收录 {{ payload.group_count }} 套资料</span>
          <template v-if="isZip && typeof payload.file_count === 'number'">
            <span>·</span>
            <span>{{ payload.file_count }} 件原件</span>
          </template>
          <template v-if="typeof payload.size_bytes === 'number' && payload.size_bytes > 0">
            <span>·</span>
            <span>{{ formatBytes(payload.size_bytes) }}</span>
          </template>
          <span>·</span>
          <span>{{ isZip ? '含缺件说明清单' : (payload.include_gap_note ? '附待核提醒' : '无附加待核提醒') }}</span>
        </Space>
      </div>
    </div>
    <Button v-if="source" type="primary" :href="source">
      <template #icon><Icon name="download" :size="15" /></template>
      {{ isZip ? '下载 ZIP' : '下载 Word' }}
    </Button>
  </article>
</template>
