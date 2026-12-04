<script setup lang="ts">
import { computed } from 'vue';
import { parseSafeMarkdown } from '@/utils/safeMarkdown';
import MarkdownInline from './MarkdownInline.vue';
const props = defineProps<{ text: string }>();
const blocks = computed(() => parseSafeMarkdown(props.text));
</script>

<template>
  <div class="assistant-prose">
    <template v-for="block in blocks">
      <p v-if="block.kind === 'paragraph'"><MarkdownInline :tokens="block.content" /></p>
      <component v-else-if="block.kind === 'heading'" :is="`h${Math.max(2, block.level)}`"><MarkdownInline :tokens="block.content" /></component>
      <component v-else-if="block.kind === 'list'" :is="block.ordered ? 'ol' : 'ul'">
        <li v-for="(item, itemIndex) in block.items" :key="itemIndex"><MarkdownInline :tokens="item" /></li>
      </component>
      <div v-else class="assistant-table-wrap">
        <table class="table"><thead><tr><th v-for="(cell, cellIndex) in block.headers" :key="cellIndex" scope="col"><MarkdownInline :tokens="cell" /></th></tr></thead>
          <tbody><tr v-for="(row, rowIndex) in block.rows" :key="rowIndex"><td v-for="(cell, cellIndex) in row" :key="cellIndex"><MarkdownInline :tokens="cell" /></td></tr></tbody></table>
      </div>
    </template>
  </div>
</template>
