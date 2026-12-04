<script setup lang="ts">
import { computed } from 'vue';
import type { AssistantAction, AssistantMessage, AssistantQuestionReply, AssistantState } from '@/api/assistantTypes';
import type { ArchiveSearchMatch } from '@/api/types';
import Icon from '@/components/Icon.vue';
import { formatBytes } from '@/utils/format';
import { companySourceUrl, type MaterialPreview } from '@/utils/materialPreview';
import SafeMarkdown from './SafeMarkdown.vue';
import AskUserQuestionCard from './cards/AskUserQuestionCard.vue';
import OcrQuoteCard from './cards/OcrQuoteCard.vue';
import IntakeDraftCard from './cards/IntakeDraftCard.vue';
import SearchResultsCard from './cards/SearchResultsCard.vue';
import TemplateMappingCard from './cards/TemplateMappingCard.vue';
import WordDownloadCard from './cards/WordDownloadCard.vue';

const props = defineProps<{ message: AssistantMessage; state: AssistantState; disabled: boolean; answerDisabled: boolean }>();
const emit = defineEmits<{
  action: [request: AssistantAction]; answer: [requestId: string, reply: AssistantQuestionReply]; group: [group: ArchiveSearchMatch];
  preview: [target: MaterialPreview]; attach: [];
}>();
const running = computed(() => props.message.turn_status === 'running');
const elapsed = computed(() => props.message.tool_steps.reduce((total, step) => total + (step.elapsed_ms || 0), 0));
</script>

<template>
  <article v-if="message.role === 'user'" class="assistant-user-turn" data-testid="assistant-message-user">
    <div class="assistant-user-bubble">
      <div v-if="message.attachments.length" class="assistant-row">
        <a v-for="file in message.attachments" :key="file.attachment_id" class="assistant-user-file" :href="companySourceUrl(file.download_url)">
          <Icon name="file" :size="14" /> {{ file.filename }} <span class="mono">{{ formatBytes(file.size_bytes) }}</span>
        </a>
      </div>
      <div v-if="message.content">{{ message.content }}</div>
    </div>
  </article>
  <article v-else-if="message.content || message.cards.length || message.tool_steps.length || message.turn_status !== 'completed'" class="assistant-reply" data-testid="assistant-message-assistant">
    <span class="assistant-avatar" aria-hidden="true"><Icon name="message" :size="16" /></span>
    <div class="assistant-reply-content">
      <details v-if="message.tool_steps.length" class="assistant-tools" :open="running || undefined">
        <summary><span v-if="running" class="spinner" /> <span>{{ running ? '正在处理资料' : `${message.tool_steps.length} 步工具调用` }}</span>
          <span v-if="elapsed" class="field-hint">· {{ (elapsed / 1000).toFixed(1) }} 秒</span></summary>
        <ul><li v-for="step in message.tool_steps" :key="step.tool_call_id || step.tool">
          <span v-if="step.status === 'running'" class="spinner" /><Icon v-else :name="step.status === 'completed' ? 'check' : 'alert'" :size="14" />
          <strong>{{ step.label }}</strong><span v-if="step.summary">{{ step.summary }}</span>
        </li></ul>
      </details>
      <SafeMarkdown v-if="message.content" :text="message.content" />
      <div v-else-if="running && !message.tool_steps.length && !message.cards.length" class="assistant-working" role="status"><span class="spinner" /> 正在处理…</div>
      <p v-if="message.turn_status === 'stopped'" class="field-hint">已停止生成，可继续发送消息。</p>
      <p v-if="message.turn_status === 'error' && !message.content" class="field-hint">本轮未完成。</p>
      <template v-for="card in message.cards" :key="card.card_id">
        <AskUserQuestionCard v-if="card.kind === 'question'" :payload="card.payload" :resolved="card.resolved" :disabled="answerDisabled" @answer="(requestId, reply) => emit('answer', requestId, reply)" />
        <OcrQuoteCard v-else-if="card.kind === 'ocr_quote'" :card="card" :disabled="disabled || state.active_intake_session_id !== card.payload.session_id" @action="emit('action', $event)" @preview="emit('preview', $event)" />
        <IntakeDraftCard v-else-if="card.kind === 'intake_draft'" :card="card" :disabled="disabled || state.active_intake_session_id !== card.payload.session_id" @action="emit('action', $event)" @preview="emit('preview', $event)" />
        <SearchResultsCard v-else-if="card.kind === 'search_results'" :card="card" :selected="state.selected_group_keys" :disabled="disabled" @action="emit('action', $event)" @group="emit('group', $event)" @preview="emit('preview', $event)" @attach="emit('attach')" />
        <TemplateMappingCard v-else-if="card.kind === 'template_mapping'" :card="card" :selected-count="state.selected_group_keys.length" :disabled="disabled || state.active_template?.template_id !== card.payload.template_id" @action="emit('action', $event)" />
        <WordDownloadCard v-else-if="card.kind === 'word_download'" :payload="card.payload" />
        <div v-else-if="card.kind === 'intake_receipt'" class="banner banner-success" role="status" data-testid="archive-intake-receipt">
          <Icon name="check" :size="16" /> 已写入档案库。新增 {{ card.payload.created_count }} 份，复用 {{ card.payload.reused_count }} 份，停用 {{ card.payload.deactivated_count }} 份。
        </div>
      </template>
    </div>
  </article>
</template>
