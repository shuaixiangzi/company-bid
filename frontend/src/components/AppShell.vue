<script setup lang="ts">
import { useRoute, useRouter } from 'vue-router';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import Icon from './Icon.vue';

const route = useRoute();
const router = useRouter();
const { user, isSuperadmin, logout } = useAuth();
const { toasts, dismiss, info } = useToast();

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
  <div class="app-shell">
    <aside class="rail">
      <div class="rail-brand">
        <div class="rail-emblem" aria-hidden="true">
          <Icon name="file" :size="17" />
        </div>
        <div>
          <div class="rail-brand-title">标书制作工作台</div>
          <div class="rail-brand-sub">商务半成品生产系统</div>
        </div>
      </div>

      <nav class="rail-nav" aria-label="主导航">
        <div class="rail-section-label">标书作业</div>
        <RouterLink to="/projects" class="rail-link" :class="{ active: isActive('/projects') }">
          <Icon name="folder" :size="17" />
          <span>{{ isSuperadmin ? '全部项目工作台' : '项目工作台' }}</span>
        </RouterLink>

        <div class="rail-section-label">公司基础库</div>
        <RouterLink to="/company" class="rail-link" :class="{ active: isActive('/company') }">
          <Icon name="library" :size="17" />
          <span>公司档案中心</span>
        </RouterLink>

        <template v-if="isSuperadmin">
          <div class="rail-section-label">系统维护（超管）</div>
          <RouterLink to="/debug" class="rail-link" :class="{ active: isActive('/debug') }">
            <Icon name="terminal" :size="17" />
            <span>运行日志与调试</span>
          </RouterLink>
        </template>
      </nav>

      <div class="rail-footer" v-if="user">
        <div class="user-card">
          <div class="user-card-left">
            <div class="user-avatar" aria-hidden="true">{{ avatarChar(user.username) }}</div>
            <div>
              <div class="user-name">{{ user.username }}</div>
              <div class="user-role">{{ user.role === 'superadmin' ? '超级管理员 · 全员可见' : '编标经办 · 仅本人项目' }}</div>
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
