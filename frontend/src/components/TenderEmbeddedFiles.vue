<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { Checkbox } from 'ant-design-vue';
import { api } from '@/api/client';
import type { TenderEmbeddedFile } from '@/api/types';
import { formatBytes, shortHash } from '@/utils/format';
import Icon from '@/components/Icon.vue';

const props = defineProps<{
  projectId: string;
  parentInputId: string;
  selected: string[];
  alreadySelected: string[];
  disabled: boolean;
}>();
const emit = defineEmits<{ change: [hashes: string[]] }>();

const items = ref<TenderEmbeddedFile[]>([]);
const loading = ref(true);
const failed = ref(false);
const expanded = ref(false);
const autoSelected = ref(false);
const controller = new AbortController();

async function load() {
  loading.value = true;
  failed.value = false;
  try {
    const result = await api.listTenderEmbeddedFiles(props.projectId, props.parentInputId, controller.signal);
    if (!Array.isArray(result?.items)) throw new Error('Invalid embedded file listing');
    if (!controller.signal.aborted) {
      items.value = result.items;
      if (!autoSelected.value && props.selected.length === 0) {
        autoSelected.value = true;
        const defaults = result.items
          .filter((file) => file.selectable && !props.alreadySelected.includes(file.sha256))
          .map((file) => file.sha256);
        if (defaults.length) emit('change', defaults);
      }
    }
  } catch {
    if (!controller.signal.aborted) failed.value = true;
  } finally {
    if (!controller.signal.aborted) loading.value = false;
  }
}

function basename(filename: string): string {
  return filename.split(/[\\/]/).pop() || '';
}

function filenameStem(filename: string): string {
  return filename.replace(/\.[a-z\d]+$/i, '');
}

const rows = computed(() => items.value.map((item) => {
  const filename = basename(item.filename) || '内嵌文件';
  const aliases = [...new Set(item.aliases.map((alias) => basename(alias).trim()))]
    .filter((alias) => alias && alias !== filename && !/^(?:\.[a-z\d]+)+$/i.test(alias));
  const readableAlias = /^\p{Nd}+$/u.test(filenameStem(filename))
    ? aliases.find((alias) => /\p{L}/u.test(filenameStem(alias)))
    : undefined;
  return {
    item,
    filename,
    title: readableAlias ?? filename,
    aliases: aliases.filter((alias) => alias !== readableAlias).join('、'),
  };
}));

const selectedRows = computed(() =>
  rows.value.filter(({ item }) => props.selected.includes(item.sha256)),
);
const selectableCount = computed(() =>
  items.value.filter((item) => item.selectable && !props.alreadySelected.includes(item.sha256)).length,
);
const hasManualXlsx = computed(() =>
  items.value.some((item) => item.format === 'xlsx' && item.downloadable && !item.selectable),
);
const summaryNames = computed(() => {
  const target = selectedRows.value.length ? selectedRows.value : rows.value;
  const names = target.slice(0, 3).map((r) => r.title);
  return target.length > 3 ? `${names.join('、')} 等 ${target.length} 份` : names.join('、');
});

function toggle(item: TenderEmbeddedFile, checked: boolean) {
  if (props.disabled || !item.selectable || props.alreadySelected.includes(item.sha256)) return;
  const next = new Set(props.selected);
  if (checked) next.add(item.sha256);
  else next.delete(item.sha256);
  emit('change', items.value.filter((file) => next.has(file.sha256)).map((file) => file.sha256));
}

onMounted(load);
onUnmounted(() => controller.abort());
</script>

<template>
  <div v-if="loading || failed || items.length" class="embedded-panel" data-testid="tender-embedded-panel">
    <p v-if="loading" class="file-note" role="status">正在检测 PDF 内嵌附件…</p>
    <div v-else-if="failed" class="embedded-row">
      <span class="file-note" role="alert">内嵌附件盘点未完成。</span>
      <button type="button" class="btn btn-secondary btn-sm" :disabled="disabled" @click="load">重试</button>
    </div>
    <template v-else>
      <div class="embedded-bar">
        <div class="embedded-summary">
          <span class="badge" :class="selectedRows.length ? 'badge-info' : 'badge-muted'" style="font-size: 11px; padding: 1px 7px">
            <template v-if="selectedRows.length">已自动纳入 {{ selectedRows.length }} 份 PDF 内嵌附件</template>
            <template v-else-if="selectableCount">发现 {{ rows.length }} 份内嵌附件（未纳入）</template>
            <template v-else>发现 {{ rows.length }} 份内嵌附件</template>
          </span>
          <span class="embedded-names">{{ summaryNames }}</span>
          <span v-if="hasManualXlsx" class="file-note">（含 XLSX 需下载后另行上传）</span>
        </div>
        <button
          type="button"
          class="embedded-toggle"
          @click.stop="expanded = !expanded"
        >
          {{ expanded ? '收起 ▴' : '调整 / 下载 ▾' }}
        </button>
      </div>
      <ul v-show="expanded" class="embedded-list">
        <li v-for="{ item, filename, title, aliases } in rows" :key="item.sha256" class="embedded-row">
          <div class="embedded-info">
            <div class="embedded-name-row">
              <Checkbox
                v-if="item.selectable && !alreadySelected.includes(item.sha256)"
                name="selected-tender-embedded"
                :aria-label="`将 ${title} 加入招标附件（${shortHash(item.sha256, 8)}）`"
                :checked="selected.includes(item.sha256)"
                :disabled="disabled"
                @update:checked="(v) => toggle(item, Boolean(v))"
              >
                <span class="embedded-name">{{ title }}</span>
              </Checkbox>
              <span v-else class="embedded-name">{{ title }}</span>
              <span class="file-note mono">
                {{ item.format === 'unknown' ? '格式待核' : item.format.toUpperCase() }} · {{ formatBytes(item.size_bytes) }}
              </span>
            </div>
            <div v-if="title !== filename" class="file-note embedded-aliases">原文件名 {{ filename }}</div>
            <div v-if="aliases" class="file-note embedded-aliases">也称 {{ aliases }}</div>
            <span v-if="item.format === 'xlsx' && item.downloadable && !item.selectable" class="file-note">
              请下载后上传到招标文件原件区即可自动纳入。
            </span>
            <span v-else-if="!item.selectable || alreadySelected.includes(item.sha256)" class="file-note">
              {{ item.selectable ? '本次已选相同内容' : item.downloadable ? '仅供下载' : '文件暂不可用' }}
            </span>
          </div>
          <a
            v-if="item.downloadable"
            :href="api.tenderEmbeddedDownloadUrl(projectId, parentInputId, item.sha256)"
            :download="filename"
            :aria-label="`下载 ${title === filename ? filename : `${title}（${filename}）`}`"
            class="btn btn-ghost btn-sm"
          >
            <Icon name="download" :size="14" />
            <span>下载</span>
          </a>
        </li>
      </ul>
    </template>
  </div>
</template>

<style scoped>
.embedded-panel {
  margin-top: 8px;
  padding: 6px 10px;
  border-radius: 6px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
}

.embedded-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.embedded-summary {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  min-width: 0;
}

.embedded-names {
  font-size: 12px;
  color: var(--ink-secondary);
  overflow-wrap: anywhere;
}

.embedded-toggle {
  border: none;
  background: transparent;
  color: var(--brand-ink);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  padding: 2px 4px;
  white-space: nowrap;
}

.embedded-toggle:hover {
  text-decoration: underline;
}

.embedded-name-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.embedded-name {
  font-size: 12.5px;
  font-weight: 600;
  overflow-wrap: anywhere;
}

.file-note {
  margin: 2px 0;
  font-size: 11.5px;
  color: var(--ink-muted);
}

.embedded-list {
  margin: 8px 0 0;
  padding: 6px 0 0;
  border-top: 1px solid var(--border-hairline);
  list-style: none;
}

.embedded-row {
  display: flex;
  align-items: center;
  gap: 8px;
  justify-content: space-between;
  padding: 5px 0;
}

.embedded-row + .embedded-row {
  border-top: 1px dashed var(--border-hairline);
}

.embedded-info {
  min-width: 0;
}

.embedded-aliases {
  overflow-wrap: anywhere;
}
</style>
