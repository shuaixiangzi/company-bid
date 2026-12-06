<script setup lang="ts">
import { computed } from 'vue';
import { Alert, Button, Space, Tag } from 'ant-design-vue';
import type { AssistantAction, AssistantCardOf } from '@/api/assistantTypes';
import Icon from '@/components/Icon.vue';

const props = defineProps<{
  card: AssistantCardOf<'mutation_proposal'>;
  disabled: boolean;
}>();

const emit = defineEmits<{ action: [request: AssistantAction] }>();

const payload = computed(() => props.card.payload);
const isPending = computed(() => !props.card.resolved && payload.value.status === 'pending');
const hasTargetCol = computed(() => payload.value.diffs.some((item) => Boolean(item.target)));

const severityMeta = computed(() => {
  if (payload.value.severity === 'high') {
    return { color: 'error', label: '高敏感变更' };
  }
  if (payload.value.severity === 'warning') {
    return { color: 'warning', label: '关键变更' };
  }
  return { color: 'default', label: '档案变更' };
});

const statusTag = computed(() => {
  if (payload.value.status === 'applied') return { color: 'success', label: '已确认执行' };
  if (payload.value.status === 'cancelled') return { color: 'default', label: '已取消' };
  return { color: 'processing', label: '待确认' };
});

function confirm() {
  emit('action', {
    action: 'confirm_mutation',
    card_id: props.card.card_id,
    payload: { proposal_id: payload.value.proposal_id },
  });
}

function cancel() {
  emit('action', {
    action: 'cancel_mutation',
    card_id: props.card.card_id,
    payload: { proposal_id: payload.value.proposal_id },
  });
}
</script>

<template>
  <article
    class="mutation-card"
    :class="[`sev-${payload.severity}`, `st-${payload.status}`]"
    data-testid="assistant-mutation-proposal-card"
  >
    <header class="mutation-card-head">
      <div class="mutation-card-title-row">
        <span class="mutation-card-icon"><Icon name="edit" :size="15" /></span>
        <h3>{{ payload.title }}</h3>
      </div>
      <Space :size="6">
        <Tag :color="severityMeta.color" :bordered="false">{{ severityMeta.label }}</Tag>
        <Tag :color="statusTag.color" :bordered="false">{{ statusTag.label }}</Tag>
      </Space>
    </header>

    <p class="mutation-card-summary">{{ payload.summary }}</p>
    <p v-if="payload.source_note" class="mutation-card-source">
      <span>变更依据：</span>{{ payload.source_note }}
    </p>

    <div v-if="payload.diffs.length" class="mutation-diff-wrap">
      <table class="mutation-diff-table">
        <thead>
          <tr>
            <th v-if="hasTargetCol">对象</th>
            <th>字段</th>
            <th>变更前</th>
            <th class="arrow-col" aria-hidden="true" />
            <th>变更后</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(diff, idx) in payload.diffs" :key="idx">
            <td v-if="hasTargetCol" class="target-col">{{ diff.target || '—' }}</td>
            <td class="field-col">{{ diff.field }}</td>
            <td class="before-col">{{ diff.before }}</td>
            <td class="arrow-col" aria-hidden="true">→</td>
            <td class="after-col">{{ diff.after }}</td>
          </tr>
        </tbody>
      </table>
    </div>

    <template v-if="isPending">
      <Alert
        :type="payload.severity === 'high' ? 'warning' : 'info'"
        show-icon
        class="mutation-notice"
        :message="payload.severity === 'high'
          ? '高敏感变更提醒：目前尚未写入档案库；点击确认后将生成不可变新版本，并向全员推送变更通知。'
          : '目前尚未写入档案库；核对无误后点击确认执行，历史版本将完整保留并同步团队通知。'"
      />
      <footer class="mutation-card-actions">
        <Button :disabled="disabled" @click="cancel">取消</Button>
        <Button
          type="primary"
          :danger="payload.severity === 'high'"
          :disabled="disabled"
          data-testid="mutation-confirm-btn"
          @click="confirm"
        >
          <template #icon><Icon name="check" :size="14" /></template>
          {{ payload.severity === 'high' ? '确认修改并通知全员' : '确认执行' }}
        </Button>
      </footer>
    </template>

    <Alert
      v-else-if="payload.status === 'applied'"
      type="success"
      show-icon
      class="mutation-notice"
      :message="payload.receipt || '已按确认卡更新公司公共档案，并同步发送团队通知。'"
    />
    <p v-else class="mutation-cancelled-note">
      {{ payload.receipt || '已取消本次变更，公司档案未改动。' }}
    </p>
  </article>
</template>

<style scoped>
.mutation-card {
  margin-top: 10px;
  padding: 14px 16px;
  border-radius: 11px;
  border: 1px solid var(--border-hairline, #e4dbd0);
  background: #fffdf9;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.mutation-card.sev-high.st-pending {
  border-color: #e4b5aa;
  background: #fffaf8;
}

.mutation-card.sev-warning.st-pending {
  border-color: #e8cfa6;
}

.mutation-card.st-cancelled {
  opacity: 0.78;
}

.mutation-card-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.mutation-card-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
}

.mutation-card-title-row h3 {
  margin: 0;
  font-size: 14.5px;
  font-weight: 600;
  color: var(--ink-primary, #1f1b16);
}

.mutation-card-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border-radius: 7px;
  background: #f5ede5;
  color: #c2532d;
  flex-shrink: 0;
}

.mutation-card-summary {
  margin: 0;
  font-size: 13px;
  color: var(--ink-secondary, #544b42);
  line-height: 1.5;
}

.mutation-card-source {
  margin: -4px 0 0;
  font-size: 12px;
  color: var(--ink-muted, #7a7066);
}

.mutation-card-source span {
  font-weight: 500;
}

.mutation-diff-wrap {
  overflow-x: auto;
  border: 1px solid #ebe3d8;
  border-radius: 8px;
  background: #fcfaf6;
}

.mutation-diff-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
}

.mutation-diff-table th,
.mutation-diff-table td {
  padding: 7px 10px;
  text-align: left;
  border-bottom: 1px solid #efe8de;
  vertical-align: top;
}

.mutation-diff-table tr:last-child td {
  border-bottom: 0;
}

.mutation-diff-table th {
  font-weight: 500;
  color: #7c7166;
  background: #f5f1ea;
  font-size: 12px;
}

.target-col {
  font-weight: 500;
  color: #362f29;
  white-space: nowrap;
}

.field-col {
  color: #5a5148;
  white-space: nowrap;
}

.before-col {
  color: #84796e;
  word-break: break-word;
}

.arrow-col {
  width: 24px;
  text-align: center !important;
  color: #a89d91;
  padding-inline: 2px !important;
}

.after-col {
  color: #9e3d1d;
  font-weight: 600;
  word-break: break-word;
}

.mutation-notice {
  font-size: 12.5px;
}

.mutation-card-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

.mutation-cancelled-note {
  margin: 0;
  font-size: 12.5px;
  color: var(--ink-muted, #7a7066);
}
</style>
