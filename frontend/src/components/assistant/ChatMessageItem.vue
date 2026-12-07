<script setup lang="ts">
import { computed, h, ref, watch } from 'vue';
import { RouterLink } from 'vue-router';
import { Alert, Tag } from 'ant-design-vue';
import { ActionsCopy, Bubble, Think, ThoughtChain, type ThoughtChainItemType } from 'ant-design-x-vue';
import type { AssistantAction, AssistantMessage, AssistantQuestionReply, AssistantState } from '@/api/assistantTypes';
import type { ArchiveSearchMatch } from '@/api/types';
import Icon from '@/components/Icon.vue';
import { categoryLabel, formatBytes } from '@/utils/format';
import { companySourceUrl, type MaterialPreviewTarget } from '@/utils/materialPreview';
import SafeMarkdown from './SafeMarkdown.vue';
import AskUserQuestionCard from './cards/AskUserQuestionCard.vue';
import OcrQuoteCard from './cards/OcrQuoteCard.vue';
import IntakeDraftCard from './cards/IntakeDraftCard.vue';
import SearchResultsCard from './cards/SearchResultsCard.vue';
import TemplateMappingCard from './cards/TemplateMappingCard.vue';
import WordDownloadCard from './cards/WordDownloadCard.vue';
import MutationProposalCard from './cards/MutationProposalCard.vue';

const props = defineProps<{
  message: AssistantMessage;
  state: AssistantState;
  disabled: boolean;
  answerDisabled: boolean;
  quietReceipt?: boolean;
  repeatCount?: number;
  adoptable?: boolean;
  adoptedPerformanceKeys?: string[];
  adoptedPersonnelRoles?: Record<string, string[]>;
  rolePresets?: string[];
}>();

const emit = defineEmits<{
  action: [request: AssistantAction];
  answer: [requestId: string, reply: AssistantQuestionReply];
  group: [group: ArchiveSearchMatch];
  preview: [target: MaterialPreviewTarget];
  attach: [];
  adopt: [payload: { item: ArchiveSearchMatch; role?: string }];
}>();

const running = computed(() => props.message.turn_status === 'running');
const elapsedMs = computed(() => props.message.tool_steps.reduce((total, step) => total + (step.elapsed_ms || 0), 0));
const allStepsFinished = computed(
  () => props.message.tool_steps.length > 0 && props.message.tool_steps.every((step) => step.status !== 'running'),
);
const composingAfterTools = computed(
  () => running.value && allStepsFinished.value && !props.message.content && !props.message.cards.length,
);

// Keep expansion user-controlled once toggled so turn completion never jolts layout unexpectedly.
const toolsExpanded = ref(running.value);
const userToggledTools = ref(false);
watch(running, (isRunning, wasRunning) => {
  if (isRunning && !userToggledTools.value) {
    toolsExpanded.value = true;
  } else if (!isRunning && wasRunning && !userToggledTools.value && props.message.content) {
    toolsExpanded.value = false;
  }
});

function onExpandTools(next: boolean) {
  userToggledTools.value = true;
  toolsExpanded.value = next;
}

function formatStepElapsed(ms?: number | null): string {
  if (ms == null || ms <= 0) return '';
  return ms < 1000 ? `${Math.round(ms)}ms` : `${(ms / 1000).toFixed(1)}s`;
}

const thinkTitle = computed(() => {
  const count = props.message.tool_steps.length;
  if (running.value) {
    const active = [...props.message.tool_steps].reverse().find((step) => step.status === 'running');
    if (active) {
      return `正在执行：${active.label}…`;
    }
    if (composingAfterTools.value) {
      return `已完成 ${count} 步档案查询，正在整理回答…`;
    }
    return `正在处理（已完成 ${count} 步）…`;
  }
  const sec = elapsedMs.value > 0
    ? ` · ${elapsedMs.value < 1000 ? `${Math.round(elapsedMs.value)}ms` : `${(elapsedMs.value / 1000).toFixed(1)} 秒`}`
    : '';
  return `已查阅档案（${count} 步${sec}）`;
});

const chainItems = computed<ThoughtChainItemType[]>(() => {
  const items: ThoughtChainItemType[] = props.message.tool_steps.map((step, index) => ({
    key: step.tool_call_id || `${step.tool}-${index}`,
    title: step.label,
    description: [step.summary, formatStepElapsed(step.elapsed_ms)]
      .filter(Boolean)
      .join(' · '),
    status: step.status === 'running' ? 'loading' : step.status === 'completed' ? 'success' : 'error',
  }));
  if (composingAfterTools.value) {
    items.push({
      key: '__composing__',
      title: '整理回答',
      description: '正在结合以上查库结果生成文字回复…',
      status: 'loading',
    });
  }
  return items;
});

const userBubbleStyles = {
  root: { width: '100%' },
  body: { maxWidth: 'min(74%, 640px)' },
  content: {
    background: 'var(--hero-bg)',
    color: 'var(--hero-ink)',
    borderRadius: '15px 15px 4px 15px',
    padding: '12px 16px',
    boxShadow: 'var(--shadow-sm)',
  },
};

const assistantBubbleStyles = {
  root: { width: '100%' },
  body: { flex: 1, minWidth: 0, width: '100%' },
  content: { padding: 0, width: '100%', maxWidth: '100%', background: 'transparent' },
  footer: { marginTop: '6px' },
};

const assistantAvatar = () => h('span', { class: 'assistant-avatar', 'aria-hidden': 'true' }, [h(Icon, { name: 'message', size: 16 })]);
</script>

<template>
  <!-- User Bubble -->
  <div v-if="message.role === 'user'" class="assistant-bubble-wrap user" data-testid="assistant-message-user">
    <Bubble placement="end" shape="corner" :styles="userBubbleStyles">
      <template #content>
        <div class="assistant-user-inner">
          <div v-if="message.attachments.length" class="assistant-row">
            <a
              v-for="file in message.attachments"
              :key="file.attachment_id"
              class="assistant-user-file"
              :href="companySourceUrl(file.download_url)"
            >
              <Icon name="file" :size="14" /> {{ file.filename }}
              <span class="mono">{{ formatBytes(file.size_bytes) }}</span>
            </a>
          </div>
          <div v-if="message.content" class="assistant-user-text">{{ message.content }}</div>
        </div>
      </template>
    </Bubble>
  </div>

  <!-- Quiet Card-Sync Receipt Pill (ant-design-x-vue Bubble) -->
  <div v-else-if="quietReceipt" class="assistant-sync-pill-row" data-testid="assistant-message-assistant">
    <Bubble
      variant="outlined"
      shape="round"
      :styles="{
        content: {
          padding: '3px 12px',
          minHeight: 'unset',
          fontSize: '12px',
          color: 'var(--ink-muted)',
          background: 'var(--bg-subtle)',
          borderColor: 'var(--border-hairline)',
        },
      }"
    >
      <template #content>
        <span class="assistant-sync-inner">
          <Icon name="check" :size="13" />
          <span>{{ message.content }}</span>
          <Tag v-if="(repeatCount ?? 1) > 1" :bordered="false" class="assistant-sync-tag">{{ repeatCount }} 次</Tag>
        </span>
      </template>
    </Bubble>
  </div>

  <!-- Assistant Bubble (Full-Width Content + ThoughtChain + Markdown + 6 Business Cards + Copy Footer) -->
  <div
    v-else-if="message.content || message.cards.length || message.tool_steps.length || message.turn_status !== 'completed'"
    class="assistant-bubble-wrap assistant"
    data-testid="assistant-message-assistant"
  >
    <Bubble placement="start" variant="borderless" :avatar="assistantAvatar" :styles="assistantBubbleStyles">
      <template #content>
        <div class="assistant-reply-content">
          <Think
            v-if="message.tool_steps.length"
            class="assistant-ax-think"
            :title="thinkTitle"
            :loading="running"
            :expanded="toolsExpanded"
            :on-expand="onExpandTools"
          >
            <ThoughtChain :items="chainItems" line="solid" class="assistant-ax-chain" />
          </Think>

          <SafeMarkdown v-if="message.content" :text="message.content" @preview="emit('preview', $event)" />

          <div
            v-else-if="running && !message.tool_steps.length && !message.cards.length"
            class="assistant-working"
            role="status"
          >
            <span class="spinner" /> 正在理解你的需求并规划查询…
          </div>

          <p v-if="message.turn_status === 'stopped'" class="field-hint">已停止生成，可继续发送消息无缝续聊。</p>
          <p v-if="message.turn_status === 'error' && !message.content" class="field-hint">本轮未完成。</p>

          <template v-for="card in message.cards" :key="card.card_id">
            <AskUserQuestionCard
              v-if="card.kind === 'question'"
              :payload="card.payload"
              :resolved="card.resolved"
              :disabled="answerDisabled"
              @answer="(requestId, reply) => emit('answer', requestId, reply)"
            />
            <OcrQuoteCard
              v-else-if="card.kind === 'ocr_quote'"
              :card="card"
              :disabled="disabled || state.active_intake_session_id !== card.payload.session_id"
              @action="emit('action', $event)"
              @preview="emit('preview', $event)"
            />
            <IntakeDraftCard
              v-else-if="card.kind === 'intake_draft'"
              :card="card"
              :disabled="disabled || state.active_intake_session_id !== card.payload.session_id"
              @action="emit('action', $event)"
              @preview="emit('preview', $event)"
            />
            <SearchResultsCard
              v-else-if="card.kind === 'search_results'"
              :card="card"
              :selected="state.selected_group_keys"
              :disabled="disabled"
              :adoptable="adoptable"
              :adopted-performance-keys="adoptedPerformanceKeys"
              :adopted-personnel-roles="adoptedPersonnelRoles"
              :role-presets="rolePresets"
              @action="emit('action', $event)"
              @group="emit('group', $event)"
              @preview="emit('preview', $event)"
              @attach="emit('attach')"
              @adopt="emit('adopt', $event)"
            />
            <TemplateMappingCard
              v-else-if="card.kind === 'template_mapping'"
              :card="card"
              :selected-count="state.selected_group_keys.length"
              :disabled="disabled || state.active_template?.template_id !== card.payload.template_id"
              @action="emit('action', $event)"
            />
            <WordDownloadCard v-else-if="card.kind === 'word_download'" :payload="card.payload" />
            <MutationProposalCard
              v-else-if="card.kind === 'mutation_proposal'"
              :card="card"
              :disabled="disabled"
              @action="emit('action', $event)"
            />
            <Alert
              v-else-if="card.kind === 'intake_receipt'"
              type="success"
              show-icon
              role="status"
              data-testid="archive-intake-receipt"
              :message="`已写入档案库。新增 ${card.payload.created_count} 份，复用 ${card.payload.reused_count} 份，停用 ${card.payload.deactivated_count} 份。`"
            >
              <template #description>
                <div style="display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 2px">
                  <Tag
                    v-for="grp in card.payload.groups || []"
                    :key="`${grp.category}:${grp.group_key}`"
                    :color="grp.category === 'other' ? 'orange' : 'green'"
                    :bordered="false"
                    style="margin: 0"
                  >
                    {{ categoryLabel(grp.category) }} · {{ grp.group_title }}（{{ grp.created_count + grp.reused_count }} 件）
                  </Tag>
                  <RouterLink to="/company" style="font-size: 12.5px; font-weight: 600">
                    前往公司档案中心查看 →
                  </RouterLink>
                </div>
              </template>
            </Alert>
          </template>
        </div>
      </template>

      <template v-if="message.content && !running" #footer>
        <div class="assistant-bubble-footer">
          <ActionsCopy :text="message.content" />
        </div>
      </template>
    </Bubble>
  </div>
</template>
