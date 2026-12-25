<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import { useStandaloneAuditTasks } from '@/stores/standaloneAuditTasks';
import { useDeliveryToolTasks } from '@/stores/deliveryToolTasks';
import { useAppVersion } from '@/composables/useAppVersion';
import Icon from './Icon.vue';
import NotificationBell from './NotificationBell.vue';

const route = useRoute();
const router = useRouter();
const { user, isSuperadmin, logout } = useAuth();
const { toasts, dismiss, info } = useToast();
const { runningCount, syncActiveTasks, resetStandaloneAuditTasks } = useStandaloneAuditTasks();
const {
  runningCount: deliveryRunningCount,
  syncActiveDeliveryTasks,
  resetDeliveryToolTasks,
} = useDeliveryToolTasks();

const adminMenuOpen = ref(false);
const adminMenuRef = ref<HTMLElement | null>(null);
const { versionDisplay, versionFull, versionTooltip } = useAppVersion();

const projectLinkLabel = computed(() => (isSuperadmin.value ? 'AI 写标' : 'AI 写标'));
const isAdminActive = computed(() => isActive('/admin') || isActive('/debug'));

async function handleLogout() {
  resetStandaloneAuditTasks();
  resetDeliveryToolTasks();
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

function onDocClick(e: MouseEvent) {
  if (!adminMenuOpen.value) return;
  const el = adminMenuRef.value;
  if (el && e.target instanceof Node && !el.contains(e.target)) {
    adminMenuOpen.value = false;
  }
}

watch(
  () => route.fullPath,
  () => {
    adminMenuOpen.value = false;
  },
);

watch(
  () => user.value?.user_id,
  (uid, prevUid) => {
    if (uid) {
      if (uid !== prevUid) {
        if (prevUid) {
          resetStandaloneAuditTasks();
          resetDeliveryToolTasks();
        }
        void syncActiveTasks();
        void syncActiveDeliveryTasks();
      }
    } else if (prevUid) {
      resetStandaloneAuditTasks();
      resetDeliveryToolTasks();
    }
  },
);

onMounted(() => {
  document.addEventListener('click', onDocClick);
  if (user.value) {
    void syncActiveTasks();
    void syncActiveDeliveryTasks();
  }
});

onBeforeUnmount(() => {
  document.removeEventListener('click', onDocClick);
});
</script>

<template>
  <div class="app-shell" :class="{ 'assistant-shell': isActive('/company/assistant') }">
    <header class="topbar">
      <div class="topbar-inner">
        <!-- Brand Lockup -->
        <RouterLink to="/audit" class="topbar-brand" :title="`标书智能工作台 · ${versionTooltip}`">
          <div class="topbar-emblem" aria-hidden="true">
            <Icon name="shield" :size="14" />
          </div>
          <span class="topbar-brand-title">标书工作台</span>
          <span v-if="versionDisplay" class="topbar-version mono">{{ versionDisplay }}</span>
        </RouterLink>

        <!-- Primary Horizontal Navigation -->
        <nav class="topbar-nav" aria-label="主导航">
          <RouterLink
            to="/tender-unpack"
            class="topbar-link"
            :class="{ active: isActive('/tender-unpack') }"
            aria-label="招标文件速拆"
            title="招标文件速拆 · 废标红线与评分分工表"
          >
            <Icon name="file" :size="14" />
            <span>招标速拆</span>
          </RouterLink>

          <RouterLink
            to="/audit"
            class="topbar-link"
            :class="{ active: isActive('/audit') }"
            aria-label="成品标书审核中心"
            :title="
              runningCount > 0
                ? `成品标书审核中心（${runningCount} 个任务后台运行中）`
                : '成品标书审核中心（免建库直审）'
            "
          >
            <Icon name="shield" :size="14" />
            <span>成品审标</span>
            <span
              v-if="runningCount > 0"
              class="topbar-run-badge"
              :title="`有 ${runningCount} 个成品审标任务正在后台运行`"
              :aria-label="`有 ${runningCount} 个成品审标任务正在后台运行`"
            >
              <i aria-hidden="true" />
              <span class="mono">{{ runningCount }}</span>
            </span>
          </RouterLink>

          <RouterLink
            to="/tools"
            class="topbar-link"
            :class="{ active: isActive('/tools') }"
            aria-label="WPS 更新目录导 PDF & 体积瘦身"
            :title="
              deliveryRunningCount > 0
                ? `交标工具（${deliveryRunningCount} 个任务后台运行中）`
                : 'WPS 更新目录导 PDF & 体积瘦身'
            "
          >
            <Icon name="package" :size="14" />
            <span>交标工具</span>
            <span
              v-if="deliveryRunningCount > 0"
              class="topbar-run-badge"
              :title="`有 ${deliveryRunningCount} 个交标工具任务正在后台运行`"
              :aria-label="`有 ${deliveryRunningCount} 个交标工具任务正在后台运行`"
            >
              <i aria-hidden="true" />
              <span class="mono">{{ deliveryRunningCount }}</span>
            </span>
          </RouterLink>

          <RouterLink
            to="/company"
            class="topbar-link"
            :class="{ active: route.path === '/company' }"
            aria-label="公司档案中心"
          >
            <Icon name="library" :size="14" />
            <span>公司档案</span>
          </RouterLink>

          <RouterLink
            to="/company/assistant"
            class="topbar-link"
            :class="{ active: isActive('/company/assistant') }"
            aria-label="档案智能助手"
          >
            <Icon name="message" :size="14" />
            <span>档案助手</span>
          </RouterLink>

          <RouterLink
            to="/projects"
            class="topbar-link"
            :class="{ active: isActive('/projects') }"
            :aria-label="projectLinkLabel"
            title="AI 写标工作台（试运行）"
          >
            <Icon name="folder" :size="14" />
            <span>{{ projectLinkLabel }}</span>
          </RouterLink>
        </nav>

        <!-- Superadmin Dropdown (kept outside scrollable nav so menu never clips on small screens) -->
        <div v-if="isSuperadmin" ref="adminMenuRef" class="topbar-dropdown">
          <button
            type="button"
            class="topbar-link topbar-dropdown-btn"
            :class="{ active: isAdminActive || adminMenuOpen }"
            :aria-expanded="adminMenuOpen"
            @click.stop="adminMenuOpen = !adminMenuOpen"
          >
            <Icon name="users" :size="14" />
            <span>系统管理</span>
            <Icon :name="adminMenuOpen ? 'arrow-up' : 'arrow-down'" :size="11" class="topbar-caret" />
          </button>

          <div v-if="adminMenuOpen" class="topbar-dropdown-panel" role="menu">
            <RouterLink
              to="/admin/users"
              class="topbar-dropdown-item"
              :class="{ active: isActive('/admin/users') }"
              role="menuitem"
            >
              <Icon name="users" :size="15" />
              <div>
                <div class="td-title">用户管理</div>
                <div class="td-sub">账号开通、角色与密码重置</div>
              </div>
            </RouterLink>
            <RouterLink
              to="/admin/logs"
              class="topbar-dropdown-item"
              :class="{ active: isActive('/admin/logs') }"
              role="menuitem"
            >
              <Icon name="activity" :size="15" />
              <div>
                <div class="td-title">系统与登录日志</div>
                <div class="td-sub">审标、出稿与登录审计记录</div>
              </div>
            </RouterLink>
            <RouterLink
              to="/debug"
              class="topbar-dropdown-item"
              :class="{ active: isActive('/debug') }"
              role="menuitem"
            >
              <Icon name="terminal" :size="15" />
              <div>
                <div class="td-title">运行日志与调试</div>
                <div class="td-sub">任务执行状态与节点诊断</div>
              </div>
            </RouterLink>
            <div v-if="versionFull" class="topbar-dropdown-version" :title="versionTooltip">
              <span>当前版本</span>
              <span class="mono">{{ versionFull }}</span>
            </div>
          </div>
        </div>

        <!-- Right Utility Cluster -->
        <div class="topbar-right" v-if="user">
          <NotificationBell variant="topbar" />

          <div class="topbar-user" :title="`${user.username}（${user.role === 'superadmin' ? '管理员' : '经办人'}）`">
            <div class="topbar-avatar" aria-hidden="true">{{ avatarChar(user.username) }}</div>
            <div class="topbar-user-meta">
              <span class="topbar-user-name">{{ user.username }}</span>
              <span class="topbar-user-role">{{ user.role === 'superadmin' ? '管理员' : '经办人' }}</span>
            </div>
            <button
              type="button"
              class="topbar-logout"
              title="退出登录"
              aria-label="退出登录"
              @click="handleLogout"
            >
              <Icon name="logout" :size="14" />
            </button>
          </div>
        </div>
      </div>
    </header>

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

<style scoped>
.topbar-version {
  display: inline-flex;
  align-items: center;
  height: 18px;
  padding: 0 6px;
  border-radius: 999px;
  border: 1px solid var(--border-hairline);
  background: rgba(120, 96, 78, 0.07);
  color: var(--ink-muted);
  font-size: 10.5px;
  font-weight: 500;
  letter-spacing: 0.01em;
  line-height: 1;
  white-space: nowrap;
  flex-shrink: 0;
  transition: color 0.16s ease, border-color 0.16s ease, background 0.16s ease;
}

.topbar-brand:hover .topbar-version {
  color: var(--brand-ink);
  border-color: var(--brand-border);
  background: var(--brand-soft);
}

.topbar-dropdown-version {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-top: 6px;
  padding: 8px 10px 4px;
  border-top: 1px solid var(--border-hairline);
  font-size: 11px;
  color: var(--ink-muted);
}

@media (max-width: 1240px) {
  .topbar-version {
    display: none;
  }
}

.topbar-run-badge {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  height: 16px;
  padding: 0 5px;
  margin-left: 1px;
  border-radius: 999px;
  border: 1px solid var(--brand-border);
  background: var(--brand-soft);
  color: var(--brand-ink);
  font-size: 10.5px;
  font-weight: 600;
  line-height: 1;
  flex-shrink: 0;
}

.topbar-run-badge i {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--brand);
  flex-shrink: 0;
  animation: topbar-run-pulse 1.4s ease-in-out infinite;
}

@keyframes topbar-run-pulse {
  0%,
  100% {
    opacity: 1;
    box-shadow: 0 0 0 0 rgba(180, 83, 42, 0.35);
  }
  50% {
    opacity: 0.55;
    box-shadow: 0 0 0 3px rgba(180, 83, 42, 0);
  }
}
</style>
