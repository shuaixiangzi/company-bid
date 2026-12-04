<script setup lang="ts">
import { computed } from 'vue';
import type { AssistantAction, AssistantCardOf } from '@/api/assistantTypes';
import type { ArchiveIntakePage } from '@/api/types';
import Icon from '@/components/Icon.vue';
import { companySourceUrl, type MaterialPreview } from '@/utils/materialPreview';

const props = defineProps<{ card: AssistantCardOf<'ocr_quote'>; disabled: boolean }>();
const emit = defineEmits<{ action: [request: AssistantAction]; preview: [target: MaterialPreview] }>();
const payload = computed(() => props.card.payload);
const duplicates = computed(() => new Map(payload.value.duplicates?.map(candidate => [candidate.page_id, candidate.basis])));
const kpis = computed(() => [
  { label: '文件数', value: payload.value.total_files }, { label: '总页数', value: payload.value.total_pages },
  { label: '原生文字', value: payload.value.native_pages, tone: 'success' },
  { label: '已缓存 OCR', value: payload.value.cached_ocr_pages },
  { label: '待识别扫描页', value: payload.value.pending_ocr_pages, tone: 'warning' },
]);
const statuses = { native: '原生文字', cached: '已缓存', pending: '待识别', simulated: '待核对', recognized: '已识别', failed: '识别失败' };

function open(page: ArchiveIntakePage) {
  const sourceUrl = companySourceUrl(page.preview_url);
  if (sourceUrl) emit('preview', { name: page.filename, description: `第 ${page.physical_page} 页`, sourceUrl, format: 'png' });
}
function act(action: 'confirm_ocr' | 'reject_ocr') {
  emit('action', { action, card_id: props.card.card_id, payload: { session_id: payload.value.session_id } });
}
</script>

<template>
  <section class="assistant-card" data-testid="assistant-ocr-quote-card">
    <header class="assistant-card-head"><h3>拆包预检与 OCR 费用确认</h3><span class="badge" :class="card.resolved ? 'badge-muted' : 'badge-warning'">{{ card.resolved ? '报价已处理' : payload.requires_ocr_confirmation ? '等待确认' : '预检完成' }}</span></header>
    <div class="assistant-card-body">
      <div class="assistant-kpis"><div v-for="stat in kpis" :key="stat.label" class="assistant-kpi" :class="stat.tone"><span>{{ stat.label }}</span><strong class="mono">{{ stat.value }}</strong></div></div>
      <div v-if="payload.requires_ocr_confirmation" class="assistant-quote" data-testid="archive-ocr-quote">
        <Icon name="alert" :size="20" /><strong>{{ payload.message }}</strong>
      </div>
      <div class="assistant-thumbs">
        <article v-for="page in payload.pages" :key="page.page_id" class="assistant-thumb">
          <button type="button" class="assistant-thumb-image" :aria-label="`预览 ${page.filename} 第 ${page.physical_page} 页`" @click="open(page)">
            <img :src="companySourceUrl(page.preview_url)" :alt="page.filename" loading="lazy" />
          </button>
          <div class="assistant-thumb-detail"><span :title="page.relative_path || page.filename">{{ page.relative_path || page.filename }}</span>
            <div class="assistant-row"><span class="mono">P{{ page.physical_page }}</span><span class="badge" :class="page.ocr_status === 'pending' ? 'badge-warning' : 'badge-muted'">{{ statuses[page.ocr_status] }}</span>
              <span v-if="duplicates.has(page.page_id)" class="badge badge-info">{{ duplicates.get(page.page_id) === 'sha256' ? '库内同图' : '同名待核' }}</span></div>
          </div>
        </article>
      </div>
    </div>
    <footer v-if="!card.resolved" class="assistant-card-foot">
      <button type="button" class="btn btn-secondary btn-sm" :disabled="disabled" @click="act('reject_ocr')">暂不识别</button>
      <button type="button" class="btn btn-primary btn-sm" :disabled="disabled" @click="act('confirm_ocr')">{{ payload.requires_ocr_confirmation ? '确认开始识别' : '生成入库草案' }}</button>
    </footer>
  </section>
</template>
