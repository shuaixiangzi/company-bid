<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { Alert, Button, Spin, Tag } from 'ant-design-vue';
import antdZhCN from 'ant-design-vue/es/locale/zh_CN';
import { XProvider } from 'ant-design-x-vue';
import type { ArchiveSearchMatch } from '@/api/types';
import CompanyMaterialDetailModal from '@/components/CompanyMaterialDetailModal.vue';
import CompanyMaterialPreviewModal from '@/components/CompanyMaterialPreviewModal.vue';
import ChatComposer from '@/components/assistant/ChatComposer.vue';
import ChatMessageItem from '@/components/assistant/ChatMessageItem.vue';
import ThreadSidebar from '@/components/assistant/ThreadSidebar.vue';
import WelcomeStarter, { type StarterAction } from '@/components/assistant/WelcomeStarter.vue';
import Icon from '@/components/Icon.vue';
import { useArchiveConversation } from '@/composables/useArchiveConversation';
import type { MaterialPreviewTarget } from '@/utils/materialPreview';
import '@/styles/assistant.css';

const w1Theme = {
  token: {
    colorPrimary: '#c2532d',
    colorPrimaryHover: '#a64120',
    colorPrimaryActive: '#9e3e1d',
    colorPrimaryBg: '#fcf0eb',
    colorPrimaryBgHover: '#f9e3d8',
    colorPrimaryBorder: '#f1c9ba',
    colorBgContainer: '#fffdf9',
    colorBgElevated: '#fffdf9',
    colorBgLayout: '#f5f1ea',
    colorFillAlter: '#faf6f0',
    colorFillTertiary: '#f2ece1',
    colorBorder: '#e5ddd0',
    colorBorderSecondary: '#ebe3d7',
    colorText: '#241b14',
    colorTextSecondary: '#52453a',
    colorTextTertiary: '#847566',
    colorTextQuaternary: '#b0a293',
    colorSuccess: '#226644',
    colorWarning: '#a35508',
    colorError: '#b42318',
    colorInfo: '#1f5f5b',
    borderRadius: 10,
    borderRadiusLG: 14,
    borderRadiusSM: 7,
    fontFamily:
      "'HarmonyOS Sans SC', 'PingFang SC', 'Microsoft YaHei UI', 'Hiragino Sans GB', 'Noto Sans SC', system-ui, -apple-system, sans-serif",
    fontSize: 14,
  },
};

const chat = useArchiveConversation();
const {
  threadId,
  threads,
  detail,
  busy,
  actionBusy,
  loading,
  running,
  waiting,
  selected,
  error,
  disconnected,
  content,
  files,
  scrollSignal,
} = chat;

const stream = ref<HTMLElement | null>(null);
const composer = ref<InstanceType<typeof ChatComposer> | null>(null);
const title = ref('');
const titleInput = ref<HTMLInputElement | null>(null);
const pendingRename = ref('');
const drawer = ref(false);
const dragDepth = ref(0);
const group = ref<ArchiveSearchMatch | null>(null);
const materialId = ref<string | null>(null);
const preview = ref<MaterialPreviewTarget | null>(null);

// Sticky-bottom scroll controller: never steals scroll when user reads above or interacts with cards.
const isNearBottom = ref(true);
const hasUnreadBelow = ref(false);

const messages = computed(() => detail.value?.messages ?? []);

const QUIET_SYNC_RECEIPTS = new Set([
  '已保存列映射与导出设置。',
  '已更新工作篮。',
  '已清空工作篮。',
  '已调整工作篮顺序。',
  '草案改动已保存。',
  '已暂缓识别。',
]);

function isQuietSyncReceipt(message: (typeof messages.value)[number]): boolean {
  return (
    message.role === 'assistant' &&
    message.turn_status === 'completed' &&
    !message.cards.length &&
    !message.tool_steps.length &&
    QUIET_SYNC_RECEIPTS.has(message.content.trim())
  );
}

const renderedMessages = computed(() => {
  const result: Array<{ message: (typeof messages.value)[number]; quiet: boolean; repeat: number }> = [];
  for (const message of messages.value) {
    const quiet = isQuietSyncReceipt(message);
    const prev = result[result.length - 1];
    if (quiet && prev && prev.quiet && prev.message.content.trim() === message.content.trim()) {
      prev.repeat += 1;
    } else {
      result.push({ message, quiet, repeat: 1 });
    }
  }
  return result;
});

const pendingOcr = computed(() =>
  messages.value.some((message) =>
    message.cards.some(
      (card) =>
        card.kind === 'ocr_quote' &&
        !card.resolved &&
        card.payload.requires_ocr_confirmation &&
        card.payload.session_id === detail.value?.state.active_intake_session_id,
    ),
  ),
);

const status = computed(() =>
  waiting.value
    ? '等待你的确认'
    : running.value
      ? '正在处理'
      : pendingOcr.value
        ? '待确认 OCR'
        : detail.value?.thread.status === 'error'
          ? '本轮出错'
          : '就绪',
);

function onStreamScroll() {
  const node = stream.value;
  if (!node) return;
  const distance = node.scrollHeight - node.scrollTop - node.clientHeight;
  const near = distance < 72;
  isNearBottom.value = near;
  if (near) hasUnreadBelow.value = false;
}

function scrollToBottom(smooth = true) {
  const node = stream.value;
  if (!node) return;
  isNearBottom.value = true;
  hasUnreadBelow.value = false;
  node.scrollTo({ top: node.scrollHeight, behavior: smooth ? 'smooth' : 'auto' });
}

watch(
  () => detail.value?.thread.title,
  (value) => {
    title.value = value || '';
  },
);

watch(threadId, () => {
  dragDepth.value = 0;
  drawer.value = false;
  isNearBottom.value = true;
  hasUnreadBelow.value = false;
  closeMaterial();
  preview.value = null;
});

watch(
  () => detail.value?.thread.thread_id,
  () => {
    if (pendingRename.value === threadId.value && detail.value) void focusTitle();
  },
);

// React ONLY to explicit scroll intents from useArchiveConversation (never on silent card edits!).
watch(
  () => scrollSignal.value.seq,
  async () => {
    const kind = scrollSignal.value.kind;
    if (kind === 'none') return;
    await nextTick();
    const node = stream.value;
    if (!node) return;
    if (kind === 'load') {
      scrollToBottom(false);
    } else if (kind === 'send') {
      scrollToBottom(true);
    } else if (kind === 'stream') {
      if (isNearBottom.value) {
        node.scrollTop = node.scrollHeight;
      } else {
        hasUnreadBelow.value = true;
      }
    }
  },
);

// Gently bring a newly arrived ask_user_question card into view once.
watch(waiting, async (isWaiting, wasWaiting) => {
  if (!isWaiting || wasWaiting) return;
  await nextTick();
  stream.value?.querySelector('[data-question-active="true"]')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
});

function closeMaterial() {
  group.value = null;
  materialId.value = null;
}

function selectGroup(value: ArchiveSearchMatch) {
  materialId.value = null;
  group.value = value;
}

function openMaterialFromPreview(id: string) {
  preview.value = null;
  materialId.value = id;
}

async function focusTitle() {
  await nextTick();
  titleInput.value?.focus();
  titleInput.value?.select();
  pendingRename.value = '';
}

async function beginRename(id: string) {
  pendingRename.value = id;
  if (detail.value?.thread.thread_id === id) await focusTitle();
  else await chat.select(id);
}

function saveTitle() {
  if (!title.value.trim()) {
    title.value = detail.value?.thread.title || '';
    return;
  }
  if (threadId.value) void chat.rename(threadId.value, title.value);
}

function startScenario(action: StarterAction) {
  if (action.mode === 'send' && action.text) {
    content.value = action.text;
    void chat.send();
    return;
  }
  if (action.mode === 'focus') {
    void composer.value?.focusWithHint(action.placeholder);
    return;
  }
  void composer.value?.chooseFiles({
    accept: action.accept,
    afterPickPrompt: action.text,
    selectToken: action.selectToken,
  });
}

function chooseReference() {
  void composer.value?.chooseFiles({ accept: '.docx' });
}

function enter(event: DragEvent) {
  if (!event.dataTransfer?.types.includes('Files')) return;
  event.preventDefault();
  dragDepth.value++;
}

function leave() {
  dragDepth.value = Math.max(0, dragDepth.value - 1);
}

function drop(event: DragEvent) {
  dragDepth.value = 0;
  chat.addFiles(Array.from(event.dataTransfer?.files ?? []));
}
</script>

<template>
  <XProvider :theme="w1Theme" :locale="antdZhCN">
    <section class="assistant-workspace" aria-label="档案智能助手对话工作区">
      <ThreadSidebar
        :threads="threads"
        :active-id="threadId"
        :drawer="drawer"
        :disabled="busy"
        :pending-ocr="pendingOcr"
        @create="chat.create"
        @select="chat.select"
        @rename="beginRename"
        @remove="chat.remove"
        @close="drawer = false"
      />
      <button v-if="drawer" type="button" class="assistant-drawer-backdrop" aria-label="关闭历史对话" @click="drawer = false" />

      <div class="assistant-chat-stage" @dragenter="enter" @dragleave="leave" @dragover.prevent @drop.prevent="drop">
        <div v-if="dragDepth > 0" class="assistant-drop-overlay">
          <Icon name="upload" :size="34" />
          <strong>松开即可添加到本条消息</strong>
          <span>支持 PDF、图片、ZIP 或参考 .docx</span>
        </div>

        <header class="assistant-topbar">
          <div class="assistant-topbar-left">
            <Button
              size="small"
              class="assistant-history-toggle"
              :aria-expanded="drawer"
              aria-controls="assistant-history"
              @click="drawer = !drawer"
            >
              历史对话
            </Button>
            <input
              v-if="detail"
              ref="titleInput"
              v-model="title"
              class="assistant-title-input"
              maxlength="120"
              aria-label="对话标题"
              @blur="saveTitle"
              @keydown.enter.prevent="($event.target as HTMLInputElement).blur()"
            />
            <strong v-else class="assistant-topbar-label">档案智能助手</strong>
          </div>
          <div class="assistant-row assistant-topbar-status">
            <Tag v-if="selected.length" color="volcano" :bordered="false" data-testid="assistant-basket">
              已选资料 {{ selected.length }} 套
            </Tag>
            <Tag
              :color="waiting || pendingOcr ? 'warning' : running ? 'processing' : detail?.thread.status === 'error' ? 'error' : 'default'"
              :bordered="false"
              role="status"
            >
              {{ status }}
            </Tag>
            <Button
              v-if="running || waiting"
              danger
              size="small"
              class="assistant-stop-top"
              :disabled="busy"
              aria-label="从对话顶栏停止生成"
              @click="chat.stop"
            >
              <template #icon><Icon name="stop" :size="13" /></template>
              停止生成
            </Button>
          </div>
        </header>

        <div
          ref="stream"
          class="chat-stream"
          data-testid="assistant-chat-stream"
          aria-label="对话消息"
          @scroll.passive="onStreamScroll"
        >
          <div class="assistant-chat-column">
            <Alert v-if="error" type="error" show-icon role="alert" :message="error" />
            <Alert v-else-if="disconnected" type="warning" show-icon role="status" message="正在恢复实时连接…" />
            <div v-if="loading" class="assistant-working" role="status"><Spin size="small" /> 正在加载对话…</div>
            <WelcomeStarter v-else-if="!messages.length && (!threadId || detail)" @start="startScenario" />
            <template v-if="detail">
              <ChatMessageItem
                v-for="entry in renderedMessages"
                :key="entry.message.message_id"
                :message="entry.message"
                :quiet-receipt="entry.quiet"
                :repeat-count="entry.repeat"
                :state="detail.state"
                :disabled="busy || actionBusy || running || waiting"
                :answer-disabled="busy || !waiting"
                @action="chat.action"
                @answer="chat.answer"
                @group="selectGroup"
                @preview="preview = $event"
                @attach="chooseReference"
              />
            </template>
          </div>
        </div>

        <button
          v-if="!isNearBottom && messages.length > 0"
          type="button"
          class="assistant-scroll-bottom-btn"
          :class="{ unread: hasUnreadBelow }"
          aria-label="回到最新消息"
          @click="scrollToBottom(true)"
        >
          <span>{{ hasUnreadBelow ? '↓ 有新回复' : '↓ 回到最新消息' }}</span>
        </button>

        <ChatComposer
          ref="composer"
          v-model:content="content"
          :files="files"
          :running="running"
          :waiting="waiting"
          :disabled="busy || loading || (!!threadId && !detail)"
          @picked="chat.addFiles"
          @remove="files.splice($event, 1)"
          @send="chat.send"
          @stop="chat.stop"
        />
      </div>

      <CompanyMaterialDetailModal
        v-if="group || materialId"
        :group="group"
        :material-id="materialId"
        :active="!preview"
        @close="closeMaterial"
        @select="materialId = $event"
        @preview="preview = $event"
      />
      <CompanyMaterialPreviewModal
        v-if="preview"
        :target="preview"
        @close="preview = null"
        @detail="openMaterialFromPreview"
      />
    </section>
  </XProvider>
</template>
