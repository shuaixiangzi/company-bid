<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { Badge, Button, Empty, Popover, Segmented, Spin, Tag } from 'ant-design-vue';
import { api } from '@/api/client';
import type { TeamNotification } from '@/api/types';
import Icon from './Icon.vue';

const props = defineProps<{ collapsed?: boolean; variant?: 'rail' | 'topbar' }>();
const isTopbar = computed(() => props.variant === 'topbar');

const open = ref(false);
const loading = ref(false);
const busyRead = ref(false);
const filterMode = ref<'all' | 'unread'>('all');
const unreadCount = ref(0);
const items = ref<TeamNotification[]>([]);
const loadError = ref('');

let pollTimer: number | null = null;

const filterOptions = [
  { label: '全部动态', value: 'all' },
  { label: '仅未读', value: 'unread' },
];

const visibleItems = computed(() =>
  filterMode.value === 'unread' ? items.value.filter((item) => !item.is_read) : items.value,
);

function channelLabel(channel: TeamNotification['source_channel']): string {
  if (channel === 'assistant') return '助手确认';
  if (channel === 'system') return '系统';
  return '网页操作';
}

function severityTag(severity: TeamNotification['severity']): { color: string; label: string } {
  if (severity === 'high') return { color: 'error', label: '高敏感' };
  if (severity === 'warning') return { color: 'warning', label: '关键变更' };
  return { color: 'default', label: '变更' };
}

function formatRelativeTime(iso: string): string {
  const parsed = Date.parse(iso);
  if (Number.isNaN(parsed)) return iso;
  const diffSec = Math.max(0, Math.floor((Date.now() - parsed) / 1000));
  if (diffSec < 60) return '刚刚';
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)} 小时前`;
  const d = new Date(parsed);
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  const hh = String(d.getHours()).padStart(2, '0');
  const mi = String(d.getMinutes()).padStart(2, '0');
  return `${mm}-${dd} ${hh}:${mi}`;
}

async function fetchNotifications(silent = false) {
  if (!silent) loading.value = true;
  loadError.value = '';
  try {
    const res = await api.listNotifications({ limit: 30 });
    unreadCount.value = res.unread_count;
    items.value = res.items;
  } catch {
    if (!silent) loadError.value = '通知列表暂时无法加载，请稍后重试。';
  } finally {
    if (!silent) loading.value = false;
  }
}

function onOpenChange(next: boolean) {
  open.value = next;
  if (next) void fetchNotifications(items.value.length > 0);
}

async function markOneRead(item: TeamNotification) {
  if (item.is_read) return;
  try {
    const res = await api.markNotificationsRead({ notification_ids: [item.notification_id] });
    item.is_read = true;
    unreadCount.value = res.unread_count;
  } catch {
    // Ignore transient read-marker error; user can retry.
  }
}

async function markAllRead() {
  if (unreadCount.value === 0 || busyRead.value) return;
  busyRead.value = true;
  try {
    const res = await api.markNotificationsRead({ all: true });
    unreadCount.value = res.unread_count;
    items.value = items.value.map((item) => ({ ...item, is_read: true }));
  } finally {
    busyRead.value = false;
  }
}

function onExternalRefresh() {
  void fetchNotifications(true);
}

function onVisibilityChange() {
  if (document.visibilityState === 'visible') void fetchNotifications(true);
}

onMounted(() => {
  void fetchNotifications(true);
  pollTimer = window.setInterval(() => {
    if (document.visibilityState === 'visible') void fetchNotifications(true);
  }, 45_000);
  window.addEventListener('company-bid:notifications-refresh', onExternalRefresh);
  document.addEventListener('visibilitychange', onVisibilityChange);
});

onBeforeUnmount(() => {
  if (pollTimer !== null) window.clearInterval(pollTimer);
  window.removeEventListener('company-bid:notifications-refresh', onExternalRefresh);
  document.removeEventListener('visibilitychange', onVisibilityChange);
});
</script>

<template>
  <Popover
    :open="open"
    trigger="click"
    :placement="isTopbar ? 'bottomRight' : 'rightBottom'"
    overlay-class-name="team-notify-popover"
    @open-change="onOpenChange"
  >
    <template #content>
      <div class="notify-panel" data-testid="team-notifications-panel">
        <div class="notify-panel-head">
          <div class="notify-panel-title">
            <strong>团队变更通知</strong>
            <Tag v-if="unreadCount > 0" color="volcano" :bordered="false">{{ unreadCount }} 未读</Tag>
          </div>
          <Button
            type="link"
            size="small"
            :disabled="unreadCount === 0 || busyRead"
            :loading="busyRead"
            @click="markAllRead"
          >
            全部已读
          </Button>
        </div>

        <div class="notify-panel-bar">
          <Segmented v-model:value="filterMode" size="small" :options="filterOptions" />
          <Button type="text" size="small" :loading="loading" aria-label="刷新通知" @click="fetchNotifications(false)">
            <template #icon><Icon name="refresh" :size="13" /></template>
          </Button>
        </div>

        <div v-if="loadError" class="notify-empty-note">{{ loadError }}</div>
        <div v-else-if="loading && !items.length" class="notify-loading">
          <Spin size="small" /> <span>正在加载变更记录…</span>
        </div>
        <div v-else-if="!visibleItems.length" class="notify-empty">
          <Empty :image="Empty.PRESENTED_IMAGE_SIMPLE" :description="filterMode === 'unread' ? '暂无未读变更' : '暂无团队变更记录'" />
        </div>
        <ul v-else class="notify-list">
          <li
            v-for="item in visibleItems"
            :key="item.notification_id"
            class="notify-item"
            :class="{ unread: !item.is_read, [`sev-${item.severity}`]: true }"
            @click="markOneRead(item)"
          >
            <div class="notify-item-top">
              <span class="notify-dot" :class="`dot-${item.severity}`" aria-hidden="true" />
              <span class="notify-item-title">{{ item.title }}</span>
              <Tag :color="severityTag(item.severity).color" :bordered="false" class="notify-sev-tag">
                {{ severityTag(item.severity).label }}
              </Tag>
            </div>
            <p v-if="item.summary" class="notify-item-summary">{{ item.summary }}</p>
            <div v-if="item.changes.length" class="notify-changes">
              <span v-for="(chg, idx) in item.changes.slice(0, 4)" :key="idx" class="notify-change-chip">
                <em>{{ chg.field }}：</em>{{ chg.before }} → <b>{{ chg.after }}</b>
              </span>
              <span v-if="item.changes.length > 4" class="notify-change-more">
                +{{ item.changes.length - 4 }} 项
              </span>
            </div>
            <div class="notify-item-meta">
              <span>{{ item.actor_username }}</span>
              <span>·</span>
              <span>{{ formatRelativeTime(item.created_at) }}</span>
              <span>·</span>
              <span>{{ channelLabel(item.source_channel) }}</span>
              <span v-if="!item.is_read" class="notify-unread-hint">点按标为已读</span>
            </div>
          </li>
        </ul>
      </div>
    </template>

    <button
      type="button"
      :class="
        isTopbar
          ? ['topbar-notify-btn', { 'has-unread': unreadCount > 0 }]
          : ['rail-notify-btn', { 'is-collapsed': props.collapsed, 'has-unread': unreadCount > 0 }]
      "
      data-testid="team-notifications-bell"
      :title="unreadCount > 0 ? `团队变更通知（${unreadCount} 条未读）` : '团队变更通知'"
      :aria-label="unreadCount > 0 ? `团队变更通知，${unreadCount} 条未读` : '团队变更通知'"
    >
      <Badge :count="isTopbar || props.collapsed ? unreadCount : 0" :overflow-count="99" size="small" :offset="[2, -2]">
        <span class="rail-notify-icon"><Icon name="bell" :size="isTopbar ? 14 : 16" /></span>
      </Badge>
      <span v-if="!isTopbar && !props.collapsed" class="rail-notify-label">变更通知</span>
      <span v-if="!isTopbar && !props.collapsed && unreadCount > 0" class="rail-notify-count">{{ unreadCount > 99 ? '99+' : unreadCount }}</span>
    </button>
  </Popover>
</template>

<style scoped>
.topbar-notify-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  padding: 0;
  border-radius: 7px;
  border: 1px solid var(--border-hairline, #e5ddd0);
  background: var(--bg-surface, #fffdf9);
  color: var(--ink-secondary, #52453a);
  cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease;
}

.topbar-notify-btn:hover {
  background: var(--bg-subtle, #faf6f0);
  border-color: var(--brand-border, #f1c9ba);
  color: var(--brand-ink, #9e3e1d);
}

.topbar-notify-btn.has-unread {
  background: var(--brand-soft, #fcf0eb);
  border-color: var(--brand-border, #f1c9ba);
  color: var(--brand-ink, #9e3e1d);
}

.rail-notify-btn {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  padding: 8px 10px;
  margin-bottom: 8px;
  border-radius: 9px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--ink-secondary, #4d453d);
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}

.rail-notify-btn:hover {
  background: rgba(194, 83, 45, 0.06);
  border-color: var(--border-hairline, #e6ded3);
  color: var(--brand-ink, #c2532d);
}

.rail-notify-btn.has-unread {
  background: rgba(194, 83, 45, 0.07);
  color: var(--ink-primary, #1f1b16);
}

.rail-notify-btn.is-collapsed {
  justify-content: center;
  padding: 8px 0;
}

.rail-notify-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: inherit;
}

.rail-notify-label {
  flex: 1;
  text-align: left;
  white-space: nowrap;
}

.rail-notify-count {
  font-size: 11px;
  line-height: 1;
  padding: 3px 6px;
  border-radius: 999px;
  background: #c2532d;
  color: #fffdf9;
  font-weight: 600;
}

.notify-panel {
  width: 380px;
  max-width: calc(100vw - 32px);
}

.notify-panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--border-hairline, #e8e0d5);
}

.notify-panel-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  color: var(--ink-primary, #1f1b16);
}

.notify-panel-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 8px 0;
}

.notify-loading,
.notify-empty-note {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 28px 12px;
  color: var(--ink-muted, #7a7066);
  font-size: 13px;
}

.notify-empty {
  padding: 12px 0;
}

.notify-list {
  list-style: none;
  margin: 0;
  padding: 0;
  max-height: 420px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.notify-item {
  padding: 10px 11px;
  border-radius: 9px;
  border: 1px solid var(--border-hairline, #e8e0d5);
  background: #fffdf9;
  transition: background 0.14s ease, border-color 0.14s ease;
}

.notify-item.unread {
  background: #fdf6f1;
  border-color: #e9c7b8;
  cursor: pointer;
}

.notify-item.unread:hover {
  border-color: #c2532d;
}

.notify-item-top {
  display: flex;
  align-items: center;
  gap: 6px;
}

.notify-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
}

.notify-dot.dot-high { background: #b43b2c; }
.notify-dot.dot-warning { background: #c57d17; }
.notify-dot.dot-info { background: #8f8478; }

.notify-item-title {
  flex: 1;
  font-size: 13px;
  font-weight: 600;
  color: var(--ink-primary, #1f1b16);
  line-height: 1.35;
}

.notify-sev-tag {
  margin-inline-end: 0;
  font-size: 11px;
  line-height: 18px;
}

.notify-item-summary {
  margin: 4px 0 0 13px;
  font-size: 12px;
  color: var(--ink-secondary, #544b42);
  line-height: 1.45;
}

.notify-changes {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin: 6px 0 0 13px;
}

.notify-change-chip {
  font-size: 11px;
  padding: 2px 6px;
  border-radius: 5px;
  background: #f5f1ea;
  color: #4f463e;
  line-height: 1.35;
}

.notify-change-chip em {
  font-style: normal;
  color: #7c7166;
}

.notify-change-chip b {
  font-weight: 600;
  color: #9e3d1d;
}

.notify-change-more {
  font-size: 11px;
  color: #7c7166;
  padding: 2px 4px;
}

.notify-item-meta {
  display: flex;
  align-items: center;
  gap: 5px;
  margin: 6px 0 0 13px;
  font-size: 11px;
  color: #8a7f74;
}

.notify-unread-hint {
  margin-left: auto;
  color: #c2532d;
  font-weight: 500;
}
</style>
