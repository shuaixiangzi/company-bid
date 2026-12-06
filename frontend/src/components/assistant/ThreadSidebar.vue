<script setup lang="ts">
import { computed, h, ref } from 'vue';
import { Button, Empty } from 'ant-design-vue';
import { Conversations, type Conversation } from 'ant-design-x-vue';
import type { AssistantThread } from '@/api/assistantTypes';
import { formatTime } from '@/utils/format';
import Icon from '@/components/Icon.vue';

const props = defineProps<{
  threads: AssistantThread[];
  activeId: string;
  drawer: boolean;
  disabled: boolean;
  pendingOcr: boolean;
}>();

const emit = defineEmits<{
  create: [];
  select: [id: string];
  rename: [id: string];
  remove: [id: string];
  close: [];
}>();

const pendingDelete = ref('');
const labels = { idle: '就绪', running: '运行中', waiting_question: '待确认', error: '出错' };

function timeGroup(iso: string): string {
  const ts = Date.parse(iso);
  if (Number.isNaN(ts)) return '近期对话';
  const now = new Date();
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  if (ts >= startOfToday) return '今天';
  if (ts >= startOfToday - 6 * 86400_000) return '近 7 天';
  return '更早';
}

const conversationItems = computed<Conversation[]>(() =>
  props.threads.map((thread) => {
    const active = props.activeId === thread.thread_id;
    const isPendingOcr =
      thread.status !== 'running' &&
      thread.status !== 'waiting_question' &&
      (thread.pending_ocr || (props.pendingOcr && active));
    const confirming = pendingDelete.value === thread.thread_id;

    return {
      key: thread.thread_id,
      group: timeGroup(thread.updated_at),
      className: `assistant-thread-row${active ? ' selected' : ''}`,
      label: h('div', { class: 'assistant-conv-cell' }, [
        h(
          'button',
          {
            type: 'button',
            class: 'assistant-thread-item',
            'data-testid': 'assistant-thread-item',
            'aria-current': active ? 'page' : undefined,
            onClick: (event: MouseEvent) => {
              event.stopPropagation();
              emit('select', thread.thread_id);
            },
          },
          [
            h('strong', { title: thread.title }, thread.title),
            h('span', { class: 'assistant-thread-meta' }, [
              h('span', formatTime(thread.updated_at)),
              isPendingOcr
                ? h('span', { class: 'thread-state-waiting_question' }, '待确认 OCR')
                : h('span', { class: `thread-state-${thread.status}` }, labels[thread.status]),
            ]),
          ],
        ),
        confirming
          ? h(
              'div',
              {
                class: 'assistant-thread-confirm',
                onClick: (event: MouseEvent) => event.stopPropagation(),
              },
              [
                h('p', '删除这条对话及其私有文件？'),
                h('div', { class: 'assistant-row' }, [
                  h(
                    Button,
                    {
                      size: 'small',
                      type: 'text',
                      onClick: () => {
                        pendingDelete.value = '';
                      },
                    },
                    { default: () => '取消' },
                  ),
                  h(
                    Button,
                    {
                      size: 'small',
                      danger: true,
                      disabled: props.disabled,
                      onClick: () => {
                        emit('remove', thread.thread_id);
                        pendingDelete.value = '';
                      },
                    },
                    { default: () => '确认删除' },
                  ),
                ]),
              ],
            )
          : h(
              'div',
              {
                class: 'assistant-thread-tools',
                onClick: (event: MouseEvent) => event.stopPropagation(),
              },
              [
                h(
                  Button,
                  {
                    type: 'text',
                    size: 'small',
                    title: '重命名对话',
                    'aria-label': '重命名对话',
                    onClick: () => emit('rename', thread.thread_id),
                  },
                  { icon: () => h(Icon, { name: 'edit', size: 13 }) },
                ),
                h(
                  Button,
                  {
                    type: 'text',
                    size: 'small',
                    danger: true,
                    title: '删除对话',
                    'aria-label': '删除对话',
                    onClick: () => {
                      pendingDelete.value = thread.thread_id;
                    },
                  },
                  { icon: () => h(Icon, { name: 'trash', size: 13 }) },
                ),
              ],
            ),
      ]),
    };
  }),
);

function handleActiveChange(key: string) {
  if (key && key !== props.activeId) emit('select', key);
}
</script>

<template>
  <aside id="assistant-history" class="assistant-thread-sidebar" :class="{ 'drawer-open': drawer }" aria-label="历史对话">
    <div class="assistant-sidebar-head">
      <Button
        type="primary"
        block
        data-testid="assistant-new-thread-btn"
        :disabled="disabled"
        @click="emit('create')"
      >
        <template #icon><Icon name="plus" :size="15" /></template>
        新建对话
      </Button>
      <div class="assistant-sidebar-links">
        <RouterLink to="/company" class="assist-back">← 返回公司档案中心</RouterLink>
        <Button
          type="text"
          size="small"
          class="assistant-drawer-close"
          aria-label="关闭历史对话"
          @click="emit('close')"
        >
          <template #icon><Icon name="x" :size="15" /></template>
        </Button>
      </div>
    </div>

    <div class="thread-list">
      <Empty
        v-if="!threads.length"
        :image="Empty.PRESENTED_IMAGE_SIMPLE"
        description="暂无历史对话"
        class="assistant-history-empty"
      />
      <Conversations
        v-else
        :items="conversationItems"
        :active-key="activeId"
        :on-active-change="handleActiveChange"
        groupable
        class="assistant-ax-conversations"
        :styles="{
          root: { padding: 0, width: '100%' },
          item: { padding: 0, height: 'auto', minHeight: 'unset', marginBottom: '4px', borderRadius: '10px' },
        }"
      />
    </div>

    <footer class="assistant-sidebar-foot">
      <Icon name="shield" :size="14" /> 历史对话仅本人可见
    </footer>
  </aside>
</template>
