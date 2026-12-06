<script setup lang="ts">
import { computed } from 'vue';
import { useRoute } from 'vue-router';
import { ConfigProvider } from 'ant-design-vue';
import antdZhCN from 'ant-design-vue/es/locale/zh_CN';
import AppShell from '@/components/AppShell.vue';
import { useAuth } from '@/stores/auth';
import { w1Theme } from '@/styles/w1Theme';

const route = useRoute();
const { initialized } = useAuth();
const isPublicPage = computed(() => Boolean(route.meta.public));
</script>

<template>
  <ConfigProvider :theme="w1Theme" :locale="antdZhCN">
    <div v-if="!initialized" class="boot-screen">
      <div class="boot-card">
        <span class="spinner" />
        <span>正在验证登录会话…</span>
      </div>
    </div>
    <RouterView v-else-if="isPublicPage" />
    <AppShell v-else>
      <RouterView :key="route.name === 'project-detail' ? route.path : undefined" />
    </AppShell>
  </ConfigProvider>
</template>

<style scoped>
.boot-screen {
  min-height: 100vh;
  display: grid;
  place-items: center;
}

.boot-card {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  padding: 14px 22px;
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-md);
  color: var(--ink-secondary);
  box-shadow: var(--shadow-xs);
}
</style>
