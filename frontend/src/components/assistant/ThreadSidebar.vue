<script setup lang="ts">
import { ref } from 'vue';
import type { AssistantThread } from '@/api/assistantTypes';
import { formatTime } from '@/utils/format';
import Icon from '@/components/Icon.vue';

defineProps<{ threads: AssistantThread[]; activeId: string; drawer: boolean; disabled: boolean; pendingOcr: boolean }>();
const emit = defineEmits<{ create: []; select: [id: string]; rename: [id: string]; remove: [id: string]; close: [] }>();
const pendingDelete = ref('');
const labels = { idle: '就绪', running: '运行中', waiting_question: '待确认', error: '出错' };
</script>

<template>
  <aside id="assistant-history" class="assistant-thread-sidebar" :class="{ 'drawer-open': drawer }" aria-label="历史对话">
    <div class="assistant-sidebar-head">
      <button type="button" class="btn btn-primary" data-testid="assistant-new-thread-btn" :disabled="disabled" @click="emit('create')"><Icon name="plus" :size="15" /> 新建对话</button>
      <div class="assistant-sidebar-links"><RouterLink to="/company" class="assist-back">← 返回公司档案中心</RouterLink>
        <button type="button" class="btn btn-ghost btn-sm assistant-drawer-close" aria-label="关闭历史对话" @click="emit('close')"><Icon name="x" :size="15" /></button>
      </div>
    </div>
    <h2 class="assistant-thread-heading">近期对话</h2>
    <div class="thread-list">
      <p v-if="!threads.length" class="field-hint assistant-history-empty">暂无历史对话</p>
      <div v-for="thread in threads" :key="thread.thread_id" class="assistant-thread-row" :class="{ selected: activeId === thread.thread_id }">
        <button type="button" class="assistant-thread-item" data-testid="assistant-thread-item" :aria-current="activeId === thread.thread_id ? 'page' : undefined" @click="emit('select', thread.thread_id)">
          <strong :title="thread.title">{{ thread.title }}</strong>
          <span class="assistant-thread-meta"><span>{{ formatTime(thread.updated_at) }}</span>
            <span v-if="thread.status !== 'running' && thread.status !== 'waiting_question' && (thread.pending_ocr || (pendingOcr && activeId === thread.thread_id))" class="thread-state-waiting_question">待确认 OCR</span>
            <span v-else :class="`thread-state-${thread.status}`">{{ labels[thread.status] }}</span>
          </span>
        </button>
        <div v-if="pendingDelete === thread.thread_id" class="assistant-thread-confirm">
          <p>删除这条对话及其私有文件？</p>
          <button type="button" class="btn btn-ghost btn-sm" @click="pendingDelete = ''">取消</button>
          <button type="button" class="btn btn-danger-outline btn-sm" :disabled="disabled" @click="emit('remove', thread.thread_id); pendingDelete = ''">确认删除</button>
        </div>
        <div v-else class="assistant-thread-tools">
          <button type="button" class="btn btn-ghost btn-sm" title="重命名对话" aria-label="重命名对话" @click="emit('rename', thread.thread_id)"><Icon name="edit" :size="13" /></button>
          <button type="button" class="btn btn-ghost btn-sm" title="删除对话" aria-label="删除对话" @click="pendingDelete = thread.thread_id"><Icon name="trash" :size="13" /></button>
        </div>
      </div>
    </div>
    <footer class="assistant-sidebar-foot"><Icon name="shield" :size="14" /> 历史对话仅本人可见</footer>
  </aside>
</template>
