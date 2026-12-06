<script setup lang="ts">
import { computed, ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import Icon from './Icon.vue';
import NotificationBell from './NotificationBell.vue';

const route = useRoute();
const router = useRouter();
const { user, isSuperadmin, logout } = useAuth();
const { toasts, dismiss, info } = useToast();
const railPreferenceKey = 'company_bid_rail_collapsed';
const railCollapsed = ref(window.localStorage.getItem(railPreferenceKey) === 'true');
const railToggleLabel = computed(() => railCollapsed.value ? '展开左侧导航栏' : '收起左侧导航栏');
const projectLinkLabel = computed(() => isSuperadmin.value ? '全部项目工作台' : '项目工作台');

function toggleRail() {
  railCollapsed.value = !railCollapsed.value;
  window.localStorage.setItem(railPreferenceKey, String(railCollapsed.value));
}

async function handleLogout() {
  await logout();
  info('已安全退出登录');
  await router.replace('/login');
}

function isActive(prefix: string): boolean {
  return route.path === prefix || route.path.startsWith(`${prefix}/`);
}

function avatarChar(name: string): string {
  const trimmed = name.trim();
  return trimmed ? trimmed.slice(0, 1).toUpperCase() : '员';
}
</script>

<template>
  <div class="app-shell" :class="{ 'assistant-shell': isActive('/company/assistant') }">
    <aside class="rail" :class="{ 'rail-collapsed': railCollapsed }">
      <div class="rail-brand">
        <div class="rail-emblem" aria-hidden="true">
          <Icon name="file" :size="17" />
        </div>
        <div class="rail-brand-text">
          <div class="rail-brand-title">标书制作工作台</div>
          <div class="rail-brand-sub">投标文件初稿辅助系统</div>
        </div>
        <button type="button" class="rail-collapse-btn" data-testid="rail-collapse-btn"
          :aria-label="railToggleLabel" :title="railToggleLabel" :aria-expanded="!railCollapsed" @click="toggleRail">
          <Icon :name="railCollapsed ? 'chevron-right' : 'chevron-left'" :size="15" />
        </button>
      </div>

      <nav class="rail-nav" aria-label="主导航">
        <div class="rail-section-label">标书制作</div>
        <RouterLink to="/projects" class="rail-link" :class="{ active: isActive('/projects') }"
          :aria-label="projectLinkLabel" :title="projectLinkLabel">
          <Icon name="folder" :size="17" />
          <span>{{ projectLinkLabel }}</span>
        </RouterLink>

        <div class="rail-section-label">公司资料库</div>
        <RouterLink to="/company" class="rail-link" :class="{ active: route.path === '/company' }"
          aria-label="公司档案中心" title="公司档案中心">
          <Icon name="library" :size="17" />
          <span>公司档案中心</span>
        </RouterLink>
        <RouterLink to="/company/assistant" class="rail-link" :class="{ active: isActive('/company/assistant') }"
          aria-label="档案智能助手" title="档案智能助手">
          <Icon name="message" :size="17" />
          <span>档案智能助手</span>
        </RouterLink>

        <template v-if="isSuperadmin">
          <div class="rail-section-label">系统管理</div>
          <RouterLink to="/debug" class="rail-link" :class="{ active: isActive('/debug') }"
            aria-label="运行日志与调试" title="运行日志与调试">
            <Icon name="terminal" :size="17" />
            <span>运行日志与调试</span>
          </RouterLink>
        </template>
      </nav>

      <div class="rail-footer" v-if="user">
        <NotificationBell :collapsed="railCollapsed" />
        <div class="user-card" :title="user.username">
          <div class="user-card-left">
            <div class="user-avatar" aria-hidden="true">{{ avatarChar(user.username) }}</div>
            <div class="user-card-text">
              <div class="user-name">{{ user.username }}</div>
              <div class="user-role">{{ user.role === 'superadmin' ? '管理员 · 可查看全员项目' : '经办人 · 仅本人项目' }}</div>
            </div>
          </div>
          <button
            type="button"
            class="rail-logout"
            title="退出登录"
            aria-label="退出登录"
            @click="handleLogout"
          >
            <Icon name="logout" :size="16" />
          </button>
        </div>
      </div>
    </aside>

    <main class="main-area">
      <slot />
    </main>

    <div class="toast-stack" aria-live="polite">
      <div v-for="item in toasts" :key="item.id" class="toast" :class="item.tone">
        <div>
          <div class="toast-title">{{ item.title }}</div>
          <div v-if="item.detail" class="toast-detail">{{ item.detail }}</div>
        </div>
        <button type="button" class="btn btn-ghost btn-sm" @click="dismiss(item.id)" aria-label="关闭">
          <Icon name="x" :size="14" />
        </button>
      </div>
    </div>
  </div>
</template>
