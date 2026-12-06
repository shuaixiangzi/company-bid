<script setup lang="ts">
import { computed, h } from 'vue';
import { Prompts, Welcome, type PromptProps } from 'ant-design-x-vue';
import Icon from '@/components/Icon.vue';

export interface StarterAction {
  mode: 'send' | 'focus' | 'attach';
  text?: string;
  placeholder?: string;
  accept?: string;
  selectToken?: string;
}

const emit = defineEmits<{ start: [action: StarterAction] }>();

const starterDefs: Array<{
  key: string;
  title: string;
  detail: string;
  tag: string;
  tone: 'brand' | 'info' | 'warning' | 'success';
  icon: 'upload' | 'library' | 'shield' | 'file' | 'edit' | 'diff';
  action: StarterAction;
}> = [
  {
    key: 'intake',
    title: '成套资料查重入库',
    detail: '选择或拖入 PDF、图片、ZIP；免费拆页查重，先报扫描页 OCR 费用再确认识别。',
    tag: '选原件入库',
    tone: 'brand',
    icon: 'upload',
    action: {
      mode: 'attach',
      accept: '.pdf,.png,.jpg,.jpeg,.zip',
      text: '帮我把这些资料查重拆页，先报 OCR 费用再整理入库草案。',
    },
  },
  {
    key: 'search',
    title: '按标书条件筛业绩与人员',
    detail: '聚焦输入框，直接用大白话描述你的年份、金额、证明或人员证书要求即可自由提问。',
    tag: '自由提问',
    tone: 'info',
    icon: 'library',
    action: {
      mode: 'focus',
      placeholder: '直接用大白话描述标书条件，例如：找近三年 100 万以上带验收的巡检业绩，再对比最稳的项目经理人选…',
    },
  },
  {
    key: 'audit',
    title: '全库缺件与到期体检',
    detail: '无需补充条件，点击立即盘点全库未标注证明的业绩与临近到期的证照、社保。',
    tag: '一键发起',
    tone: 'warning',
    icon: 'shield',
    action: {
      mode: 'send',
      text: '请盘点全库缺件和证照到期情况。',
    },
  },
  {
    key: 'template',
    title: '按参考 Word 填表',
    detail: '选择参考 .docx 表格模板，选好后补充要填入的业绩/人员要求，保留原版式导出。',
    tag: '选模板导表',
    tone: 'success',
    icon: 'file',
    action: {
      mode: 'attach',
      accept: '.docx',
      text: '请解析我上传的参考 Word 表格，并从公司档案中查找【请填写要填入的业绩或人员条件】填入该表。',
      selectToken: '【请填写要填入的业绩或人员条件】',
    },
  },
  {
    key: 'personnel_status',
    title: '维护人员在建 / 可派状态',
    detail: '用自然语言批量更新在职、在建占用项目或预计释放日期，生成确认卡核对后生效并通知全员。',
    tag: '确认卡变更',
    tone: 'warning',
    icon: 'edit',
    action: {
      mode: 'focus',
      placeholder: '例如：把姜刚的状态改为可拟派，清空在建项目；或把张三设为在建占用“酒泉项目”，预计 2027-03-01 释放…',
    },
  },
  {
    key: 'checklist_compare',
    title: '粘贴招标条件逐项对账',
    detail: '直接粘贴招标资格/评分要求段落，助手逐条对照公司业绩、人员与证照原件并标出缺口。',
    tag: '条件对账',
    tone: 'info',
    icon: 'diff',
    action: {
      mode: 'focus',
      placeholder: '把招标文件中的业绩要求、项目经理/安全员要求或资质条款粘贴在这里，帮你逐条核对库内原件…',
    },
  },
];

const byKey = new Map(starterDefs.map((item) => [item.key, item]));

const promptItems = computed<PromptProps[]>(() =>
  starterDefs.map((item) => ({
    key: item.key,
    icon: h('span', { class: `assistant-prompt-icon tone-${item.tone}` }, [h(Icon, { name: item.icon, size: 16 })]),
    label: h('span', { class: 'assistant-starter-heading' }, [
      h('strong', item.title),
      h('span', { class: `badge badge-${item.tone}` }, item.tag),
    ]),
    description: item.detail,
  })),
);

function handleItemClick(info: { data: PromptProps }) {
  const matched = byKey.get(info.data.key);
  if (matched) emit('start', matched.action);
}
</script>

<template>
  <section class="assistant-welcome">
    <Welcome
      variant="borderless"
      class="assistant-ax-welcome"
      :icon="h('span', { class: 'assistant-emblem' }, [h(Icon, { name: 'message', size: 26 })])"
      :title="h('h1', { class: 'assistant-welcome-h1' }, '公司档案智能助手')"
      description="从成套原件入库、自由多轮查档到参考 Word 填表，像和资深标书助理一样直接对话办理。"
    />
    <Prompts
      :items="promptItems"
      wrap
      class="assistant-ax-prompts"
      :styles="{
        list: { display: 'grid', gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', gap: '12px', width: '100%' },
        item: {
          flex: 'none',
          width: '100%',
          margin: 0,
          padding: '15px 17px',
          borderRadius: '11px',
          borderColor: 'var(--border-hairline)',
          background: 'var(--bg-surface)',
        },
      }"
      :on-item-click="handleItemClick"
    />
  </section>
</template>
