<script setup lang="ts">
import { nextTick, ref, watch } from 'vue';
import Icon from '@/components/Icon.vue';
import { formatBytes } from '@/utils/format';

const props = defineProps<{ content: string; files: File[]; running: boolean; waiting: boolean; disabled: boolean }>();
const emit = defineEmits<{
  'update:content': [text: string]; picked: [files: File[]]; remove: [index: number]; send: []; stop: [];
}>();
const picker = ref<HTMLInputElement | null>(null);
const editor = ref<HTMLTextAreaElement | null>(null);
let composing = false;
function setComposition(active: boolean) {
  composing = active;
}

function pick(event: Event) {
  const input = event.target as HTMLInputElement;
  emit('picked', Array.from(input.files ?? []));
  input.value = '';
}

function onKey(event: KeyboardEvent) {
  if (event.key !== 'Enter' || event.shiftKey || event.isComposing || event.keyCode === 229 || composing) return;
  event.preventDefault();
  if (!props.running && !props.waiting && !props.disabled && (props.content.trim() || props.files.length)) emit('send');
}

watch(() => props.content, async () => {
  await nextTick();
  if (!editor.value) return;
  editor.value.style.height = 'auto';
  editor.value.style.height = `${Math.min(editor.value.scrollHeight, 140)}px`;
});

defineExpose({ focus: () => editor.value?.focus(), chooseFiles: () => picker.value?.click() });
</script>

<template>
  <div class="assistant-composer">
    <form class="assistant-composer-inner" @submit.prevent="emit('send')">
      <ul v-if="files.length" class="assistant-attachments">
        <li v-for="(file, index) in files" :key="`${file.name}:${index}`" class="assistant-file-chip" :class="{ reference: /\.docx$/i.test(file.name) }">
          <Icon name="file" :size="14" /><span>{{ file.name }}</span><span class="mono">{{ formatBytes(file.size) }}</span>
          <button type="button" class="assistant-remove" :aria-label="`移除 ${file.name}`" @click="emit('remove', index)"><Icon name="x" :size="13" /></button>
        </li>
      </ul>
      <div class="assistant-composer-box">
        <input ref="picker" type="file" hidden multiple accept=".pdf,.png,.jpg,.jpeg,.zip,.docx" data-testid="assistant-composer-files" @change="pick" />
        <button type="button" class="btn btn-secondary btn-sm assistant-add-files" title="添加成套资料或参考 Word" @click="picker?.click()">
          <Icon name="attachment" :size="15" /><span>添加文件</span>
        </button>
        <textarea ref="editor" :value="content" class="assistant-composer-input" rows="1" maxlength="4000" aria-label="消息" data-testid="assistant-composer-input"
          placeholder="描述你的需求，或拖入成套原件与参考 Word…" @input="emit('update:content', ($event.target as HTMLTextAreaElement).value)"
          @keydown="onKey" @compositionstart="setComposition(true)" @compositionend="setComposition(false)" />
        <button v-if="running || waiting" type="button" class="btn btn-secondary assistant-stop" data-testid="assistant-stop-btn" @click="emit('stop')">
          <Icon name="stop" :size="14" /> 停止生成
        </button>
        <button v-else type="submit" class="btn btn-primary" data-testid="assistant-send-btn"
          :disabled="disabled || (!content.trim() && !files.length)">发送</button>
      </div>
      <div class="assistant-composer-hint">
        <span v-if="waiting" role="status">请先在提问卡片提交回答，或取消提问。</span>
        <span v-else>扫描页估费确认后识别 · 核对原件后写入档案</span><span>Enter 发送 · Shift+Enter 换行</span>
      </div>
    </form>
  </div>
</template>
