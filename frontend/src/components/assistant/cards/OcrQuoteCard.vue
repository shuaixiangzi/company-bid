<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { Alert, Button, Card, Space, Statistic, Tag } from 'ant-design-vue';
import type { AssistantAction, AssistantCardOf } from '@/api/assistantTypes';
import type { ArchiveIntakePage } from '@/api/types';
import { companySourceUrl, companyThumbUrl, type MaterialPreview } from '@/utils/materialPreview';

const PAGE_BATCH = 24;
const props = defineProps<{ card: AssistantCardOf<'ocr_quote'>; disabled: boolean }>();
const emit = defineEmits<{ action: [request: AssistantAction]; preview: [target: MaterialPreview] }>();

const payload = computed(() => props.card.payload);
const duplicates = computed(() => new Map(payload.value.duplicates?.map((candidate) => [candidate.page_id, candidate.basis])));
const thumbsExpanded = ref(!props.card.resolved);
const visibleCount = ref(PAGE_BATCH);

watch(
  () => props.card.resolved,
  (resolved) => {
    if (resolved) thumbsExpanded.value = false;
  },
);

watch(
  () => payload.value.session_id,
  () => {
    visibleCount.value = PAGE_BATCH;
    thumbsExpanded.value = !props.card.resolved;
  },
);

const visiblePages = computed(() => payload.value.pages.slice(0, visibleCount.value));
const remainingPages = computed(() => Math.max(0, payload.value.pages.length - visibleCount.value));

const kpis = computed(() => [
  { label: '文件数', value: payload.value.total_files, tone: '' },
  { label: '总页数', value: payload.value.total_pages, tone: '' },
  { label: '可直接读取', value: payload.value.native_pages, tone: payload.value.native_pages > 0 ? 'success' : '' },
  { label: '已识别复用', value: payload.value.cached_ocr_pages, tone: payload.value.cached_ocr_pages > 0 ? 'success' : '' },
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
        <span class="assistant-card-heading">文件预检与查重结果</span>
      </template>
      <template #extra>
        <Tag :color="card.resolved ? 'success' : 'processing'">
          {{ card.resolved ? '已处理' : '预检完成' }}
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
          v-if="payload.pending_ocr_pages > 0 || (payload.duplicates && payload.duplicates.length > 0)"
          type="info"
          show-icon
          data-testid="archive-ocr-quote"
          :message="payload.message"
          description="文字清晰的页面和此前已识别过的扫描页会自动复用缓存，仅识别新的扫描页。"
        />

        <div v-if="payload.pages.length && card.resolved && !thumbsExpanded">
          <Button size="small" @click="thumbsExpanded = true">
            展开预检缩略图（共 {{ payload.pages.length }} 页）
          </Button>
        </div>

        <template v-else-if="payload.pages.length">
          <div v-if="card.resolved" style="display: flex; justify-content: flex-end">
            <Button size="small" type="text" @click="thumbsExpanded = false">收起缩略图</Button>
          </div>
          <div class="assistant-thumbs">
            <article v-for="page in visiblePages" :key="page.page_id" class="assistant-thumb">
              <button
                type="button"
                class="assistant-thumb-image"
                :aria-label="`预览 ${page.filename} 第 ${page.physical_page} 页`"
                @click="open(page)"
              >
                <img
                  :src="companyThumbUrl(page.preview_url)"
                  :alt="page.filename"
                  loading="lazy"
                  decoding="async"
                />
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
          <div v-if="remainingPages > 0" style="display: flex; gap: 8px; justify-content: center">
            <Button size="small" @click="visibleCount += PAGE_BATCH">
              再显示 {{ Math.min(PAGE_BATCH, remainingPages) }} 页（剩余 {{ remainingPages }} 页）
            </Button>
            <Button size="small" type="text" @click="visibleCount = payload.pages.length">
              展开全部 {{ payload.pages.length }} 页
            </Button>
          </div>
        </template>
      </div>

      <footer v-if="!card.resolved" class="assistant-card-foot">
        <Button size="small" :disabled="disabled" @click="act('reject_ocr')">暂不处理</Button>
        <Button type="primary" size="small" :disabled="disabled" @click="act('confirm_ocr')">
          {{ payload.pending_ocr_pages > 0 ? '开始识别并生成草案' : '生成入库草案' }}
        </Button>
      </footer>
    </Card>
  </section>
</template>
