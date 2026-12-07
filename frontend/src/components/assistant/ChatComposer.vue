<script setup lang="ts">
import { computed, h, nextTick, onMounted, ref, watch, type VNode } from 'vue';
import { Button, Divider, Flex, Space, Tooltip } from 'ant-design-vue';
import { FileCard, Sender, SenderHeader, Suggestion, type SenderRef } from 'ant-design-x-vue';
import Icon from '@/components/Icon.vue';

export interface ChooseFilesOptions {
  accept?: string;
  afterPickPrompt?: string;
  selectToken?: string;
}

const DEFAULT_ACCEPT = '.pdf,.png,.jpg,.jpeg,.zip,.docx';
const DEFAULT_PLACEHOLDER = '直接用大白话描述你的需求（输入 / 可唤起快捷指令，或拖入 / Ctrl+V 粘贴原件与参考 Word）…';

const props = defineProps<{ content: string; files: File[]; running: boolean; waiting: boolean; disabled: boolean }>();
const emit = defineEmits<{
  'update:content': [text: string];
  picked: [files: File[]];
  remove: [index: number];
  send: [];
  stop: [];
}>();

const picker = ref<HTMLInputElement | null>(null);
const senderRef = ref<SenderRef | null>(null);
const pickerAccept = ref(DEFAULT_ACCEPT);
const customPlaceholder = ref('');
const pulseFocus = ref(false);
const suggestionOpen = ref(false);
let pendingPick: { prompt?: string; selectToken?: string } | null = null;

const placeholderText = computed(() => customPlaceholder.value || DEFAULT_PLACEHOLDER);
const canSend = computed(() => !props.running && !props.waiting && !props.disabled && !!(props.content.trim() || props.files.length));

const slashItems: Array<{ label: string; value: string; icon?: VNode; extra?: string }> = [
  {
    label: '全库缺件与到期体检',
    value: 'audit',
    icon: h(Icon, { name: 'shield', size: 14 }),
    extra: '立即盘点',
  },
  {
    label: '按标书条件筛业绩',
    value: 'search_perf',
    icon: h(Icon, { name: 'library', size: 14 }),
    extra: '自由条件',
  },
  {
    label: '筛项目经理与人员证书',
    value: 'search_person',
    icon: h(Icon, { name: 'library', size: 14 }),
    extra: '证书与社保',
  },
  {
    label: '成套资料查重入库',
    value: 'intake',
    icon: h(Icon, { name: 'upload', size: 14 }),
    extra: '选 PDF/图片/ZIP',
  },
  {
    label: '按参考 Word 填表',
    value: 'template',
    icon: h(Icon, { name: 'file', size: 14 }),
    extra: '选 .docx 模板',
  },
];

function textareaElement(): HTMLTextAreaElement | null {
  const root = senderRef.value?.nativeElement;
  return root ? root.querySelector('textarea') : null;
}

function syncTextareaAttrs() {
  const el = textareaElement();
  if (!el) return;
  if (el.getAttribute('data-testid') !== 'assistant-composer-input') {
    el.setAttribute('data-testid', 'assistant-composer-input');
  }
  if (el.getAttribute('aria-label') !== '消息') {
    el.setAttribute('aria-label', '消息');
  }
}

onMounted(syncTextareaAttrs);
watch(senderRef, () => {
  void nextTick(syncTextareaAttrs);
});

async function focusAndSelect(token?: string) {
  await nextTick();
  const el = textareaElement();
  if (!el) {
    senderRef.value?.focus({ cursor: 'end' });
    return;
  }
  el.focus();
  if (token) {
    const start = el.value.indexOf(token);
    if (start >= 0) {
      el.setSelectionRange(start, start + token.length);
      return;
    }
  }
  const end = el.value.length;
  el.setSelectionRange(end, end);
}

async function focusWithHint(hint?: string) {
  pendingPick = null;
  if (hint) customPlaceholder.value = hint;
  pulseFocus.value = true;
  await focusAndSelect();
  setTimeout(() => {
    pulseFocus.value = false;
  }, 1100);
}

async function prefill(text: string, selectToken?: string) {
  pendingPick = null;
  customPlaceholder.value = '';
  emit('update:content', text);
  await focusAndSelect(selectToken);
}

async function chooseFiles(options?: ChooseFilesOptions) {
  pickerAccept.value = options?.accept || DEFAULT_ACCEPT;
  pendingPick = options?.afterPickPrompt
    ? { prompt: options.afterPickPrompt, selectToken: options.selectToken }
    : null;
  await nextTick();
  picker.value?.click();
}

function onPickerCancel() {
  pendingPick = null;
  pickerAccept.value = DEFAULT_ACCEPT;
}

async function pick(event: Event) {
  const input = event.target as HTMLInputElement;
  const chosen = Array.from(input.files ?? []);
  input.value = '';
  const pending = pendingPick;
  pendingPick = null;
  pickerAccept.value = DEFAULT_ACCEPT;
  if (!chosen.length) return;
  emit('picked', chosen);
  if (pending?.prompt && !props.content.trim()) {
    emit('update:content', pending.prompt);
    await focusAndSelect(pending.selectToken);
  } else {
    await focusAndSelect();
  }
}

function handleChange(next: string, onTrigger?: (info?: string | false) => void) {
  if (next && customPlaceholder.value) customPlaceholder.value = '';
  if (next === '/') {
    onTrigger?.('slash');
  } else {
    onTrigger?.(false);
  }
  emit('update:content', next);
}

async function handleSelectSuggestion(value: string) {
  if (value === 'audit') {
    emit('update:content', '请盘点全库缺件和证照到期情况。');
    await nextTick();
    handleSubmit();
    return;
  }
  if (value === 'search_perf') {
    emit('update:content', '');
    await focusWithHint('例如：帮我找近三年 100 万以上带合同签章和验收证明的巡检业绩…');
    return;
  }
  if (value === 'search_person') {
    emit('update:content', '');
    await focusWithHint('例如：对比现有项目经理人选，看谁的证书和近半年社保最齐全…');
    return;
  }
  if (value === 'intake') {
    emit('update:content', '');
    await chooseFiles({
      accept: '.pdf,.png,.jpg,.jpeg,.zip',
      afterPickPrompt: '帮我把这些资料查重拆页并识别，整理成入库草案。',
    });
    return;
  }
  if (value === 'template') {
    emit('update:content', '');
    await chooseFiles({
      accept: '.docx',
      afterPickPrompt: '请解析我上传的参考 Word 表格，并从公司档案中查找【请填写要填入的业绩或人员条件】填入该表。',
      selectToken: '【请填写要填入的业绩或人员条件】',
    });
  }
}

function handleSubmit() {
  if (!canSend.value || suggestionOpen.value) return;
  customPlaceholder.value = '';
  emit('send');
}

function handlePasteFile(fileList: FileList) {
  const list = Array.from(fileList);
  if (list.length) emit('picked', list);
}

defineExpose({
  focus: () => focusAndSelect(),
  focusWithHint,
  prefill,
  chooseFiles,
});
</script>

<template>
  <div class="assistant-composer">
    <div class="assistant-composer-inner">
      <input
        ref="picker"
        type="file"
        hidden
        multiple
        :accept="pickerAccept"
        data-testid="assistant-composer-files"
        @change="pick"
        @cancel="onPickerCancel"
      />

      <Suggestion
        :items="() => slashItems"
        :on-select="handleSelectSuggestion"
        :on-open-change="(open) => { suggestionOpen = open; }"
        block
      >
        <template #default="slotProps">
          <Sender
            ref="senderRef"
            :value="content"
            :loading="running || waiting"
            :disabled="disabled"
            :send-disabled="!canSend"
            :placeholder="placeholderText"
            :auto-size="{ minRows: 2, maxRows: 6 }"
            :suffix="false"
            submit-type="enter"
            class="assistant-ax-sender"
            :class="{ 'pulse-focus': pulseFocus }"
            :styles="{
              content: { padding: '12px 14px 4px' },
              input: { fontSize: '14px', lineHeight: '1.62', padding: 0 },
              footer: { padding: '6px 12px 10px' },
            }"
            :on-change="(next) => handleChange(next, slotProps?.onTrigger)"
            :on-key-down="(event) => slotProps?.onKeyDown(event)"
            :on-submit="handleSubmit"
            :on-cancel="() => emit('stop')"
            :on-paste-file="handlePasteFile"
          >
            <template #header>
              <SenderHeader
                :open="files.length > 0"
                :closable="false"
                :styles="{ header: { display: 'none' }, content: { padding: '10px 12px 6px' } }"
              >
                <ul class="assistant-file-cards">
                  <li v-for="(file, index) in files" :key="`${file.name}:${index}`" class="assistant-file-card-item">
                    <FileCard
                      size="small"
                      type="file"
                      :name="file.name"
                      :byte="file.size"
                      :description="/\.docx$/i.test(file.name) ? '参考 Word 模板' : '待处理原件'"
                      :styles="{
                        file: {
                          background: /\.docx$/i.test(file.name) ? 'var(--info-soft)' : 'var(--bg-surface)',
                          borderColor: /\.docx$/i.test(file.name) ? 'var(--info-border)' : 'var(--border-hairline)',
                          paddingRight: '28px',
                        },
                      }"
                    />
                    <button
                      type="button"
                      class="assistant-file-card-remove"
                      :aria-label="`移除 ${file.name}`"
                      @click="emit('remove', index)"
                    >
                      <Icon name="x" :size="12" />
                    </button>
                  </li>
                </ul>
              </SenderHeader>
            </template>

            <template #footer="{ info }">
              <Flex justify="space-between" align="center" gap="small" wrap="wrap" class="assistant-sender-footer">
                <Space :size="4" align="center" wrap>
                  <Tooltip title="上传成套原件（PDF / 图片 / ZIP）或参考 Word（.docx）">
                    <Button
                      type="text"
                      size="small"
                      class="assistant-sender-tool"
                      :disabled="disabled"
                      @click="chooseFiles()"
                    >
                      <template #icon><Icon name="attachment" :size="15" /></template>
                      <span class="assistant-tool-label">添加文件</span>
                    </Button>
                  </Tooltip>
                  <Divider type="vertical" class="assistant-footer-divider" />
                  <span v-if="waiting" class="assistant-footer-status" role="status">
                    请先在上方提问卡片提交回答，或点击右侧停止按钮取消提问
                  </span>
                  <span v-else class="assistant-footer-note">
                    输入 <code>/</code> 快捷指令 · 支持拖拽与 Ctrl+V 粘贴截图
                  </span>
                </Space>

                <Space :size="8" align="center">
                  <span class="assistant-footer-shortcut">Enter 发送 · Shift+Enter 换行</span>
                  <Tooltip v-if="running || waiting" title="停止生成">
                    <component
                      :is="info.components.LoadingButton"
                      data-testid="assistant-stop-btn"
                      aria-label="停止生成"
                    />
                  </Tooltip>
                  <Tooltip v-else :title="canSend ? '发送（Enter）' : '请输入消息或添加文件'">
                    <component
                      :is="info.components.SendButton"
                      type="primary"
                      shape="circle"
                      data-testid="assistant-send-btn"
                      aria-label="发送"
                      :disabled="!canSend"
                    />
                  </Tooltip>
                </Space>
              </Flex>
            </template>
          </Sender>
        </template>
      </Suggestion>

      <div class="assistant-composer-footnote">
        自动拆页查重与扫描页识别 · 核对原件后写入档案库
      </div>
    </div>
  </div>
</template>
