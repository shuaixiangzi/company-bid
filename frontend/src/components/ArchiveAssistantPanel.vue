<script setup lang="ts">
import { nextTick, ref } from 'vue';
import ArchiveAssistantIntake from '@/components/ArchiveAssistantIntake.vue';
import ArchiveAssistantSearch from '@/components/ArchiveAssistantSearch.vue';

const emit = defineEmits<{
  committed: [];
  'open-material': [materialId: string];
  'open-preview': [materialId: string];
}>();

const tabs = [
  { key: 'intake', label: '成套资料辅助录入' },
  { key: 'search', label: '查资料与导 Word' },
] as const;
type Tab = typeof tabs[number]['key'];
const activeTab = ref<Tab>('intake');
const tabList = ref<HTMLElement | null>(null);

async function handleTabKey(event: KeyboardEvent) {
  const target = {
    ArrowLeft: activeTab.value === 'intake' ? 'search' : 'intake',
    ArrowRight: activeTab.value === 'intake' ? 'search' : 'intake',
    Home: 'intake',
    End: 'search',
  }[event.key] as Tab | undefined;
  if (!target) return;
  event.preventDefault();
  activeTab.value = target;
  await nextTick();
  tabList.value?.querySelector<HTMLElement>(`#archive-tab-${target}`)?.focus();
}
</script>

<template>
  <section id="archive-assistant" class="card" aria-labelledby="archive-assistant-title">
    <header class="card-header">
      <h2 id="archive-assistant-title" class="card-title">档案智能助手</h2>
    </header>
    <div ref="tabList" class="tabs" role="tablist" aria-label="档案智能助手功能" @keydown="handleTabKey">
      <button
        v-for="tab in tabs"
        :id="`archive-tab-${tab.key}`"
        :key="tab.key"
        type="button"
        role="tab"
        class="tab-btn"
        :class="{ active: activeTab === tab.key }"
        :aria-selected="activeTab === tab.key"
        :aria-controls="`archive-panel-${tab.key}`"
        :tabindex="activeTab === tab.key ? 0 : -1"
        @click="activeTab = tab.key"
      >{{ tab.label }}</button>
    </div>
    <div
      v-show="activeTab === 'intake'"
      id="archive-panel-intake"
      role="tabpanel"
      aria-labelledby="archive-tab-intake"
      class="card-body"
    >
      <ArchiveAssistantIntake @committed="emit('committed')" />
    </div>
    <div
      v-show="activeTab === 'search'"
      id="archive-panel-search"
      role="tabpanel"
      aria-labelledby="archive-tab-search"
      class="card-body"
    >
      <ArchiveAssistantSearch
        @open-material="emit('open-material', $event)"
        @open-preview="emit('open-preview', $event)"
      />
    </div>
  </section>
</template>
