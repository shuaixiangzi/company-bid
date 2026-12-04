<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import type { ArchiveSearchMatch } from '@/api/types';
import CompanyMaterialDetailModal from '@/components/CompanyMaterialDetailModal.vue';
import CompanyMaterialPreviewModal from '@/components/CompanyMaterialPreviewModal.vue';
import ChatComposer from '@/components/assistant/ChatComposer.vue';
import ChatMessageItem from '@/components/assistant/ChatMessageItem.vue';
import ThreadSidebar from '@/components/assistant/ThreadSidebar.vue';
import WelcomeStarter from '@/components/assistant/WelcomeStarter.vue';
import Icon from '@/components/Icon.vue';
import { useArchiveConversation } from '@/composables/useArchiveConversation';
import type { MaterialPreview } from '@/utils/materialPreview';
import '@/styles/assistant.css';

const chat = useArchiveConversation();
const { threadId, threads, detail, busy, loading, running, waiting, selected, error, disconnected, content, files } = chat;
const stream = ref<HTMLElement | null>(null);
const composer = ref<InstanceType<typeof ChatComposer> | null>(null);
const title = ref('');
const titleInput = ref<HTMLInputElement | null>(null);
const pendingRename = ref('');
const drawer = ref(false);
const dragDepth = ref(0);
const group = ref<ArchiveSearchMatch | null>(null);
const materialId = ref<string | null>(null);
const preview = ref<MaterialPreview | null>(null);
const messages = computed(() => detail.value?.messages ?? []);
const pendingOcr = computed(() => messages.value.some(message => message.cards.some(card => card.kind === 'ocr_quote' && !card.resolved &&
  card.payload.requires_ocr_confirmation && card.payload.session_id === detail.value?.state.active_intake_session_id)));
const status = computed(() => waiting.value ? '等待你的确认' : running.value ? '正在处理' : pendingOcr.value ? '待确认 OCR' : detail.value?.thread.status === 'error' ? '本轮出错' : '就绪');

watch(() => detail.value?.thread.title, value => { title.value = value || ''; });
watch(threadId, () => { dragDepth.value = 0; drawer.value = false; closeMaterial(); preview.value = null; });
watch(() => detail.value?.thread.thread_id, () => {
  if (pendingRename.value === threadId.value && detail.value) void focusTitle();
});
watch(() => {
  const latest = messages.value[messages.value.length - 1];
  return [messages.value.length, latest?.content, latest?.tool_steps.length, latest?.cards.length, waiting.value, loading.value] as const;
}, async ([count, , , , question, isLoading], previous) => {
  const node = stream.value;
  const nearEnd = !node || node.scrollHeight - node.scrollTop - node.clientHeight < 150;
  await nextTick();
  if (question && !previous?.[4]) {
    stream.value?.querySelector('[data-question-active="true"]')?.scrollIntoView({ block: 'nearest' });
  } else if (!isLoading && stream.value && (nearEnd || count !== previous?.[0])) {
    stream.value.scrollTop = stream.value.scrollHeight;
  }
});

function closeMaterial() { group.value = null; materialId.value = null; }
function selectGroup(value: ArchiveSearchMatch) { materialId.value = null; group.value = value; }
function openMaterialFromPreview(id: string) { preview.value = null; materialId.value = id; }
async function focusTitle() {
  await nextTick();
  titleInput.value?.focus();
  titleInput.value?.select();
  pendingRename.value = '';
}
async function beginRename(id: string) {
  pendingRename.value = id;
  if (detail.value?.thread.thread_id === id) await focusTitle(); else await chat.select(id);
}
function saveTitle() {
  if (!title.value.trim()) { title.value = detail.value?.thread.title || ''; return; }
  if (threadId.value) void chat.rename(threadId.value, title.value);
}
function startScenario(prompt: string, attach: boolean) {
  content.value = prompt;
  if (attach) composer.value?.chooseFiles(); else void chat.send();
}
function chooseReference() { composer.value?.chooseFiles(); }
function enter(event: DragEvent) {
  if (!event.dataTransfer?.types.includes('Files')) return;
  event.preventDefault();
  dragDepth.value++;
}
function leave() { dragDepth.value = Math.max(0, dragDepth.value - 1); }
function drop(event: DragEvent) {
  dragDepth.value = 0;
  chat.addFiles(Array.from(event.dataTransfer?.files ?? []));
}
</script>

<template>
  <section class="assistant-workspace" aria-label="档案智能助手对话工作区">
    <ThreadSidebar :threads="threads" :active-id="threadId" :drawer="drawer" :disabled="busy" :pending-ocr="pendingOcr" @create="chat.create" @select="chat.select" @rename="beginRename" @remove="chat.remove" @close="drawer = false" />
    <button v-if="drawer" type="button" class="assistant-drawer-backdrop" aria-label="关闭历史对话" @click="drawer = false" />
    <div class="assistant-chat-stage" @dragenter="enter" @dragleave="leave" @dragover.prevent @drop.prevent="drop">
      <div v-if="dragDepth > 0" class="assistant-drop-overlay"><Icon name="upload" :size="34" /><strong>松开即可添加到本条消息</strong><span>PDF、图片、ZIP 或参考 .docx</span></div>
      <header class="assistant-topbar">
        <div class="assistant-topbar-left">
          <button type="button" class="btn btn-secondary btn-sm assistant-history-toggle" :aria-expanded="drawer" aria-controls="assistant-history" @click="drawer = !drawer">历史对话</button>
          <input v-if="detail" ref="titleInput" v-model="title" class="assistant-title-input" maxlength="120" aria-label="对话标题" @blur="saveTitle" @keydown.enter.prevent="($event.target as HTMLInputElement).blur()" />
          <strong v-else class="assistant-topbar-label">档案智能助手</strong>
        </div>
        <div class="assistant-row assistant-topbar-status">
          <span v-if="selected.length" class="badge badge-brand" data-testid="assistant-basket">工作篮 {{ selected.length }} 套</span>
          <span class="badge" :class="waiting || pendingOcr ? 'badge-warning' : running ? 'badge-brand' : 'badge-muted'" role="status">{{ status }}</span>
          <button v-if="running || waiting" type="button" class="btn btn-secondary btn-sm assistant-stop assistant-stop-top"
            :disabled="busy" aria-label="从对话顶栏停止生成" @click="chat.stop"><Icon name="stop" :size="13" /> 停止生成</button>
        </div>
      </header>
      <div ref="stream" class="chat-stream" data-testid="assistant-chat-stream" aria-label="对话消息">
        <div class="assistant-chat-column">
          <div v-if="error" class="banner banner-danger" role="alert"><Icon name="alert" :size="16" /> {{ error }}</div>
          <div v-else-if="disconnected" class="banner banner-warning" role="status">正在恢复实时连接…</div>
          <div v-if="loading" class="assistant-working" role="status"><span class="spinner" /> 正在加载对话…</div>
          <WelcomeStarter v-else-if="!messages.length && (!threadId || detail)" @start="startScenario" />
          <template v-if="detail">
            <ChatMessageItem v-for="message in messages" :key="message.message_id" :message="message" :state="detail.state" :disabled="busy || running || waiting" :answer-disabled="busy || !waiting"
              @action="chat.action" @answer="chat.answer" @group="selectGroup" @preview="preview = $event" @attach="chooseReference" />
          </template>
        </div>
      </div>
      <ChatComposer ref="composer" v-model:content="content" :files="files" :running="running" :waiting="waiting"
        :disabled="busy || loading || (!!threadId && !detail)" @picked="chat.addFiles" @remove="files.splice($event, 1)" @send="chat.send" @stop="chat.stop" />
    </div>
    <CompanyMaterialDetailModal v-if="group || materialId" :group="group" :material-id="materialId" :active="!preview"
      @close="closeMaterial" @select="materialId = $event" @preview="preview = $event" />
    <CompanyMaterialPreviewModal v-if="preview" :target="preview" @close="preview = null" @detail="openMaterialFromPreview" />
  </section>
</template>
