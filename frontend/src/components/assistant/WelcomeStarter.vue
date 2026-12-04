<script setup lang="ts">
import Icon from '@/components/Icon.vue';
const emit = defineEmits<{ start: [text: string, attach: boolean] }>();
const starters = [
  { title: '成套资料查重入库', detail: '拖入 PDF、图片或 ZIP，免费拆页查重，先报识别费用。', tag: '成套原件', tone: 'brand', text: '帮我把附件查重拆页，先报 OCR 费用再核对入库。', attach: true },
  { title: '按标书条件筛业绩与人员', detail: '按年份、金额和所需证明筛查，随时打开原件核对。', tag: '组合筛查', tone: 'info', text: '帮我查近五年巡检业绩，并列出可核对的证明。', attach: false },
  { title: '全库缺件与到期体检', detail: '查找未标注的发票、验收和临近到期的证照。', tag: '档案体检', tone: 'warning', text: '请盘点全库缺件和证照到期情况。', attach: false },
  { title: '按参考 Word 填表', detail: '拖入参考 .docx，保留原表版式并确认列映射。', tag: 'Word 导出', tone: 'success', text: '用这份参考 Word 填写当前工作篮的档案。', attach: true },
];
</script>

<template>
  <section class="assistant-welcome">
    <span class="assistant-emblem"><Icon name="message" :size="27" /></span>
    <h1>公司档案智能助手</h1>
    <p>从原件入库、组合查档到 Word 摘录，按对话继续核对与办理。</p>
    <div class="assistant-starters">
      <button v-for="item in starters" :key="item.title" type="button" class="assistant-starter" @click="emit('start', item.text, item.attach)">
        <span class="assistant-starter-heading"><strong>{{ item.title }}</strong><span class="badge" :class="`badge-${item.tone}`">{{ item.tag }}</span></span>
        <span>{{ item.detail }}</span>
      </button>
    </div>
  </section>
</template>
