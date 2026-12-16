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
const controller = new AbortController();

async function load() {
  loading.value = true;
  failed.value = false;
  try {
    const result = await api.listTenderEmbeddedFiles(props.projectId, props.parentInputId, controller.signal);
    if (!Array.isArray(result?.items)) throw new Error('Invalid embedded file listing');
    if (!controller.signal.aborted) items.value = result.items;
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
    <p v-if="loading" class="file-note" role="status">正在查找 PDF 内嵌附件…</p>
    <div v-else-if="failed" class="embedded-row">
      <span class="file-note" role="alert">内嵌附件盘点未完成。</span>
      <button type="button" class="btn btn-secondary btn-sm" :disabled="disabled" @click="load">重试</button>
    </div>
    <template v-else>
      <div class="embedded-head">
        <span class="embedded-title">PDF 内嵌附件</span>
        <span class="badge badge-info" style="font-size: 11px; padding: 1px 7px">发现 {{ rows.length }} 个内嵌文件</span>
      </div>
      <p v-if="items.some((item) => item.selectable)" class="file-note">
        检测到该 PDF 内部夹带了以下文件。勾上“加入招标附件”后将自动拆出并与主件一并读取（如开标一览表、响应格式等）；不勾则仅可下载查看。
      </p>
      <ul class="embedded-list">
        <li v-for="{ item, filename, title, aliases } in rows" :key="item.sha256" class="embedded-row">
          <div class="embedded-info">
            <div class="embedded-name">{{ title }}</div>
            <div class="file-note">
              {{ item.format === 'unknown' ? '格式待核' : item.format.toUpperCase() }} · {{ formatBytes(item.size_bytes) }} · SHA {{ shortHash(item.sha256, 8) }}
            </div>
            <div v-if="title !== filename" class="file-note embedded-aliases">原文件名 {{ filename }}</div>
            <div v-if="aliases" class="file-note embedded-aliases">也称 {{ aliases }}</div>
            <div
              v-if="item.selectable && !alreadySelected.includes(item.sha256)"
              class="embedded-choice"
              :class="{ checked: selected.includes(item.sha256) }"
            >
              <Checkbox
                name="selected-tender-embedded"
                :aria-label="`将 ${title} 加入招标附件（${shortHash(item.sha256, 8)}）`"
                :checked="selected.includes(item.sha256)"
                :disabled="disabled"
                @update:checked="(v) => toggle(item, Boolean(v))"
              >
                加入招标附件
              </Checkbox>
            </div>
            <span v-else-if="item.format === 'xlsx' && item.downloadable && !item.selectable" class="file-note">
              请下载后上传到招标文件原件区，再将其勾选为官方招标附件。
            </span>
            <span v-else class="file-note">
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
  margin-top: 10px;
  padding-left: 10px;
  border-left: 2px solid var(--border-strong);
}

.embedded-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.embedded-title,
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
  margin: 4px 0 0;
  padding: 0;
  list-style: none;
}

.embedded-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  justify-content: space-between;
  padding: 6px 0;
}

.embedded-row + .embedded-row {
  border-top: 1px solid var(--border-hairline);
}

.embedded-info {
  min-width: 0;
}

.embedded-aliases {
  overflow-wrap: anywhere;
}

.embedded-choice {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-top: 5px;
  padding: 3px 9px;
  border: 1px solid var(--border-strong);
  border-radius: 6px;
  background: var(--bg-surface);
  font-size: 12px;
  font-weight: 500;
  color: var(--ink-primary);
  cursor: pointer;
  transition: border-color 0.14s ease, background 0.14s ease;
}

.embedded-choice:hover {
  border-color: var(--brand);
}

.embedded-choice.checked {
  border-color: var(--brand);
  background: var(--brand-soft);
  color: var(--brand-ink);
}

.embedded-choice input {
  accent-color: var(--brand);
}
</style>
