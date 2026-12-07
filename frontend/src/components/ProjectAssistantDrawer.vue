<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { Alert, Button, Drawer, Select, Space, Spin, Tag } from 'ant-design-vue';
import antdZhCN from 'ant-design-vue/es/locale/zh_CN';
import { XProvider } from 'ant-design-x-vue';
import type { AssistantAction } from '@/api/assistantTypes';
import type { ArchiveSearchMatch } from '@/api/types';
import ChatComposer from '@/components/assistant/ChatComposer.vue';
import ChatMessageItem from '@/components/assistant/ChatMessageItem.vue';
import CompanyMaterialDetailModal from '@/components/CompanyMaterialDetailModal.vue';
import CompanyMaterialPreviewModal from '@/components/CompanyMaterialPreviewModal.vue';
import Icon from '@/components/Icon.vue';
import { useArchiveConversation } from '@/composables/useArchiveConversation';
import { w1Theme } from '@/styles/w1Theme';
import type { MaterialPreviewTarget } from '@/utils/materialPreview';
import '@/styles/assistant.css';

const props = defineProps<{
  open: boolean;
  projectName?: string;
  adoptedPerformanceKeys: string[];
  adoptedPersonnelRoles: Record<string, string[]>;
  rolePresets: string[];
}>();

const emit = defineEmits<{
  close: [];
  adopt: [payload: { item: ArchiveSearchMatch; role?: string }];
  adoptKeys: [groupKeys: string[]];
}>();

const chat = useArchiveConversation({ syncRoute: false, active: () => props.open });
const {
  threadId,
  threads,
  detail,
  busy,
  actionBusy,
  loading,
  running,
  waiting,
  selected,
  error,
  disconnected,
  content,
  files,
  scrollSignal,
} = chat;

const stream = ref<HTMLElement | null>(null);
const composer = ref<InstanceType<typeof ChatComposer> | null>(null);
const group = ref<ArchiveSearchMatch | null>(null);
const materialId = ref<string | null>(null);
const preview = ref<MaterialPreviewTarget | null>(null);

const messages = computed(() => detail.value?.messages ?? []);

const threadOptions = computed(() =>
  threads.value.map((t) => ({
    value: t.thread_id,
    label: t.title || '未命名对话',
  })),
);

const quickPrompts = computed(() => [
  {
    label: '推荐可拟派项目经理',
    text: '请查出当前在职且可拟派的人员档案，对比职称、证书与社保情况，并展示资料套表卡片方便我采纳到本项目。',
  },
  {
    label: '筛选近三年优质业绩',
    text: '请检索近三年阴保/防腐/管网相关业绩，列出金额、业主及签章/发票/验收齐全情况，并展示资料套表卡片。',
  },
  {
    label: '排查在建释放与缺件',
    text: '请检查当前标记在建占用人员是否已过预计释放日期，并盘点缺少劳动合同或社保标注的人员。',
  },
]);

watch(
  () => scrollSignal.value.seq,
  async () => {
    if (scrollSignal.value.kind === 'none') return;
    await nextTick();
    const node = stream.value;
    if (node) node.scrollTop = node.scrollHeight;
  },
);

function pickPrompt(text: string) {
  content.value = text;
  void chat.send();
}

function onSelectThread(value: unknown) {
  if (typeof value === 'string' && value) void chat.select(value);
}

async function handleAction(req: AssistantAction) {
  await chat.action(req);
  if (req.action === 'confirm_mutation') {
    window.dispatchEvent(new Event('company-bid:notifications-refresh'));
  }
}

function adoptBasket() {
  if (!selected.value.length) return;
  emit('adoptKeys', [...selected.value]);
}

function closeMaterial() {
  group.value = null;
  materialId.value = null;
}

function openMaterialFromPreview(id: string) {
  preview.value = null;
  materialId.value = id;
}
</script>

<template>
  <Drawer
    :open="open"
    :width="760"
    :z-index="1000"
    :keyboard="!(group || materialId || preview)"
    placement="right"
    :destroy-on-close="false"
    :body-style="{ padding: 0, display: 'flex', flexDirection: 'column', overflow: 'hidden', background: '#faf7f2' }"
    data-testid="project-assistant-drawer"
    @close="emit('close')"
  >
    <template #title>
      <div class="pad-header">
        <span class="pad-title">档案智能助手 · 辅助挑选</span>
        <Tag v-if="projectName" :bordered="false" color="volcano" style="margin: 0; max-width: 240px; overflow: hidden; text-overflow: ellipsis;">
          {{ projectName }}
        </Tag>
      </div>
    </template>

    <template #extra>
      <Space :size="6">
        <Select
          :value="threadId || undefined"
          :options="threadOptions"
          placeholder="选择历史对话"
          size="small"
          style="width: 170px"
          :disabled="busy || running"
          @change="onSelectThread"
        />
        <Button size="small" :disabled="busy || running" @click="chat.create">
          <template #icon><Icon name="plus" :size="13" /></template>
          新对话
        </Button>
      </Space>
    </template>

    <XProvider :theme="w1Theme" :locale="antdZhCN">
      <div class="pad-stage">
        <div class="pad-tip-bar">
          <span>在对话中让助手<strong>展示资料套表卡片</strong>后，可直接点每条候选右侧的「采纳到本项目」同步回清单。</span>
          <Button
            v-if="selected.length"
            type="primary"
            size="small"
            data-testid="adopt-assistant-basket-btn"
            @click="adoptBasket"
          >
            采纳工作篮 {{ selected.length }} 套
          </Button>
        </div>

        <div ref="stream" class="pad-stream">
          <Alert v-if="disconnected" type="warning" show-icon message="正在恢复实时连接…" style="margin-bottom: 10px" />
          <div v-if="loading" class="pad-loading"><Spin size="small" /> <span>正在加载对话…</span></div>

          <div v-else-if="!messages.length" class="pad-empty">
            <h3>把招标条件直接贴给助手，帮你挑人选和业绩</h3>
            <p>支持自然语言筛选、原件预览与变更确认卡；也可以关闭本抽屉，直接用左侧系统筛选器零费用秒选。</p>
            <div class="pad-quick-grid">
              <button
                v-for="item in quickPrompts"
                :key="item.label"
                type="button"
                class="pad-quick-btn"
                :disabled="busy || running"
                @click="pickPrompt(item.text)"
              >
                <strong>{{ item.label }}</strong>
                <span>{{ item.text }}</span>
              </button>
            </div>
          </div>

          <template v-if="detail">
            <ChatMessageItem
              v-for="message in messages"
              :key="message.message_id"
              :message="message"
              :state="detail.state"
              :disabled="busy || actionBusy || running || waiting"
              :answer-disabled="busy || !waiting"
              :adoptable="true"
              :adopted-performance-keys="adoptedPerformanceKeys"
              :adopted-personnel-roles="adoptedPersonnelRoles"
              :role-presets="rolePresets"
              @action="handleAction"
              @answer="chat.answer"
              @group="(val) => { materialId = null; group = val; }"
              @preview="preview = $event"
              @attach="composer?.chooseFiles({ accept: '.docx' })"
              @adopt="emit('adopt', $event)"
            />
          </template>
        </div>

        <div v-if="error" style="padding: 6px 14px 0; background: #fffdf9;">
          <Alert type="error" show-icon closable role="alert" :message="error" @close="error = ''" />
        </div>

        <div class="pad-composer-wrap">
          <ChatComposer
            ref="composer"
            v-model:content="content"
            :files="files"
            :running="running"
            :waiting="waiting"
            :disabled="busy || loading || (!!threadId && !detail)"
            @picked="chat.addFiles"
            @remove="files.splice($event, 1)"
            @send="chat.send"
            @stop="chat.stop"
          />
        </div>
      </div>
    </XProvider>
  </Drawer>

  <CompanyMaterialDetailModal
    v-if="group || materialId"
    :group="group"
    :material-id="materialId"
    :active="!preview"
    @close="closeMaterial"
    @select="materialId = $event"
    @preview="preview = $event"
  />
  <CompanyMaterialPreviewModal
    v-if="preview"
    :target="preview"
    @close="preview = null"
    @detail="openMaterialFromPreview"
  />
</template>

<style scoped>
.pad-header {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.pad-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--ink-primary, #1f1b16);
}
.pad-stage {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  overflow: hidden;
}
.pad-tip-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 16px;
  background: #f5efe6;
  border-bottom: 1px solid #e6ddd0;
  font-size: 12px;
  color: #5c5147;
  flex-shrink: 0;
}
.pad-stream {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.pad-loading {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 36px 0;
  color: #7c7166;
  font-size: 13px;
}
.pad-empty {
  padding: 28px 12px;
  text-align: center;
}
.pad-empty h3 {
  margin: 0 0 6px;
  font-size: 16px;
  font-weight: 600;
  color: #1f1b16;
}
.pad-empty p {
  margin: 0 auto 18px;
  max-width: 460px;
  font-size: 13px;
  color: #6e6358;
  line-height: 1.5;
}
.pad-quick-grid {
  display: flex;
  flex-direction: column;
  gap: 10px;
  max-width: 520px;
  margin: 0 auto;
  text-align: left;
}
.pad-quick-btn {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid #e4dbd0;
  background: #fffdf9;
  cursor: pointer;
  transition: border-color 0.15s ease, background 0.15s ease;
}
.pad-quick-btn:hover {
  border-color: #c2532d;
  background: #fff9f5;
}
.pad-quick-btn strong {
  font-size: 13px;
  color: #1f1b16;
}
.pad-quick-btn span {
  font-size: 12px;
  color: #75695d;
  line-height: 1.45;
}
.pad-composer-wrap {
  border-top: 1px solid #e6ddd0;
  background: #fffdf9;
  padding: 8px 14px 12px;
  flex-shrink: 0;
}
</style>
