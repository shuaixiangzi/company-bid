<script setup lang="ts">
import { computed, reactive } from 'vue';
import type { AssistantQuestionReply, QuestionPayload } from '@/api/assistantTypes';
import Icon from '@/components/Icon.vue';

const props = defineProps<{ payload: QuestionPayload; resolved: boolean; disabled: boolean }>();
const emit = defineEmits<{ answer: [requestId: string, reply: AssistantQuestionReply] }>();
const selected = reactive<Record<string, string[]>>({});
const custom = reactive<Record<string, string>>({});
const ready = computed(() => props.payload.questions.length > 0 && props.payload.questions.every(question =>
  selected[question.id]?.length || (question.allow_custom && custom[question.id]?.trim())));

function toggle(id: string, value: string, multi: boolean, checked: boolean) {
  if (!multi) { selected[id] = [value]; return; }
  selected[id] = checked ? [...(selected[id] || []), value] : (selected[id] || []).filter(item => item !== value);
}

function submit() {
  if (!ready.value || props.disabled || props.resolved) return;
  emit('answer', props.payload.request_id, { answers: props.payload.questions.map(question => {
    const other = question.allow_custom ? custom[question.id]?.trim() : undefined;
    return { id: question.id, selected: selected[question.id] || [], ...(other ? { custom: other } : {}) };
  }) });
}
</script>

<template>
  <section class="assistant-card assistant-question" :class="{ resolved }" data-testid="assistant-question-card" :data-question-active="!resolved">
    <div v-if="resolved" class="assistant-card-body assistant-row">
      <Icon :name="payload.cancelled ? 'x' : 'check'" :size="16" />
      <strong>{{ payload.cancelled ? '提问已取消' : payload.answers?.length ? '已提交回答' : '提问已结束' }}</strong>
      <span v-for="answer in payload.answers || []" :key="answer.id" class="badge badge-success">{{ [...answer.selected, answer.custom].filter(Boolean).join('、') }}</span>
    </div>
    <form v-else @submit.prevent="submit">
      <header class="assistant-card-head"><h3>需要你确认</h3><span class="badge badge-warning">等待回答</span></header>
      <div class="assistant-card-body">
        <section v-for="question in payload.questions" :key="question.id" class="stack-sm">
          <h4 class="card-title">{{ question.header }}</h4><div>{{ question.question }}</div>
          <p v-if="question.detail" class="field-hint">{{ question.detail }}</p>
          <div class="assistant-question-options">
            <label v-for="option in question.options" :key="option.label" class="assistant-question-option" :class="{ picked: selected[question.id]?.includes(option.label) }">
              <input :type="question.multi_select ? 'checkbox' : 'radio'" :name="`${payload.request_id}-${question.id}`" :disabled="disabled" :checked="selected[question.id]?.includes(option.label)"
                @change="toggle(question.id, option.label, question.multi_select, ($event.target as HTMLInputElement).checked)" />
              <span><strong>{{ option.label }}</strong><small v-if="option.description">{{ option.description }}</small></span>
            </label>
          </div>
          <label v-if="question.allow_custom" class="field"><span class="field-label">补充说明（选填）</span><input v-model="custom[question.id]" maxlength="500" class="input" :disabled="disabled" /></label>
        </section>
      </div>
      <footer class="assistant-card-foot">
        <button type="button" class="btn btn-secondary btn-sm" :disabled="disabled" @click="emit('answer', payload.request_id, { cancelled: true })">取消提问</button>
        <button type="submit" class="btn btn-primary btn-sm" :disabled="!ready || disabled">提交回答</button>
      </footer>
    </form>
  </section>
</template>
