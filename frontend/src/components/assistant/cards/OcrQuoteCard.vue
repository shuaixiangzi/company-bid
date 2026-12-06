<script setup lang="ts">
import { computed } from 'vue';
import { Alert, Button, Card, Space, Statistic, Tag } from 'ant-design-vue';
import type { AssistantAction, AssistantCardOf } from '@/api/assistantTypes';
import type { ArchiveIntakePage } from '@/api/types';
import { companySourceUrl, type MaterialPreview } from '@/utils/materialPreview';

const props = defineProps<{ card: AssistantCardOf<'ocr_quote'>; disabled: boolean }>();
const emit = defineEmits<{ action: [request: AssistantAction]; preview: [target: MaterialPreview] }>();

const payload = computed(() => props.card.payload);
const duplicates = computed(() => new Map(payload.value.duplicates?.map((candidate) => [candidate.page_id, candidate.basis])));

const kpis = computed(() => [
  { label: '文件数', value: payload.value.total_files, tone: '' },
  { label: '总页数', value: payload.value.total_pages, tone: '' },
  { label: '可直接读取', value: payload.value.native_pages, tone: payload.value.native_pages > 0 ? 'success' : '' },
  { label: '已识别（免费）', value: payload.value.cached_ocr_pages, tone: payload.value.cached_ocr_pages > 0 ? 'success' : '' },
  { label: '待识别扫描页', value: payload.value.pending_ocr_pages, tone: payload.value.pending_ocr_pages > 0 ? 'warning' : '' },
]);

const statuses = {
  native: '可直接读取',
  cached: '已识别',
  pending: '待识别',
  simulated: '待核对',
  recognized: '已识别',
  failed: '识别失败',
};

function open(page: ArchiveIntakePage) {
  const sourceUrl = companySourceUrl(page.preview_url);
  if (sourceUrl) emit('preview', { name: page.filename, description: `第 ${page.physical_page} 页`, sourceUrl, format: 'png' });
}

function act(action: 'confirm_ocr' | 'reject_ocr') {
  emit('action', { action, card_id: props.card.card_id, payload: { session_id: payload.value.session_id } });
}
</script>

<template>
  <section class="assistant-card-shell" data-testid="assistant-ocr-quote-card">
    <Card size="small" class="assistant-ax-card">
      <template #title>
        <span class="assistant-card-heading">文件预检与扫描页识别费用确认</span>
      </template>
      <template #extra>
        <Tag :color="card.resolved ? 'success' : 'warning'">
          {{ card.resolved ? '报价已处理' : payload.requires_ocr_confirmation ? '等待确认' : '预检完成' }}
        </Tag>
      </template>

      <div class="assistant-card-body-inner">
        <div class="assistant-kpis">
          <div v-for="stat in kpis" :key="stat.label" class="assistant-kpi" :class="stat.tone">
            <Statistic
              :title="stat.label"
              :value="stat.value"
              :value-style="{
                fontSize: '20px',
                fontWeight: 700,
                fontFamily: 'var(--font-mono)',
                color:
                  stat.tone === 'warning'
                    ? 'var(--warning)'
                    : stat.tone === 'success'
                      ? 'var(--success)'
                      : 'var(--ink-primary)',
              }"
            />
          </div>
        </div>

        <Alert
          v-if="payload.requires_ocr_confirmation"
          type="warning"
          show-icon
          data-testid="archive-ocr-quote"
          :message="payload.message"
          description="文字清晰的页面和此前已识别过的扫描页均免费跳过，仅在确认后识别新的扫描页。"
        />

        <div class="assistant-thumbs">
          <article v-for="page in payload.pages" :key="page.page_id" class="assistant-thumb">
            <button
              type="button"
              class="assistant-thumb-image"
              :aria-label="`预览 ${page.filename} 第 ${page.physical_page} 页`"
              @click="open(page)"
            >
              <img :src="companySourceUrl(page.preview_url)" :alt="page.filename" loading="lazy" />
            </button>
            <div class="assistant-thumb-detail">
              <span :title="page.relative_path || page.filename">{{ page.relative_path || page.filename }}</span>
              <Space :size="4" wrap align="center">
                <span class="mono">P{{ page.physical_page }}</span>
                <Tag :color="page.ocr_status === 'pending' ? 'warning' : 'default'" :bordered="false">
                  {{ statuses[page.ocr_status] }}
                </Tag>
                <Tag v-if="duplicates.has(page.page_id)" color="cyan" :bordered="false">
                  {{ duplicates.get(page.page_id) === 'sha256' ? '库内同图' : '同名待核' }}
                </Tag>
              </Space>
            </div>
          </article>
        </div>
      </div>

      <footer v-if="!card.resolved" class="assistant-card-foot">
        <Button size="small" :disabled="disabled" @click="act('reject_ocr')">暂不识别</Button>
        <Button type="primary" size="small" :disabled="disabled" @click="act('confirm_ocr')">
          {{ payload.requires_ocr_confirmation ? '确认开始识别' : '生成入库草案' }}
        </Button>
      </footer>
    </Card>
  </section>
</template>
