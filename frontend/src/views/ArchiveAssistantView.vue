<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { Alert, Button, Drawer, Empty, Input, Space, Spin, Switch, Tag, Tooltip } from 'ant-design-vue';
import antdZhCN from 'ant-design-vue/es/locale/zh_CN';
import { XProvider } from 'ant-design-x-vue';
import type { AssistantAction } from '@/api/assistantTypes';
import { api } from '@/api/client';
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
import { w1Theme } from '@/styles/w1Theme';
import '@/styles/assistant.css';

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
const basketOpen = ref(false);
const basketTitle = ref('');
const groupCatalogCache = ref<Record<string, { title: string; category: string; count: number }>>({});
const catalogLoaded = ref(false);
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
        ? '待生成草案'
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

const CATEGORY_LABELS: Record<string, string> = {
  business_license: '营业执照',
  qualification_certificate: '资质证书',
  personnel_social_security: '人员与社保',
  performance_contract: '业绩合同',
  financial_audit: '财务审计',
  technical_reference: '技术参考',
  other: '其他资料',
};

const basketMetaByKey = computed(() => {
  const map: Record<string, { title: string; category: string; count?: number }> = { ...groupCatalogCache.value };
  for (const msg of messages.value) {
    for (const card of msg.cards) {
      if (card.kind === 'search_results') {
        for (const item of card.payload.items) {
          map[item.group_key] = {
            title: item.title,
            category: item.category,
            count: item.materials?.length,
          };
        }
      }
    }
  }
  return map;
});

const basketItems = computed(() =>
  selected.value.map((key, index) => {
    const info = basketMetaByKey.value[key];
    return {
      group_key: key,
      index,
      title: info?.title || key,
      categoryLabel: info?.category ? (CATEGORY_LABELS[info.category] || info.category) : '',
      count: info?.count,
    };
  }),
);

async function ensureCatalogTitles() {
  if (catalogLoaded.value) return;
  const missing = selected.value.some((k) => !basketMetaByKey.value[k]);
  if (!missing) return;
  try {
    const rows = await api.listMaterials();
    const next: Record<string, { title: string; category: string; count: number }> = {};
    for (const row of rows) {
      if (!row.group_key) continue;
      const prev = next[row.group_key];
      if (prev) {
        prev.count += 1;
      } else {
        next[row.group_key] = {
          title: row.group_title || row.name || row.group_key,
          category: row.category,
          count: 1,
        };
      }
    }
    groupCatalogCache.value = next;
    catalogLoaded.value = true;
  } catch {
    // Non-fatal: fallback to raw group_key labels.
  }
}

function openBasket() {
  basketOpen.value = true;
  void ensureCatalogTitles();
}

async function handleAssistantAction(req: AssistantAction) {
  await chat.action(req);
  if (req.action === 'confirm_mutation') {
    window.dispatchEvent(new Event('company-bid:notifications-refresh'));
  }
}

async function moveBasketItem(index: number, delta: -1 | 1) {
  const nextIndex = index + delta;
  if (nextIndex < 0 || nextIndex >= selected.value.length) return;
  const next = [...selected.value];
  const [moved] = next.splice(index, 1);
  next.splice(nextIndex, 0, moved);
  await handleAssistantAction({ action: 'reorder_selection', payload: { group_keys: next } });
}

async function removeBasketItem(groupKey: string) {
  await handleAssistantAction({ action: 'toggle_selection', payload: { group_key: groupKey } });
}

async function clearBasket() {
  await handleAssistantAction({ action: 'clear_selection', payload: {} });
}

async function exportBasketWord() {
  const trimmed = basketTitle.value.trim();
  await handleAssistantAction({
    action: 'export_word',
    payload: { mode: 'default', ...(trimmed ? { title: trimmed } : {}) },
  });
  basketOpen.value = false;
}

async function exportBasketZip() {
  const trimmed = basketTitle.value.trim();
  await handleAssistantAction({
    action: 'export_zip',
    payload: trimmed ? { title: trimmed } : {},
  });
  basketOpen.value = false;
}

watch(threadId, () => {
  dragDepth.value = 0;
  drawer.value = false;
  basketOpen.value = false;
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
            <Tooltip
              v-if="detail"
              title="默认关闭（仍自动支持内网零单价外发的分项门槛核验）。开启后允许本次对话按需解密读取原始分项单价，并记入审计日志。"
            >
              <span
                style="display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--ink-secondary); padding: 2px 8px; border-radius: 999px; background: var(--bg-subtle); border: 1px solid var(--border-hairline);"
                data-testid="assistant-pricing-access-toggle"
              >
                <span>解密查分项价</span>
                <Switch
                  size="small"
                  :checked="Boolean(detail.state.allow_protected_pricing_detail)"
                  :disabled="busy"
                  @change="(checked) => chat.setPricingAccess(Boolean(checked))"
                />
              </span>
            </Tooltip>
            <button
              v-if="selected.length"
              type="button"
              class="assistant-basket-trigger"
              data-testid="assistant-basket"
              title="查看并管理导出工作篮"
              @click="openBasket"
            >
              <Tag color="volcano" :bordered="false" style="margin: 0; cursor: pointer;">
                已选资料 {{ selected.length }} 套 ▾
              </Tag>
            </button>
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
            <Alert v-if="disconnected" type="warning" show-icon role="status" message="正在恢复实时连接…" />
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
                @action="handleAssistantAction"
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

        <div v-if="error" class="assistant-inline-error">
          <Alert type="error" show-icon closable role="alert" :message="error" @close="error = ''" />
        </div>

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

      <Drawer
        v-model:open="basketOpen"
        title="导出工作篮"
        :width="430"
        placement="right"
        data-testid="assistant-basket-drawer"
      >
        <template #extra>
          <Button
            v-if="selected.length"
            type="link"
            size="small"
            danger
            :disabled="busy || actionBusy || running || waiting"
            @click="clearBasket"
          >
            清空
          </Button>
        </template>

        <div v-if="!basketItems.length" style="padding: 36px 0;">
          <Empty description="当前工作篮为空，可在检索结果卡片中勾选套包，或让助手帮你加入工作篮。" />
        </div>
        <div v-else class="basket-drawer-body">
          <div class="basket-title-box">
            <label class="basket-title-label" for="basket-export-title">导出文件标题（选填）</label>
            <Input
              id="basket-export-title"
              v-model:value="basketTitle"
              placeholder="默认：公司档案摘录 / 公司档案原件打包"
              :maxlength="120"
              allow-clear
            />
          </div>

          <p class="basket-hint">共 {{ basketItems.length }} 套，按以下顺序导出 Word 摘录或原件 ZIP（含缺件说明清单）。</p>

          <ul class="basket-list">
            <li v-for="item in basketItems" :key="item.group_key" class="basket-row">
              <span class="basket-seq">{{ String(item.index + 1).padStart(2, '0') }}</span>
              <div class="basket-row-main">
                <div class="basket-row-title" :title="item.title">{{ item.title }}</div>
                <Space :size="4" wrap class="basket-row-meta">
                  <Tag v-if="item.categoryLabel" :bordered="false" style="margin: 0; font-size: 11px;">
                    {{ item.categoryLabel }}
                  </Tag>
                  <span v-if="item.count">{{ item.count }} 件原件</span>
                </Space>
              </div>
              <div class="basket-row-ops">
                <Button
                  type="text"
                  size="small"
                  title="上移"
                  aria-label="上移"
                  :disabled="item.index === 0 || busy || actionBusy || running || waiting"
                  @click="moveBasketItem(item.index, -1)"
                >
                  <template #icon><Icon name="arrow-up" :size="13" /></template>
                </Button>
                <Button
                  type="text"
                  size="small"
                  title="下移"
                  aria-label="下移"
                  :disabled="item.index === basketItems.length - 1 || busy || actionBusy || running || waiting"
                  @click="moveBasketItem(item.index, 1)"
                >
                  <template #icon><Icon name="arrow-down" :size="13" /></template>
                </Button>
                <Button
                  type="text"
                  size="small"
                  danger
                  title="移出工作篮"
                  aria-label="移出工作篮"
                  :disabled="busy || actionBusy || running || waiting"
                  @click="removeBasketItem(item.group_key)"
                >
                  <template #icon><Icon name="x" :size="13" /></template>
                </Button>
              </div>
            </li>
          </ul>
        </div>

        <template v-if="basketItems.length" #footer>
          <div class="basket-drawer-footer">
            <Button
              :disabled="busy || actionBusy || running || waiting"
              :loading="actionBusy"
              @click="exportBasketWord"
            >
              <template #icon><Icon name="file" :size="14" /></template>
              导出 Word 摘录
            </Button>
            <Button
              type="primary"
              :disabled="busy || actionBusy || running || waiting"
              :loading="actionBusy"
              data-testid="basket-export-zip-btn"
              @click="exportBasketZip"
            >
              <template #icon><Icon name="package" :size="14" /></template>
              打包原件 ZIP
            </Button>
          </div>
        </template>
      </Drawer>
    </section>
  </XProvider>
</template>

<style scoped>
.assistant-basket-trigger {
  border: 0;
  padding: 0;
  background: transparent;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  border-radius: 6px;
}
.assistant-basket-trigger:hover {
  opacity: 0.88;
}
.assistant-inline-error {
  padding: 6px 20px 0;
  max-width: 880px;
  width: 100%;
  margin: 0 auto;
}
.basket-drawer-body {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.basket-title-box {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.basket-title-label {
  font-size: 12.5px;
  font-weight: 500;
  color: var(--ink-secondary, #544b42);
}
.basket-hint {
  margin: 0;
  font-size: 12px;
  color: var(--ink-muted, #7a7066);
}
.basket-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.basket-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 11px;
  border-radius: 9px;
  border: 1px solid var(--border-hairline, #e6ded3);
  background: #fffdf9;
}
.basket-seq {
  font-size: 11.5px;
  font-weight: 600;
  color: #9e3d1d;
  background: #f9ede7;
  padding: 2px 6px;
  border-radius: 5px;
  flex-shrink: 0;
}
.basket-row-main {
  flex: 1;
  min-width: 0;
}
.basket-row-title {
  font-size: 13px;
  font-weight: 500;
  color: var(--ink-primary, #1f1b16);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.basket-row-meta {
  margin-top: 4px;
  font-size: 11.5px;
  color: var(--ink-muted, #7a7066);
}
.basket-row-ops {
  display: flex;
  align-items: center;
  flex-shrink: 0;
}
.basket-drawer-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
</style>
