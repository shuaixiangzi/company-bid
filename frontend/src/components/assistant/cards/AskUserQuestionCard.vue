<script setup lang="ts">
import { computed, reactive } from 'vue';
import { Alert, Button, Card, Input, Space, Tag } from 'ant-design-vue';
import type { AssistantQuestionReply, QuestionPayload } from '@/api/assistantTypes';

const props = defineProps<{ payload: QuestionPayload; resolved: boolean; disabled: boolean }>();
const emit = defineEmits<{ answer: [requestId: string, reply: AssistantQuestionReply] }>();

const selected = reactive<Record<string, string[]>>({});
const custom = reactive<Record<string, string>>({});

const ready = computed(
  () =>
    props.payload.questions.length > 0 &&
    props.payload.questions.every(
      (question) => selected[question.id]?.length || (question.allow_custom && custom[question.id]?.trim()),
    ),
);

function toggle(id: string, value: string, multi: boolean, checked: boolean) {
  if (!multi) {
    selected[id] = [value];
    return;
  }
  selected[id] = checked
    ? [...(selected[id] || []), value]
    : (selected[id] || []).filter((item) => item !== value);
}

function submit() {
  if (!ready.value || props.disabled || props.resolved) return;
  emit('answer', props.payload.request_id, {
    answers: props.payload.questions.map((question) => {
      const other = question.allow_custom ? custom[question.id]?.trim() : undefined;
      return {
        id: question.id,
        selected: selected[question.id] || [],
        ...(other ? { custom: other } : {}),
      };
    }),
  });
}
</script>

<template>
  <section
    class="assistant-card-shell"
    data-testid="assistant-question-card"
    :data-question-active="!resolved"
  >
    <Alert
      v-if="resolved"
      :type="payload.cancelled ? 'info' : 'success'"
      show-icon
      class="assistant-question-resolved"
    >
      <template #message>
        <Space :size="8" wrap align="center">
          <strong>{{ payload.cancelled ? '提问已取消' : payload.answers?.length ? '已提交回答' : '提问已结束' }}</strong>
          <Tag v-for="answer in payload.answers || []" :key="answer.id" color="success">
            {{ [...answer.selected, answer.custom].filter(Boolean).join('、') }}
          </Tag>
        </Space>
      </template>
    </Alert>

    <form v-else @submit.prevent="submit">
      <Card size="small" class="assistant-ax-card assistant-ax-question">
        <template #title>
          <span class="assistant-card-heading">需要你确认</span>
        </template>
        <template #extra>
          <Tag color="warning">等待回答</Tag>
        </template>

        <div class="assistant-card-body-inner">
          <section v-for="question in payload.questions" :key="question.id" class="stack-sm">
            <h4 class="card-title">{{ question.header }}</h4>
            <div class="assistant-question-text">{{ question.question }}</div>
            <p v-if="question.detail" class="field-hint">{{ question.detail }}</p>
            <div class="assistant-question-options">
              <label
                v-for="option in question.options"
                :key="option.label"
                class="assistant-question-option"
                :class="{ picked: selected[question.id]?.includes(option.label) }"
              >
                <input
                  :type="question.multi_select ? 'checkbox' : 'radio'"
                  :name="`${payload.request_id}-${question.id}`"
                  :disabled="disabled"
                  :checked="selected[question.id]?.includes(option.label)"
                  @change="
                    toggle(question.id, option.label, question.multi_select, ($event.target as HTMLInputElement).checked)
                  "
                />
                <span>
                  <strong>{{ option.label }}</strong>
                  <small v-if="option.description">{{ option.description }}</small>
                </span>
              </label>
            </div>
            <label v-if="question.allow_custom" class="field">
              <span class="field-label">补充说明（选填）</span>
              <Input
                v-model:value="custom[question.id]"
                :maxlength="500"
                :disabled="disabled"
                placeholder="可填写自定义补充条件…"
              />
            </label>
          </section>
        </div>

        <footer class="assistant-card-foot">
          <Button
            size="small"
            :disabled="disabled"
            @click="emit('answer', payload.request_id, { cancelled: true })"
          >
            取消提问
          </Button>
          <Button type="primary" size="small" html-type="submit" :disabled="!ready || disabled">
            提交回答
          </Button>
        </footer>
      </Card>
    </form>
  </section>
</template>
